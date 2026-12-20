# -*- coding: utf-8 -*-
"""Nacos 组件：单机（1~8 台独立实例，默认内嵌 Derby，可选外接 MySQL/PG）/
集群（3 节点，外接 MySQL 或 PG）。

- 官方 nacos-server-3.x.y.tar.gz（免编译，依赖 Java 17+，本平台用 Java 21），systemd 托管
- 3.3.1 发行包内置 MySQL/PostgreSQL 数据源插件与 JDBC 驱动，无需额外下载；
  外接数据源自动建库 + 导入官方 schema（mysql-schema.sql / pg-schema.sql）
- 单机 standalone 默认内嵌 Derby 零外部依赖；集群 cluster.conf 由引擎按主机生成，
  任一节点 IP:8848 均为统一入口；3.x 控制台独立端口（默认 8080）
- 3.x 无默认管理员密码：部署后调 v3 Admin API 用表单密码初始化管理员 nacos
- 配置为整文件渲染（application.properties）：可编辑，nacos.server.main.port /
  nacos.console.port / nacos.inetutils.ip-address 由引擎按主机强制重写
仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
"""
import os
import re
import base64
import secrets
import shlex
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

KEY = "nacos"
RUN_USER = "nacos"
DEFAULT_VERSION = "3.3.1"
DEPS = "java-21-openjdk-headless tar"
TOOL_CHECK = "java -version >/dev/null 2>&1 && tar --version >/dev/null 2>&1"

