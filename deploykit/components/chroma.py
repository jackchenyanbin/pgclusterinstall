# -*- coding: utf-8 -*-
"""Chroma 组件：单机（1~8 台独立实例），venv + pip 清华源（真机 Rocky 10 已验证）。

- 目标机 EL10 自带 python3.12；venv 内 pip install chromadb（清华 pypi 镜像）
- unit chroma：chroma run --host 0.0.0.0 --port --path；token 非空注入
  CHROMA_SERVER_AUTHN_PROVIDER/CREDENTIALS/TOKEN_HEADER（1.x token_authn 通道）
- 验证走 v2 API：heartbeat → 建 collection → add 向量 → query 断言
- 离线例外：自定义 run_bundle——控制端两阶段 pip download
  （--platform manylinux 系 --only-binary=:all: → 失败回退 二进制 wheel+纯 Python sdist；
  额外 wheel/setuptools），wheels 目录 tar 后随包上传；目标机
  pip install --no-index --no-build-isolation --find-links（先装 wheel/setuptools）
- AIDBM 备份联动为目录级 tar 快照（engines/chroma.py）：db_name 填数据目录即可
仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
"""
import os
import re
import shutil
import tarfile
import traceback
from datetime import datetime

from pgdeploy import context
from pgdeploy.bundle import _pip_download
from pgdeploy.offline import sha256_of
from .. import common, runner, bundle_generic

KEY = "chroma"
RUN_USER = "chroma"
PYPI = "https://pypi.tuna.tsinghua.edu.cn/simple"
DEPS = "python3 python3-pip python3-venv tar"
PYVER = "3.12"
MANYLINUX = ("manylinux2014_x86_64", "manylinux_2_17_x86_64", "manylinux_2_28_x86_64")
# 回退通道需按目标平台取 wheel 的二进制扩展（纯 Python 依赖允许 sdist）
BINARY_PKGS = ("numpy", "pydantic-core", "grpcio", "tokenizers", "chroma-hnswlib",
               "mmh3", "bcrypt", "orjson", "PyYAML", "rpds-py", "uvloop",
               "httptools", "watchfiles", "zstandard")
# uvicorn[standard] 的 Linux-only 条件依赖：Windows 控制端 pip download 按控制端
# marker（sys_platform != "win32"）评估会跳过，必须显式补下目标平台 wheel
LINUX_ONLY_PKGS = ("uvloop", "httptools", "watchfiles")
API_BASE = "/api/v2/tenants/default_tenant/databases/default_database"

FORM = [
    {"key": "port", "label": "HTTP 端口", "type": "number", "default": 8000,
     "watch": True, "summary": True, "port": True},
    {"key": "base_path", "label": "安装目录", "type": "text", "default": "/opt/chroma",
     "placeholder": "/opt/chroma", "watch": True, "summary": True},
    {"key": "chroma_token", "label": "访问 Token（可选，留空则无鉴权）",
     "short": "访问 Token", "type": "password", "watch": True,
     "placeholder": "留空则无鉴权（仅限内网测试）",
     "hint": "非空启用 token 鉴权（X-Chroma-Token 头）；备份联动为目录快照不受影响"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/chroma-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "chroma_version", "label": "chromadb 版本（可选，留空取最新）",
     "type": "text", "placeholder": "如 1.5.9"},
]

STAGE_WEIGHTS = {"deps": 10, "pkg": 50, "service": 15, "verify": 25}

