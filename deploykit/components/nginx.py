# -*- coding: utf-8 -*-
"""Nginx 组件：单机源码编译安装，systemd 托管。

仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
配置为整文件渲染（nginx.conf），override 时整文件替换。
"""
import os
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

RUN_USER = "nginx"
# libcrypt-dev：Ubuntu 24.04+ glibc 拆出 libcrypt，编译需 crypt.h（rhel 系 libcrypt-devel 随 glibc 自带）
COMPILE_DEPS = "gcc make pcre2-devel zlib-devel openssl-devel libcrypt-dev"
TOOL_CHECK = "gcc --version >/dev/null 2>&1 && make --version >/dev/null 2>&1"

FORM = [
    {"key": "version", "label": "Nginx 版本", "type": "text", "default": "1.26.2",
     "placeholder": "1.26.2", "watch": True, "summary": True},
    {"key": "port", "label": "监听端口", "type": "number", "default": 80,
     "watch": True, "summary": True, "port": True},
    {"key": "base_path", "label": "安装目录", "type": "text", "default": "/opt/nginx",
     "placeholder": "/opt/nginx", "watch": True, "summary": True},
    # 日志保留策略字段（log_keep_days/log_max_mb）由 registry 注册时统一注入
    {"key": "package", "label": "本地 Nginx 源码包（可选，留空则在线下载）",
     "short": "Nginx 源码包", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/nginx-1.26.2.tar.gz"},
    {"key": "url", "label": "源码包下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://nginx.org/download/nginx-1.26.2.tar.gz"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/nginx-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "Nginx 版本", "type": "text", "default": "1.26.2"},
    {"key": "package", "label": "本地 Nginx 源码包（可选，填写则不下载）", "type": "file"},
]

STAGE_WEIGHTS = {"deps": 15, "src": 10, "build": 50, "conf": 10, "service": 10, "verify": 5}

MODES = {
    "single": {
        "label": "单机部署", "desc": "Nginx 源码编译安装，systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
}


def default_urls(ver):
    return [
        f"https://nginx.org/download/nginx-{ver}.tar.gz",
        f"https://mirrors.huaweicloud.com/nginx/nginx-{ver}.tar.gz",
        f"https://mirrors.tuna.tsinghua.edu.cn/nginx/download/nginx-{ver}.tar.gz",
    ]


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/opt/nginx"
    config["prefix"] = bp
    config["src_dir"] = f"/tmp/nginx-{config['version']}"
    config["conf_path"] = f"{bp}/conf/nginx.conf"
    config["logs_dir"] = f"{bp}/logs"
    return config


def validate_package(config):
    # 本地包可选：填写则必须存在，留空走在线下载
    if config.get("package"):
        return common.validate_package_file(config, "package", "Nginx 源码包")
    return True, ""


def render_nginx_conf(config):
    """渲染完整 nginx.conf（部署与预览同一来源）。"""
    keep = int(config.get("log_keep_days") or common.LOG_KEEP_DAYS)
    cap = int(config.get("log_max_mb") or common.LOG_MAX_MB)
    return f"""# 由 deploykit 生成 · Nginx 单机
# 日志每日 00:00 切分（nginx-log-rotate.timer），保留 {keep} 天 / 总量上限 {cap}MB（nginx-log-clean.timer 每日 03:10 清理）
user  {RUN_USER};
worker_processes  auto;
error_log  logs/error.log;
pid        logs/nginx.pid;

events {{
    worker_connections  1024;
}}

http {{
    include       mime.types;
    default_type  application/octet-stream;
    log_format  main  '$remote_addr - $remote_user [$time_local] "$request" '
                      '$status $body_bytes_sent "$http_referer" '
                      '"$http_user_agent"';
    access_log  logs/access.log  main;
    sendfile        on;
    keepalive_timeout  65;

    server {{
        listen       {config['port']};
        server_name  localhost;

        location / {{
            root   html;
            index  index.html index.htm;
        }}

        location /nginx_status {{
            stub_status;
            allow 127.0.0.1;
            deny all;
        }}

        error_page   500 502 503 504  /50x.html;
        location = /50x.html {{
            root   html;
        }}
    }}
}}
"""


def _conf_validator(content):
    if not content.strip():
        return False, "nginx.conf 不能为空"
    if content.count("{") != content.count("}"):
        return False, "nginx.conf 花括号不配平"
    if "listen" not in content:
        return False, "nginx.conf 缺少 listen 指令"
    return True, ""


CONF_RULES = {"nginx_conf": {"eof": "NGINXEOF", "validator": _conf_validator}}


def preview(config, mode):
    content = config["CONF_OVERRIDES"].get("nginx_conf") or render_nginx_conf(config)
    return [{"key": "nginx_conf", "name": "nginx.conf",
             "content": content,
             "note": "部署时整文件写入 conf/nginx.conf；编辑后按编辑内容生效"}]


def _unit(config):
    prefix = config["prefix"]
    return f"""[Unit]
Description=Nginx (deploykit)
After=network.target

[Service]
Type=forking
PIDFile={prefix}/logs/nginx.pid
ExecStartPre={prefix}/sbin/nginx -t
ExecStart={prefix}/sbin/nginx
ExecReload=/bin/kill -s HUP $MAINPID
ExecStop=/bin/kill -s QUIT $MAINPID
Restart=on-failure

[Install]
WantedBy=multi-user.target
"""


def _fail(msg):
    print(f"❌ {msg}")
    return False


def deploy_single(config):
    ctx = context.get_current()
    ip = config["master_ip"]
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
            ok, msg = common.install_deps(ssh, f"{COMPILE_DEPS} wget tar curl")
            if not ok:
                return _fail(f"编译依赖安装失败: {msg}")

        ctx.stage("src", "获取 Nginx 源码", 0)
        pkg = f"/tmp/nginx-{ver}.tar.gz"
        if config.get("_OFFLINE"):
            pkg = config["_OFFLINE_FILES"]["nginx"]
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
        # gcc15+ 新增 -Wunterminated-string-initialization 告警，nginx≤1.26 的 http_v2
        # HPACK 静态表触发 -Werror；按 gcc 主版本条件降级（旧 gcc 不认识该选项）
        cc_opt = ""
        code, gout, _ = ssh.exec_cmd("gcc -dumpversion", print_output=False)
        gmaj = gout.strip().split(".")[0]
        if code == 0 and gmaj.isdigit() and int(gmaj) >= 15:
            cc_opt = ' --with-cc-opt="-Wno-error=unterminated-string-initialization"'
        for cmd in (
            f"cd {src} && ./configure --prefix={prefix} "
            "--with-http_ssl_module --with-http_v2_module --with-http_stub_status_module"
            + cc_opt,
            f"cd {src} && make -j$(nproc)",
            f"cd {src} && make install",
        ):
            code, out, err = ssh.exec_cmd(cmd, print_output=True, timeout=1800)
            if code != 0:
                return _fail(f"编译安装失败: {(err or out)[-300:]}")

        ctx.stage("conf", "写入配置", 0)
        content = config["CONF_OVERRIDES"].get("nginx_conf") or render_nginx_conf(config)
        ok, msg = common.write_remote_file(ssh, config["conf_path"], content, eof="NGINXEOF")
        if not ok:
            return _fail(f"写入 nginx.conf 失败: {msg}")
        ok, msg = common.run_cmds(ssh, [f"mkdir -p {config['logs_dir']}",
                                        f"chown -R {RUN_USER}:{RUN_USER} {prefix}"])
        if not ok:
            return _fail(f"目录授权失败: {msg}")

        ctx.stage("service", "启动服务", 0)
        ok, msg = common.install_systemd_unit(ssh, "nginx", _unit(config))
        if not ok:
            return _fail(f"服务启动失败: {msg}")

        ctx.stage("verify", "验证服务", 0)
        if not common.wait_port(ssh, port):
            return _fail(f"端口 {port} 未监听")
        code, body = common.probe_http(f"http://{ip}:{port}/")
        if code != 200 or "Welcome to nginx" not in body:
            return _fail(f"首页验证失败（HTTP {code}）")
        _, stub, _ = ssh.exec_cmd(
            f"curl -s --max-time 5 http://127.0.0.1:{port}/nginx_status", print_output=False)
        first = stub.strip().splitlines()[0] if stub.strip() else "无响应"
        print(f"✅ Nginx 部署成功: http://{ip}:{port}/ （stub_status: {first}）")
        return True
    finally:
        ssh.close()


def deploy(config):
    """单机入口：多台时逐机独立部署（同参数、互不关联），失败不影响其余机器。"""
    hosts = config.get("hosts") or []
    if len(hosts) <= 1:
        return deploy_single(config)
    ctx = context.get_current()
    n = len(hosts)
    ok_all = True
    results = config.setdefault("_HOST_RESULTS", {})
    for i, ip in enumerate(hosts, 1):
        context.check_cancel()
        ctx.emit("stage", key="hosts",
                 label=f"({i}/{n}) {ip} 单机部署", percent=round((i - 1) / n * 100))
        ctx.host_status(ip, "running")
        ok = deploy_single(dict(config, master_ip=ip))
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip])
        ok_all = ok_all and ok
    return ok_all