FORM = [
    {"key": "version", "label": "Nacos 版本", "type": "text", "default": DEFAULT_VERSION,
     "placeholder": "3.3.1", "watch": True, "summary": True,
     "hint": "3.x 系列（需 Java 17+，本平台用 Java 21）；3.3.1 内置 MySQL/PG 数据源插件与驱动"},
    {"key": "port", "label": "主端口", "type": "number", "default": 8848,
     "watch": True, "summary": True, "port": True,
     "hint": "另自动占用 +1000/+1001（gRPC）与 -1000（Raft）端口"},
    {"key": "console_port", "label": "控制台端口", "type": "number", "default": 8080,
     "watch": True, "summary": True, "port": True,
     "hint": "3.x 控制台独立端口，入口 http://IP:8080/"},
    {"key": "base_path", "label": "安装目录", "type": "text", "default": "/opt/nacos",
     "placeholder": "/opt/nacos", "watch": True, "summary": True},
    {"key": "heap_mb", "label": "JVM 堆内存（MB）", "type": "number", "default": 1024,
     "watch": True, "summary": True},
    {"key": "console_pass", "label": "控制台管理员密码（nacos 账号）", "short": "控制台密码",
     "type": "password", "required": True, "min_len": 6, "watch": True,
     "placeholder": "至少 6 位",
     "hint": "3.x 无默认密码，部署后自动用该密码初始化管理员 nacos；API/控制台登录均用此密码"},
    {"key": "db_type", "label": "数据源类型", "type": "select",
     "options": ["derby", "mysql", "pg"], "default": "derby",
     "watch": True, "summary": True,
     "hint": "单机默认 derby（内嵌零依赖）；集群仅支持 mysql/pg（外接已有实例）"},
    {"key": "db_host", "label": "数据库主机 IP（已有实例）", "short": "数据库主机",
     "type": "text", "required": True, "show_if_param": {"db_type": ["mysql", "pg"]},
     "watch": True, "summary": True, "placeholder": "192.168.100.134",
     "hint": "已有实例即可，无需本平台部署；控制端可直达时支持测试连接/直接建库"},
    {"key": "db_port", "label": "数据库端口", "type": "text",
     "show_if_param": {"db_type": ["mysql", "pg"]}, "watch": True,
     "placeholder": "留空默认：MySQL 3306 / PG 5785",
     "hint": "本平台 PG 组件默认端口 5785"},
    {"key": "db_name", "label": "Nacos 数据库名", "type": "text", "default": "nacos",
     "show_if_param": {"db_type": ["mysql", "pg"]}, "watch": True, "summary": True,
     "hint": "不存在则自动创建并导入官方 schema"},
    {"key": "db_user", "label": "数据库账号", "type": "text",
     "show_if_param": {"db_type": ["mysql", "pg"]}, "watch": True,
     "placeholder": "留空默认：MySQL root / PG postgres",
     "hint": "需有建库权限（首次导入 schema）"},
    {"key": "db_pass", "label": "数据库密码", "type": "password", "required": True,
     "show_if_param": {"db_type": ["mysql", "pg"]}, "watch": True, "test_db": True},
    {"key": "db_ssh_user", "label": "数据库主机 SSH 账号（可选）", "type": "text", "default": "root",
     "show_if_param": {"db_type": ["mysql", "pg"]},
     "hint": "填写 SSH 密码后在该机执行建库与 schema 导入（控制端无法直达数据库时适用）；"
             "若该机已在部署主机列表中则自动复用其凭据"},
    {"key": "db_ssh_pass", "label": "数据库主机 SSH 密码（可选）", "type": "password",
     "show_if_param": {"db_type": ["mysql", "pg"]},
     "hint": "留空则控制端凭地址/账号/密码直连数据库建库导 schema"},
    {"key": "db_cli", "label": "数据库客户端路径（数据库主机上）", "short": "数据库客户端",
     "type": "text", "show_if_param": {"db_type": ["mysql", "pg"]},
     "placeholder": "留空默认：MySQL /opt/mysql/bin/mysql；PG /pgdb/pgsql/bin/psql",
     "hint": "默认本平台 MySQL/PG 组件安装路径"},
    {"key": "package", "label": "本地 Nacos 发行包（可选，留空则在线下载）",
     "short": "Nacos 发行包", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/nacos-server-3.3.1.tar.gz"},
    {"key": "url", "label": "发行包下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://ghfast.top/https://github.com/alibaba/nacos/releases/download/3.3.1/nacos-server-3.3.1.tar.gz"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/nacos-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "Nacos 版本", "type": "text", "default": DEFAULT_VERSION},
    {"key": "package", "label": "本地 Nacos 发行包（可选，填写则不下载）", "type": "file"},
]

STAGE_WEIGHTS = {"deps": 10, "pkg": 30, "conf": 15, "service": 25, "verify": 20}

MODES = {
    "single": {
        "label": "单机部署", "desc": "standalone 默认内嵌 Derby，可选外接 MySQL/PG；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
    "cluster": {
        "label": "集群部署", "desc": "3 节点集群，外接 MySQL 或 PG（自动建库导 schema），统一入口",
        "hosts": {"min": 3, "max": 3}, "role": "node",
        "hint": "固定 3 台组成集群；数据源选 mysql/pg 并填写连接信息", "add_label": "+ 添加节点",
        "stage_weights": {"hosts": 80, "verify": 20},
    },
}


def pkg_name(ver):
    return f"nacos-server-{ver}.tar.gz"


def default_urls(ver):
    # Nacos 官方仅 GitHub release 发行；国内直连限速，加速代理作主源
    gh = f"https://github.com/alibaba/nacos/releases/download/{ver}/{pkg_name(ver)}"
    return [f"https://ghfast.top/{gh}", gh]


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/opt/nacos"
    port = config["port"]
    db_type = str(config.get("db_type") or "derby").lower()
    config["db_type"] = db_type
    if db_type in ("mysql", "pg"):
        # 端口/账号/客户端留空时按数据源类型取本平台默认值
        config["db_port"] = int(str(config.get("db_port") or "").strip()
                                or (3306 if db_type == "mysql" else 5785))
        config["db_user"] = str(config.get("db_user") or "").strip() or (
            "root" if db_type == "mysql" else "postgres")
        config["db_cli"] = str(config.get("db_cli") or "").strip() or (
            "/opt/mysql/bin/mysql" if db_type == "mysql" else "/pgdb/pgsql/bin/psql")
    config.update({
        "prefix": bp,
        "conf_path": f"{bp}/conf/application.properties",
        "cluster_conf": f"{bp}/conf/cluster.conf",
        "logs_dir": f"{bp}/logs",
        "jar_path": f"{bp}/target/nacos-server.jar",
        "pkg_path": f"/tmp/{pkg_name(config['version'])}",
        "grpc_port": port + 1000,
        "grpc_srv_port": port + 1001,
        "raft_port": port - 1000,
        "console_port": int(config.get("console_port") or 8080),
        # 鉴权密钥引擎生成（集群全节点一致；预览每次随机，部署时以任务 config 为准）
        "_TOKEN_SECRET": base64.b64encode(secrets.token_bytes(32)).decode(),
        "_IDENTITY_VAL": secrets.token_hex(16),
    })
    return config


def _validate_params(mode, params):
    ok, msg = common.validate_params(SPEC, mode, params)
    if not ok:
        return ok, msg
    ver = str(params.get("version") or DEFAULT_VERSION)
    if not re.match(r"^3\.\d+\.\d+$", ver):
        return False, "版本格式应为 3.x.y（如 3.3.1）"
    heap = params.get("heap_mb")
    if heap not in (None, "") and int(heap) < 512:
        return False, "JVM 堆内存不能小于 512MB"
    port = int(params.get("port") or 8848)
    if port <= 1000:
        return False, "主端口需大于 1000（Raft 端口为主端口 -1000）"
    if int(params.get("console_port") or 8080) == port:
        return False, "控制台端口不能与主端口相同"
    pw = str(params.get("console_pass") or "")
    if pw and re.search(r"[&=+\s'\"%]", pw):
        return False, "控制台密码不能含 & = + % 引号或空白字符"
    db_type = str(params.get("db_type") or "derby").lower()
    if db_type not in ("derby", "mysql", "pg"):
        return False, "数据源类型仅支持 derby/mysql/pg"
    if mode == "cluster" and db_type == "derby":
        return False, "集群模式数据源仅支持 mysql/pg，请修改数据源类型"
    if db_type in ("mysql", "pg"):
        db = str(params.get("db_name") or "nacos")
        if not re.match(r"^[A-Za-z0-9_]+$", db):
            return False, "数据库名仅允许字母/数字/下划线"
        if not str(params.get("db_host") or "").strip():
            return False, "外接数据源需填写数据库主机 IP"
        dp = str(params.get("db_port") or "").strip()
        if dp and not (dp.isdigit() and 1 <= int(dp) <= 65535):
            return False, "数据库端口应为 1~65535 的整数"
    return True, ""


def validate_package(config):
    if config.get("package"):
        ok, msg = common.validate_package_file(config, "package", "Nacos 发行包")
        if not ok:
            return ok, msg
        if not os.path.basename(config["package"]).startswith("nacos-server"):
            return False, "不是 Nacos 发行包（文件名应以 nacos-server 开头）"
    return True, ""


# ---------------- 配置渲染 ----------------

def render_properties(config, ip=None):
    """渲染完整 application.properties（部署与预览同一来源，3.x 配置键）。"""
    port = config["port"]
    ip = ip or config.get("master_ip") or (config.get("hosts") or ["127.0.0.1"])[0]
    cluster = config.get("_MODE") == "cluster"
    db_type = config.get("db_type") or "derby"
    external = db_type in ("mysql", "pg")
    label = ("集群" if cluster else "单机") + (
        f"（外接 {db_type.upper()}）" if external else "（内嵌 Derby）")
    lines = [
        "# 由 deploykit 生成 · Nacos " + label,
        f"# 日志{common.log_policy_text(config)}，nacos-log-clean.timer 每日 03:10 清理",
        f"nacos.server.main.port={port}",
        "nacos.server.contextPath=/nacos",
        f"nacos.console.port={config.get('console_port', 8080)}",
        "nacos.console.contextPath=",
        "nacos.console.ui.enabled=true",
        f"nacos.inetutils.ip-address={ip}",
        "nacos.core.auth.enabled=true",
        "nacos.core.auth.admin.enabled=true",
        "nacos.core.auth.console.enabled=true",
        "nacos.plugin.auth.type=nacos",
        # 鉴权缓存每 15s 才从库刷新，开启会导致部署初始化密码后无法立即登录，故关闭
        "nacos.plugin.auth.nacos.caching.enabled=false",
        f"nacos.plugin.auth.nacos.token.secret.key={config.get('_TOKEN_SECRET', '')}",
        "nacos.core.auth.server.identity.key=serverIdentity",
        f"nacos.core.auth.server.identity.value={config.get('_IDENTITY_VAL', '')}",
    ]
    if external:
        if db_type == "mysql":
            url = (f"jdbc:mysql://{config['db_host']}:{config['db_port']}/{config['db_name']}"
                   "?characterEncoding=utf8&connectTimeout=1000&socketTimeout=3000"
                   "&autoReconnect=true&useUnicode=true&useSSL=false"
                   "&allowPublicKeyRetrieval=true&serverTimezone=UTC")
        else:
            url = (f"jdbc:postgresql://{config['db_host']}:{config['db_port']}/{config['db_name']}"
                   "?currentSchema=public")
        lines += [
            f"nacos.plugin.datasource-dialect.type={'postgresql' if db_type == 'pg' else 'mysql'}",
            "nacos.plugin.datasource.db.num=1",
            f"nacos.plugin.datasource.db.url.0={url}",
            # 账号/密码同时写 .0 与无后缀两种键：兼容不同数据源插件的读取习惯
            f"nacos.plugin.datasource.db.user.0={config['db_user']}",
            f"nacos.plugin.datasource.db.password.0={config['db_pass']}",
            f"nacos.plugin.datasource.db.user={config['db_user']}",
            f"nacos.plugin.datasource.db.password={config['db_pass']}",
            "db.pool.config.connectionTimeout=30000",
            "db.pool.config.validationTimeout=10000",
            "db.pool.config.maximumPoolSize=20",
            "db.pool.config.minimumIdle=2",
        ]
    return "\n".join(lines) + "\n"


def render_cluster_conf(config):
    return "".join(f"{ip}:{config['port']}\n" for ip in config.get("hosts") or [])


def _force_host_keys(content, config, ip):
    """按主机强制重写端口/绑定 IP，并强制保留鉴权密钥（集群全节点一致，
    编辑内容亦不破坏节点身份与鉴权）。"""
    repl = {"nacos.server.main.port": str(config["port"]),
            "nacos.console.port": str(config.get("console_port", 8080)),
            "nacos.inetutils.ip-address": ip,
            "nacos.core.auth.enabled": "true",
            "nacos.plugin.auth.nacos.caching.enabled": "false",
            "nacos.plugin.auth.nacos.token.secret.key": config.get("_TOKEN_SECRET", ""),
            "nacos.core.auth.server.identity.key": "serverIdentity",
            "nacos.core.auth.server.identity.value": config.get("_IDENTITY_VAL", "")}
    for key, val in repl.items():
        pat = re.compile(rf"^\s*{re.escape(key)}\s*=.*$", re.M)
        if pat.search(content):
            content = pat.sub(f"{key}={val}", content)
        else:
            content += f"\n{key}={val}\n"
    return content


def _conf_validator(content):
    if not content.strip():
        return False, "application.properties 不能为空"
    if not re.search(r"^\s*nacos\.server\.main\.port\s*=", content, re.M):
        return False, "application.properties 缺少 nacos.server.main.port 配置"
    return True, ""


CONF_RULES = {
    "nacos_conf": {"eof": "NACOSEOF", "validator": _conf_validator},
    "nacos_cluster": {"readonly": True, "modes": ["cluster"]},
}


def _unit(config):
    bp, heap = config["prefix"], int(config.get("heap_mb") or 1024)
    cluster = config.get("_MODE") == "cluster"
    jvm = f"-Xms{heap}M -Xmx{heap}M -Xmn{heap // 2}M"
    if cluster:
        jvm += (f" -server -XX:MetaspaceSize=128m -XX:MaxMetaspaceSize=320m"
                f" -XX:-OmitStackTraceInFastThrow -XX:+HeapDumpOnOutOfMemoryError"
                f" -XX:HeapDumpPath={bp}/logs/java_heapdump.hprof")
    else:
        jvm += " -Dnacos.standalone=true"
        if (config.get("db_type") or "derby") == "derby":
            jvm += " -DembeddedStorage=true"
    # JDK9+ 统一 Xlog GC；add-opens 兼容 Java 17/21 反射访问
    jvm += (f" -Xlog:gc*:file={bp}/logs/nacos_gc.log:time,tags:filecount=10,filesize=100m"
            " --add-opens=java.base/java.lang=ALL-UNNAMED"
            " --add-opens=java.base/java.lang.reflect=ALL-UNNAMED"
            " --add-opens=java.base/java.util=ALL-UNNAMED")
    return f"""[Unit]
Description=Nacos server (deploykit · {config.get('_MODE', 'single')})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={RUN_USER}
Group={RUN_USER}
WorkingDirectory={bp}
ExecStart=/usr/bin/java {jvm} -Dnacos.home={bp} -Dloader.path={bp}/plugins -jar {bp}/target/nacos-server.jar --spring.config.additional-location=file:{bp}/conf/ --logging.config={bp}/conf/nacos-logback.xml --server.max-http-request-header-size=524288
Restart=on-failure
RestartSec=5
LimitNOFILE=65535
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
"""


def preview(config, mode):
    files = [{"key": "nacos_conf", "name": "application.properties",
              "content": config["CONF_OVERRIDES"].get("nacos_conf") or render_properties(config),
              "note": "部署时整文件写入；nacos.server.main.port / nacos.console.port / "
                      "nacos.inetutils.ip-address 由引擎按各主机自动重写，其余配置按编辑内容生效"}]
    if mode == "cluster":
        files.append({"key": "nacos_cluster", "name": "cluster.conf（只读）",
                      "content": render_cluster_conf(config), "readonly": True,
                      "note": "成员列表由引擎按主机表单自动生成，如需修改请回到上方机器列表"})
    return files


def _fail(msg):
    print(f"❌ {msg}")
    return False


# ---------------- 部署 ----------------

def _install_pkg(ssh, config):
    """获取并展开发行包到安装目录：离线包 > 本地上传 > 在线多源下载。"""
    pkg = config["pkg_path"]
    if config.get("_OFFLINE"):
        pkg = config["_OFFLINE_FILES"]["nacos"]
        print(f"使用离线包内发行包: {pkg}")
    elif config.get("package") and os.path.exists(config["package"]):
        context.check_cancel()
        if not ssh.upload_file(config["package"], pkg):
            return False, "Nacos 发行包上传失败"
        print(f"已上传本地发行包: {config['package']}")
    else:
        urls = [config["url"]] if config.get("url") else default_urls(config["version"])
        if not any(common.download(ssh, u, pkg)[0] for u in urls):
            return False, "发行包下载失败（所有源不可达），可填写本地包或下载地址覆盖"
    ok, msg = common.run_cmds(ssh, [
        "rm -rf /tmp/nacos",
        f"tar -xzf {pkg} -C /tmp",
        f"test -f /tmp/nacos/target/nacos-server.jar",
        f"rm -rf {config['prefix']}",
        f"mv /tmp/nacos {config['prefix']}",
    ], timeout=1800)
    return ok, msg or "发行包解压/安装失败"


def _readiness(ssh, config, tries=40, interval=3):
    url = f"http://127.0.0.1:{config['port']}/nacos/v3/admin/core/state/readiness"
    for _ in range(tries):
        context.check_cancel()
        _, out, _ = ssh.exec_cmd(f"curl -s {url}", print_output=False)
        if re.search(r'"data"\s*:\s*"ok"', out):
            return True
        ssh.exec_cmd(f"sleep {interval}", print_output=False)
    return False


def _login(ssh, config, password, tries=5, interval=3):
    """nacos 账号登录取 accessToken（v3 Auth API）；失败重试（auth 模块就绪可能略晚）。"""
    port = config["port"]
    for i in range(tries):
        context.check_cancel()
        _, out, _ = ssh.exec_cmd(
            f"curl -s -X POST 'http://127.0.0.1:{port}/nacos/v3/auth/user/login' "
            f"-d 'username=nacos&password={password}'", print_output=False)
        m = re.search(r'"accessToken"\s*:\s*"([^"]+)"', out)
        if m:
            return m.group(1)
        if i < tries - 1:
            ssh.exec_cmd(f"sleep {interval}", print_output=False)
    return ""


def _init_admin(config, ip):
    """用表单密码初始化管理员 nacos（3.x 无默认密码；幂等：已初始化则直接登录验证）。"""
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return False, f"{ip} SSH 连接失败"
    try:
        pw, port = config["console_pass"], config["port"]
        if _login(ssh, config, pw, tries=1):
            print("管理员 nacos 已初始化，表单密码登录验证通过")
            return True, ""
        _, out, _ = ssh.exec_cmd(
            f"curl -s -X POST 'http://127.0.0.1:{port}/nacos/v3/auth/user/admin' "
            f"-d 'password={pw}'", print_output=False)
        if not _login(ssh, config, pw):
            return False, f"管理员初始化/登录失败: {out[:200]}"
        print("✅ 已用表单密码初始化管理员 nacos")
        return True, ""
    finally:
        ssh.close()


def deploy_one(config, host=None, start=True, verify=True):
    """单台安装（单机实例 / 集群节点共用）；start=False 仅安装不启动；
    verify=False 启动后不做就绪校验（集群由 deploy_cluster 统一验证）。"""
    ctx = context.get_current()
    ip = host or config["master_ip"]
    bp, port = config["prefix"], config["port"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "安装运行依赖", 0)
        ok, msg = common.firewall_open(
            ssh, [port, config["grpc_port"], config["grpc_srv_port"], config["raft_port"],
                  config.get("console_port", 8080)])
        if not ok:
            return _fail(f"防火墙开放端口失败: {msg}")
        ok, msg = common.ensure_user(ssh, RUN_USER)
        if not ok:
            return _fail(f"创建运行用户失败: {msg}")
        if config.get("_OFFLINE"):
            ok, msg = common.run_cmds(ssh, [TOOL_CHECK])
            if not ok:
                return _fail("离线依赖不完整（Java/tar 校验失败）")
        else:
            ok, msg = common.install_deps(ssh, DEPS)
            if not ok:
                return _fail(f"依赖安装失败: {msg}")

        ctx.stage("pkg", "安装 Nacos 发行包", 0)
        ok, msg = _install_pkg(ssh, config)
        if not ok:
            return _fail(msg)

        ctx.stage("conf", "写入配置", 0)
        # 单机外接数据源：启动前先建库导 schema（幂等；集群由 deploy_cluster 统一准备）
        if (config.get("_MODE") != "cluster"
                and (config.get("db_type") or "derby") != "derby"):
            ok, msg = _prepare_db(config, ip)
            if not ok:
                return _fail(msg)
        content = config["CONF_OVERRIDES"].get("nacos_conf") or render_properties(config, ip)
        content = _force_host_keys(content, config, ip)
        ok, msg = common.write_remote_file(ssh, config["conf_path"], content, eof="NACOSEOF")
        if not ok:
            return _fail(f"写入 application.properties 失败: {msg}")
        if config.get("_MODE") == "cluster":
            ok, msg = common.write_remote_file(ssh, config["cluster_conf"],
                                               render_cluster_conf(config), eof="NACOSEOF")
            if not ok:
                return _fail(f"写入 cluster.conf 失败: {msg}")
        ok, msg = common.run_cmds(ssh, [
            f"mkdir -p {config['logs_dir']}",
            f"chown -R {RUN_USER}:{RUN_USER} {bp}",
        ])
        if not ok:
            return _fail(f"目录授权失败: {msg}")

        ctx.stage("service", "启动服务", 0)
        ok, msg = common.install_systemd_unit(ssh, "nacos", _unit(config), enable=start)
        if not ok:
            return _fail(f"服务安装失败: {msg}")
        if not start:
            return True
        if not verify:
            print(f"Nacos 节点已启动: {ip}:{port}（等待集群就绪）")
            return True

        ctx.stage("verify", "验证服务", 0)
        if not common.wait_port(ssh, port, tries=60):
            return _fail(f"端口 {port} 未监听")
        if not _readiness(ssh, config):
            return _fail("readiness 健康检查未通过")
        ok, msg = _init_admin(config, ip)
        if not ok:
            return _fail(msg)
        db_label = _db_label(config)
        print(f"✅ Nacos 部署成功: {ip}:{port}（版本 {config['version']}，单机 {db_label}）")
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
        ok = deploy_one(dict(config, master_ip=ip))
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip])
        ok_all = ok_all and ok
    return ok_all


