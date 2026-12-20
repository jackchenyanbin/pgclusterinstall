# -*- coding: utf-8 -*-
"""MinIO 对象存储组件：单机（1~8 台独立实例）/ 分布式（3~8 节点纠删码集群）。

- 官方静态二进制安装（无编译、无运行时依赖），systemd 托管
- 单机：每台独立实例，本地数据目录；分布式：每节点 2 块数据盘（目录），
  全部节点使用同一组 endpoint 启动，任一节点 IP:9000 均为统一 S3 入口
- 认证：MINIO_ROOT_USER / MINIO_ROOT_PASSWORD（环境文件，配置预览可编辑）
仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
"""
import os
import re
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

KEY = "minio"
RUN_USER = "minio"
DEFAULT_VERSION = "RELEASE.2025-09-07T16-13-09Z"
_VER_RE = re.compile(r"^RELEASE\.\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z$")
TOOL_CHECK = "curl --version >/dev/null 2>&1 && tar --version >/dev/null 2>&1"

FORM = [
    {"key": "version", "label": "MinIO 版本", "type": "text", "default": DEFAULT_VERSION,
     "placeholder": DEFAULT_VERSION, "watch": True, "summary": True,
     "hint": "官方 RELEASE 时间戳版本（二进制发行，无编译）"},
    {"key": "api_port", "label": "S3 API 端口", "type": "number", "default": 9000,
     "watch": True, "summary": True, "port": True},
    {"key": "console_port", "label": "控制台端口", "type": "number", "default": 9001,
     "watch": True, "summary": True, "port": True},
    {"key": "base_path", "label": "安装目录", "type": "text", "default": "/opt/minio",
     "placeholder": "/opt/minio", "watch": True, "summary": True},
    {"key": "root_user", "label": "管理员账号（MINIO_ROOT_USER）", "short": "管理员账号",
     "type": "text", "default": "minioadmin", "watch": True,
     "placeholder": "至少 3 位，S3 与控制台共用"},
    {"key": "root_pass", "label": "管理员密码（MINIO_ROOT_PASSWORD）", "short": "管理员密码",
     "type": "password", "required": True, "min_len": 8, "watch": True,
     "placeholder": "至少 8 位"},
    {"key": "root_drive", "label": "允许根文件系统数据盘", "type": "select",
     "options": ["否（生产推荐）", "是（测试环境）"], "default": "否（生产推荐）",
     "watch": True,
     "hint": "MinIO 默认拒绝根分区上的数据目录；目标机无独立数据盘时选「是」"},
    {"key": "package", "label": "本地 minio 二进制（可选，留空则在线下载）",
     "short": "minio 二进制", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/minio.linux-amd64.RELEASE.2025-09-07T16-13-09Z"},
    {"key": "url", "label": "二进制下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://github.com/minio/minio/releases/download/RELEASE.../minio.linux-amd64.RELEASE..."},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/minio-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "MinIO 版本", "type": "text", "default": DEFAULT_VERSION},
    {"key": "package", "label": "本地 minio 二进制（可选，填写则不下载）", "type": "file"},
]

STAGE_WEIGHTS = {"deps": 10, "bin": 35, "conf": 15, "service": 20, "verify": 20}

