# -*- coding: utf-8 -*-
"""引擎编排器：注入上下文/凭据/离线开关，调用已验证的部署实现，
把阶段钩子与 stdout 转成结构化事件流。GUI/API/CLI 共用。"""
import os
import traceback

from . import context, offline
from . import pg_impl, ha_impl

# 各模式阶段权重（百分比按累计权重折算；done 恒为 100）
STAGE_WEIGHTS = {
    "single": {"env": 5, "optimize": 5, "deps": 10, "user": 5,
               "compile": 45, "initdb": 15, "service": 15},
    "master_slave": {"master": 45, "sshkey": 5, "slaves": 30,
                     "master_repl": 5, "slave_repl": 10, "verify": 5},
    "ha": {"env": 5, "sshkey": 3, "optimize": 5, "compile": 35,
           "etcd": 15, "patroni": 20, "verify": 17},
    "bundle": {"pg": 15, "etcd": 10, "wheels": 20, "rpms": 45, "pack": 10},
    "teardown": {"clean": 90, "check": 10},
}

ORCHESTRATORS = {
    "single": lambda cfg: pg_impl.pg_standalone_deploy(cfg),
    "master_slave": lambda cfg: pg_impl.pg_master_slave_deploy(cfg),
    "ha": lambda cfg: ha_impl.pg_ha_cluster_deploy(cfg),
}


def deploy_hosts(config):
    mode = config.get("_MODE")
    if mode == "ha":
        return config["NODE_IPS"]
    if mode == "master_slave":
        return [config["MASTER_IP"]] + config["SLAVE_IPS"]
    return [config["MASTER_IP"]]


def _inject(config):
    creds = config.get("_HOST_CREDS", {})
    pg_impl.HOST_CREDS = creds
    ha_impl.HOST_CREDS = creds
    off = bool(config.get("_OFFLINE"))
    pg_impl.OFFLINE = off
    ha_impl.OFFLINE = off
    ha_impl.CONF_OVERRIDES = config.get("CONF_OVERRIDES") or {}
    ha_impl.LOG_POLICY = {"keep_days": config.get("LOG_KEEP_DAYS"),
                          "max_mb": config.get("LOG_MAX_MB")}
    return off


def _reset():
    pg_impl.OFFLINE = False
    ha_impl.OFFLINE = False
    pg_impl.HOST_CREDS = {}
    ha_impl.HOST_CREDS = {}
    ha_impl.CONF_OVERRIDES = {}
    ha_impl.LOG_POLICY = {}
    context.set_current(None)


def _ensure_pg_package(config, ctx):
    """在线模式包路径留空：多源自动下载（同版本缓存复用）；填写则校验存在。

    下载/上传的包统一落 data/packages/，与浏览器上传入口同目录。
    """
    pkg = config.get("PG_INSTALL_PACKAGE") or ""
    if pkg:
        if not os.path.exists(pkg):
            raise RuntimeError(f"PG 源码包不存在: {pkg}")
        return
    from . import bundle
    ver = config.get("PG_VERSION") or "16.16"
    cache_dir = os.path.join(os.environ.get("PG_DEPLOY_DATA_DIR", "data"), "packages")
    os.makedirs(cache_dir, exist_ok=True)
    dest = os.path.join(cache_dir, f"postgresql-{ver}.tar.gz")
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        ctx.log(f"复用已缓存的 PG 源码包: {dest}")
    else:
        ctx.log(f"未填写 PG 源码包，在线自动下载（版本 {ver}，多源依次尝试）…")
        tmp = dest + ".downloading"
        if not bundle.fetch_pg_source(ver, tmp, ctx):
            raise RuntimeError("PG 源码包下载失败（所有源不可达），请填写本地包路径或上传安装包")
        os.replace(tmp, dest)   # 原子落盘：中断不会留下半截包被后续误当缓存复用
    config["PG_INSTALL_PACKAGE"] = dest
    config["PG_VERSION"] = pg_impl.extract_pg_version_from_package(dest)