def _db_label(config):
    db_type = config.get("db_type") or "derby"
    if db_type == "derby":
        return "内嵌 Derby"
    return (f"外接 {db_type.upper()} {config.get('db_host')}:"
            f"{config.get('db_port')}/{config.get('db_name')}")


def _db_ssh(config):
    """连接外接数据库主机（若该机已在部署主机列表中则复用其凭据）。"""
    mh = config["db_host"]
    cred = config["_HOST_CREDS"].get(mh) or {
        "user": config.get("db_ssh_user") or "root",
        "pass": config.get("db_ssh_pass") or "", "port": 22}
    ssh = common.SSHClient(mh, cred["user"], cred["pass"], port=cred.get("port", 22))
    if not ssh.connect():
        return None
    return ssh


def _fetch_schema(config, first_ip, filename):
    """从首节点发行包取官方 schema SQL（经控制端中转）。"""
    ssh2 = common.ssh_for(config, first_ip)
    if ssh2 is None:
        return "", f"{first_ip} SSH 连接失败（读取 schema）"
    try:
        code, schema, err = ssh2.exec_cmd(
            f"cat {config['prefix']}/conf/{filename}", print_output=False)
    finally:
        ssh2.close()
    if code != 0 or not schema.strip():
        return "", f"读取 {filename} 失败: {(err or schema)[-200:]}"
    return schema, ""