MODES = {
    "single": {
        "label": "单机部署", "desc": "每台目标机独立部署一个 MinIO（同参数、互不关联）",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立对象存储实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
    "distributed": {
        "label": "分布式集群", "desc": "3~8 节点纠删码集群（每节点 2 块数据盘），统一 S3 入口",
        "hosts": {"min": 3, "max": 8}, "role": "node",
        "hint": "全部节点地位对等，数据自动分片冗余；任一节点 IP:9000 均可访问",
        "add_label": "+ 添加节点",
        "stage_weights": {"hosts": 80, "verify": 20},
    },
}


def default_urls(ver):
    # MinIO 官方二进制仅 GitHub release 发行（dl.min.io 已停服返回 410）；
    # 国内网络 GitHub 直连限速，加速代理作主源，直连/官方作备用
    gh = f"https://github.com/minio/minio/releases/download/{ver}/minio.linux-amd64.{ver}"
    return [
        f"https://ghfast.top/{gh}",
        gh,
        f"https://dl.min.io/server/minio/release/linux-amd64/archive/minio.{ver}",
    ]


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/opt/minio"
    config["prefix"] = bp
    config["bin_path"] = f"{bp}/bin/minio"
    config["env_path"] = f"{bp}/minio.env"
    config["data_dirs"] = ([f"{bp}/data"] if mode == "single"
                           else [f"{bp}/data1", f"{bp}/data2"])
    config["allow_root"] = str(params.get("root_drive") or "").startswith("是")
    return config


def _validate_params(mode, params):
    ok, msg = common.validate_params(SPEC, mode, params)
    if not ok:
        return ok, msg
    ver = str(params.get("version") or DEFAULT_VERSION)
    if not _VER_RE.match(ver):
        return False, "版本格式应为 RELEASE.YYYY-MM-DDTHH-MM-SSZ"
    if len(str(params.get("root_user") or "minioadmin")) < 3:
        return False, "管理员账号至少 3 位"
    if str(params.get("api_port") or 9000) == str(params.get("console_port") or 9001):
        return False, "S3 端口与控制台端口不能相同"
    return True, ""


def validate_package(config):
    if config.get("package"):
        ok, msg = common.validate_package_file(config, "package", "minio 二进制")
        if not ok:
            return ok, msg
        if not os.path.basename(config["package"]).startswith("minio"):
            return False, "不是 minio 二进制（文件名应以 minio 开头）"
    return True, ""


# ---------------- 配置渲染 ----------------

def volumes_arg(config):
    """minio server 存储参数：单机本地目录；分布式全节点 endpoint（每节点 2 盘）。"""
    if config.get("_MODE") == "single":
        return config["data_dirs"][0]
    port, bp = config["api_port"], config["prefix"]
    return " ".join(f"http://{ip}:{port}{bp}/data{d}"
                    for ip in config["hosts"] for d in (1, 2))


def render_env(config):
    env = (f"MINIO_ROOT_USER={config['root_user']}\n"
           f"MINIO_ROOT_PASSWORD={config['root_pass']}\n")
    if config.get("allow_root"):
        env += "# 允许根文件系统数据盘（测试环境，跳过 root drive 检查）\nMINIO_CI_CD=1\n"
    return env


_env_lines = common.lines_validator(r"^[A-Za-z_][A-Za-z0-9_]*=.*$", "KEY=VALUE 环境变量")


def _env_validator(content):
    ok, msg = _env_lines(content)
    if not ok:
        return ok, msg
    for key in ("MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD"):
        if not re.search(rf"^{key}=\S+", content, re.M):
            return False, f"缺少 {key}（或值为空）"
    m = re.search(r"^MINIO_ROOT_PASSWORD=(.*)$", content, re.M)
    if m and len(m.group(1).strip()) < 8:
        return False, "MINIO_ROOT_PASSWORD 至少 8 位"
    return True, ""


CONF_RULES = {
    "minio_env": {"eof": "MINIOEOF", "validator": _env_validator},
    "minio_unit": {"readonly": True},
}


def _unit(config):
    bp = config["prefix"]
    return f"""[Unit]
Description=MinIO object storage (deploykit · {config.get('_MODE', 'single')})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={RUN_USER}
Group={RUN_USER}
EnvironmentFile={bp}/minio.env
ExecStart={bp}/bin/minio server --address :{config['api_port']} --console-address :{config['console_port']} {volumes_arg(config)}
Restart=on-failure
RestartSec=5
LimitNOFILE=65535
TasksMax=infinity
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
"""


def preview(config, mode):
    env = config["CONF_OVERRIDES"].get("minio_env") or render_env(config)
    return [
        {"key": "minio_env", "name": "minio.env（环境变量）", "content": env,
         "note": "部署时写入 minio.env（所有节点生效）；编辑后按编辑内容生效"},
        {"key": "minio_unit", "name": "minio.service（只读）", "content": _unit(config),
         "readonly": True,
         "note": "unit 由引擎按表单参数自动生成（含存储 endpoint），如需修改请回到上方参数表单"},
    ]


def _fail(msg):
    print(f"❌ {msg}")
    return False


# ---------------- 部署 ----------------

def _install_bin(ssh, config):
    """安装 minio 二进制：离线包 > 本地上传 > 在线多源下载；ELF 魔数校验防占位页。"""
    bp = config["prefix"]
    ok, msg = common.run_cmds(ssh, [f"mkdir -p {bp}/bin"])
    if not ok:
        return False, msg
    elf_check = f"head -c 4 {config['bin_path']} | grep -q ELF"
    if config.get("_OFFLINE"):
        src = config["_OFFLINE_FILES"]["minio"]
        print(f"使用离线包内二进制: {src}")
        ok, msg = common.run_cmds(ssh, [f"install -m 755 {src} {config['bin_path']}", elf_check])
        return ok, msg or "离线包内二进制不是有效 ELF 文件"
    if config.get("package") and os.path.exists(config["package"]):
        context.check_cancel()
        if not ssh.upload_file(config["package"], config["bin_path"]):
            return False, "minio 二进制上传失败"
        print(f"已上传本地二进制: {config['package']}")
        ok, msg = common.run_cmds(ssh, [f"chmod 755 {config['bin_path']}", elf_check])
        return ok, msg or "本地文件不是有效 minio ELF 二进制"
    urls = [config["url"]] if config.get("url") else default_urls(config["version"])
    # 经 common.download 走控制端缓存；临时文件名按版本稳定，多源回退也能命中
    tmp = f"/tmp/minio.linux-amd64.{config['version']}"
    for u in urls:
        context.check_cancel()
        if common.download(ssh, u, tmp)[0] and common.run_cmds(
                ssh, [f"install -m 755 {tmp} {config['bin_path']}", elf_check])[0]:
            return True, ""
    return False, "minio 二进制下载失败（所有源不可达或内容非法），可填写本地包或下载地址覆盖"


def _write_env_and_dirs(ssh, config):
    env = config["CONF_OVERRIDES"].get("minio_env") or render_env(config)
    # 表单选了允许根盘时强制保留 MINIO_CI_CD（用户编辑 env 也不能丢）
    if config.get("allow_root") and not re.search(r"^MINIO_CI_CD=\S+", env, re.M):
        env = env.rstrip("\n") + "\nMINIO_CI_CD=1\n"
    ok, msg = common.write_remote_file(ssh, config["env_path"], env, eof="MINIOEOF")
    if not ok:
        return False, msg
    return common.run_cmds(ssh, [
        f"mkdir -p {' '.join(config['data_dirs'])}",
        f"chmod 700 {config['env_path']}",
        f"chown -R {RUN_USER}:{RUN_USER} {config['prefix']}",
    ])


def _health(ssh, config, kind="live", tries=30, interval=3):
    """健康检查循环：live=本机存活；cluster=集群写 quorum 形成。"""
    url = f"http://127.0.0.1:{config['api_port']}/minio/health/{kind}"
    for _ in range(tries):
        context.check_cancel()
        _, code, _ = ssh.exec_cmd(
            f"curl -s -o /dev/null -w '%{{http_code}}' {url}", print_output=False)
        if code.strip() == "200":
            return True
        ssh.exec_cmd(f"sleep {interval}", print_output=False)
    return False


def deploy_one(config, host=None):
    """单机实例全流程（每台独立，volumes 为本地数据目录）。"""
    ctx = context.get_current()
    ip = host or config["master_ip"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "环境与依赖", 0)
        ok, msg = common.firewall_open(ssh, [config["api_port"], config["console_port"]])
        if not ok:
            return _fail(f"防火墙开放端口失败: {msg}")
        ok, msg = common.ensure_user(ssh, RUN_USER)
        if not ok:
            return _fail(f"创建运行用户失败: {msg}")
        if config.get("_OFFLINE"):
            ok, msg = common.run_cmds(ssh, [TOOL_CHECK])
            if not ok:
                return _fail("离线工具链不完整（curl/tar 校验失败）")
        else:
            ok, msg = common.install_deps(ssh, "curl tar")
            if not ok:
                return _fail(f"依赖安装失败: {msg}")

        ctx.stage("bin", "安装 MinIO 二进制", 0)
        ok, msg = _install_bin(ssh, config)
        if not ok:
            return _fail(msg)

        ctx.stage("conf", "环境与数据目录", 0)
        ok, msg = _write_env_and_dirs(ssh, config)
        if not ok:
            return _fail(f"环境文件/数据目录写入失败: {msg}")

        ctx.stage("service", "启动服务", 0)
        ok, msg = common.install_systemd_unit(ssh, "minio", _unit(config))
        if not ok:
            return _fail(f"服务启动失败: {msg}")

        ctx.stage("verify", "健康检查", 0)
        if not common.wait_port(ssh, config["api_port"]):
            return _fail(f"端口 {config['api_port']} 未监听")
        if not _health(ssh, config, "live"):
            return _fail("health/live 未通过")
        print(f"✅ MinIO 部署成功: {ip}（S3 :{config['api_port']} 控制台 :{config['console_port']}）")
        return True
    finally:
        ssh.close()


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
        ok = deploy_one(config, host=ip)
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip])
        ok_all = ok_all and ok
    return ok_all


