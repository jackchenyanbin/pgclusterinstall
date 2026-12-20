# -*- coding: utf-8 -*-
"""ClickHouse 组件：单机（1~8 台独立实例）/ 集群（3 节点 1 分片 3 副本 + 内置 keeper）。

- Ali 镜像 rpm 三件套（server/client/common-static，静态构建零外部依赖）；
  RHEL 系 dnf 安装（rpm 自带 unit），Ubuntu 系 rpm2cpio|cpio 解包直装 + 自管 unit
  （静态二进制无 rpm 数据库依赖，真机 repodata 确证文件名无 release 段）
- 集群免 ZooKeeper：每节点内置 clickhouse-keeper（Raft），ReplicatedMergeTree 3 副本
- 配置为 config.d/users.d 覆盖片段：单机 dk-custom.xml 可编辑（端口/身份键按主机强制重写），
  集群片段逐台派生（只读），用户片段只读
仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
"""
import re
import shlex
from datetime import datetime
from xml.sax.saxutils import escape

from pgdeploy import context

from .. import common, runner, bundle_generic

KEY = "clickhouse"
RUN_USER = "clickhouse"
DEFAULT_VERSION = "25.8.33.6"
DEFAULT_REPO = "https://mirrors.aliyun.com/clickhouse/rpm/stable/"
REPO_FILE = "/etc/yum.repos.d/dk-clickhouse.repo"
CONF_DIR = "/etc/clickhouse-server"
DATA_DIR = "/var/lib/clickhouse"
LOG_DIR = "/var/log/clickhouse-server"
INTER_PORT = 9009
KEEPER_PORT = 9181
RAFT_PORT = 9234
CLUSTER_NAME = "dk_cluster"
TOOL_CHECK = "command -v clickhouse-server && command -v clickhouse-client"
RPM_NAMES = ("clickhouse-common-static", "clickhouse-server", "clickhouse-client")


def rpm_filename(name, ver, arch="x86_64"):
    """Ali 镜像 rpm 真实文件名（repodata 确证：无 release 段）。"""
    return f"{name}-{ver}.{arch}.rpm"

FORM = [
    {"key": "version", "label": "ClickHouse 版本", "type": "text", "default": DEFAULT_VERSION,
     "placeholder": DEFAULT_VERSION, "watch": True, "summary": True,
     "hint": "四段版本（如 25.8.33.6，LTS）；Ali 镜像提供全部 stable 版本"},
    {"key": "port", "label": "HTTP 端口", "type": "number", "default": 8123,
     "watch": True, "summary": True, "port": True},
    {"key": "tcp_port", "label": "Native TCP 端口", "type": "number", "default": 9000,
     "watch": True, "summary": True, "port": True},
    {"key": "ck_pass", "label": "default 用户密码", "short": "访问密码",
     "type": "password", "required": True, "min_len": 6, "watch": True,
     "placeholder": "至少 6 位"},
    {"key": "repo_url", "label": "yum 源 baseurl 覆盖（可选，填写则优先使用）",
     "short": "源地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": DEFAULT_REPO,
     "hint": "RHEL 系作 yum 源；Ubuntu 系作 rpm 直链基址（rpm2cpio 解包直装）"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/clickhouse-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "ClickHouse 版本", "type": "text", "default": DEFAULT_VERSION},
]

STAGE_WEIGHTS = {"deps": 10, "pkg": 40, "conf": 15, "service": 20, "verify": 15}