def _prepare_db(config, first_ip):
    """在外接数据库上建库并导入官方 schema。

    提供了 SSH 凭据（或库主机在部署列表中）则走 SSH 在库主机执行；
    否则控制端凭地址/账号/密码直连建库导 schema（无需库主机 SSH）。
    """
    db_type = config.get("db_type") or "derby"
    if db_type not in ("mysql", "pg"):
        return True, ""
    has_ssh = ((config.get("_HOST_CREDS") or {}).get(config.get("db_host"))
               or str(config.get("db_ssh_pass") or "").strip())
    if has_ssh:
        return (_prepare_mysql(config, first_ip) if db_type == "mysql"
                else _prepare_pg(config, first_ip))
    return _prepare_db_direct(config, first_ip)


def _prepare_db_direct(config, first_ip):
    """控制端直连数据库建库导 schema（pymysql/psycopg2，幂等）。"""
    db_type, db = config["db_type"], config["db_name"]
    host, port = config["db_host"], config["db_port"]
    user, pw = config["db_user"], config["db_pass"]
    schema, msg = _fetch_schema(
        config, first_ip,
        "mysql-schema.sql" if db_type == "mysql" else "pg-schema.sql")
    if not schema:
        return False, msg
    try:
        if db_type == "mysql":
            import pymysql
            from pymysql.constants import CLIENT
            conn = pymysql.connect(host=host, port=port, user=user, password=pw,
                                   connect_timeout=8, client_flag=CLIENT.MULTI_STATEMENTS)
            try:
                with conn.cursor() as cur:
                    cur.execute(f"CREATE DATABASE IF NOT EXISTS `{db}` "
                                "DEFAULT CHARACTER SET utf8mb4")
                    cur.execute("SELECT COUNT(*) FROM information_schema.tables "
                                "WHERE table_schema=%s AND table_name='config_info'", (db,))
                    if cur.fetchone()[0]:
                        print(f"MySQL 库 {db} 已含 Nacos schema，跳过导入")
                        return True, ""
                    cur.execute(f"USE `{db}`")
                    cur.execute(schema)
                    while cur.nextset():
                        pass
                conn.commit()
            finally:
                conn.close()
        else:
            import psycopg2
            conn = psycopg2.connect(host=host, port=port, user=user, password=pw,
                                    dbname="postgres", connect_timeout=8)
            conn.autocommit = True
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM pg_database WHERE datname=%s", (db,))
                    if not cur.fetchone():
                        cur.execute(f'CREATE DATABASE "{db}"')
            finally:
                conn.close()
            conn = psycopg2.connect(host=host, port=port, user=user, password=pw,
                                    dbname=db, connect_timeout=8)
            conn.autocommit = True
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT COUNT(*) FROM information_schema.tables "
                                "WHERE table_schema='public' AND table_name='config_info'")
                    if cur.fetchone()[0]:
                        print(f"PG 库 {db} 已含 Nacos schema，跳过导入")
                        return True, ""
                    cur.execute(schema)
            finally:
                conn.close()
    except ImportError as e:
        return False, (f"控制端缺少数据库驱动（{e.name}），请 pip install pymysql psycopg2-binary，"
                       "或填写数据库主机 SSH 密码改用 SSH 建库")
    except Exception as e:
        return False, f"控制端直连数据库失败: {str(e)[:200]}"
    print(f"✅ {db_type.upper()} 库 {db} 已创建并导入 Nacos schema（控制端直连）")
    return True, ""