def _install_node(config, ip):
    """分布式单节点：依赖 + 二进制 + 环境 + unit 启动（Type=simple 立即返回，
    minio 自行重试等待其余节点 endpoint，全部启动后集群自动形成）。"""
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ok, msg = common.firewall_open(ssh, [config["api_port"], config["console_port"]])
        if not ok:
            return _fail(f"防火墙开放端口失败: {msg}")
        ok, msg = common.ensure_user(ssh, RUN_USER)
        if not ok:
            return _fail(f"创建运行用户失败: {msg}")
        if config.get("_OFFLINE"):
            ok, msg = common.run_cmds(ssh, [TOOL_CHECK])
            if not ok:
                return _fail("离线工具链不完整（curl/tar 校验失败）")
        else:
            ok, msg = common.install_deps(ssh, "curl tar")
            if not ok:
                return _fail(f"依赖安装失败: {msg}")
        ok, msg = _install_bin(ssh, config)
        if not ok:
            return _fail(msg)
        ok, msg = _write_env_and_dirs(ssh, config)
        if not ok:
            return _fail(f"环境文件/数据目录写入失败: {msg}")
        ok, msg = common.install_systemd_unit(ssh, "minio", _unit(config))
        if not ok:
            return _fail(f"服务启动失败: {msg}")
        return True
    finally:
        ssh.close()


