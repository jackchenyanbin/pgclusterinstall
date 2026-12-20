# -*- coding: utf-8 -*-
"""Redis 组件：单机（1~8 台独立实例）/ 主从（1 主 N 从），源码编译安装，systemd 托管。

仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
配置为整文件渲染（redis.conf）：主/单机段可编辑，从库段按表单参数自动生成（只读）。
"""
import os
import re
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

RUN_USER = "redis"
COMPILE_DEPS = "gcc make"
TOOL_CHECK = "gcc --version >/dev/null 2>&1 && make --version >/dev/null 2>&1"

FORM = [
    {"key": "version", "label": "Redis 版本", "type": "text", "default": "7.2.7",
     "placeholder": "7.2.7", "watch": True, "summary": True},
    {"key": "port", "label": "监听端口", "type": "number", "default": 6379,
     "watch": True, "summary": True, "port": True},
    {"key": "base_path", "label": "安装目录", "type": "text", "default": "/opt/redis",
     "placeholder": "/opt/redis", "watch": True, "summary": True},
    {"key": "redis_pass", "label": "访问密码（requirepass，主从共用）", "short": "访问密码",
     "type": "password", "required": True, "min_len": 6, "watch": True,
     "placeholder": "至少 6 位"},
    {"key": "package", "label": "本地 Redis 源码包（可选，留空则在线下载）",
     "short": "Redis 源码包", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/redis-7.2.7.tar.gz"},
    {"key": "url", "label": "源码包下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://download.redis.io/releases/redis-7.2.7.tar.gz"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/redis-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "Redis 版本", "type": "text", "default": "7.2.7"},
    {"key": "package", "label": "本地 Redis 源码包（可选，填写则不下载）", "type": "file"},
]

STAGE_WEIGHTS = {"deps": 15, "src": 10, "build": 50, "conf": 10, "service": 10, "verify": 5}

MODES = {
    "single": {
        "label": "单机部署", "desc": "Redis 源码编译安装，systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
    "master_slave": {
        "label": "主从部署", "desc": "1 主 N 从异步复制（replicaof），从库只读",
        "hosts": {"min": 2, "max": 8}, "role": "master_slave",
        "hint": "第 1 台为主库，其余为从库（2~8 台）", "add_label": "+ 添加从库",
        "stage_weights": {"hosts": 100},
    },
}


def default_urls(ver):
    return [
        f"https://download.redis.io/releases/redis-{ver}.tar.gz",
        f"https://mirrors.huaweicloud.com/redis/redis-{ver}.tar.gz",
        f"https://github.com/redis/redis/archive/refs/tags/{ver}.tar.gz",
    ]


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/opt/redis"
    config["prefix"] = bp
    config["src_dir"] = f"/tmp/redis-{config['version']}"
    config["conf_path"] = f"{bp}/conf/redis.conf"
    config["data_dir"] = f"{bp}/data"
    config["logs_dir"] = f"{bp}/logs"
    return config


def validate_package(config):
    # 本地包可选：填写则必须存在，留空走在线下载
    if config.get("package"):
        return common.validate_package_file(config, "package", "Redis 源码包")
    return True, ""


def render_redis_conf(config, role="master"):
    """渲染完整 redis.conf（部署与预览同一来源）；role=slave 时追加复制段。"""
    prefix, port = config["prefix"], config["port"]
    lines = [
        "# 由 deploykit 生成 · Redis " + ("主从" if config.get("_MODE") == "master_slave" else "单机"),
        f"# 日志{common.log_policy_text(config)}，redis-log-clean.timer 每日 03:10 清理",
        "bind 0.0.0.0",
        "protected-mode no",
        f"port {port}",
        "daemonize no",
        f"pidfile {prefix}/redis.pid",
        f"logfile {config['logs_dir']}/redis.log",
        f"dir {config['data_dir']}",
        "databases 16",
        "timeout 0",
        "tcp-keepalive 300",
        "loglevel notice",
        "",
        "# 持久化：AOF + RDB 默认快照策略",
        "appendonly yes",
        'appendfilename "appendonly.aof"',
        "appendfsync everysec",
        'dbfilename "dump.rdb"',
        "save 900 1",
        "save 300 10",
        "save 60 10000",
        "",
        "# 访问认证（主从共用同一密码）",
        f"requirepass {config['redis_pass']}",
    ]
    if role == "slave":
        lines += [
            "",
            "# 主从复制：从库只读，断线自动重连增量同步",
            f"replicaof {config['master_ip']} {port}",
            f"masterauth {config['redis_pass']}",
            "replica-read-only yes",
            "replica-serve-stale-data yes",
            "repl-diskless-sync no",
        ]
    return "\n".join(lines) + "\n"


def _conf_validator(content):
    if not content.strip():
        return False, "redis.conf 不能为空"
    if not re.search(r"^\s*port\s+\d+", content, re.M):
        return False, "redis.conf 缺少 port 指令"
    return True, ""


CONF_RULES = {
    "redis_conf": {"eof": "REDISEOF", "validator": _conf_validator},
    "redis_slave_conf": {"eof": "REDISEOF", "readonly": True, "modes": ["master_slave"]},
}


def preview(config, mode):
    content = config["CONF_OVERRIDES"].get("redis_conf") or render_redis_conf(config)
    files = [{"key": "redis_conf",
              "name": "redis.conf（主库）" if mode == "master_slave" else "redis.conf",
              "content": content,
              "note": "部署时整文件写入 conf/redis.conf；编辑后按编辑内容生效"}]
    if mode == "master_slave":
        files.append({"key": "redis_slave_conf", "name": "redis.conf（从库·只读）",
                      "content": render_redis_conf(config, role="slave"), "readonly": True,
                      "note": "从库配置由引擎按表单参数自动生成（含 replicaof/masterauth），如需修改请回到上方参数表单"})
    return files


def _unit(config):
    prefix = config["prefix"]
    return f"""[Unit]
Description=Redis (deploykit)
After=network.target

[Service]
Type=simple
User={RUN_USER}
Group={RUN_USER}
ExecStart={prefix}/bin/redis-server {config['conf_path']}
Restart=on-failure
LimitNOFILE=65535
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
"""


def _fail(msg):
    print(f"❌ {msg}")
    return False


def _cli(config, args):
    """本机 redis-cli 命令（REDISCLI_AUTH 传密码，避免命令行明文）。"""
    return (f"REDISCLI_AUTH={config['redis_pass']} {config['prefix']}/bin/redis-cli "
            f"-h 127.0.0.1 -p {config['port']} --no-auth-warning {args}")


def deploy_one(config, role="master", host=None):
    """单台部署（单机实例 / 主库 / 从库共用；role=slave 时 conf 含 replicaof）。

    host 显式指定目标机（从库场景）；缺省用 config["master_ip"]（单机/主库）。
    """
    ctx = context.get_current()
    ip = host or config["master_ip"]
    prefix, port, ver = config["prefix"], config["port"], config["version"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "安装编译依赖", 0)
        ok, msg = common.firewall_open(ssh, [port])
        if not ok:
            return _fail(f"防火墙开放端口失败: {msg}")
        ok, msg = common.ensure_user(ssh, RUN_USER)
        if not ok:
            return _fail(f"创建运行用户失败: {msg}")
        if config.get("_OFFLINE"):
            # 依赖已由离线准备阶段从 RPM 闭包安装，断网环境不再走 dnf
            ok, msg = common.run_cmds(ssh, [TOOL_CHECK])
            if not ok:
                return _fail("离线工具链不完整（gcc/make 校验失败）")
        else:
            ok, msg = common.install_deps(ssh, f"{COMPILE_DEPS} wget tar")
            if not ok:
                return _fail(f"编译依赖安装失败: {msg}")

        ctx.stage("src", "获取 Redis 源码", 0)
        pkg = f"/tmp/redis-{ver}.tar.gz"
        if config.get("_OFFLINE"):
            pkg = config["_OFFLINE_FILES"]["redis"]
            print(f"使用离线包内源码: {pkg}")
        elif config.get("package") and os.path.exists(config["package"]):
            if not ssh.upload_file(config["package"], pkg):
                return _fail("本地源码包上传失败")
            print(f"已上传本地源码包: {config['package']}")
        else:
            urls = [config["url"]] if config.get("url") else default_urls(ver)
            if not any(common.download(ssh, u, pkg)[0] for u in urls):
                return _fail("源码包下载失败（所有源不可达），可填写本地包或下载地址覆盖")
        src = config["src_dir"]
        ok, msg = common.run_cmds(ssh, [f"rm -rf {src}", f"tar -xzf {pkg} -C /tmp"])
        if not ok:
            return _fail(f"源码解压失败: {msg}")

        ctx.stage("build", "编译安装", 0)
        # MALLOC=libc：规避 jemalloc 在新工具链上的编译差异，行为稳定
        for cmd in (
            f"cd {src} && make -j$(nproc) MALLOC=libc",
            f"cd {src} && make PREFIX={prefix} install",
        ):
            code, out, err = ssh.exec_cmd(cmd, print_output=True, timeout=1800)
            if code != 0:
                return _fail(f"编译安装失败: {(err or out)[-300:]}")

        ctx.stage("conf", "写入配置", 0)
        if role == "slave":
            content = render_redis_conf(config, role="slave")
        else:
            content = config["CONF_OVERRIDES"].get("redis_conf") or render_redis_conf(config)
        ok, msg = common.write_remote_file(ssh, config["conf_path"], content, eof="REDISEOF")
        if not ok:
            return _fail(f"写入 redis.conf 失败: {msg}")
        ok, msg = common.run_cmds(ssh, [f"mkdir -p {config['data_dir']} {config['logs_dir']}",
                                        f"chown -R {RUN_USER}:{RUN_USER} {prefix}"])
        if not ok:
            return _fail(f"目录授权失败: {msg}")

        ctx.stage("service", "启动服务", 0)
        ok, msg = common.install_systemd_unit(ssh, "redis", _unit(config))
        if not ok:
            return _fail(f"服务启动失败: {msg}")

        ctx.stage("verify", "验证服务", 0)
        if not common.wait_port(ssh, port):
            return _fail(f"端口 {port} 未监听")
        _, pong, _ = ssh.exec_cmd(_cli(config, "ping"), print_output=False)
        if pong.strip() != "PONG":
            return _fail(f"PING 验证失败: {pong.strip()[:120]}")
        if role == "slave":
            if not _wait_replication(ssh, config):
                return _fail("从库复制链路未建立（master_link_status 非 up）")
            print(f"✅ Redis 从库部署成功: {ip}:{port}（已连接主库 {config['master_ip']}）")
        else:
            print(f"✅ Redis 部署成功: {ip}:{port}（PING=PONG）")
        return True
    finally:
        ssh.close()


def _wait_replication(ssh, config, tries=30, interval=2):
    """等待从库与主库完成握手/全量同步（master_link_status:up）。"""
    for _ in range(tries):
        context.check_cancel()
        _, out, _ = ssh.exec_cmd(_cli(config, "info replication"), print_output=False)
        if "master_link_status:up" in out:
            return True
        ssh.exec_cmd(f"sleep {interval}", print_output=False)
    return False


def deploy_single(config):
    """单机入口：多台时逐机独立部署（同参数、互不关联），失败不影响其余机器。"""
    hosts = config.get("hosts") or []
    if len(hosts) <= 1:
        return deploy_one(config)
    ctx = context.get_current()
    n = len(hosts)
    ok_all = True
    results = config.setdefault("_HOST_RESULTS", {})
    for i, ip in enumerate(hosts, 1):
        context.check_cancel()
        ctx.emit("stage", key="hosts",
                 label=f"({i}/{n}) {ip} 单机部署", percent=round((i - 1) / n * 100))
        ctx.host_status(ip, "running")
        ok = deploy_one(dict(config, master_ip=ip))
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip])
        ok_all = ok_all and ok
    return ok_all