def test_db(params):
    """测试外接数据库连接：控制端直连优先；不可达且填了 SSH 密码则经 SSH 复测。"""
    db_type = str(params.get("db_type") or "").lower()
    host = str(params.get("db_host") or "").strip()
    if db_type not in ("mysql", "pg"):
        return False, "请先选择 mysql/pg 数据源类型"
    if not host:
        return False, "请先填写数据库主机 IP"
    port = int(str(params.get("db_port") or "").strip()
               or (3306 if db_type == "mysql" else 5785))
    user = str(params.get("db_user") or "").strip() or (
        "root" if db_type == "mysql" else "postgres")
    pw = str(params.get("db_pass") or "")
    try:
        if db_type == "mysql":
            import pymysql
            conn = pymysql.connect(host=host, port=port, user=user, password=pw,
                                   connect_timeout=6)
            conn.close()
        else:
            import psycopg2
            conn = psycopg2.connect(host=host, port=port, user=user, password=pw,
                                    dbname="postgres", connect_timeout=6)
            conn.close()
        return True, f"连接成功（{db_type.upper()} {host}:{port}，账号 {user}）"
    except ImportError as e:
        direct_err = f"控制端缺少驱动（{e.name}）"
    except Exception as e:
        direct_err = str(e)[:200]
    ssh_pass = str(params.get("db_ssh_pass") or "")
    if not ssh_pass:
        return False, (f"直连失败: {direct_err}；若控制端无法直达数据库，"
                       "可填写数据库主机 SSH 密码经 SSH 测试")
    ssh = common.SSHClient(host, params.get("db_ssh_user") or "root", ssh_pass, port=22)
    if not ssh.connect():
        return False, f"直连失败: {direct_err}；SSH 连接亦失败"
    try:
        if db_type == "mysql":
            cli = (f"MYSQL_PWD={shlex.quote(pw)} {params.get('db_cli') or '/opt/mysql/bin/mysql'} "
                   f"-u{shlex.quote(user)} -h127.0.0.1 -P{port} -N -e 'SELECT 1'")
        else:
            cli = (f"PGPASSWORD={shlex.quote(pw)} {params.get('db_cli') or '/pgdb/pgsql/bin/psql'} "
                   f"-h 127.0.0.1 -p {port} -U {shlex.quote(user)} -d postgres -tAc 'SELECT 1'")
        code, out, err = ssh.exec_cmd(cli, print_output=False)
        if code == 0 and out.strip().endswith("1"):
            return True, f"连接成功（经 {host} SSH，{db_type.upper()} 账号 {user}）"
        return False, f"SSH 测试失败: {(err or out)[-200:]}"
    finally:
        ssh.close()