def run_deploy(mode, config, ctx):
    """执行一次部署任务（在任务线程内调用）。结果经 ctx 事件发出。"""
    ctx.set_stage_weights(STAGE_WEIGHTS[mode])
    context.set_current(ctx)
    off = _inject(config)
    ctx.offline = off
    hosts = deploy_hosts(config)
    for h in hosts:
        ctx.host_status(h, "pending")
    try:
        with context.capture_stdout(ctx):
            if off:
                ctx.emit("stage", key="offline", label="离线环境准备", percent=0)
                bundle = offline.extract_bundle(config["_OFFLINE_BUNDLE"])
                # 复用已验证的本地包上传逻辑：PG/etcd 指向解压出的组件
                config["PG_INSTALL_PACKAGE"] = bundle["pg"]
                config["ETCD_LOCAL_PACKAGE"] = bundle["etcd"]
                config["PG_VERSION"] = bundle["manifest"].get("pg_version", config.get("PG_VERSION", "16.16"))
                for h in hosts:
                    cred = config.get("_HOST_CREDS", {}).get(h, {})
                    ctx.host_status(h, "running", "离线环境准备")
                    ok, msg = offline.prepare_host(
                        h, cred.get("user", config["SSH_USER"]),
                        cred.get("pass", config["SSH_PASS"]),
                        cred.get("port", config["SSH_PORT"]), bundle)
                    ctx.host_status(h, "ok" if ok else "failed", msg)
                    if not ok:
                        ctx.emit("done", success=False, error=msg)
                        return False
            else:
                _ensure_pg_package(config, ctx)
            ok = ORCHESTRATORS[mode](config)
            if ok and not ctx.cancelled:
                # 日志清理三模式统一安装（保留策略随表单，缺省 7 天/1024MB）；失败仅告警不影响部署结果
                for h in hosts:
                    cred = config.get("_HOST_CREDS", {}).get(h, {})
                    if not pg_impl.setup_log_cleanup(
                            h, cred.get("user", config["SSH_USER"]),
                            cred.get("pass", config["SSH_PASS"]),
                            cred.get("port", config["SSH_PORT"]), config):
                        ctx.log(f"⚠️ {h} 日志清理安装失败，请手动检查 pg-log-clean.timer", level="warn")
                # 连接池（可选，默认关）：逐机安装，失败仅告警不影响部署结果
                if config.get("POOL_ENABLED"):
                    for h in hosts:
                        cred = config.get("_HOST_CREDS", {}).get(h, {})
                        if not pg_impl.setup_pg_pool(
                                h, cred.get("user", config["SSH_USER"]),
                                cred.get("pass", config["SSH_PASS"]),
                                cred.get("port", config["SSH_PORT"]), config):
                            ctx.log(f"⚠️ {h} 连接池安装未完成（缺包/缺二进制），请手动检查", level="warn")
        if ctx.cancelled:
            ctx.emit("done", success=False, cancelled=True)
            return False
        for h in hosts:
            ctx.host_status(h, "ok" if ok else "failed")
        ctx.emit("done", success=bool(ok))
        return bool(ok)
    except context.DeployCancelled:
        ctx.emit("done", success=False, cancelled=True)
        return False
    except Exception as e:
        ctx.log(traceback.format_exc(), level="error")
        ctx.emit("done", success=False, error=str(e))
        return False
    finally:
        _reset()