def deploy_master_slave(config):
    """主从入口：先主库后逐台从库；主库失败则跳过从库（复制无从建立）。"""
    ctx = context.get_current()
    master, slaves = config["master_ip"], config["slave_ips"]
    hosts = [master] + slaves
    n = len(hosts)
    results = config.setdefault("_HOST_RESULTS", {})
    ctx.emit("stage", key="hosts", label=f"(1/{n}) {master} 主库部署", percent=0)
    ctx.host_status(master, "running")
    ok = deploy_one(config)
    results[master] = "ok" if ok else "failed"
    ctx.host_status(master, results[master])
    if not ok:
        for s in slaves:
            results[s] = "failed"
            ctx.host_status(s, "failed", "主库部署失败，跳过")
        return False
    ok_all = True
    for i, s in enumerate(slaves, 2):
        context.check_cancel()
        ctx.emit("stage", key="hosts", label=f"({i}/{n}) {s} 从库部署",
                 percent=round((i - 1) / n * 100))
        ctx.host_status(s, "running")
        ok = deploy_one(config, role="slave", host=s)
        results[s] = "ok" if ok else "failed"
        ctx.host_status(s, results[s])
        ok_all = ok_all and ok
    return ok_all


MODES["single"]["deploy"] = deploy_single
MODES["master_slave"]["deploy"] = deploy_master_slave


