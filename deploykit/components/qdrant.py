# -*- coding: utf-8 -*-
"""Qdrant 组件：单机（1~8 台独立实例），官方 release 单二进制（真机 Rocky 10 已验证）。

- 下载源如实记录：目标机 GitHub release 直连不可达（HEAD 无响应），
  ghfast.top 代理可达（魔数 1f 8b 真 gzip）→ 目标机在线下载 ghfast 优先；
  控制端 GitHub 直连可达（制包走直连，ghfast 兜底）
- 版本兼容如实记录：最新 v1.20.3 二进制需 GLIBC_2.43（Rocky 10 为 2.39）不兼容；
  默认 1.12.4（GLIBC 需求 ≤2.34，真机 --version 通过）
- tarball 仅含单二进制 qdrant（无 config 目录）：config.yaml 由组件渲染，
  ExecStart=qdrant --config-path {base}/config/config.yaml --disable-telemetry
- api_key 非空写 service.api_key（验证与备份联动带 api-key 头）
- 验证：PUT collections/dktest → PUT points → POST points/search 断言命中
- AIDBM 备份联动走原生 REST 快照 API（engines/qdrant.py，HTTP 直连无需 SSH）：
  db_name 填 collection 名（留空备份全部），password 填 api_key
仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
"""
import os
import re
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

KEY = "qdrant"
RUN_USER = "qdrant"
DEFAULT_VERSION = "1.12.4"
GH_BASE = "https://github.com/qdrant/qdrant/releases/download/"
MIRROR = "https://ghfast.top/"
TARBALL = "qdrant-x86_64-unknown-linux-gnu.tar.gz"
DEPS = "tar wget curl"