MODES = {
    "single": {
        "label": "单机部署", "desc": "venv + pip 清华源安装 chromadb，systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
}


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/opt/chroma"
    config.update({
        "prefix": bp,
        "venv": f"{bp}/venv",
        "data_dir": f"{bp}/data",
    })
    return config


def _validate_params(mode, params):
    return common.validate_params(SPEC, mode, params)


def validate_package(config):
    return True, ""


# ---------------- 配置渲染 ----------------

def render_unit(config):
    bp, venv = config["prefix"], config["venv"]
    auth = ""
    if config.get("chroma_token"):
        auth = (
            "Environment=CHROMA_SERVER_AUTHN_PROVIDER=chromadb.auth.token_authn.TokenAuthServerProvider\n"
            f"Environment=CHROMA_SERVER_AUTHN_CREDENTIALS={config['chroma_token']}\n"
            "Environment=CHROMA_SERVER_AUTHN_TOKEN_HEADER=X-Chroma-Token\n"
        )
    return f"""[Unit]
Description=Chroma vector database (deploykit)
After=network.target

[Service]
Type=simple
User={RUN_USER}
Group={RUN_USER}
WorkingDirectory={bp}
Environment=PATH={venv}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
{auth}ExecStart={venv}/bin/chroma run --host 0.0.0.0 --port {config['port']} --path {config['data_dir']}
Restart=on-failure
RestartSec=5
LimitNOFILE=65535
TimeoutStartSec=300

[Install]
WantedBy=multi-user.target
"""


def _unit_validator(content):
    if not content.strip():
        return False, "unit 不能为空"
    if "ExecStart=" not in content or "chroma run" not in content:
        return False, "unit 缺少 ExecStart=... chroma run"
    return True, ""


CONF_RULES = {
    "chroma_unit": {"eof": "CHUNITEOF", "validator": _unit_validator},
}


def preview(config, mode):
    content = config["CONF_OVERRIDES"].get("chroma_unit") or render_unit(config)
    return [{"key": "chroma_unit", "name": "chroma.service（systemd unit）", "content": content,
             "note": "部署时写入 /usr/lib/systemd/system/chroma.service；编辑后按编辑内容生效"}]


def _fail(msg):
    print(f"❌ {msg}")
    return False


def _curl(config, method, path, body=None):
    auth = ""
    if config.get("chroma_token"):
        auth = f"-H 'X-Chroma-Token: {config['chroma_token']}' "
    data = f"-d '{body}' " if body else ""
    return (f"curl -s {auth}-H 'Content-Type: application/json' -X{method} "
            f"http://127.0.0.1:{config['port']}{path} {data}".rstrip())


def _install_pkg(ssh, config):
    """venv + chromadb 安装：离线 wheels > 在线清华 pypi。"""
    venv = config["venv"]
    ok, msg = common.run_cmds(ssh, [
        f"mkdir -p {config['prefix']}",
        f"python3 -m venv {venv}",
    ], timeout=300)
    if not ok:
        return False, f"venv 创建失败: {msg}"
    if config.get("_OFFLINE"):
        rd = bundle_generic.remote_dir(KEY)
        wheels = f"{rd}/wheels"
        ok, msg = common.run_cmds(ssh, [
            f"tar -xzf {rd}/wheels.tar.gz -C {rd}",
            f"{venv}/bin/pip install --no-index --find-links={wheels} wheel setuptools",
            f"{venv}/bin/pip install --no-index --no-build-isolation --find-links={wheels} chromadb",
        ], timeout=1800)
        if not ok:
            return False, f"离线 wheels 安装 chromadb 失败: {msg}"
    else:
        ok, msg = common.run_cmds(ssh, [
            f"{venv}/bin/pip install -i {PYPI} chromadb",
        ], timeout=1800)
        if not ok:
            return False, f"pip 安装 chromadb 失败（清华 pypi）: {msg}"
    ok, msg = common.run_cmds(ssh, [
        f"test -x {venv}/bin/chroma",
        f"mkdir -p {config['data_dir']}",
        f"chown -R {RUN_USER}:{RUN_USER} {config['prefix']}",
    ])
    return ok, msg or "chroma 命令缺失或目录授权失败"


def deploy_one(config, host=None):
    """单台部署（venv + chromadb）。"""
    ctx = context.get_current()
    ip = host or config["master_ip"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "安装依赖与运行用户", 0)
        ok, msg = common.firewall_open(ssh, [config["port"]])
        if not ok:
            return _fail(f"防火墙开放端口失败: {msg}")
        ok, msg = common.ensure_user(ssh, RUN_USER)
        if not ok:
            return _fail(f"创建运行用户失败: {msg}")
        if config.get("_OFFLINE"):
            ok, msg = common.run_cmds(ssh, ["command -v python3 >/dev/null 2>&1"])
            if not ok:
                return _fail("离线依赖不完整（python3 校验失败）")
        else:
            ok, msg = common.install_deps(ssh, DEPS)
            if not ok:
                return _fail(f"依赖安装失败: {msg}")

        ctx.stage("pkg", "venv 与 chromadb 安装", 0)
        ok, msg = _install_pkg(ssh, config)
        if not ok:
            return _fail(msg)

        ctx.stage("service", "systemd 启动", 0)
        content = config["CONF_OVERRIDES"].get("chroma_unit") or render_unit(config)
        ok, msg = common.install_systemd_unit(ssh, KEY, content)
        if not ok:
            return _fail(f"chroma 服务启动失败: {msg}")
        if not common.wait_port(ssh, config["port"], tries=60):
            return _fail(f"端口 {config['port']} 未监听")

        ctx.stage("verify", "验证心跳与向量写读", 0)
        ok, msg = _verify_write_read(ssh, config)
        if not ok:
            return _fail(msg)
        print(f"✅ Chroma 部署成功: {ip}:{config['port']}（向量写读通过）")
        return True
    finally:
        ssh.close()


def _verify_write_read(ssh, config):
    """v2 API：heartbeat → 建 collection → add → query 断言命中。"""
    code, out, err = ssh.exec_cmd(_curl(config, "GET", "/api/v2/heartbeat"),
                                  print_output=False, timeout=60)
    if code != 0 or "heartbeat" not in out:
        return False, f"heartbeat 验证失败: {(out or err)[-300:]}"
    code, out, err = ssh.exec_cmd(
        _curl(config, "POST", f"{API_BASE}/collections",
              '{"name":"dktest","get_or_create":true}'),
        print_output=False, timeout=60)
    m = re.search(r'"id"\s*:\s*"([^"]+)"', out or "")
    if code != 0 or not m:
        return False, f"建 collection 失败: {(out or err)[-300:]}"
    cid = m.group(1)
    code, out, err = ssh.exec_cmd(
        _curl(config, "POST", f"{API_BASE}/collections/{cid}/add",
              '{"ids":["dk1"],"embeddings":[[0.1,0.2,0.3,0.4]]}'),
        print_output=False, timeout=60)
    if code != 0 or "error" in (out or "").lower():
        return False, f"add 向量失败: {(out or err)[-300:]}"
    code, out, err = ssh.exec_cmd(
        _curl(config, "POST", f"{API_BASE}/collections/{cid}/query",
              '{"query_embeddings":[[0.1,0.2,0.3,0.4]],"n_results":1}'),
        print_output=False, timeout=60)
    if code != 0 or "dk1" not in out:
        return False, f"query 验证失败: {(out or err)[-300:]}"
    return True, ""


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


MODES["single"]["deploy"] = deploy_single


def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块列表)。"""
    out = {"component": KEY, "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    bp = config.get("prefix", "/opt/chroma")
    venv = config.get("venv", f"{bp}/venv")
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, active, _ = ssh.exec_cmd(f"systemctl is-active {KEY}", print_output=False)
            _, ver, _ = ssh.exec_cmd(
                f"{venv}/bin/pip show chromadb 2>/dev/null | grep -i '^version:'",
                print_output=False)
            _, up, _ = ssh.exec_cmd(
                f"systemctl show {KEY} -p ActiveEnterTimestamp --value", print_output=False)
        finally:
            ssh.close()
        out["nodes"].append({"ip": ip, "state": "running" if active.strip() == "active" else "stopped",
                             "detail": ver.strip() or "chromadb（版本未知）", "uptime": up.strip()})
    out["sections"].append({"title": "部署信息", "kv": [
        ["HTTP 端口", config.get("port", 8000)],
        ["安装目录", bp], ["venv", venv], ["数据目录", f"{bp}/data"],
        ["运行用户", RUN_USER],
        ["鉴权", "token（X-Chroma-Token）" if config.get("chroma_token") else "无（内网测试）"],
        ["备份方式", "AIDBM 目录级 tar 快照（db_name 填数据目录）"]]})
    return out


def teardown(config):
    """声明式卸载规格（venv/数据随安装目录清理）。"""
    bp = config.get("prefix") or config.get("base_path") or "/opt/chroma"
    return {"units": [KEY],
            "dirs": [bp, bundle_generic.remote_dir(KEY)],
            "files": [],
            "users": [RUN_USER], "ports": [config.get("port") or 8000],
            "extra_cmd": ""}


# ---------------- 离线包：控制端 wheel 闭包（自定义 run_bundle） ----------------

def _collect_wheels(wheels_dir, ctx, version=None):
    """两阶段 pip download：目标平台全 wheel → 回退 二进制 wheel+纯 Python sdist。"""
    os.makedirs(wheels_dir, exist_ok=True)
    pkg = f"chromadb=={version}" if version else "chromadb"
    plat_args = []
    for p in MANYLINUX:
        plat_args += ["--platform", p]
    for a in ("cp312", "abi3", "none"):
        plat_args += ["--abi", a]
    common_args = plat_args + ["--python-version", PYVER,
                               "--implementation", "cp", "--only-binary=:all:",
                               "-d", wheels_dir]
    if not _pip_download([pkg] + common_args, ctx):
        ctx.log("整体 wheel 下载失败，改用 二进制wheel + 纯Python源码包 组合", level="warn")
        if not _pip_download(list(BINARY_PKGS) + common_args, ctx):
            return False
        tmp = wheels_dir + "_src"
        if not _pip_download([pkg, "-d", tmp], ctx):
            return False
        for f in os.listdir(tmp):
            # 剔除控制端平台（win/mac）的 wheel，避免混入离线包
            if f.endswith(".whl") and ("win_" in f or "macosx" in f):
                continue
            shutil.copy2(os.path.join(tmp, f), os.path.join(wheels_dir, f))
        shutil.rmtree(tmp, ignore_errors=True)
    # Linux-only 条件依赖显式补下（控制端 marker 评估会漏掉，真机离线安装已验证）
    if not _pip_download(list(LINUX_ONLY_PKGS) + ["--no-deps"] + common_args, ctx):
        return False
    # sdist 离线构建需要 wheel/setuptools（--no-build-isolation 配套）
    if not _pip_download(["wheel", "setuptools", "--no-deps", "-d", wheels_dir], ctx):
        return False
    return True


def _chromadb_ver(wheels_dir):
    for f in os.listdir(wheels_dir):
        m = re.match(r"chromadb-([\d.]+(?:\.post\d+)?)-", f)
        if m:
            return m.group(1)
    return "unknown"


def make_bundle(params, ctx):
    """制作离线包：wheels 闭包（控制端 pip download）+ RPM 闭包（辅助机）。"""
    helper = params.get("helper") or {}
    if not helper.get("ip") or not helper.get("ssh_pass"):
        return False, "未填写辅助机（需与目标机同 OS 家族与版本且可安装软件）"
    out_dir = os.path.join(os.environ.get("PG_DEPLOY_DATA_DIR", "data"), "bundles")
    os.makedirs(out_dir, exist_ok=True)
    work = os.path.join(out_dir, f".work_{datetime.now().strftime('%Y%m%d%H%M%S')}")
    os.makedirs(work, exist_ok=True)
    try:
        ctx.stage("wheels", "控制端下载 chromadb wheel 闭包", 0)
        wheels_dir = os.path.join(work, "wheels")
        if not _collect_wheels(wheels_dir, ctx, params.get("chroma_version")):
            return False, "chromadb wheel 闭包下载失败（清华 pypi 不可达或平台 wheel 缺失）"
        ver = _chromadb_ver(wheels_dir)
        wheels_tar = os.path.join(work, "wheels.tar.gz")
        with tarfile.open(wheels_tar, "w:gz") as tf:
            tf.add(wheels_dir, arcname="wheels")
        ctx.log(f"wheels 闭包: {len(os.listdir(wheels_dir))} 个文件，chromadb {ver}")

        ctx.stage("rpms", "辅助机收集依赖闭包", 0)
        rpms_path, tag, family = bundle_generic.collect_rpms(helper, DEPS, work, ctx)

        ctx.stage("pack", "生成 manifest 并打包", 0)
        components = [wheels_tar, rpms_path]
        manifest = {
            "component": KEY, "chromadb_version": ver,
            "os_family": family, "os_major": tag, "files": {"wheels": "wheels.tar.gz"},
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "sha256": {os.path.basename(p): sha256_of(p) for p in components},
        }
        import json
        with open(os.path.join(work, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        bundle_path = os.path.join(
            out_dir, f"chroma-offline-{ver}-{tag}-{datetime.now().strftime('%Y%m%d')}.tar.gz")
        with tarfile.open(bundle_path, "w:gz") as tf:
            for p in components + [os.path.join(work, "manifest.json")]:
                tf.add(p, arcname=os.path.basename(p))
        ctx.log(f"离线包生成: {bundle_path} ({os.path.getsize(bundle_path) >> 20}MB)")
        ctx.stage("done", "离线包制作完成", 100)
        return True, bundle_path
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_bundle(params, ctx):
    """任务线程入口（结构对齐 bundle_generic.run_bundle，自行发射 done）。"""
    ctx.set_stage_weights({"wheels": 50, "rpms": 35, "pack": 15})
    context.set_current(ctx)
    try:
        with context.capture_stdout(ctx):
            ok, result = make_bundle(params, ctx)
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


SPEC = {
    "key": KEY, "name": "Chroma", "badge": "CH",
    "desc": "向量数据库 · 单机 · AI 工作负载（venv + pip）",
    "modes": MODES,
    "form": FORM,
    "bundle_form": BUNDLE_FORM,
    "build_config": build_config,
    "validate_params": _validate_params,
    "validate_overrides": lambda mode, ov: common.validate_overrides(SPEC, mode, ov),
    "validate_package": validate_package,
    "conf_rules": CONF_RULES,
    "preview": preview,
    "status": query_status,
    "run_deploy": lambda mode, config, ctx: runner.run_deploy(SPEC, mode, config, ctx),
    "run_teardown": lambda config, ctx: runner.run_teardown(SPEC, config, ctx),
    "run_bundle": run_bundle,
    "teardown": teardown,
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, KEY,
        "command -v python3 >/dev/null 2>&1 && command -v tar >/dev/null 2>&1"),
}


def register():
    from .. import registry
    registry.register(SPEC)