def _prepare_mysql(config, first_ip):
    """在外接 MySQL 主机上建库并导入官方 schema（幂等：已有 config_info 表则跳过）。"""
    db = config["db_name"]
    ssh = _db_ssh(config)
    if ssh is None:
        return False, f"MySQL 主机 {config['db_host']} SSH 连接失败"
    try:
        cli = (f"MYSQL_PWD={shlex.quote(config['db_pass'])} {config['db_cli']} "
               f"-u{shlex.quote(config['db_user'])} -h127.0.0.1 -P{config['db_port']}")
        ok, msg = common.run_cmds(ssh, [
            f'{cli} -N -e "CREATE DATABASE IF NOT EXISTS {db} DEFAULT CHARACTER SET utf8mb4;"'])
        if not ok:
            return False, f"建库失败（检查账号/密码/客户端路径）: {msg}"
        code, out, err = ssh.exec_cmd(
            f"{cli} -N -e \"SELECT COUNT(*) FROM information_schema.tables "
            f"WHERE table_schema='{db}' AND table_name='config_info';\"", print_output=False)
        if code != 0:
            return False, f"查询 schema 状态失败: {(err or out)[-200:]}"
        if out.strip() != "0":
            print(f"MySQL 库 {db} 已含 Nacos schema，跳过导入")
            return True, ""
        schema, msg = _fetch_schema(config, first_ip, "mysql-schema.sql")
        if not schema:
            return False, msg
        ok, msg = common.write_remote_file(ssh, "/tmp/nacos-mysql-schema.sql",
                                           schema, eof="NACOSSQLEOF")
        if not ok:
            return False, f"上传 schema 失败: {msg}"
        ok, msg = common.run_cmds(ssh, [
            f"{cli} {db} < /tmp/nacos-mysql-schema.sql",
            "rm -f /tmp/nacos-mysql-schema.sql",
        ], timeout=300)
        if not ok:
            return False, f"导入 schema 失败: {msg}"
        print(f"✅ MySQL 库 {db} 已创建并导入 Nacos schema")
        return True, ""
    finally:
        ssh.close()