def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块)。"""
    out = {"component": "redis", "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    prefix = config.get("prefix", "/opt/redis")
    port = config.get("port", 6379)
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, active, _ = ssh.exec_cmd("systemctl is-active redis", print_output=False)
            _, ver, _ = ssh.exec_cmd(f"{prefix}/bin/redis-server --version", print_output=False)
            _, up, _ = ssh.exec_cmd(
                "systemctl show redis -p ActiveEnterTimestamp --value", print_output=False)
            _, repl, _ = ssh.exec_cmd(_cli(config, "info replication"), print_output=False)
        finally:
            ssh.close()
        ver_short = ver.strip().split(" ")[2] if ver.strip().startswith("Redis server") else ver.strip()
        node = {"ip": ip, "state": "running" if active.strip() == "active" else "stopped",
                "detail": ver_short, "uptime": up.strip()}
        role = re.search(r"^role:(\w+)", repl, re.M)
        if role:
            node["detail"] = f"{ver_short} · {role.group(1)}"
        out["nodes"].append(node)
        if repl.strip():
            keep = [ln for ln in repl.splitlines() if ln.strip() and not ln.startswith("#")]
            out["pre"].append({"title": f"{ip} · replication", "text": "\n".join(keep)})
    out["sections"].append({"title": "部署信息", "kv": [
        ["监听端口", port], ["安装目录", prefix],
        ["配置文件", f"{prefix}/conf/redis.conf"], ["数据目录", f"{prefix}/data"],
        ["日志目录", f"{prefix}/logs"],
        ["日志清理", f"redis-log-clean.timer（{common.log_policy_text(config)}）"]]})
    return out


def teardown(config):
    """声明式卸载规格（手动卸载无表单参数时用默认路径）。"""
    bp = config.get("prefix") or config.get("base_path") or "/opt/redis"
    return {"units": ["redis"],
            "dirs": [bp, bundle_generic.remote_dir("redis"), "/tmp/redis-*"],
            "users": [RUN_USER], "ports": [config.get("port") or 6379]}


BUNDLE = {
    "component": "redis",
    "downloads": [{
        "key": "redis", "label": "获取 Redis 源码包", "local_param": "package",
        "filename": lambda p: f"redis-{p.get('version') or '7.2.7'}.tar.gz",
        "urls": lambda p: default_urls(p.get("version") or "7.2.7"),
    }],
    "rpms": f"{COMPILE_DEPS} wget tar",
    "manifest": lambda p: {"redis_version": p.get("version") or "7.2.7"},
    "name": lambda p, el: (f"redis-offline-{p.get('version') or '7.2.7'}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": "redis", "name": "Redis", "badge": "RD",
    "desc": "内存数据库 / 缓存 · 单机 / 主从",
    "modes": MODES,
    "form": FORM,
    "bundle_form": BUNDLE_FORM,
    "build_config": build_config,
    "validate_params": lambda mode, params: common.validate_params(SPEC, mode, params),
    "validate_overrides": lambda mode, ov: common.validate_overrides(SPEC, mode, ov),
    "validate_package": validate_package,
    "conf_rules": CONF_RULES,
    "preview": preview,
    "status": query_status,
    "run_deploy": lambda mode, config, ctx: runner.run_deploy(SPEC, mode, config, ctx),
    "run_teardown": lambda config, ctx: runner.run_teardown(SPEC, config, ctx),
    "run_bundle": lambda params, ctx: bundle_generic.run_bundle(BUNDLE, params, ctx),
    "teardown": teardown,
    "log_dirs": lambda c: [c.get("logs_dir", "/opt/redis/logs")],
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, "redis", TOOL_CHECK),
}


def register():
    from .. import registry
    registry.register(SPEC)