MODES = {
    "single": {
        "label": "单机部署", "desc": "rpm 安装 clickhouse-server（Ubuntu 系 rpm2cpio 解包直装），systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
    "cluster": {
        "label": "集群部署", "desc": "3 节点 1 分片 3 副本（ReplicatedMergeTree）+ 内置 clickhouse-keeper",
        "hosts": {"min": 3, "max": 3}, "role": "node",
        "hint": "固定 3 台组成集群（免 ZooKeeper，keeper Raft 选主）", "add_label": "+ 添加节点",
        "stage_weights": {"hosts": 85, "verify": 15},
    },
}


def render_repo(config):
    return f"""[dk-clickhouse]
name=ClickHouse (aliyun mirror)
baseurl={config.get("repo_url") or DEFAULT_REPO}
enabled=1
gpgcheck=0
"""


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    config["repo_url"] = str(config.get("repo_url") or DEFAULT_REPO).rstrip("/") + "/"
    config["rd"] = bundle_generic.remote_dir(KEY)
    return config


def _validate_params(mode, params):
    ok, msg = common.validate_params(SPEC, mode, params)
    if not ok:
        return ok, msg
    ver = str(params.get("version") or DEFAULT_VERSION)
    if not re.match(r"^\d+\.\d+\.\d+\.\d+$", ver):
        return False, "版本格式应为四段 x.y.z.w（如 25.8.33.6）"
    return True, ""


# ---------------- 配置渲染 ----------------

def render_custom(config, node_id=1, ip=None):
    """渲染完整 config.d/dk-custom.xml（部署与预览同一来源）；集群逐台派生。"""
    ip = ip or config.get("master_ip") or (config.get("hosts") or ["127.0.0.1"])[0]
    cluster = config.get("_MODE") == "cluster"
    lines = ["<!-- 由 deploykit 生成 · ClickHouse "
             + ("集群（1 分片 3 副本 + keeper）" if cluster else "单机") + " -->",
             "<clickhouse>",
             "  <listen_host>0.0.0.0</listen_host>",
             f"  <http_port>{config['port']}</http_port>",
             f"  <tcp_port>{config['tcp_port']}</tcp_port>",
             f"  <interserver_http_port>{INTER_PORT}</interserver_http_port>",
             f"  <interserver_http_host>{ip}</interserver_http_host>"]
    if cluster:
        hosts = config.get("hosts") or []
        lines += [
            "  <keeper_server>",
            f"    <tcp_port>{KEEPER_PORT}</tcp_port>",
            f"    <server_id>{node_id}</server_id>",
            f"    <log_storage_path>{DATA_DIR}/coordination/log</log_storage_path>",
            f"    <snapshot_storage_path>{DATA_DIR}/coordination/snapshots</snapshot_storage_path>",
            "    <four_letter_word_white_list>*</four_letter_word_white_list>",
            "    <coordination_settings>",
            "      <operation_timeout_ms>10000</operation_timeout_ms>",
            "      <session_timeout_ms>30000</session_timeout_ms>",
            "      <raft_logs_level>warning</raft_logs_level>",
            "    </coordination_settings>",
            "    <raft_configuration>",
        ]
        for i, h in enumerate(hosts, 1):
            lines += ["      <server>", f"        <id>{i}</id>",
                      f"        <hostname>{h}</hostname>",
                      f"        <port>{RAFT_PORT}</port>", "      </server>"]
        lines += ["    </raft_configuration>", "  </keeper_server>", "  <zookeeper>"]
        for h in hosts:
            lines += ["    <node>", f"      <host>{h}</host>",
                      f"      <port>{KEEPER_PORT}</port>", "    </node>"]
        lines += ["  </zookeeper>", "  <remote_servers>", f"    <{CLUSTER_NAME}>",
                  "      <shard>",
                  "        <internal_replication>true</internal_replication>"]
        for h in hosts:
            lines += ["        <replica>", f"          <host>{h}</host>",
                      f"          <port>{config['tcp_port']}</port>",
                      "          <user>default</user>",
                      f"          <password>{escape(str(config['ck_pass']))}</password>",
                      "        </replica>"]
        lines += ["      </shard>", f"    </{CLUSTER_NAME}>", "  </remote_servers>",
                  "  <macros>", "    <shard>01</shard>",
                  f"    <replica>node{node_id}</replica>", "  </macros>",
                  "  <distributed_ddl>",
                  "    <path>/clickhouse/task_queue/ddl</path>",
                  "  </distributed_ddl>"]
    lines += ["</clickhouse>"]
    return "\n".join(lines) + "\n"


def render_users(config):
    """users.d/dk-user.xml：default 用户密码/网络（表单驱动，只读）。"""
    return ("<clickhouse>\n  <users>\n    <default>\n"
            f"      <password>{escape(str(config['ck_pass']))}</password>\n"
            "      <networks><ip>::/0</ip></networks>\n"
            "      <profile>default</profile>\n      <quota>default</quota>\n"
            "      <access_management>1</access_management>\n"
            "    </default>\n  </users>\n</clickhouse>\n")


def _force_host_keys(content, config, ip):
    """按主机强制重写端口/身份键（编辑内容亦不破坏表单联动）。"""
    repl = {"http_port": str(config["port"]), "tcp_port": str(config["tcp_port"]),
            "interserver_http_host": ip}
    for tag, val in repl.items():
        pat = re.compile(rf"<{tag}>[^<]*</{tag}>")
        if pat.search(content):
            content = pat.sub(f"<{tag}>{val}</{tag}>", content)
        else:
            content = content.replace("</clickhouse>",
                                      f"  <{tag}>{val}</{tag}>\n</clickhouse>")
    return content


def _conf_validator(content):
    if "<clickhouse>" not in content or "</clickhouse>" not in content:
        return False, "配置须为 <clickhouse>...</clickhouse> XML 片段"
    return True, ""


CONF_RULES = {
    "ck_conf": {"eof": "CKEOF", "validator": _conf_validator, "modes": ["single"]},
    "ck_cluster_conf": {"eof": "CKEOF", "readonly": True, "modes": ["cluster"]},
    "ck_users": {"eof": "CKEOF", "readonly": True},
}


def preview(config, mode):
    files = []
    if mode == "cluster":
        files.append({"key": "ck_cluster_conf",
                      "name": "config.d/dk-custom.xml（node1 视角·只读）",
                      "content": render_custom(config, 1, (config.get("hosts") or ["127.0.0.1"])[0]),
                      "readonly": True,
                      "note": "逐台派生 server_id / macros.replica / interserver_http_host；"
                              "keeper 与副本拓扑按节点列表自动生成"})
    else:
        content = config["CONF_OVERRIDES"].get("ck_conf") or render_custom(config)
        files.append({"key": "ck_conf", "name": "config.d/dk-custom.xml",
                      "content": content,
                      "note": "部署时整文件写入；http_port / tcp_port / interserver_http_host "
                              "由引擎按各主机自动重写，其余配置按编辑内容生效"})
    files.append({"key": "ck_users", "name": "users.d/dk-user.xml（只读）",
                  "content": render_users(config), "readonly": True,
                  "note": "default 用户密码/网络由表单参数生成，如需修改请回到上方参数表单"})
    return files


def _fail(msg):
    print(f"❌ {msg}")
    return False


def _uses_rpm_extract(fam):
    """debian/suse 无 dk 官方 yum 源（suse 更无 dnf）：走 rpm2cpio 解包直装 + 自管 unit。

    openSUSE 为 RPM 原生发行版，官方 clickhouse rpm 可直接解包，无需 RHEL yum repo。
    """
    return fam in ("debian", "suse")


def _unit():
    """debian 解包安装无 rpm scriptlet：自管 unit（语义对齐官方 rpm unit）。"""
    return """[Unit]
Description=ClickHouse Server (deploykit)
After=network.target

[Service]
Type=notify
User=clickhouse
Group=clickhouse
ExecStart=/usr/bin/clickhouse-server --config-file=/etc/clickhouse-server/config.xml --pid-file=/run/clickhouse-server/clickhouse-server.pid
LimitNOFILE=500000
LimitCORE=infinity
TimeoutStartSec=300
Restart=always
RestartSec=30
RuntimeDirectory=clickhouse-server
RuntimeDirectoryMode=0755
CapabilityBoundingSet=CAP_NET_ADMIN CAP_IPC_LOCK CAP_SYS_NICE
AmbientCapabilities=CAP_NET_ADMIN CAP_IPC_LOCK CAP_SYS_NICE

[Install]
WantedBy=multi-user.target
"""


def _install_extract(ssh, config, paths):
    """debian 系：rpm2cpio 解包直装（静态二进制）+ 运行用户/目录/自管 unit。"""
    ok, msg = common.run_cmds(ssh, [
        f"cd / && rpm2cpio {paths['clickhouse-common-static']} | cpio -idm --quiet",
        f"cd / && rpm2cpio {paths['clickhouse-server']} | cpio -idm --quiet",
        f"cd / && rpm2cpio {paths['clickhouse-client']} | cpio -idm --quiet",
        "for t in server client keeper local; do "
        "[ -e /usr/bin/clickhouse-$t ] || ln -s clickhouse /usr/bin/clickhouse-$t; done",
        f"mkdir -p {DATA_DIR} {LOG_DIR} {CONF_DIR}/config.d {CONF_DIR}/users.d /etc/clickhouse-client",
    ], timeout=900)
    if not ok:
        return False, f"rpm2cpio 解包失败: {msg}"
    ok, msg = common.ensure_user(ssh, RUN_USER)
    if not ok:
        return False, f"创建运行用户失败: {msg}"
    ok, msg = common.run_cmds(ssh, [
        f"chown -R {RUN_USER}:{RUN_USER} {DATA_DIR} {LOG_DIR} {CONF_DIR} /etc/clickhouse-client",
        "test -x /usr/bin/clickhouse && test -x /usr/bin/clickhouse-server",
    ])
    if not ok:
        return False, f"解包后目录/二进制校验失败: {msg}"
    return common.install_systemd_unit(ssh, "clickhouse-server", _unit(), enable=False)


def _cli(config, sql):
    return (f"clickhouse-client --host 127.0.0.1 --port {config['tcp_port']} "
            f"--password {shlex.quote(str(config['ck_pass']))} --query {shlex.quote(sql)}")


def _wait_query(ssh, config, sql, expect=None, tries=30, interval=2):
    """重试执行 SQL 直至成功（expect 非空时还须输出匹配）。"""
    out = ""
    for _ in range(tries):
        context.check_cancel()
        code, out, _ = ssh.exec_cmd(_cli(config, sql), print_output=False, timeout=60)
        if code == 0 and (expect is None or out.strip() == expect):
            return True, out.strip()
        ssh.exec_cmd(f"sleep {interval}", print_output=False)
    return False, (out or "").strip()


# ---------------- 部署 ----------------

def deploy_one(config, host=None, node_id=1, verify=True):
    """单台安装（单机实例 / 集群节点共用）；verify=False 留给集群统一验证。"""
    ctx = context.get_current()
    ip = host or config["master_ip"]
    ver = config["version"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "防火墙与系统检查", 0)
        ports = [config["port"], config["tcp_port"], INTER_PORT]
        if config.get("_MODE") == "cluster":
            ports += [KEEPER_PORT, RAFT_PORT]
        ok, msg = common.firewall_open(ssh, ports)
        if not ok:
            return _fail(f"防火墙开放端口失败: {msg}")

        ctx.stage("pkg", "安装 ClickHouse", 0)
        fam = common.os_family.detect(ssh)["family"]
        if config.get("_OFFLINE"):
            if _uses_rpm_extract(fam):
                paths = {k: config["_OFFLINE_FILES"][k] for k in RPM_NAMES}
                ok, msg = _install_extract(ssh, config, paths)
                if not ok:
                    return _fail(msg)
            else:
                # 三件套已由离线准备阶段从 RPM 闭包安装
                ok, msg = common.run_cmds(ssh, [TOOL_CHECK])
                if not ok:
                    return _fail("离线 rpm 未就绪（clickhouse-server/client 校验失败）")
        elif _uses_rpm_extract(fam):
            ok, msg = common.install_deps(ssh, "rpm2cpio cpio curl")
            if not ok:
                return _fail(f"依赖安装失败: {msg}")
            _, arch, _ = ssh.exec_cmd("uname -m", print_output=False)
            arch = (arch or "x86_64").strip()
            rd = "/tmp/dk-clickhouse-rpms"
            ok, msg = common.run_cmds(ssh, [f"mkdir -p {rd}"])
            if not ok:
                return _fail(msg)
            base = config.get("repo_url") or DEFAULT_REPO
            paths = {}
            for n in RPM_NAMES:
                fn = rpm_filename(n, ver, arch)
                if not common.download(ssh, base + fn, f"{rd}/{fn}")[0]:
                    return _fail(f"{n} rpm 下载失败（{base}）")
                paths[n] = f"{rd}/{fn}"
            ok, msg = _install_extract(ssh, config, paths)
            if not ok:
                return _fail(msg)
        else:
            ok, msg = common.write_remote_file(ssh, REPO_FILE, render_repo(config))
            if not ok:
                return _fail(f"写入 yum 源失败: {msg}")
            ok, msg = common.run_cmds(
                ssh, [f"dnf install -y clickhouse-server-{ver} clickhouse-client-{ver}"],
                timeout=1800)
            if not ok:
                return _fail(f"rpm 安装失败: {msg}")

        ctx.stage("conf", "写入配置", 0)
        if config.get("_MODE") == "cluster":
            content = render_custom(config, node_id, ip)
        else:
            content = config["CONF_OVERRIDES"].get("ck_conf") or render_custom(config, node_id, ip)
            content = _force_host_keys(content, config, ip)
        ok, msg = common.write_remote_file(ssh, f"{CONF_DIR}/config.d/dk-custom.xml",
                                          content, eof="CKEOF")
        if not ok:
            return _fail(f"写入 dk-custom.xml 失败: {msg}")
        ok, msg = common.write_remote_file(ssh, f"{CONF_DIR}/users.d/dk-user.xml",
                                          render_users(config), eof="CKEOF")
        if not ok:
            return _fail(f"写入 dk-user.xml 失败: {msg}")

        ctx.stage("service", "启动服务", 0)
        ok, msg = common.run_cmds(ssh, ["systemctl enable clickhouse-server",
                                        "systemctl restart clickhouse-server"], timeout=300)
        if not ok:
            return _fail(f"服务启动失败: {msg}")
        if not common.wait_port(ssh, config["tcp_port"], tries=60):
            return _fail(f"端口 {config['tcp_port']} 未监听")
        if not common.wait_port(ssh, config["port"], tries=60):
            return _fail(f"端口 {config['port']} 未监听")
        if not verify:
            print(f"ClickHouse 节点已启动: {ip}（等待集群统一验证）")
            return True

        ctx.stage("verify", "验证服务", 0)
        code, out, _ = ssh.exec_cmd(_cli(config, "SELECT version()"),
                                    print_output=False, timeout=60)
        if code != 0 or not out.strip():
            return _fail(f"SELECT version() 验证失败: {out.strip()[:120]}")
        print(f"✅ ClickHouse 部署成功: {ip}（版本 {out.strip()}）")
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


def deploy_cluster(config):
    """集群入口：逐节点安装启动（keeper 随节点上线形成 quorum），统一验证副本同步。"""
    ctx = context.get_current()
    hosts = config.get("hosts") or []
    n = len(hosts)
    results = config.setdefault("_HOST_RESULTS", {})
    ctx.emit("stage", key="hosts", label=f"(1/{n}) {hosts[0]} 节点部署", percent=0)
    ctx.host_status(hosts[0], "running")
    ok = deploy_one(dict(config, master_ip=hosts[0]), node_id=1, verify=False)
    results[hosts[0]] = "ok" if ok else "failed"
    ctx.host_status(hosts[0], results[hosts[0]])
    if not ok:
        for s in hosts[1:]:
            results[s] = "failed"
            ctx.host_status(s, "failed", "首节点部署失败，跳过")
        return False
    ok_all = True
    for i, ip in enumerate(hosts[1:], 2):
        context.check_cancel()
        ctx.emit("stage", key="hosts", label=f"({i}/{n}) {ip} 节点部署",
                 percent=round((i - 1) / n * 100))
        ctx.host_status(ip, "running")
        ok = deploy_one(config, host=ip, node_id=i, verify=False)
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip])
        ok_all = ok_all and ok
    if not ok_all:
        return False

    ctx.stage("verify", "验证 keeper quorum 与副本同步", 85)
    ssh = common.ssh_for(config, hosts[0])
    if ssh is None:
        return _fail(f"{hosts[0]} SSH 连接失败")
    try:
        ok, out = _wait_query(ssh, config,
                              "SELECT count() FROM system.zookeeper WHERE path = '/'", tries=45)
        if not ok:
            return _fail(f"keeper quorum 未就绪: {out[:200]}")
        # INSERT 用 SELECT 而非 VALUES：VALUES 会让 clickhouse-client 继续读 stdin 等数据行，
        # SSH 通道未关 stdin 会阻塞至超时（实测）；SELECT numbers 立即返回
        for sql in (
            f"CREATE DATABASE IF NOT EXISTS dk_check ON CLUSTER {CLUSTER_NAME}",
            f"CREATE TABLE IF NOT EXISTS dk_check.t ON CLUSTER {CLUSTER_NAME} "
            "(id UInt32, ts DateTime DEFAULT now()) ENGINE = ReplicatedMergeTree("
            "'/clickhouse/tables/{shard}/dk_check/t', '{replica}') ORDER BY id",
            "INSERT INTO dk_check.t (id) SELECT number FROM numbers(3)",
        ):
            code, out, err = ssh.exec_cmd(_cli(config, sql), print_output=False, timeout=300)
            if code != 0:
                return _fail(f"集群验证 SQL 失败: {(err or out)[-300:]}")
    finally:
        ssh.close()
    for ip in hosts:
        context.check_cancel()
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            return _fail(f"{ip} SSH 连接失败")
        try:
            ok, out = _wait_query(ssh, config, "SELECT count() FROM dk_check.t",
                                  expect="3", tries=45)
            if not ok:
                return _fail(f"{ip} 副本同步未完成: {out[:200]}")
        finally:
            ssh.close()
    ssh = common.ssh_for(config, hosts[0])
    try:
        ssh.exec_cmd(_cli(config, f"DROP DATABASE IF EXISTS dk_check ON CLUSTER {CLUSTER_NAME} SYNC"),
                     print_output=False, timeout=300)
    finally:
        ssh.close()
    print(f"✅ ClickHouse 集群部署成功: {n} 节点（keeper quorum + 3 副本同步验证通过）")
    return True


