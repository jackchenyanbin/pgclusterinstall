# -*- coding: utf-8 -*-
"""Neo4j 组件：单机（1~8 台独立实例），官方 yum rpm + 私有 JDK21（真机 Rocky 10 已验证）。

- 下载源如实记录：dist.neo4j.org tarball 控制端/目标机均 403（换 UA、走 http 仍 403），
  国内无 tarball 镜像（华为云门户假 200、阿里/清华 404、Maven Central 无 dist 构件）；
  改用官方 yum.neo4j.com/stable/{major}/ 的 neo4j/cypher-shell noarch rpm（魔数真机确证）
- RHEL 系 rpm --nodeps 安装；Ubuntu 系无 rpm 数据库，改用 rpm2cpio|cpio 解包直装
  （noarch 包文件布局与 rpm 安装一致，unit/配置/程序目录同路径，后续流程完全复用）
- rpm 依赖 java-17/newt，EL10 无 java-17 包：rpm --nodeps --nosignature 安装，
  Java 由清华 Adoptium JDK21 tarball 装 /opt/neo4j-jdk（不动系统 alternatives），
  systemd drop-in 与 /usr/local/bin 包装脚本注入 JAVA_HOME/NEO4J_CONF
  （SSH 非登录 shell 不读 profile.d，包装脚本保证 AIDBM 备份联动可用）
- rpm postinstall 为空不建用户：ensure_user 自建 neo4j；unit 由 rpm 自带（名 neo4j，
  与 AIDBM 引擎默认 systemctl stop/start neo4j 对齐），仅追加 drop-in 环境
- 初始密码首启前 neo4j-admin dbms set-initial-password（已设过则跳过）；
  备份联动走社区版离线 dump 通道（停服→dump→起服），任务无需额外高级参数
仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
"""
import os
import re
import shlex
import time
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

KEY = "neo4j"
RUN_USER = "neo4j"
DEFAULT_VERSION = "5.26.0"
RPM_BASE = "https://yum.neo4j.com/stable/"
JDK_DIR = "https://mirrors.tuna.tsinghua.edu.cn/Adoptium/21/jdk/x64/linux/"
JDK_HOME = "/opt/neo4j-jdk"
DEPS = "tar wget curl rpm2cpio cpio"
CONF_PATH = "/etc/neo4j/neo4j.conf"
CONF_DIR = "/etc/neo4j"
LOG_DIR = "/var/log/neo4j"
DROPIN_DIR = "/etc/systemd/system/neo4j.service.d"
DROPIN_PATH = f"{DROPIN_DIR}/10-deploykit.conf"
WRAPPERS = ("/usr/local/bin/neo4j-admin", "/usr/local/bin/cypher-shell")
JDK_PATTERN = r'OpenJDK21U-jdk_x64_linux_hotspot_[^"]+\.tar\.gz'

