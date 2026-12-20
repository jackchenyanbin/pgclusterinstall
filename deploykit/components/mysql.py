# -*- coding: utf-8 -*-
"""MySQL 组件：单机（1~8 台独立实例）/ 主从（1 主 N 从 GTID 复制），官方二进制安装。

- 官方 linux-glibc2.28 二进制 tar.xz（无编译），systemd 托管
- 主从：GTID 自动定位复制（repl 专用账号，mysql_native_password），从库只读
- 配置为整文件渲染（my.cnf）：主/单机段可编辑，从库段按表单参数自动生成（只读）
仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
"""
import os
import re
import shlex
import uuid
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

KEY = "mysql"
RUN_USER = "mysql"
DEFAULT_VERSION = "8.0.28"
DEPS = "libaio numactl-libs tar xz"
TOOL_CHECK = "ldconfig -p | grep -q libaio.so.1 && xz --version >/dev/null 2>&1"
REPL_USER = "repl"
# 备份联动兼容：AIDBM 远端探测走 PATH/常见目录，将客户端符号链接到 /usr/local/bin（卸载按文件清理）。
# 必须用符号链接而非硬链：客户端 RUNPATH=$ORIGIN/../lib/private（openssl1.1 包内自解析），
# 硬链的 $ORIGIN 会变为 /usr/local/bin 导致 libcrypto.so.1.1 加载失败，符号链接按真实路径解析
CLIENT_LINKS = ("/usr/local/bin/mysqldump", "/usr/local/bin/mysql")