FORM = [
    {"key": "version", "label": "Qdrant 版本", "type": "text", "default": DEFAULT_VERSION,
     "placeholder": "1.12.4", "watch": True, "summary": True,
     "hint": "Rocky 10（glibc 2.39）兼容上限实测：1.20.3 需 GLIBC_2.43 不兼容，默认 1.12.4"},
    {"key": "port", "label": "HTTP 端口", "type": "number", "default": 6333,
     "watch": True, "summary": True, "port": True,
     "hint": "gRPC 端口自动取 HTTP+1（默认 6334）"},
    {"key": "base_path", "label": "安装目录", "type": "text", "default": "/opt/qdrant",
     "placeholder": "/opt/qdrant", "watch": True, "summary": True},
    {"key": "api_key", "label": "API Key（可选，留空则无鉴权）", "short": "API Key",
     "type": "password", "watch": True,
     "placeholder": "留空则无鉴权（仅限内网测试）",
     "hint": "非空启用 api-key 鉴权；备份联动任务 password 填同一 key"},
    {"key": "package", "label": "本地 Qdrant tar.gz 包（可选，留空则在线下载）",
     "short": "本地安装包", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/qdrant-x86_64-unknown-linux-gnu.tar.gz"},
    {"key": "url", "label": "下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://ghfast.top/https://github.com/qdrant/qdrant/releases/download/v1.12.4/qdrant-x86_64-unknown-linux-gnu.tar.gz"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/qdrant-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "Qdrant 版本", "type": "text", "default": DEFAULT_VERSION},
    {"key": "package", "label": "本地 Qdrant tar.gz 包（可选，填写则不下载）", "type": "file"},
]

STAGE_WEIGHTS = {"deps": 10, "pkg": 40, "conf": 15, "verify": 35}

MODES = {
    "single": {
        "label": "单机部署", "desc": "官方 release 单二进制 + config.yaml，systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
}


def tarball_url(ver):
    return f"{GH_BASE}v{ver}/{TARBALL}"


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/opt/qdrant"
    port = int(config["port"])
    config.update({
        "prefix": bp,
        "bin_path": f"{bp}/qdrant",
        "conf_path": f"{bp}/config/config.yaml",
        "storage_dir": f"{bp}/storage",
        "snapshots_dir": f"{bp}/snapshots",
        "grpc_port": port + 1,
        "pkg_path": "/tmp/qdrant-pkg/qdrant.tar.gz",
    })
    return config


def _validate_params(mode, params):
    ok, msg = common.validate_params(SPEC, mode, params)
    if not ok:
        return ok, msg
    ver = str(params.get("version") or DEFAULT_VERSION)
    if not re.match(r"^\d+\.\d+\.\d+$", ver):
        return False, "版本格式应为 x.y.z（如 1.12.4）"
    return True, ""


def validate_package(config):
    if config.get("package"):
        ok, msg = common.validate_package_file(config, "package", "Qdrant tar.gz 包")
        if not ok:
            return ok, msg
        name = os.path.basename(config["package"])
        if not name.startswith("qdrant-") or not name.endswith(".tar.gz"):
            return False, "不是 Qdrant release 包（文件名应为 qdrant-*.tar.gz）"
    return True, ""


# ---------------- 配置渲染 ----------------

def render_conf(config):
    auth = f"  api_key: {config['api_key']}\n" if config.get("api_key") else ""
    return f"""# deploykit qdrant config
service:
  host: 0.0.0.0
  http_port: {config['port']}
  grpc_port: {config['grpc_port']}
{auth}storage:
  storage_path: {config['storage_dir']}
  snapshots_path: {config['snapshots_dir']}
telemetry_disabled: true
"""


def _conf_validator(content):
    if not content.strip():
        return False, "config.yaml 不能为空"
    if "http_port" not in content or "storage_path" not in content:
        return False, "config.yaml 缺少 http_port 或 storage_path"
    return True, ""


def render_unit(config):
    return f"""[Unit]
Description=Qdrant vector database (deploykit)
After=network.target

[Service]
Type=simple
User={RUN_USER}
Group={RUN_USER}
WorkingDirectory={config['prefix']}
ExecStart={config['bin_path']} --config-path {config['conf_path']} --disable-telemetry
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
    if "ExecStart=" not in content or "qdrant" not in content:
        return False, "unit 缺少 ExecStart=... qdrant"
    return True, ""


CONF_RULES = {
    "qdrant_conf": {"eof": "QDCONFEOF", "validator": _conf_validator},
    "qdrant_unit": {"eof": "QDUNITEOF", "validator": _unit_validator},
}


def preview(config, mode):
    ov = config["CONF_OVERRIDES"]
    return [
        {"key": "qdrant_conf", "name": "config.yaml", "content":
            ov.get("qdrant_conf") or render_conf(config),
         "note": "部署时写入 {base}/config/config.yaml；编辑后按编辑内容生效"},
        {"key": "qdrant_unit", "name": "qdrant.service（systemd unit）", "content":
            ov.get("qdrant_unit") or render_unit(config),
         "note": "部署时写入 /usr/lib/systemd/system/qdrant.service；编辑后按编辑内容生效"},
    ]


def _fail(msg):
    print(f"❌ {msg}")
    return False


def _curl(config, method, path, body=None):
    auth = ""
    if config.get("api_key"):
        auth = f"-H 'api-key: {config['api_key']}' "
    data = f"-d '{body}' " if body else ""
    return (f"curl -s {auth}-H 'Content-Type: application/json' -X{method} "
            f"http://127.0.0.1:{config['port']}{path} {data}".rstrip())


def _install_pkg(ssh, config):
    """单二进制获取与解包：离线包 > 本地上传 > url 覆盖 > ghfast/GitHub 在线。"""
    bp = config["prefix"]
    if config.get("_OFFLINE"):
        pkg = dict(config["_OFFLINE_FILES"])["qdrant"]
        print(f"使用离线包内发行包: {os.path.basename(pkg)}")
    else:
        ok, msg = common.run_cmds(ssh, ["mkdir -p /tmp/qdrant-pkg"])
        if not ok:
            return False, msg
        pkg = config["pkg_path"]
        if config.get("package") and os.path.exists(config["package"]):
            context.check_cancel()
            if not ssh.upload_file(config["package"], pkg):
                return False, "Qdrant tar.gz 上传失败"
            print(f"已上传本地包: {config['package']}")
        else:
            ver = config["version"]
            urls = ([config["url"]] if config.get("url")
                    else [MIRROR + tarball_url(ver), tarball_url(ver)])
            if not any(common.download(ssh, u, pkg)[0] for u in urls):
                return False, "Qdrant tar.gz 下载失败（ghfast/GitHub 均不可达或该版本不存在），可填写本地包或下载地址覆盖"
    ok, msg = common.run_cmds(ssh, [
        f"mkdir -p {bp} {bp}/config {config['storage_dir']} {config['snapshots_dir']}",
        f"tar -xzf {pkg} -C {bp}",
        f"chmod +x {config['bin_path']}",
        f"{config['bin_path']} --version",
        f"chown -R {RUN_USER}:{RUN_USER} {bp}",
    ], timeout=600)
    return ok, msg or "Qdrant 二进制解包/校验失败（glibc 不兼容或包损坏）"


def _apply_conf(ssh, config):
    content = config["CONF_OVERRIDES"].get("qdrant_conf") or render_conf(config)
    ok, msg = common.write_remote_file(ssh, config["conf_path"], content)
    if not ok:
        return False, f"写入 config.yaml 失败: {msg}"
    return common.run_cmds(ssh, [
        f"chown -R {RUN_USER}:{RUN_USER} {config['prefix']}",
    ])


def deploy_one(config, host=None):
    """单台部署（单二进制 + config.yaml）。"""
    ctx = context.get_current()
    ip = host or config["master_ip"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "安装依赖与运行用户", 0)
        ok, msg = common.firewall_open(ssh, [config["port"], config["grpc_port"]])
        if not ok:
            return _fail(f"防火墙开放端口失败: {msg}")
        ok, msg = common.ensure_user(ssh, RUN_USER)
        if not ok:
            return _fail(f"创建运行用户失败: {msg}")
        if config.get("_OFFLINE"):
            ok, msg = common.run_cmds(ssh, ["command -v tar >/dev/null 2>&1"])
            if not ok:
                return _fail("离线依赖不完整（tar 校验失败）")
        else:
            ok, msg = common.install_deps(ssh, DEPS)
            if not ok:
                return _fail(f"依赖安装失败: {msg}")

        ctx.stage("pkg", "下载并解包 Qdrant 二进制", 0)
        ok, msg = _install_pkg(ssh, config)
        if not ok:
            return _fail(msg)

        ctx.stage("conf", "写入配置与 systemd 启动", 0)
        ok, msg = _apply_conf(ssh, config)
        if not ok:
            return _fail(msg if isinstance(msg, str) else "写入配置失败")
        content = config["CONF_OVERRIDES"].get("qdrant_unit") or render_unit(config)
        ok, msg = common.install_systemd_unit(ssh, KEY, content)
        if not ok:
            return _fail(f"qdrant 服务启动失败: {msg}")
        if not common.wait_port(ssh, config["port"], tries=60):
            return _fail(f"HTTP 端口 {config['port']} 未监听")

        ctx.stage("verify", "验证向量写读", 0)
        ok, msg = _verify_write_read(ssh, config)
        if not ok:
            return _fail(msg)
        print(f"✅ Qdrant 部署成功: {ip}:{config['port']}（向量写读通过）")
        return True
    finally:
        ssh.close()


def _verify_write_read(ssh, config):
    """PUT collection → PUT points → POST search 断言命中。"""
    code, out, err = ssh.exec_cmd(
        _curl(config, "PUT", "/collections/dktest",
              '{"vectors":{"size":4,"distance":"Cosine"}}'),
        print_output=False, timeout=120)
    if code != 0 or '"status":"ok"' not in (out or "").replace(" ", ""):
        return False, f"建 collection 失败: {(out or err)[-300:]}"
    code, out, err = ssh.exec_cmd(
        _curl(config, "PUT", "/collections/dktest/points?wait=true",
              '{"points":[{"id":1,"vector":[0.1,0.2,0.3,0.4],"payload":{"dk":"dk1"}}]}'),
        print_output=False, timeout=120)
    if code != 0 or "completed" not in (out or ""):
        return False, f"写 points 失败: {(out or err)[-300:]}"
    code, out, err = ssh.exec_cmd(
        _curl(config, "POST", "/collections/dktest/points/search",
              '{"vector":[0.1,0.2,0.3,0.4],"limit":1}'),
        print_output=False, timeout=120)
    if code != 0 or '"id":1' not in (out or "").replace(" ", ""):
        return False, f"search 验证失败: {(out or err)[-300:]}"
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
    bp = config.get("prefix", "/opt/qdrant")
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, active, _ = ssh.exec_cmd(f"systemctl is-active {KEY}", print_output=False)
            _, ver, _ = ssh.exec_cmd(f"{bp}/qdrant --version 2>/dev/null", print_output=False)
            _, up, _ = ssh.exec_cmd(
                f"systemctl show {KEY} -p ActiveEnterTimestamp --value", print_output=False)
        finally:
            ssh.close()
        out["nodes"].append({"ip": ip, "state": "running" if active.strip() == "active" else "stopped",
                             "detail": ver.strip() or "qdrant（版本未知）", "uptime": up.strip()})
    out["sections"].append({"title": "部署信息", "kv": [
        ["HTTP 端口", config.get("port", 6333)],
        ["gRPC 端口", config.get("grpc_port", 6334)],
        ["安装目录", bp], ["数据目录", f"{bp}/storage"], ["快照目录", f"{bp}/snapshots"],
        ["运行用户", RUN_USER],
        ["鉴权", "api-key" if config.get("api_key") else "无（内网测试）"],
        ["备份方式", "AIDBM 原生 REST 快照（db_name 填 collection 名，留空备份全部）"]]})
    return out


def teardown(config):
    """声明式卸载规格（二进制/数据/快照随安装目录清理）。"""
    bp = config.get("prefix") or config.get("base_path") or "/opt/qdrant"
    port = config.get("port") or 6333
    return {"units": [KEY],
            "dirs": [bp, bundle_generic.remote_dir(KEY), "/tmp/qdrant-pkg"],
            "files": [],
            "users": [RUN_USER], "ports": [port, config.get("grpc_port") or port + 1],
            "extra_cmd": ""}


# ---------------- 离线包：通用 BUNDLE（单发行包 + RPM 闭包） ----------------

BUNDLE = {
    "component": KEY,
    "downloads": [
        {"key": "qdrant", "label": "获取 Qdrant release tar.gz", "local_param": "package",
         "filename": lambda p: f"qdrant-{p.get('version') or DEFAULT_VERSION}-x86_64-unknown-linux-gnu.tar.gz",
         "urls": lambda p: [tarball_url(p.get("version") or DEFAULT_VERSION),
                            MIRROR + tarball_url(p.get("version") or DEFAULT_VERSION)]},
    ],
    "rpms": DEPS,
    "manifest": lambda p: {"qdrant_version": p.get("version") or DEFAULT_VERSION},
    "name": lambda p, el: (f"qdrant-offline-{p.get('version') or DEFAULT_VERSION}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": KEY, "name": "Qdrant", "badge": "QD",
    "desc": "向量数据库 · 单机 · AI 工作负载（官方 release 单二进制）",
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
    "run_bundle": lambda params, ctx: bundle_generic.run_bundle(BUNDLE, params, ctx),
    "teardown": teardown,
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, KEY, "command -v tar >/dev/null 2>&1"),
}


def register():
    from .. import registry
    registry.register(SPEC)