MODES["single"]["deploy"] = deploy_single
MODES["cluster"]["deploy"] = deploy_cluster


# ---------------- 状态 / 卸载 / 离线包 ----------------

def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块)。"""
    out = {"component": KEY, "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    cluster = config.get("_MODE") == "cluster"
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        code, ver, extra = -1, "", ""
        try:
            _, active, _ = ssh.exec_cmd("systemctl is-active clickhouse-server", print_output=False)
            _, up, _ = ssh.exec_cmd(
                "systemctl show clickhouse-server -p ActiveEnterTimestamp --value", print_output=False)
            code, ver, _ = ssh.exec_cmd(_cli(config, "SELECT version()"),
                                        print_output=False, timeout=60)
            if cluster and code == 0:
                _, role, _ = ssh.exec_cmd(
                    f"timeout 3 bash -c 'exec 3<>/dev/tcp/127.0.0.1/{KEEPER_PORT}; "
                    "printf srvr >&3; head -8 <&3'", print_output=False)
                m = re.search(r"Mode:\s*(\w+)", role)
                if m:
                    extra = f" · keeper {m.group(1)}"
                _, topo, _ = ssh.exec_cmd(_cli(
                    config, "SELECT shard_num, replica_num, host_name, is_local "
                            f"FROM system.clusters WHERE cluster = '{CLUSTER_NAME}'"),
                    print_output=False, timeout=60)
                if topo.strip():
                    out["pre"].append({"title": f"{ip} · {CLUSTER_NAME} 拓扑", "text": topo.strip()})
        finally:
            ssh.close()
        detail = (ver.strip() + extra) if code == 0 and ver.strip() else f"clickhouse-server: {active.strip()}"
        out["nodes"].append({"ip": ip, "state": "running" if active.strip() == "active" else "stopped",
                             "detail": detail, "uptime": up.strip()})
    kv = [["HTTP 端口", config.get("port") or 8123],
          ["Native TCP 端口", config.get("tcp_port") or 9000],
          ["Interserver 端口", INTER_PORT],
          ["数据目录", DATA_DIR], ["配置目录", CONF_DIR], ["日志目录", LOG_DIR],
          ["日志清理", f"clickhouse-log-clean.timer（{common.log_policy_text(config)}）"]]
    if cluster:
        kv.insert(2, ["Keeper", f"{KEEPER_PORT} client / {RAFT_PORT} raft（3 节点 Raft）"])
        kv.insert(3, ["集群拓扑", f"{CLUSTER_NAME}：1 分片 × 3 副本（ReplicatedMergeTree）"])
    out["sections"].append({"title": "部署信息", "kv": kv})
    return out


def teardown(config):
    """声明式卸载：rpm 卸载 + 数据/配置/日志全清（含 keeper coordination）。"""
    return {"units": ["clickhouse-server", "clickhouse-keeper"],
            "dirs": [DATA_DIR, LOG_DIR, CONF_DIR, "/etc/clickhouse-client", "/etc/clickhouse-keeper",
                     bundle_generic.remote_dir(KEY), "/tmp/dk-clickhouse-*", "/tmp/dk-clickhouse-rpms"],
            "users": [RUN_USER],
            "ports": [config.get("port") or 8123, config.get("tcp_port") or 9000,
                      INTER_PORT, KEEPER_PORT, RAFT_PORT],
            "extra_cmd": ("dnf remove -y clickhouse-server clickhouse-client clickhouse-common-static "
                          ">/dev/null 2>&1 || true; "
                          "rm -f /usr/bin/clickhouse*; "
                          # rpm 附带 SysV 脚本：不清则 systemd-sysv-generator 仍生成 unit
                          "rm -f /etc/init.d/clickhouse-server /etc/rc*.d/[SK]??clickhouse-server; "
                          "systemctl daemon-reload >/dev/null 2>&1 || true; "
                          f"rm -f {REPO_FILE}")}


def _rpms(p):
    """NEVRA 全限定：锁版本 + 锁 arch（多架构同仓，k8s 实测 resolve 冲突教训）。"""
    ver = p.get("version") or DEFAULT_VERSION
    return " ".join(f"{n}-{ver}-1.$(uname -m)" for n in
                    ("clickhouse-server", "clickhouse-client", "clickhouse-common-static"))


def _bundle_downloads(p):
    """debian 系离线包：三件套 rpm 作发行包（目标机解包直装）；rhel 走 rpm 闭包。"""
    if not _uses_rpm_extract(p.get("_family")):
        return []
    return [{"key": n, "label": f"获取 {n} rpm", "local_param": f"package_{n}",
             "filename": lambda p, n=n: rpm_filename(n, p.get("version") or DEFAULT_VERSION),
             "urls": lambda p, n=n: [((p.get("repo_url") or DEFAULT_REPO).rstrip("/") + "/")
                                     + rpm_filename(n, p.get("version") or DEFAULT_VERSION)]}
            for n in RPM_NAMES]


BUNDLE = {
    "component": KEY,
    "downloads": _bundle_downloads,
    "rpms": lambda p: ("rpm2cpio cpio curl tar" if _uses_rpm_extract(p.get("_family")) else _rpms(p)),
    "repo_setup": lambda p: [] if _uses_rpm_extract(p.get("_family")) else [
        "cat > /etc/yum.repos.d/dk-clickhouse.repo << 'DKCKEOF'\n"
        + render_repo({"repo_url": p.get("repo_url") or DEFAULT_REPO}) + "\nDKCKEOF"],
    "repo_cleanup": lambda p: [] if _uses_rpm_extract(p.get("_family")) else [f"rm -f {REPO_FILE}"],
    "manifest": lambda p: {"clickhouse_version": p.get("version") or DEFAULT_VERSION},
    "name": lambda p, el: (f"clickhouse-offline-{p.get('version') or DEFAULT_VERSION}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": KEY, "name": "ClickHouse", "badge": "CK",
    "desc": "列式分析数据库 · 单机 / 3 节点集群（keeper）",
    "modes": MODES,
    "form": FORM,
    "bundle_form": BUNDLE_FORM,
    "build_config": build_config,
    "validate_params": _validate_params,
    "validate_overrides": lambda mode, ov: common.validate_overrides(SPEC, mode, ov),
    "validate_package": lambda config: (True, ""),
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
        "command -v rpm2cpio >/dev/null 2>&1 && command -v cpio >/dev/null 2>&1"
        if _uses_rpm_extract(common.first_host_family(config)) else TOOL_CHECK),
}


def register():
    from .. import registry
    registry.register(SPEC)