FORM = [
    {"key": "version", "label": "MySQL 版本", "type": "text", "default": DEFAULT_VERSION,
     "placeholder": "8.0.28", "watch": True, "summary": True,
     "hint": "8.0.x 系列；国内镜像提供 8.0.24~8.0.29 minimal 包，其他版本可用本地包/下载地址覆盖"},
    {"key": "port", "label": "监听端口", "type": "number", "default": 3306,
     "watch": True, "summary": True, "port": True},
    {"key": "base_path", "label": "安装目录", "type": "text", "default": "/opt/mysql",
     "placeholder": "/opt/mysql", "watch": True, "summary": True},
    {"key": "root_pass", "label": "root 密码（主从共用，repl 复制账号同密码）", "short": "root 密码",
     "type": "password", "required": True, "min_len": 6, "watch": True,
     "placeholder": "至少 6 位"},
    {"key": "package", "label": "本地 MySQL 二进制包（可选，留空则在线下载）",
     "short": "MySQL 二进制包", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/mysql-8.0.28-linux-glibc2.17-x86_64-minimal.tar.xz"},
    {"key": "url", "label": "二进制包下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://mirrors.aliyun.com/mysql/MySQL-8.0/mysql-8.0.28-linux-glibc2.17-x86_64-minimal.tar.xz"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/mysql-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "MySQL 版本", "type": "text", "default": DEFAULT_VERSION},
    {"key": "package", "label": "本地 MySQL 二进制包（可选，填写则不下载）", "type": "file"},
]

STAGE_WEIGHTS = {"deps": 10, "pkg": 30, "conf": 10, "init": 20, "service": 15, "verify": 15}

MODES = {
    "single": {
        "label": "单机部署", "desc": "官方二进制安装，systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
    "master_slave": {
        "label": "主从部署", "desc": "1 主 N 从 GTID 自动定位复制，从库只读",
        "hosts": {"min": 2, "max": 8}, "role": "master_slave",
        "hint": "第 1 台为主库，其余为从库（2~8 台）", "add_label": "+ 添加从库",
        "stage_weights": {"hosts": 100},
    },
    "mgr": {
        "label": "MGR 集群", "desc": "3 节点 Group Replication 单主，同步认证，自动故障转移",
        "hosts": {"min": 3, "max": 3}, "role": "node",
        "hint": "填写恰好 3 台，第 1 台为 bootstrap 主节点", "add_label": "+ 添加节点",
        "stage_weights": {"hosts": 100},
    },
}


def pkg_name(ver):
    return f"mysql-{ver}-linux-glibc2.17-x86_64-minimal.tar.xz"


def default_urls(ver):
    name = pkg_name(ver)
    # 国内镜像为主源（minimal 小包约 50MB）；华为云实测最快，阿里云备用，官方 CDN 兜底
    return [
        f"https://mirrors.huaweicloud.com/mysql/Downloads/MySQL-8.0/{name}",
        f"https://mirrors.aliyun.com/mysql/MySQL-8.0/{name}",
        f"https://cdn.mysql.com/Downloads/MySQL-8.0/{name}",
    ]


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/opt/mysql"
    ver = config["version"]
    config.update({
        "prefix": bp,
        "bin_dir": f"{bp}/bin",
        "data_dir": f"{bp}/data",
        "logs_dir": f"{bp}/logs",
        "conf_path": f"{bp}/my.cnf",
        "socket": f"{bp}/mysql.sock",
        "src_dir": f"/tmp/mysql-{ver}-linux-glibc2.17-x86_64-minimal",
        "pkg_path": f"/tmp/{pkg_name(ver)}",
    })
    if mode == "mgr":
        config["mgr_group_name"] = str(uuid.uuid4())
    return config


def _validate_params(mode, params):
    ok, msg = common.validate_params(SPEC, mode, params)
    if not ok:
        return ok, msg
    ver = str(params.get("version") or DEFAULT_VERSION)
    if not re.match(r"^8\.0\.\d+$", ver):
        return False, "版本格式应为 8.0.x（如 8.0.28）"
    return True, ""


def validate_package(config):
    if config.get("package"):
        ok, msg = common.validate_package_file(config, "package", "MySQL 二进制包")
        if not ok:
            return ok, msg
        if not os.path.basename(config["package"]).startswith("mysql-"):
            return False, "不是 MySQL 二进制包（文件名应以 mysql- 开头）"
    return True, ""


# ---------------- 配置渲染 ----------------

def render_my_cnf(config, server_id=1, slave=False, mgr_ip=None):
    """渲染完整 my.cnf（部署与预览同一来源）；slave 追加只读与中继日志段；mgr_ip 追加 MGR 段。"""
    bp, port = config["prefix"], config["port"]
    lines = [
        "# 由 deploykit 生成 · MySQL " + ("MGR" if mgr_ip else "主从" if config.get("_MODE") == "master_slave" else "单机"),
        f"# 日志{common.log_policy_text(config)}，mysql-log-clean.timer 每日 03:10 清理",
        "[mysqld]",
        f"basedir={bp}",
        f"datadir={config['data_dir']}",
        f"socket={config['socket']}",
        f"port={port}",
        "bind-address=0.0.0.0",
        f"user={RUN_USER}",
        f"pid-file={bp}/mysqld.pid",
        f"log-error={config['logs_dir']}/mysqld.log",
        "character-set-server=utf8mb4",
        "collation-server=utf8mb4_general_ci",
        "default_authentication_plugin=mysql_native_password",
        "lower_case_table_names=1",
        "max_connections=1024",
        "",
        "# GTID 与 binlog（主从复制基础，单机亦保留便于恢复）",
        f"server-id={server_id}",
        "log-bin=mysql-bin",
        "binlog_format=ROW",
        "gtid_mode=ON",
        "enforce-gtid-consistency=ON",
    ]
    if slave:
        lines += [
            "",
            "# 从库：只读 + 中继日志（复制链路由引擎 CHANGE REPLICATION SOURCE 建立）",
            "relay-log=relay-bin",
            "read_only=ON",
            "super_read_only=ON",
        ]
    if mgr_ip:
        ips = config.get("node_ips") or config.get("hosts") or []
        gport = port + 1
        lines += [
            "",
            "# MGR 组复制（单主；secondary 只读由插件自管）",
            "plugin-load-add=group_replication.so",
            "log_replica_updates=ON",
            "binlog_checksum=NONE",
            "relay-log=relay-bin",
            f"report_host={mgr_ip}",
            f"loose-group_replication_group_name={config['mgr_group_name']}",
            "loose-group_replication_start_on_boot=OFF",
            f"loose-group_replication_local_address={mgr_ip}:{gport}",
            f"loose-group_replication_group_seeds={','.join(f'{i}:{gport}' for i in ips)}",
            f"loose-group_replication_ip_allowlist={','.join(ips)}",
            "loose-group_replication_single_primary_mode=ON",
        ]
    lines += ["", "[client]", f"socket={config['socket']}", f"port={port}"]
    return "\n".join(lines) + "\n"


def _conf_validator(content):
    if not content.strip():
        return False, "my.cnf 不能为空"
    if "[mysqld]" not in content:
        return False, "my.cnf 缺少 [mysqld] 段"
    if not re.search(r"^\s*port\s*=\s*\d+", content, re.M):
        return False, "my.cnf 缺少 port 配置"
    return True, ""


CONF_RULES = {
    "mysql_conf": {"eof": "MYSQLEOF", "validator": _conf_validator,
                   "modes": ["single", "master_slave"]},
    "mysql_slave_conf": {"eof": "MYSQLEOF", "readonly": True, "modes": ["master_slave"]},
    "mysql_mgr_conf": {"eof": "MYSQLEOF", "readonly": True, "modes": ["mgr"]},
}


def preview(config, mode):
    if mode == "mgr":
        ips = config.get("node_ips") or config.get("hosts") or []
        return [{"key": "mysql_mgr_conf", "name": "my.cnf（MGR node1·只读）",
                 "content": render_my_cnf(config, server_id=1,
                                          mgr_ip=ips[0] if ips else config.get("master_ip")),
                 "readonly": True,
                 "note": "MGR 配置逐台自动生成（server-id/local_address 逐台派生），如需修改请回到上方参数表单"}]
    content = config["CONF_OVERRIDES"].get("mysql_conf") or render_my_cnf(config)
    files = [{"key": "mysql_conf",
              "name": "my.cnf（主库）" if mode == "master_slave" else "my.cnf",
              "content": content,
              "note": "部署时整文件写入 my.cnf；编辑后按编辑内容生效"}]
    if mode == "master_slave":
        files.append({"key": "mysql_slave_conf", "name": "my.cnf（从库·只读）",
                      "content": render_my_cnf(config, server_id=2, slave=True), "readonly": True,
                      "note": "从库配置由引擎按表单参数自动生成（server-id 逐台递增），如需修改请回到上方参数表单"})
    return files


def _unit(config):
    bp = config["prefix"]
    return f"""[Unit]
Description=MySQL server (deploykit)
After=network.target

[Service]
Type=simple
ExecStart={bp}/bin/mysqld --defaults-file={bp}/my.cnf
Restart=on-failure
RestartSec=5
LimitNOFILE=65535
TimeoutStopSec=120

[Install]
WantedBy=multi-user.target
"""


def _fail(msg):
    print(f"❌ {msg}")
    return False


def _cli(config, sql, user="root", skip_names=True):
    r"""本机 mysql 客户端命令（MYSQL_PWD 传密码，避免命令行明文）。

    skip_names=True 加 -N（标量 SELECT 只取值）；\G 状态查询须 skip_names=False
    保留字段名，否则 Replica_IO_Running 等键被 stripped 无法匹配。
    """
    nflag = "-N " if skip_names else ""
    return (f"MYSQL_PWD={shlex.quote(config['root_pass'])} {config['bin_dir']}/mysql "
            f"-u{user} -S {config['socket']} {nflag}-e {shlex.quote(sql)}")


def _install_pkg(ssh, config):
    """获取并展开二进制包到安装目录：离线包 > 本地上传 > 在线多源下载。"""
    ver = config["version"]
    pkg = config["pkg_path"]
    if config.get("_OFFLINE"):
        pkg = config["_OFFLINE_FILES"]["mysql"]
        print(f"使用离线包内二进制包: {pkg}")
    elif config.get("package") and os.path.exists(config["package"]):
        context.check_cancel()
        if not ssh.upload_file(config["package"], pkg):
            return False, "MySQL 二进制包上传失败"
        print(f"已上传本地二进制包: {config['package']}")
    else:
        urls = [config["url"]] if config.get("url") else default_urls(ver)
        if not any(common.download(ssh, u, pkg)[0] for u in urls):
            return False, "二进制包下载失败（所有源不可达），可填写本地包或下载地址覆盖"
    ok, msg = common.run_cmds(ssh, [
        f"rm -rf {config['src_dir']}",
        f"tar -xJf {pkg} -C /tmp",
        f"test -x {config['src_dir']}/bin/mysqld",
        f"rm -rf {config['prefix']}",
        f"mv {config['src_dir']} {config['prefix']}",
    ], timeout=1800)
    if not ok:
        return ok, msg or "二进制包解压/安装失败"
    return _compat_libs(ssh, config)


def _compat_libs(ssh, config):
    """minimal 包客户端依赖 ncurses5/tinfo5，新系统（EL9/10、Ubuntu）仅有 so.6：
    在包私有 lib/private（客户端 RUNPATH 指向）建兼容软链，不动系统库。
    搜索路径覆盖 rhel(/usr/lib64) 与 debian 多架构(/usr/lib/x86_64-linux-gnu)。"""
    bp = config["prefix"]
    ok, msg = common.run_cmds(ssh, [
        f"mkdir -p {bp}/lib/private",
        f"for lib in ncurses tinfo; do "
        f"if ldd {bp}/bin/mysql 2>/dev/null | grep -q \"lib$lib.so.5 => not found\"; then "
        f"src=$(ls /usr/lib64/lib$lib.so.6* /usr/lib/x86_64-linux-gnu/lib$lib.so.6* "
        f"/lib/x86_64-linux-gnu/lib$lib.so.6* 2>/dev/null | head -1); "
        f"test -n \"$src\" && ln -sf \"$src\" {bp}/lib/private/lib$lib.so.5; fi; done",
        # Ubuntu 24.04+ t64  transition：libaio1t64 仅提供 libaio.so.1t64，同样建私有兼容软链
        f"if ldd {bp}/bin/mysqld 2>/dev/null | grep -q 'libaio.so.1 => not found'; then "
        f"src=$(ls /usr/lib64/libaio.so.1* /usr/lib/x86_64-linux-gnu/libaio.so.1* "
        f"/lib/x86_64-linux-gnu/libaio.so.1* 2>/dev/null | head -1); "
        f"test -n \"$src\" && ln -sf \"$src\" {bp}/lib/private/libaio.so.1; fi",
        f"ldd {bp}/bin/mysql 2>/dev/null | grep -q 'not found' && exit 1 || exit 0",
        f"ldd {bp}/bin/mysqld 2>/dev/null | grep -q 'not found' && exit 1 || exit 0",
    ])
    return ok, msg or "mysql 客户端兼容库缺失（ncurses/tinfo so.5）"


def deploy_one(config, role="master", host=None, server_id=1):
    """单台部署（单机实例 / 主库 / 从库共用；slave 时 conf 只读并建立复制）。

    host 显式指定目标机（从库场景）；缺省用 config["master_ip"]（单机/主库）。
    """
    ctx = context.get_current()
    ip = host or config["master_ip"]
    bp, port = config["prefix"], config["port"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "安装运行依赖", 0)
        ok, msg = common.firewall_open(ssh, [port, port + 1] if role == "mgr" else [port])
        if not ok:
            return _fail(f"防火墙开放端口失败: {msg}")
        ok, msg = common.ensure_user(ssh, RUN_USER)
        if not ok:
            return _fail(f"创建运行用户失败: {msg}")
        if config.get("_OFFLINE"):
            ok, msg = common.run_cmds(ssh, [TOOL_CHECK])
            if not ok:
                return _fail("离线依赖不完整（libaio/xz 校验失败）")
        else:
            ok, msg = common.install_deps(ssh, DEPS)
            if not ok:
                return _fail(f"依赖安装失败: {msg}")

        ctx.stage("pkg", "安装 MySQL 二进制", 0)
        ok, msg = _install_pkg(ssh, config)
        if not ok:
            return _fail(msg)

        ctx.stage("conf", "写入配置", 0)
        if role == "slave":
            content = render_my_cnf(config, server_id=server_id, slave=True)
        elif role == "mgr":
            content = render_my_cnf(config, server_id=server_id, mgr_ip=ip)
        else:
            content = config["CONF_OVERRIDES"].get("mysql_conf") or render_my_cnf(config, server_id=server_id)
        ok, msg = common.write_remote_file(ssh, config["conf_path"], content, eof="MYSQLEOF")
        if not ok:
            return _fail(f"写入 my.cnf 失败: {msg}")
        ok, msg = common.run_cmds(ssh, [
            f"mkdir -p {config['data_dir']} {config['logs_dir']}",
            f"chown -R {RUN_USER}:{RUN_USER} {bp}",
        ])
        if not ok:
            return _fail(f"目录授权失败: {msg}")

        ctx.stage("init", "初始化数据目录", 0)
        code, out, err = ssh.exec_cmd(
            f"{bp}/bin/mysqld --defaults-file={config['conf_path']} --initialize-insecure --user={RUN_USER}",
            print_output=True, timeout=600)
        if code != 0:
            return _fail(f"初始化失败: {(err or out)[-300:]}")

        ctx.stage("service", "启动服务", 0)
        ok, msg = common.install_systemd_unit(ssh, "mysql", _unit(config))
        if not ok:
            return _fail(f"服务启动失败: {msg}")

        ctx.stage("verify", "验证服务与账号", 0)
        if not common.wait_port(ssh, port, tries=60):
            return _fail(f"端口 {port} 未监听")
        # 客户端符号链接到 /usr/local/bin（备份平台远端工具探测兼容；$ORIGIN RUNPATH 需符号链接）
        ok, msg = common.run_cmds(ssh, [
            f"ln -sf {bp}/bin/mysqldump /usr/local/bin/mysqldump",
            f"ln -sf {bp}/bin/mysql /usr/local/bin/mysql"])
        if not ok:
            return _fail(f"客户端工具链接失败: {msg}")
        if role == "mgr":
            # MGR 账号由 deploy_mgr 在首节点集中初始化（bootstrap 前）；其余节点保持空密码初始态，
            # 避免各自账号初始化产生本地 GTID 事务导致加入组时被拒（ERROR 3092），加入后经分布式恢复同步账号
            print(f"✅ MySQL MGR 节点安装成功: {ip}:{port}（server-id={server_id}，待组编排）")
            return True
        # 从库 conf 含 super_read_only，账号初始化前临时关闭，完成后恢复
        if role == "slave":
            ssh.exec_cmd(_cli_empty(config, "SET GLOBAL super_read_only=OFF; SET GLOBAL read_only=OFF;"),
                         print_output=False)
        # 初始化后 root 空密码 → 设置密码并开放远程 root（与 PG 组件行为一致）
        pwd = config["root_pass"].replace("'", "''")
        sql = (f"ALTER USER 'root'@'localhost' IDENTIFIED WITH mysql_native_password BY '{pwd}'; "
               f"CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED WITH mysql_native_password BY '{pwd}'; "
               f"GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION; ")
        if role != "slave":
            sql += (f"CREATE USER IF NOT EXISTS '{REPL_USER}'@'%' IDENTIFIED WITH mysql_native_password BY '{pwd}'; "
                    f"GRANT REPLICATION SLAVE ON *.* TO '{REPL_USER}'@'%'; ")
        sql += "FLUSH PRIVILEGES;"
        code, out, err = ssh.exec_cmd(_cli_empty(config, sql), print_output=False, timeout=120)
        if code != 0:
            return _fail(f"账号初始化失败: {(err or out)[-300:]}")
        _, ver, _ = ssh.exec_cmd(_cli(config, "SELECT VERSION();"), print_output=False)
        if role == "slave":
            if not _setup_replication(ssh, config):
                return _fail("复制链路建立失败")
            if not _wait_replication(ssh, config):
                return _fail("从库复制未运行（IO/SQL 线程非 Yes）")
            ssh.exec_cmd(_cli(config, "SET GLOBAL read_only=ON; SET GLOBAL super_read_only=ON;"),
                         print_output=False)
            print(f"✅ MySQL 从库部署成功: {ip}:{port}（GTID 复制已连接主库 {config['master_ip']}）")
        else:
            print(f"✅ MySQL 部署成功: {ip}:{port}（版本 {ver.strip()}）")
        return True
    finally:
        ssh.close()


def _cli_empty(config, sql):
    """初始化后 root 空密码阶段的客户端命令。"""
    return f"{config['bin_dir']}/mysql -uroot -S {config['socket']} -N -e {shlex.quote(sql)}"


def _setup_replication(ssh, config):
    pwd = config["root_pass"].replace("'", "''")
    sql = (f"CHANGE REPLICATION SOURCE TO SOURCE_HOST='{config['master_ip']}', "
           f"SOURCE_PORT={config['port']}, SOURCE_USER='{REPL_USER}', "
           f"SOURCE_PASSWORD='{pwd}', SOURCE_AUTO_POSITION=1, GET_SOURCE_PUBLIC_KEY=1; "
           f"START REPLICA;")
    code, out, err = ssh.exec_cmd(_cli(config, sql), print_output=False, timeout=120)
    if code != 0:
        print(f"❌ CHANGE REPLICATION SOURCE 失败: {(err or out)[-300:]}")
        return False
    return True


def _wait_replication(ssh, config, tries=30, interval=2):
    """等待从库 IO/SQL 线程均为 Yes。"""
    for _ in range(tries):
        context.check_cancel()
        _, out, _ = ssh.exec_cmd(_cli(config, "SHOW REPLICA STATUS\\G", skip_names=False), print_output=False)
        if "Replica_IO_Running: Yes" in out and "Replica_SQL_Running: Yes" in out:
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
    """主从入口：先主库后逐台从库（server-id 逐台递增）；主库失败则跳过从库。"""
    ctx = context.get_current()
    master, slaves = config["master_ip"], config["slave_ips"]
    hosts = [master] + slaves
    n = len(hosts)
    results = config.setdefault("_HOST_RESULTS", {})
    ctx.emit("stage", key="hosts", label=f"(1/{n}) {master} 主库部署", percent=0)
    ctx.host_status(master, "running")
    ok = deploy_one(config, server_id=1)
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
        ok = deploy_one(config, role="slave", host=s, server_id=i)
        results[s] = "ok" if ok else "failed"
        ctx.host_status(s, results[s])
        ok_all = ok_all and ok
    return ok_all


def _wait_mgr_online(ssh, config, expect, tries=30, interval=2):
    """等待 replication_group_members 中 ONLINE 成员数达 expect。

    加入节点账号同步前 root 空密码、同步后有密码，故查询空密码失败自动回退密码客户端。
    """
    sql = ("SELECT COUNT(*) FROM performance_schema.replication_group_members "
           "WHERE MEMBER_STATE='ONLINE';")
    for _ in range(tries):
        context.check_cancel()
        _, out, _ = ssh.exec_cmd(_cli_empty(config, sql), print_output=False)
        if not out.strip().isdigit():
            _, out, _ = ssh.exec_cmd(_cli(config, sql), print_output=False)
        if out.strip() == str(expect):
            return True
        ssh.exec_cmd(f"sleep {interval}", print_output=False)
    return False


def deploy_mgr(config):
    """MGR 入口：3 台安装 → 恢复通道凭据 → 首节点 bootstrap → 其余加入 → 验证。"""
    ctx = context.get_current()
    ips = config.get("node_ips") or config.get("hosts") or []
    n = len(ips)
    results = config.setdefault("_HOST_RESULTS", {})
    for i, ip in enumerate(ips, 1):
        context.check_cancel()
        ctx.emit("stage", key="hosts", label=f"({i}/{n}) {ip} MGR 节点安装",
                 percent=round((i - 1) / n * 60))
        ctx.host_status(ip, "running")
        ok = deploy_one(config, role="mgr", host=ip, server_id=i)
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip])
        if not ok:
            for rest in ips[i:]:
                results[rest] = "failed"
                ctx.host_status(rest, "failed", "前置节点失败，跳过")
            return False
    pwd = config["root_pass"].replace("'", "''")
    # 首节点账号初始化（bootstrap 前）：root 密码 + 远程 root + repl；其余节点加入后经组同步
    ssh = common.ssh_for(config, ips[0])
    if ssh is None:
        return _fail(f"{ips[0]} SSH 连接失败")
    try:
        sql = (f"ALTER USER 'root'@'localhost' IDENTIFIED WITH mysql_native_password BY '{pwd}'; "
               f"CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED WITH mysql_native_password BY '{pwd}'; "
               f"GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION; "
               f"CREATE USER IF NOT EXISTS '{REPL_USER}'@'%' IDENTIFIED WITH mysql_native_password BY '{pwd}'; "
               f"GRANT REPLICATION SLAVE ON *.* TO '{REPL_USER}'@'%'; FLUSH PRIVILEGES;")
        code, out, err = ssh.exec_cmd(_cli_empty(config, sql), print_output=False, timeout=120)
        if code != 0:
            return _fail(f"首节点账号初始化失败: {(err or out)[-300:]}")
    finally:
        ssh.close()
    for ip in ips:
        context.check_cancel()
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            return _fail(f"{ip} SSH 连接失败")
        try:
            # recovery 通道不允许 GET_SOURCE_PUBLIC_KEY（ERROR 3139）；repl 为 mysql_native_password 亦无需
            sql = (f"CHANGE REPLICATION SOURCE TO SOURCE_USER='{REPL_USER}', "
                   f"SOURCE_PASSWORD='{pwd}' "
                   f"FOR CHANNEL 'group_replication_recovery';")
            cli = _cli if ip == ips[0] else _cli_empty
            code, out, err = ssh.exec_cmd(cli(config, sql), print_output=False, timeout=120)
            if code != 0:
                return _fail(f"{ip} 恢复通道凭据失败: {(err or out)[-300:]}")
        finally:
            ssh.close()
    ctx.emit("stage", key="hosts", label="bootstrap 主节点", percent=65)
    ssh = common.ssh_for(config, ips[0])
    try:
        sql = ("SET GLOBAL group_replication_bootstrap_group=ON; "
               "START GROUP_REPLICATION; "
               "SET GLOBAL group_replication_bootstrap_group=OFF;")
        code, out, err = ssh.exec_cmd(_cli(config, sql), print_output=False, timeout=180)
        if code != 0:
            return _fail(f"bootstrap 失败: {(err or out)[-300:]}")
        if not _wait_mgr_online(ssh, config, 1):
            return _fail("bootstrap 后主节点未 ONLINE")
    finally:
        ssh.close()
    for i, ip in enumerate(ips[1:], 2):
        context.check_cancel()
        ctx.emit("stage", key="hosts", label=f"({i}/{n}) {ip} 加入组", percent=60 + i * 10)
        ssh = common.ssh_for(config, ip)
        try:
            code, out, err = ssh.exec_cmd(_cli_empty(config, "START GROUP_REPLICATION;"),
                                          print_output=False, timeout=180)
            if code != 0:
                return _fail(f"{ip} 加入组失败: {(err or out)[-300:]}")
            if not _wait_mgr_online(ssh, config, i):
                return _fail(f"{ip} 加入后未达 {i} 节点 ONLINE")
        finally:
            ssh.close()
    # 跨节点写读：主节点写、末节点读
    ssh = common.ssh_for(config, ips[0])
    try:
        # MGR 要求每表有主键（ERROR 3098），验证表带 PK
        sql = ("CREATE DATABASE IF NOT EXISTS dktest; USE dktest; "
               "CREATE TABLE IF NOT EXISTS t(v INT PRIMARY KEY); INSERT INTO t VALUES(1);")
        code, out, err = ssh.exec_cmd(_cli(config, sql), print_output=False, timeout=120)
        if code != 0:
            return _fail(f"MGR 主节点写入失败: {(err or out)[-300:]}")
    finally:
        ssh.close()
    ssh = common.ssh_for(config, ips[-1])
    try:
        for _ in range(15):
            _, out, _ = ssh.exec_cmd(_cli(config, "SELECT v FROM dktest.t;"), print_output=False)
            if "1" in out:
                break
            ssh.exec_cmd("sleep 2", print_output=False)
        else:
            return _fail("MGR 跨节点同步读失败")
    finally:
        ssh.close()
    print(f"✅ MySQL MGR 集群部署成功: {n} 节点 ONLINE（单主，跨节点写读通过）")
    return True