FORM = [
    {"key": "version", "label": "Neo4j 社区版版本", "type": "text", "default": DEFAULT_VERSION,
     "placeholder": "5.26.0", "watch": True, "summary": True,
     "hint": "官方 yum rpm 源（dist.neo4j.org tarball 已 403）；Ubuntu 系 rpm2cpio 解包直装"},
    {"key": "base_path", "label": "数据根目录", "type": "text", "default": "/var/lib/neo4j",
     "placeholder": "/var/lib/neo4j", "watch": True, "summary": True,
     "hint": "rpm 程序目录固定 /usr/share/neo4j、配置 /etc/neo4j；此处为数据根目录"},
    {"key": "http_port", "label": "HTTP 端口", "type": "number", "default": 7474,
     "watch": True, "summary": True, "port": True},
    {"key": "bolt_port", "label": "Bolt 端口", "type": "number", "default": 7687,
     "watch": True, "summary": True, "port": True},
    {"key": "heap_max", "label": "JVM 堆上限", "type": "text", "default": "1G",
     "placeholder": "1G", "watch": True, "summary": True,
     "hint": "测试机小规格；pagecache 固定 512m"},
    {"key": "neo4j_pass", "label": "neo4j 用户密码", "short": "neo4j 密码",
     "type": "password", "required": True, "min_len": 8, "watch": True,
     "placeholder": "至少 8 位",
     "hint": "备份联动用户 neo4j；社区版走离线 dump 通道（备份期间短暂停服）"},
    {"key": "package", "label": "本地 neo4j rpm 包（可选，留空则在线下载）",
     "short": "neo4j rpm 包", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/neo4j-5.26.0-1.noarch.rpm"},
    {"key": "url", "label": "rpm 下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://yum.neo4j.com/stable/5/neo4j-5.26.0-1.noarch.rpm"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/neo4j-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "Neo4j 社区版版本", "type": "text", "default": DEFAULT_VERSION},
    {"key": "package", "label": "本地 neo4j rpm 包（可选，填写则不下载）", "type": "file"},
    {"key": "cypher_package", "label": "本地 cypher-shell rpm 包（可选，填写则不下载）", "type": "file"},
    {"key": "jdk_package", "label": "本地 Adoptium JDK21 tar.gz（可选，填写则不下载）", "type": "file"},
]

STAGE_WEIGHTS = {"deps": 10, "pkg": 30, "conf": 15, "start": 25, "verify": 20}

MODES = {
    "single": {
        "label": "单机部署", "desc": "官方 rpm（Ubuntu 系 rpm2cpio 解包）+ 私有 JDK21，systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
}


def rpm_name(pkg, ver):
    return f"{pkg}-{ver}-1.noarch.rpm"


def rpm_url(pkg, ver):
    major = str(ver).split(".")[0]
    return f"{RPM_BASE}{major}/{rpm_name(pkg, ver)}"


_JDK_CACHE = {"ts": 0.0, "name": ""}


def resolve_jdk_name():
    """控制端列清华 Adoptium 目录取最新 JDK21 tarball（5 分钟缓存）。"""
    now = time.time()
    if now - _JDK_CACHE["ts"] > 300 or not _JDK_CACHE["name"]:
        st, html = common.probe_http(JDK_DIR, timeout=30)
        if st != 200:
            raise RuntimeError(f"清华 Adoptium JDK21 目录不可达（HTTP {st}）")
        names = sorted(set(re.findall(JDK_PATTERN, html)))
        if not names:
            raise RuntimeError("清华 Adoptium 目录未找到 JDK21 tarball")
        _JDK_CACHE.update(ts=now, name=names[-1])
    return _JDK_CACHE["name"]


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/var/lib/neo4j"
    ver = config["version"]
    config.update({
        "prefix": bp,
        "data_dir": f"{bp}/data",
        "logs_dir": LOG_DIR,
        "rpm_dir": "/tmp/neo4j-rpms",
        "neo4j_rpm": f"/tmp/neo4j-rpms/{rpm_name('neo4j', ver)}",
        "cypher_rpm": f"/tmp/neo4j-rpms/{rpm_name('cypher-shell', ver)}",
        "jdk_path": "/tmp/neo4j-rpms/adoptium-jdk21.tar.gz",
    })
    return config


def _validate_params(mode, params):
    ok, msg = common.validate_params(SPEC, mode, params)
    if not ok:
        return ok, msg
    ver = str(params.get("version") or DEFAULT_VERSION)
    if not re.match(r"^\d+\.\d+\.\d+$", ver):
        return False, "版本格式应为 x.y.z（如 5.26.0）"
    heap = str(params.get("heap_max") or "1G")
    if not re.match(r"^\d+[GM]$", heap):
        return False, "heap_max 格式应为数字+G/M（如 1G）"
    return True, ""


def validate_package(config):
    if config.get("package"):
        ok, msg = common.validate_package_file(config, "package", "neo4j rpm 包")
        if not ok:
            return ok, msg
        if not os.path.basename(config["package"]).startswith("neo4j-"):
            return False, "不是 neo4j rpm 包（文件名应以 neo4j- 开头）"
    return True, ""


# ---------------- 配置渲染 ----------------

CONF_KEYS = ("server.default_listen_address", "server.default_advertised_address",
             "server.http.listen_address", "server.bolt.listen_address",
             "server.directories.data", "server.memory.heap.initial_size",
             "server.memory.heap.max_size", "server.memory.pagecache.size")


def render_conf(config, ip):
    """neo4j.conf deploykit 覆盖块（rpm 默认配置保留，同键旧行先删后追加）。"""
    return "\n".join([
        "# BEGIN deploykit neo4j",
        "server.default_listen_address=0.0.0.0",
        f"server.default_advertised_address={ip}",
        f"server.http.listen_address=:{config['http_port']}",
        f"server.bolt.listen_address=:{config['bolt_port']}",
        f"server.directories.data={config['data_dir']}",
        "server.memory.heap.initial_size=512m",
        f"server.memory.heap.max_size={config['heap_max']}",
        "server.memory.pagecache.size=512m",
        "# END deploykit neo4j",
    ]) + "\n"


def _conf_validator(content):
    ok, msg = common.lines_validator(r"^[A-Za-z_][A-Za-z0-9_.]*\s*=\s*\S.*$", "key=value")(content)
    if not ok:
        return ok, msg
    for key in ("server.default_listen_address", "server.bolt.listen_address"):
        if not re.search(rf"^\s*{re.escape(key)}\s*=", content, re.M):
            return False, f"配置缺少 {key}"
    return True, ""


CONF_RULES = {
    "neo4j_conf": {"eof": "N4CONFEOF", "validator": _conf_validator},
}


def preview(config, mode):
    ip = config.get("master_ip") or (config.get("hosts") or ["目标机IP"])[0]
    content = config["CONF_OVERRIDES"].get("neo4j_conf") or render_conf(config, ip)
    return [{"key": "neo4j_conf", "name": "neo4j.conf 覆盖块", "content": content,
             "note": "部署时替换 /etc/neo4j/neo4j.conf 中 deploykit 块（rpm 默认配置保留）；编辑后按编辑内容生效"}]


def _dropin(config):
    # rpm 自带 unit（User=neo4j/NEO4J_CONF 已设）；仅注入私有 JDK 环境
    return f"""[Service]
Environment=JAVA_HOME={JDK_HOME} PATH={JDK_HOME}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
"""


def _wrapper(tool, target):
    # SSH 非登录 shell 不读 profile.d：/usr/local/bin 包装脚本注入环境，
    # 保证 AIDBM 经 SSH 调 neo4j-admin/cypher-shell 时 Java 与配置路径可用
    return f"""#!/bin/bash
# deploykit 包装：注入私有 JDK21 与 rpm 配置路径
export JAVA_HOME={JDK_HOME}
export NEO4J_CONF={CONF_DIR}
export PATH="$JAVA_HOME/bin:$PATH"
exec {target} "$@"
"""


def _fail(msg):
    print(f"❌ {msg}")
    return False


def _install_jdk(ssh, jdk_pkg):
    """清华 Adoptium JDK21 → /opt/neo4j-jdk（已装则跳过，不动系统 alternatives）。"""
    ok, msg = common.run_cmds(ssh, [
        f"if [ ! -x {JDK_HOME}/bin/java ]; then "
        f"rm -rf {JDK_HOME} /tmp/n4jdk && mkdir -p /tmp/n4jdk && "
        f"tar -xzf {jdk_pkg} -C /tmp/n4jdk && "
        f"mv /tmp/n4jdk/jdk-* {JDK_HOME} && rm -rf /tmp/n4jdk; fi",
        f"test -x {JDK_HOME}/bin/java",
    ], timeout=600)
    return ok, msg or "私有 JDK21 安装失败（Adoptium tarball）"


def _install_pkg(ssh, config):
    """rpm 两件套 + JDK 获取与安装：离线包 > 本地上传 > 在线下载。"""
    rd = config["rpm_dir"]
    ver = config["version"]
    if config.get("_OFFLINE"):
        # prepare_hosts 已上传发行包到目标机，_OFFLINE_FILES 为完整远端路径
        paths = dict(config["_OFFLINE_FILES"])
        neo, cyp, jdk = paths["neo4j"], paths["cypher-shell"], paths["jdk"]
        print(f"使用离线包内 rpm: {os.path.basename(neo)}, {os.path.basename(cyp)}")
    else:
        ok, msg = common.run_cmds(ssh, [f"mkdir -p {rd}"])
        if not ok:
            return False, msg
        neo, cyp, jdk = config["neo4j_rpm"], config["cypher_rpm"], config["jdk_path"]
        if config.get("package") and os.path.exists(config["package"]):
            context.check_cancel()
            if not ssh.upload_file(config["package"], neo):
                return False, "neo4j rpm 上传失败"
            print(f"已上传本地 rpm: {config['package']}")
        else:
            urls = [config["url"]] if config.get("url") else [rpm_url("neo4j", ver)]
            if not any(common.download(ssh, u, neo)[0] for u in urls):
                return False, "neo4j rpm 下载失败（yum.neo4j.com 不可达或该版本不存在），可填写本地包或下载地址覆盖"
        if not common.download(ssh, rpm_url("cypher-shell", ver), cyp)[0]:
            return False, "cypher-shell rpm 下载失败（yum.neo4j.com）"
        # 目标机列清华 Adoptium 目录取最新 JDK21 文件名再下载
        code, out, err = ssh.exec_cmd(
            f"curl -s --max-time 60 {shlex.quote(JDK_DIR)} | grep -oE '{JDK_PATTERN}' | sort -u | tail -1",
            print_output=False, timeout=120)
        jname = (out or "").strip()
        if code != 0 or not jname:
            return False, "清华 Adoptium JDK21 目录不可达（目标机网络）"
        if not common.download(ssh, JDK_DIR + jname, jdk)[0]:
            return False, "Adoptium JDK21 tarball 下载失败"
    ok, msg = _install_jdk(ssh, jdk)
    if not ok:
        return False, msg
    # rpm 依赖 java-17/newt（EL10 无 java-17 包）：--nodeps 安装，Java 走私有 JDK；
    # debian 系无 rpm 数据库：rpm2cpio 解包直装（noarch 文件布局一致，unit 随包提取）
    if common.os_family.detect(ssh)["family"] == "debian":
        install = [f"cd / && rpm2cpio {cyp} | cpio -idm --quiet",
                   f"cd / && rpm2cpio {neo} | cpio -idm --quiet"]
    else:
        install = [f"rpm -ivh --nodeps --nosignature --replacepkgs {cyp} {neo}"]
    ok, msg = common.run_cmds(ssh, install + [
        f"mkdir -p {LOG_DIR}",
        f"chown -R {RUN_USER}:{RUN_USER} {config['prefix']} {LOG_DIR}",
    ], timeout=900)
    if not ok:
        return False, f"neo4j/cypher-shell rpm 安装失败: {msg}"
    for path, tool, target in (
            (WRAPPERS[0], "neo4j-admin", "/usr/share/neo4j/bin/neo4j-admin"),
            (WRAPPERS[1], "cypher-shell", "/usr/share/cypher-shell/bin/cypher-shell")):
        ok, msg = common.write_remote_file(ssh, path, _wrapper(tool, target), mode="755")
        if not ok:
            return False, f"写入 {tool} 包装脚本失败: {msg}"
    return True, ""


def _apply_conf(ssh, config, ip):
    """删旧 deploykit 块与同键默认行 → 追加覆盖块 → 首启前设初始密码。"""
    content = config["CONF_OVERRIDES"].get("neo4j_conf") or render_conf(config, ip)
    keys_re = "|".join(re.escape(k) for k in CONF_KEYS)
    ok, msg = common.run_cmds(ssh, [
        f"sed -i '/^# BEGIN deploykit neo4j/,/^# END deploykit neo4j/d' {CONF_PATH}",
        f"sed -i -E '/^({keys_re})=/d' {CONF_PATH}",
        f"cat >> {CONF_PATH} << 'N4CONFEOF'\n{content}\nN4CONFEOF",
        f"mkdir -p {config['data_dir']} {LOG_DIR}",
        f"chown -R {RUN_USER}:{RUN_USER} {config['prefix']} {LOG_DIR}",
    ])
    if not ok:
        return False, f"写入 neo4j.conf 失败: {msg}"
    # 初始密码仅首启前可设；auth.ini 已存在（重部署）则跳过
    ok, msg = common.run_cmds(ssh, [
        f"test -e {config['data_dir']}/dbms/auth.ini && echo '初始密码已设置，跳过' || "
        f"runuser -u {RUN_USER} -- env JAVA_HOME={JDK_HOME} NEO4J_CONF={CONF_DIR} "
        f"/usr/share/neo4j/bin/neo4j-admin dbms set-initial-password {shlex.quote(config['neo4j_pass'])}",
    ], timeout=300)
    if not ok:
        return False, f"设置初始密码失败: {msg}"
    return True, ""


def deploy_one(config, host=None):
    """单台部署（官方 rpm + 私有 JDK21）。"""
    ctx = context.get_current()
    ip = host or config["master_ip"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "安装依赖与运行用户", 0)
        ok, msg = common.firewall_open(ssh, [config["http_port"], config["bolt_port"]])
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

        ctx.stage("pkg", "安装 rpm 与私有 JDK21", 0)
        ok, msg = _install_pkg(ssh, config)
        if not ok:
            return _fail(msg)

        ctx.stage("conf", "写入配置与初始密码", 0)
        ok, msg = _apply_conf(ssh, config, ip)
        if not ok:
            return _fail(msg)

        ctx.stage("start", "systemd 启动（rpm 自带 unit + drop-in）", 0)
        ok, msg = common.write_remote_file(ssh, DROPIN_PATH, _dropin(config))
        if not ok:
            return _fail(f"写入 systemd drop-in 失败: {msg}")
        ok, msg = common.run_cmds(ssh, [
            "systemctl daemon-reload",
            "systemctl enable --now neo4j",
        ], timeout=600)
        if not ok:
            return _fail(f"neo4j 服务启动失败: {msg}")
        if not common.wait_port(ssh, config["http_port"], tries=60):
            return _fail(f"HTTP 端口 {config['http_port']} 未监听")

        ctx.stage("verify", "验证服务与账号", 0)
        if not common.wait_port(ssh, config["bolt_port"], tries=30):
            return _fail(f"Bolt 端口 {config['bolt_port']} 未监听")
        ok, msg = _verify_write_read(ssh, config)
        if not ok:
            return _fail(msg)
        print(f"✅ Neo4j 部署成功: {ip}:{config['http_port']}（neo4j 鉴权写读通过）")
        return True
    finally:
        ssh.close()


def _verify_write_read(ssh, config):
    """HTTP tx/commit 鉴权写读（CREATE 节点 RETURN 值）。"""
    body = '{"statements":[{"statement":"CREATE (n:DkTest {v:1}) RETURN n.v"}]}'
    cmd = (f"curl -s -u neo4j:{shlex.quote(config['neo4j_pass'])} "
           f"-H 'Content-Type: application/json' -XPOST "
           f"http://127.0.0.1:{config['http_port']}/db/neo4j/tx/commit -d '{body}'")
    code, out, err = ssh.exec_cmd(cmd, print_output=False, timeout=120)
    if code != 0 or '"errors":[]' not in out or '"results"' not in out:
        return False, f"鉴权写读验证失败: {(out or err)[-300:]}"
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
    bp = config.get("prefix", "/var/lib/neo4j")
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, active, _ = ssh.exec_cmd("systemctl is-active neo4j", print_output=False)
            if common.os_family.detect(ssh)["family"] == "debian":
                ver = str(config.get("version") or "")
            else:
                _, ver, _ = ssh.exec_cmd("rpm -q neo4j --qf '%{VERSION}'", print_output=False)
            _, up, _ = ssh.exec_cmd(
                "systemctl show neo4j -p ActiveEnterTimestamp --value", print_output=False)
        finally:
            ssh.close()
        out["nodes"].append({"ip": ip, "state": "running" if active.strip() == "active" else "stopped",
                             "detail": f"Neo4j {ver.strip()}" if ver.strip() and "not installed" not in ver else ver.strip()[:80],
                             "uptime": up.strip()})
    out["sections"].append({"title": "部署信息", "kv": [
        ["HTTP 端口", config.get("http_port", 7474)], ["Bolt 端口", config.get("bolt_port", 7687)],
        ["程序目录（rpm）", "/usr/share/neo4j"], ["数据根目录", bp],
        ["配置目录", CONF_DIR], ["私有 JDK", JDK_HOME],
        ["运行用户", RUN_USER],
        ["日志清理", f"neo4j-log-clean.timer（{common.log_policy_text(config)}）"]]})
    return out


def teardown(config):
    """声明式卸载规格（rpm 按包名卸载；包装脚本/drop-in/私有 JDK 一并清理）。"""
    bp = config.get("prefix") or config.get("base_path") or "/var/lib/neo4j"
    extra = (
        "rpm -e --nodeps neo4j cypher-shell >/dev/null 2>&1 || true; "
        # rpm 附带 SysV 脚本：不清则 systemd-sysv-generator 仍生成 neo4j.service
        "rm -f /etc/init.d/neo4j /etc/rc*.d/[SK]??neo4j; "
        "systemctl daemon-reload >/dev/null 2>&1 || true; "
        f"rm -f {WRAPPERS[0]} {WRAPPERS[1]}"
    )
    return {"units": [KEY],
            "dirs": [bp, LOG_DIR, "/usr/share/neo4j", "/usr/share/cypher-shell",
                     CONF_DIR, JDK_HOME, DROPIN_DIR, "/tmp/n4jdk",
                     bundle_generic.remote_dir(KEY), "/tmp/neo4j-rpms"],
            "files": [],
            "users": [RUN_USER], "ports": [config.get("http_port") or 7474,
                                           config.get("bolt_port") or 7687],
            "extra_cmd": extra}


BUNDLE = {
    "component": KEY,
    "downloads": [
        {"key": "neo4j", "label": "获取 neo4j rpm", "local_param": "package",
         "filename": lambda p: rpm_name("neo4j", p.get("version") or DEFAULT_VERSION),
         "urls": lambda p: [rpm_url("neo4j", p.get("version") or DEFAULT_VERSION)]},
        {"key": "cypher-shell", "label": "获取 cypher-shell rpm", "local_param": "cypher_package",
         "filename": lambda p: rpm_name("cypher-shell", p.get("version") or DEFAULT_VERSION),
         "urls": lambda p: [rpm_url("cypher-shell", p.get("version") or DEFAULT_VERSION)]},
        {"key": "jdk", "label": "获取 Adoptium JDK21", "local_param": "jdk_package",
         "filename": lambda p: resolve_jdk_name(),
         "urls": lambda p: [JDK_DIR + resolve_jdk_name()]},
    ],
    "rpms": DEPS,
    "manifest": lambda p: {"neo4j_version": p.get("version") or DEFAULT_VERSION},
    "name": lambda p, el: (f"neo4j-offline-{p.get('version') or DEFAULT_VERSION}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": KEY, "name": "Neo4j", "badge": "N4",
    "desc": "图数据库 · 单机 · 社区版（官方 rpm/解包 + 私有 JDK21）",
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
    "log_dirs": lambda c: [LOG_DIR],
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, KEY,
        ("command -v tar >/dev/null 2>&1 && command -v rpm2cpio >/dev/null 2>&1 "
         "&& command -v cpio >/dev/null 2>&1")
        if common.first_host_family(config) == "debian"
        else "command -v tar >/dev/null 2>&1 && command -v rpm >/dev/null 2>&1"),
}


def register():
    from .. import registry
    registry.register(SPEC)