def deploy_distributed(config):
    """分布式入口：逐节点安装启动 → 全节点端口/存活校验 → 集群写 quorum 校验。"""
    ctx = context.get_current()
    hosts = config["hosts"]
    n = len(hosts)
    results = config.setdefault("_HOST_RESULTS", {})
    for i, ip in enumerate(hosts, 1):
        context.check_cancel()
        ctx.emit("stage", key="hosts", label=f"({i}/{n}) {ip} 安装并启动",
                 percent=round((i - 1) / n * 100))
        ctx.host_status(ip, "running")
        ok = _install_node(config, ip)
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip], "已启动，等待集群形成" if ok else "")
        if not ok:
            return False
    ctx.stage("verify", "集群形成与健康校验", 0)
    for ip in hosts:
        context.check_cancel()
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            results[ip] = "failed"
            ctx.host_status(ip, "failed", "SSH 连接失败")
            return False
        try:
            # 集群初始化需等待全部节点 endpoint 就绪，放宽端口等待窗口
            if not common.wait_port(ssh, config["api_port"], tries=60, interval=3):
                results[ip] = "failed"
                ctx.host_status(ip, "failed", f"端口 {config['api_port']} 未监听")
                return _fail(f"{ip} 端口 {config['api_port']} 未监听（集群未形成）")
            if not _health(ssh, config, "live"):
                results[ip] = "failed"
                ctx.host_status(ip, "failed", "health/live 未通过")
                return _fail(f"{ip} health/live 未通过")
        finally:
            ssh.close()
    ssh = common.ssh_for(config, hosts[0])
    if ssh is None:
        return _fail(f"{hosts[0]} SSH 连接失败")
    try:
        if not _health(ssh, config, "cluster", tries=40, interval=3):
            for ip in hosts:
                results[ip] = "failed"
                ctx.host_status(ip, "failed", "集群写 quorum 未形成")
            return _fail("集群写 quorum 未形成（health/cluster 未通过）")
    finally:
        ssh.close()
    for ip in hosts:
        ctx.host_status(ip, "ok", "集群节点就绪")
    print(f"✅ MinIO 分布式集群就绪: {n} 节点 × 2 盘，S3 入口任一节点 :{config['api_port']}")
    return True