MODES["single"]["deploy"] = deploy_single
MODES["master_slave"]["deploy"] = deploy_master_slave
MODES["mgr"]["deploy"] = deploy_mgr


def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块列表)。"""
    out = {"component": KEY, "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    bp = config.get("prefix", "/opt/mysql")
    port = config.get("port", 3306)
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, active, _ = ssh.exec_cmd("systemctl is-active mysql", print_output=False)
            _, ver, _ = ssh.exec_cmd(_cli(config, "SELECT VERSION();"), print_output=False)
            _, up, _ = ssh.exec_cmd(
                "systemctl show mysql -p ActiveEnterTimestamp --value", print_output=False)
            _, repl, _ = ssh.exec_cmd(_cli(config, "SHOW REPLICA STATUS\\G", skip_names=False), print_output=False)
            _, ms, _ = ssh.exec_cmd(_cli(config, "SHOW MASTER STATUS\\G", skip_names=False), print_output=False)
            _, mgr, _ = (ssh.exec_cmd(_cli(config,
                "SELECT MEMBER_HOST,MEMBER_STATE,MEMBER_ROLE "
                "FROM performance_schema.replication_group_members;"), print_output=False)
                if config.get("_MODE") == "mgr" else (0, "", ""))
        finally:
            ssh.close()
        is_slave = "Replica_IO_Running" in repl
        detail = (f"{ver.strip()} · MGR" if config.get("_MODE") == "mgr"
                  else f"{ver.strip()} · {'slave' if is_slave else 'master'}")
        node = {"ip": ip, "state": "running" if active.strip() == "active" else "stopped",
                "detail": detail, "uptime": up.strip()}
        out["nodes"].append(node)
        if config.get("_MODE") == "mgr" and mgr.strip():
            out["pre"].append({"title": f"{ip} · group members", "text": mgr.strip()})
        elif is_slave:
            keep = [ln for ln in repl.splitlines()
                    if re.search(r"(Running|Source_Host|Seconds_Behind|Last_.*Error)", ln)]
            out["pre"].append({"title": f"{ip} · replica", "text": "\n".join(keep)})
        elif ms.strip():
            keep = [ln for ln in ms.splitlines() if ln.strip()]
            out["pre"].append({"title": f"{ip} · binlog", "text": "\n".join(keep)})
    out["sections"].append({"title": "部署信息", "kv": [
        ["监听端口", port], ["安装目录", bp],
        ["配置文件", f"{bp}/my.cnf"], ["数据目录", f"{bp}/data"],
        ["日志目录", f"{bp}/logs"],
        ["复制账号", REPL_USER],
        ["日志清理", f"mysql-log-clean.timer（{common.log_policy_text(config)}）"]]})
    return out


def teardown(config):
    """声明式卸载规格（手动卸载无表单参数时用默认路径）。"""
    bp = config.get("prefix") or config.get("base_path") or "/opt/mysql"
    return {"units": ["mysql"],
            "dirs": [bp, bundle_generic.remote_dir(KEY), "/tmp/mysql-*"],
            "files": list(CLIENT_LINKS),
            "users": [RUN_USER],
            "ports": ([config.get("port") or 3306, (config.get("port") or 3306) + 1]
                      if config.get("_MODE") == "mgr" else [config.get("port") or 3306])}


BUNDLE = {
    "component": KEY,
    "downloads": [{
        "key": "mysql", "label": "获取 MySQL 二进制包", "local_param": "package",
        "filename": lambda p: pkg_name(p.get("version") or DEFAULT_VERSION),
        "urls": lambda p: default_urls(p.get("version") or DEFAULT_VERSION),
    }],
    "rpms": DEPS,
    "manifest": lambda p: {"mysql_version": p.get("version") or DEFAULT_VERSION},
    "name": lambda p, el: (f"mysql-offline-{p.get('version') or DEFAULT_VERSION}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": KEY, "name": "MySQL", "badge": "MY",
    "desc": "关系数据库 · 单机 / 主从 GTID 复制 / MGR 集群",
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
    "log_dirs": lambda c: [c.get("logs_dir", "/opt/mysql/logs")],
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, KEY, TOOL_CHECK),
}


def register():
    from .. import registry
    registry.register(SPEC)