MODES["single"]["deploy"] = deploy


def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块)。"""
    out = {"component": "nginx", "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    prefix = config.get("prefix", "/opt/nginx")
    port = config.get("port", 80)
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, active, _ = ssh.exec_cmd("systemctl is-active nginx", print_output=False)
            _, ver, _ = ssh.exec_cmd(f"{prefix}/sbin/nginx -v 2>&1", print_output=False)
            _, up, _ = ssh.exec_cmd(
                "systemctl show nginx -p ActiveEnterTimestamp --value", print_output=False)
            _, stub, _ = ssh.exec_cmd(
                f"curl -s --max-time 5 http://127.0.0.1:{port}/nginx_status", print_output=False)
        finally:
            ssh.close()
        out["nodes"].append({
            "ip": ip, "state": "running" if active.strip() == "active" else "stopped",
            "detail": ver.strip(), "uptime": up.strip()})
        if stub.strip():
            out["pre"].append({"title": f"{ip} · stub_status", "text": stub.strip()})
    out["sections"].append({"title": "部署信息", "kv": [
        ["监听端口", port], ["安装目录", prefix],
        ["配置文件", f"{prefix}/conf/nginx.conf"], ["日志目录", f"{prefix}/logs"],
        ["日志切分", "nginx-log-rotate.timer（每日 00:00 切分并重开日志）"],
        ["日志清理", f"nginx-log-clean.timer（保留 {int(config.get('log_keep_days') or common.LOG_KEEP_DAYS)} 天 / "
                    f"上限 {int(config.get('log_max_mb') or common.LOG_MAX_MB)}MB）"]]})
    return out


def teardown(config):
    """声明式卸载规格（手动卸载无表单参数时用默认路径）。"""
    bp = config.get("prefix") or config.get("base_path") or "/opt/nginx"
    return {"units": ["nginx"], "log_rotate": True,
            "dirs": [bp, bundle_generic.remote_dir("nginx"), "/tmp/nginx-*"],
            "files": ["/opt/scripts/nginx_log_clean.sh", "/opt/scripts/nginx_log_rotate.sh"],
            "users": [RUN_USER], "ports": [config.get("port") or 80]}


BUNDLE = {
    "component": "nginx",
    "downloads": [{
        "key": "nginx", "label": "获取 Nginx 源码包", "local_param": "package",
        "filename": lambda p: f"nginx-{p.get('version') or '1.26.2'}.tar.gz",
        "urls": lambda p: default_urls(p.get("version") or "1.26.2"),
    }],
    "rpms": f"{COMPILE_DEPS} wget tar curl",
    "manifest": lambda p: {"nginx_version": p.get("version") or "1.26.2"},
    "name": lambda p, el: (f"nginx-offline-{p.get('version') or '1.26.2'}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": "nginx", "name": "Nginx", "badge": "NX",
    "desc": "Web 服务器 / 反向代理 · 单机",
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
    "log_dirs": lambda c: [c.get("logs_dir", "/opt/nginx/logs")],
    "log_rotate": lambda c: {"dirs": [c.get("logs_dir", "/opt/nginx/logs")],
                             "reopen": f"{c.get('prefix', '/opt/nginx')}/sbin/nginx -s reopen"},
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, "nginx", TOOL_CHECK),
}


def register():
    from .. import registry
    registry.register(SPEC)