def _prepare_pg(config, first_ip):
    """在外接 PG 主机上建库并导入官方 pg-schema.sql（幂等：已有 config_info 表则跳过）。
    用同一超级账号建库/导表/运行，无需额外授权脚本。"""
    db = config["db_name"]
    ssh = _db_ssh(config)
    if ssh is None:
        return False, f"PG 主机 {config['db_host']} SSH 连接失败"
    try:
        cli = (f"PGPASSWORD={shlex.quote(config['db_pass'])} {config['db_cli']} "
               f"-h 127.0.0.1 -p {config['db_port']} -U {shlex.quote(config['db_user'])}")
        code, out, err = ssh.exec_cmd(
            f"{cli} -d postgres -tAc \"SELECT 1 FROM pg_database WHERE datname='{db}'\"",
            print_output=False)
        if code != 0:
            return False, f"PG 连接失败（检查账号/密码/psql 路径）: {(err or out)[-200:]}"
        if out.strip() != "1":
            ok, msg = common.run_cmds(ssh, [f'{cli} -d postgres -c "CREATE DATABASE {db}"'])
            if not ok:
                return False, f"建库失败: {msg}"
        code, out, err = ssh.exec_cmd(
            f"{cli} -d {db} -tAc \"SELECT COUNT(*) FROM information_schema.tables "
            f"WHERE table_schema='public' AND table_name='config_info'\"", print_output=False)
        if code != 0:
            return False, f"查询 schema 状态失败: {(err or out)[-200:]}"
        if out.strip() != "0":
            print(f"PG 库 {db} 已含 Nacos schema，跳过导入")
            return True, ""
        schema, msg = _fetch_schema(config, first_ip, "pg-schema.sql")
        if not schema:
            return False, msg
        ok, msg = common.write_remote_file(ssh, "/tmp/nacos-pg-schema.sql",
                                           schema, eof="NACOSSQLEOF")
        if not ok:
            return False, f"上传 schema 失败: {msg}"
        ok, msg = common.run_cmds(ssh, [
            f"{cli} -d {db} -v ON_ERROR_STOP=1 -f /tmp/nacos-pg-schema.sql",
            "rm -f /tmp/nacos-pg-schema.sql",
        ], timeout=300)
        if not ok:
            return False, f"导入 schema 失败: {msg}"
        print(f"✅ PG 库 {db} 已创建并导入 Nacos schema")
        return True, ""
    finally:
        ssh.close()


def deploy_cluster(config):
    """集群入口：首节点安装取 schema → 外接 MySQL/PG 建库导入 → 逐节点启动 → 统一验证。"""
    ctx = context.get_current()
    hosts = config.get("hosts") or []
    n = len(hosts)
    results = config.setdefault("_HOST_RESULTS", {})
    ctx.emit("stage", key="hosts", label=f"(1/{n}) {hosts[0]} 节点安装", percent=0)
    ctx.host_status(hosts[0], "running")
    ok = deploy_one(dict(config, master_ip=hosts[0]), start=False)
    if not ok:
        for s in hosts:
            results[s] = "failed"
            ctx.host_status(s, "failed", "首节点安装失败，跳过")
        return False
    ok, msg = _prepare_db(config, hosts[0])
    if not ok:
        for s in hosts:
            results[s] = "failed"
            ctx.host_status(s, "failed", "数据源准备失败")
        return _fail(msg)
    ssh = common.ssh_for(config, hosts[0])
    try:
        ok, msg = common.run_cmds(ssh, ["systemctl enable --now nacos"])
    finally:
        ssh.close()
    if not ok:
        results[hosts[0]] = "failed"
        ctx.host_status(hosts[0], "failed")
        return _fail(f"首节点启动失败: {msg}")
    results[hosts[0]] = "ok"
    ctx.host_status(hosts[0], "ok", "已启动，等待集群就绪")
    ok_all = True
    for i, ip in enumerate(hosts[1:], 2):
        context.check_cancel()
        ctx.emit("stage", key="hosts", label=f"({i}/{n}) {ip} 节点部署",
                 percent=round((i - 1) / n * 100))
        ctx.host_status(ip, "running")
        ok = deploy_one(config, host=ip, verify=False)
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip])
        ok_all = ok_all and ok
    if not ok_all:
        return False

    ctx.stage("verify", "验证集群成员与配置读写", 80)
    for ip in hosts:
        context.check_cancel()
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            return _fail(f"{ip} SSH 连接失败")
        try:
            if not common.wait_port(ssh, config["port"], tries=60, interval=3):
                return _fail(f"{ip} 端口 {config['port']} 未监听")
            if not _readiness(ssh, config):
                return _fail(f"{ip} readiness 未通过（集群未就绪）")
        finally:
            ssh.close()
    ok, msg = _init_admin(config, hosts[0])
    if not ok:
        return _fail(msg)
    ssh = common.ssh_for(config, hosts[0])
    try:
        token = _login(ssh, config, config["console_pass"])
        if not token:
            return _fail("管理员密码登录失败，无法验证集群 API")
        _, out, _ = ssh.exec_cmd(
            f"curl -s -H 'accessToken: {token}' "
            f"'http://127.0.0.1:{config['port']}/nacos/v3/admin/core/cluster/node/list'",
            print_output=False)
        if not all(ip in out for ip in hosts):
            return _fail(f"集群成员列表不完整: {out[:300]}")
        port = config["port"]
        code, out, err = ssh.exec_cmd(
            f'curl -s -X POST -H "accessToken: {token}" '
            f'"http://127.0.0.1:{port}/nacos/v3/admin/cs/config" '
            f'-d "dataId=dk-check&groupName=DEFAULT_GROUP&content=cluster_ok"',
            print_output=False)
        if code != 0 or '"code":0' not in out.replace(" ", ""):
            return _fail(f"集群发布配置失败: {(err or out)[-200:]}")
    finally:
        ssh.close()
    ssh = common.ssh_for(config, hosts[-1])
    try:
        token = _login(ssh, config, config["console_pass"])
        _, out, _ = ssh.exec_cmd(
            f"curl -s -H 'accessToken: {token}' "
            f"'http://127.0.0.1:{config['port']}/nacos/v3/client/cs/config"
            f"?dataId=dk-check&groupName=DEFAULT_GROUP'",
            print_output=False)
        # v3 client 返回 data 为对象，配置内容在 data.content
        if not re.search(r'"content"\s*:\s*"cluster_ok"', out):
            return _fail(f"跨节点读配置失败: {out[:200]}")
    finally:
        ssh.close()
    ssh = common.ssh_for(config, hosts[0])
    try:
        token = _login(ssh, config, config["console_pass"])
        ssh.exec_cmd(
            f"curl -s -X DELETE -H 'accessToken: {token}' "
            f"'http://127.0.0.1:{config['port']}/nacos/v3/admin/cs/config"
            f"?dataId=dk-check&groupName=DEFAULT_GROUP'",
            print_output=False)
    finally:
        ssh.close()
    for ip in hosts:
        ctx.host_status(ip, "ok", "集群节点就绪")
    print(f"✅ Nacos 集群部署成功: {n} 节点（{_db_label(config)}，配置跨节点读写验证通过）")
    return True