MODES["single"]["deploy"] = deploy_single
MODES["distributed"]["deploy"] = deploy_distributed


def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块列表)。"""
    out = {"component": KEY, "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    bp = config.get("prefix", "/opt/minio")
    port = config.get("api_port", 9000)
    role = "单机实例" if config.get("_MODE") == "single" else "分布式节点"
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, active, _ = ssh.exec_cmd("systemctl is-active minio", print_output=False)
            _, ver, _ = ssh.exec_cmd(f"{bp}/bin/minio --version 2>/dev/null | head -1",
                                     print_output=False)
            _, up, _ = ssh.exec_cmd(
                "systemctl show minio -p ActiveEnterTimestamp --value", print_output=False)
            _, live, _ = ssh.exec_cmd(
                f"curl -s -o /dev/null -w '%{{http_code}}' http://127.0.0.1:{port}/minio/health/live",
                print_output=False)
        finally:
            ssh.close()
        ver_short = ver.strip().split(" ")[-1] if ver.strip() else ""
        out["nodes"].append({"ip": ip,
                             "state": "running" if active.strip() == "active" else "stopped",
                             "detail": f"{ver_short} · {role}".strip(" ·"), "uptime": up.strip()})
        out["pre"].append({"title": f"{ip} · 健康检查", "text": f"health/live: HTTP {live.strip()}"})
    out["sections"].append({"title": "部署信息", "kv": [
        ["部署模式", "单机（独立实例）" if config.get("_MODE") == "single"
         else f"分布式（{len(config.get('hosts', []))} 节点 × 2 盘）"],
        ["版本", str(config.get("version", ""))],
        ["S3 入口", " / ".join(f"http://{ip}:{port}" for ip in config.get("hosts", [])[:3])],
        ["控制台", " / ".join(f"http://{ip}:{config.get('console_port', 9001)}"
                              for ip in config.get("hosts", [])[:3])],
        ["管理员账号", str(config.get("root_user", ""))],
        ["安装目录", bp], ["数据目录", " ".join(config.get("data_dirs", []))]]})
    return out


def teardown(config):
    """声明式卸载规格（手动卸载无表单参数时用默认路径）。"""
    bp = config.get("prefix") or config.get("base_path") or "/opt/minio"
    return {"units": ["minio"],
            "dirs": [bp, bundle_generic.remote_dir(KEY), "/tmp/minio*"],
            "users": [RUN_USER],
            "ports": [config.get("api_port") or 9000, config.get("console_port") or 9001]}


BUNDLE = {
    "component": KEY,
    "downloads": [{
        "key": "minio", "label": "获取 MinIO 二进制", "local_param": "package",
        "filename": lambda p: f"minio.{p.get('version') or DEFAULT_VERSION}",
        "urls": lambda p: default_urls(p.get("version") or DEFAULT_VERSION),
    }],
    "rpms": "curl tar",
    "manifest": lambda p: {"minio_version": p.get("version") or DEFAULT_VERSION},
    "name": lambda p, el: (f"minio-offline-{p.get('version') or DEFAULT_VERSION}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": KEY, "name": "MinIO", "badge": "MI",
    "desc": "对象存储 · 单机 / 分布式纠删码集群",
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
    # MinIO 日志走 journald（无文件日志），无需日志清理 timer
    "log_dirs": None,
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, KEY, TOOL_CHECK),
}


def register():
    from .. import registry
    registry.register(SPEC)