def run_deploy_multi_single(config, ctx):
    """单机多台：逐机部署独立单机实例（同参数、互不关联）。

    复用已验证的单机编排 pg_standalone_deploy；某台失败不影响其余机器，
    结果逐机汇总。config["_MULTI_SINGLE"] 为逐机构建的单机 config 列表。
    """
    configs = config["_MULTI_SINGLE"]
    ctx.set_stage_weights({"hosts": 100})
    context.set_current(ctx)
    off = _inject(config)
    ctx.offline = off
    hosts = [c["MASTER_IP"] for c in configs]
    for h in hosts:
        ctx.host_status(h, "pending")
    n = len(configs)
    ok_all = True
    try:
        with context.capture_stdout(ctx):
            bundle = None
            if off:
                ctx.emit("stage", key="offline", label="离线环境准备", percent=0)
                bundle = offline.extract_bundle(config["_OFFLINE_BUNDLE"])
            else:
                # 同参数逐机部署：下载一次，各机共用同一本地包
                _ensure_pg_package(configs[0], ctx)
                for c in configs[1:]:
                    c["PG_INSTALL_PACKAGE"] = configs[0]["PG_INSTALL_PACKAGE"]
                    c["PG_VERSION"] = configs[0]["PG_VERSION"]
            for i, cfg_i in enumerate(configs, 1):
                context.check_cancel()
                h = cfg_i["MASTER_IP"]
                cred = config.get("_HOST_CREDS", {}).get(h, {})
                user = cred.get("user", config["SSH_USER"])
                pw = cred.get("pass", config["SSH_PASS"])
                port = cred.get("port", config["SSH_PORT"])
                ctx.emit("stage", key="hosts",
                         label=f"({i}/{n}) {h} 单机部署", percent=round((i - 1) / n * 100))
                ctx.host_status(h, "running")
                if off:
                    cfg_i["PG_INSTALL_PACKAGE"] = bundle["pg"]
                    cfg_i["PG_VERSION"] = bundle["manifest"].get(
                        "pg_version", cfg_i.get("PG_VERSION", "16.16"))
                    ok, msg = offline.prepare_host(h, user, pw, port, bundle)
                    if not ok:
                        ctx.host_status(h, "failed", msg)
                        ok_all = False
                        continue
                ok = pg_impl.pg_standalone_deploy(cfg_i)
                if ok and not ctx.cancelled:
                    if not pg_impl.setup_log_cleanup(h, user, pw, port, cfg_i):
                        ctx.log(f"⚠️ {h} 日志清理安装失败，请手动检查 pg-log-clean.timer", level="warn")
                    if cfg_i.get("POOL_ENABLED") and not pg_impl.setup_pg_pool(h, user, pw, port, cfg_i):
                        ctx.log(f"⚠️ {h} 连接池安装未完成（缺包/缺二进制），请手动检查", level="warn")
                ctx.host_status(h, "ok" if ok else "failed")
                ok_all = ok_all and bool(ok)
        if ctx.cancelled:
            ctx.emit("done", success=False, cancelled=True)
            return False
        ctx.emit("done", success=ok_all)
        return ok_all
    except context.DeployCancelled:
        ctx.emit("done", success=False, cancelled=True)
        return False
    except Exception as e:
        ctx.log(traceback.format_exc(), level="error")
        ctx.emit("done", success=False, error=str(e))
        return False
    finally:
        _reset()


def run_bundle(params, ctx):
    """制作离线包（任务线程内调用）。"""
    from . import bundle
    ctx.set_stage_weights(STAGE_WEIGHTS["bundle"])
    context.set_current(ctx)
    try:
        with context.capture_stdout(ctx):
            ok, result = bundle.make_bundle(params, ctx)
        if ctx.cancelled:
            ctx.emit("done", success=False, cancelled=True)
            return False
        if ok:
            ctx.emit("done", success=True, bundle=result)
        else:
            ctx.emit("done", success=False, error=result)
        return ok
    except context.DeployCancelled:
        ctx.emit("done", success=False, cancelled=True)
        return False
    except Exception as e:
        ctx.log(traceback.format_exc(), level="error")
        ctx.emit("done", success=False, error=str(e))
        return False
    finally:
        context.set_current(None)


def run_teardown(config, ctx):
    """卸载清理（复用已验证的 teardown 逻辑，见 teardown 模块）。"""
    from . import teardown
    ctx.set_stage_weights(STAGE_WEIGHTS["teardown"])
    context.set_current(ctx)
    _inject(config)
    try:
        with context.capture_stdout(ctx):
            ok = teardown.teardown_hosts(config, ctx)
        ctx.emit("done", success=bool(ok))
        return bool(ok)
    except context.DeployCancelled:
        ctx.emit("done", success=False, cancelled=True)
        return False
    except Exception as e:
        ctx.log(traceback.format_exc(), level="error")
        ctx.emit("done", success=False, error=str(e))
        return False
    finally:
        _reset()