MODES["single"]["deploy"] = deploy_single
MODES["cluster"]["deploy"] = deploy_cluster


def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块列表)。"""
    out = {"component": KEY, "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    bp = config.get("prefix", "/opt/nacos")
    port = config.get("port", 8848)
    ver = config.get("version", DEFAULT_VERSION)
    cluster = config.get("_MODE") == "cluster"
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, active, _ = ssh.exec_cmd("systemctl is-active nacos", print_output=False)
            _, up, _ = ssh.exec_cmd(
                "systemctl show nacos -p ActiveEnterTimestamp --value", print_output=False)
            _, ready, _ = ssh.exec_cmd(
                f"curl -s http://127.0.0.1:{port}/nacos/v3/admin/core/state/readiness",
                print_output=False)
        finally:
            ssh.close()
        db_type = config.get("db_type") or "derby"
        db_short = {"derby": "Derby", "mysql": "MySQL", "pg": "PG"}.get(db_type, db_type)
        out["nodes"].append({
            "ip": ip, "state": "running" if active.strip() == "active" else "stopped",
            "detail": f"{ver} · {'集群节点' if cluster else '单机实例'} · {db_short}",
            "uptime": up.strip()})
        ready_ok = re.search(r'"data"\s*:\s*"ok"', ready)
        out["pre"].append({"title": f"{ip} · 健康检查",
                           "text": f"readiness: {'ok' if ready_ok else (ready.strip()[:200] or '无响应')}"})
    info = [["部署模式", f"单机（{_db_label(config)}）" if not cluster
             else f"集群（{len(config.get('hosts', []))} 节点 · {_db_label(config)}）"],
            ["版本", str(ver)],
            ["入口", " / ".join(f"http://{ip}:{port}/nacos" for ip in config.get("hosts", [])[:3])],
            ["控制台", " / ".join(f"http://{ip}:{config.get('console_port', 8080)}/"
                                  for ip in config.get("hosts", [])[:3])],
            ["安装目录", bp], ["日志目录", f"{bp}/logs"],
            ["日志清理", f"nacos-log-clean.timer（{common.log_policy_text(config)}）"]]
    out["sections"].append({"title": "部署信息", "kv": info})
    return out


def teardown(config):
    """声明式卸载规格（不清理外接 MySQL/PG 中的 Nacos 库，由用户自行决定）。"""
    bp = config.get("prefix") or config.get("base_path") or "/opt/nacos"
    port = config.get("port") or 8848
    console_port = config.get("console_port") or 8080
    return {"units": ["nacos"],
            "dirs": [bp, bundle_generic.remote_dir(KEY), "/tmp/nacos",
                     "/tmp/nacos-server-*.tar.gz", "/tmp/nacos-mysql-schema.sql",
                     "/tmp/nacos-pg-schema.sql"],
            "users": [RUN_USER],
            "ports": [port, port + 1000, port + 1001, port - 1000, console_port]}


BUNDLE = {
    "component": KEY,
    "downloads": [{
        "key": "nacos", "label": "获取 Nacos 发行包", "local_param": "package",
        "filename": lambda p: pkg_name(p.get("version") or DEFAULT_VERSION),
        "urls": lambda p: default_urls(p.get("version") or DEFAULT_VERSION),
    }],
    "rpms": DEPS,
    "manifest": lambda p: {"nacos_version": p.get("version") or DEFAULT_VERSION},
    "name": lambda p, el: (f"nacos-offline-{p.get('version') or DEFAULT_VERSION}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": KEY, "name": "Nacos", "badge": "NC",
    "desc": "注册配置中心 · 单机 / 3 节点集群 · Derby/MySQL/PG 数据源",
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
    "test_db": test_db,
    "run_deploy": lambda mode, config, ctx: runner.run_deploy(SPEC, mode, config, ctx),
    "run_teardown": lambda config, ctx: runner.run_teardown(SPEC, config, ctx),
    "run_bundle": lambda params, ctx: bundle_generic.run_bundle(BUNDLE, params, ctx),
    "teardown": teardown,
    "log_dirs": lambda c: [c.get("logs_dir", "/opt/nacos/logs")],
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, KEY, TOOL_CHECK),
}


def register():
    from .. import registry
    registry.register(SPEC)