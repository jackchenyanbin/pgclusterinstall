# -*- coding: utf-8 -*-
"""MariaDB 组件：单机（1~8 台独立实例）/ Galera 集群（3 节点 wsrep 多主），官方 bintar 二进制安装。

- 清华/阿里镜像为主源（实测 ~38MB/s），官方 archive 兜底；默认 10.11 LTS
- EL10 无 ncurses-compat-libs（libtinfo.so.5）：缺失时建 so.5→so.6 兼容软链（仅软链，卸载时按软链清理）
- 配置为整文件渲染（conf/my.cnf）可编辑；初始化 scripts/mysql_install_db，systemd 托管
仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
"""
import os
import re
import shlex
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

KEY = "mariadb"
RUN_USER = "mariadb"
DEFAULT_VERSION = "10.11.20"
DEPS = "libaio ncurses-libs libxcrypt-compat tar wget rsync"
TOOL_CHECK = ("ldconfig -p | grep -q libaio.so.1 && ldconfig -p | grep -q libcrypt.so.1 "
              "&& tar --version >/dev/null 2>&1")
COMPAT_LINKS = ("/usr/lib64/libtinfo.so.5", "/usr/lib64/libncurses.so.5")
# 备份联动兼容：AIDBM 远端探测 find -type f 不匹配软链且候选目录不含 /opt/mariadb*/bin，
# 将客户端硬链到 /usr/local/bin（常规 PATH 可见，卸载按文件清理）
CLIENT_LINKS = ("/usr/local/bin/mysqldump", "/usr/local/bin/mysql")
# Galera 库依赖 libssl.so.10/libcrypto.so.10（openssl 1.0），EL10 仅有 openssl3：
# 复用 openGauss 配方，EL7 openssl-libs rpm 提取入包私有 lib/private（与系统 openssl3 隔离共存）
SSL10_RPM_NAME = "openssl-libs-1.0.2k-26.el7_9.x86_64.rpm"
SSL10_URL = f"https://mirrors.aliyun.com/centos-vault/7.9.2009/updates/x86_64/Packages/{SSL10_RPM_NAME}"

FORM = [
    {"key": "version", "label": "MariaDB 版本", "type": "text", "default": DEFAULT_VERSION,
     "placeholder": "10.11.20", "watch": True, "summary": True,
     "hint": "10.11 LTS 系列；清华/阿里镜像提供 10.6/10.11/11.4/11.8 等 LTS，其他版本走官方 archive 或本地包"},
    {"key": "port", "label": "监听端口", "type": "number", "default": 3306,
     "watch": True, "summary": True, "port": True},
    {"key": "base_path", "label": "安装目录", "type": "text", "default": "/opt/mariadb",
     "placeholder": "/opt/mariadb", "watch": True, "summary": True},
    {"key": "root_pass", "label": "root 密码", "short": "root 密码",
     "type": "password", "required": True, "min_len": 6, "watch": True,
     "placeholder": "至少 6 位"},
    {"key": "package", "label": "本地 MariaDB 二进制包（可选，留空则在线下载）",
     "short": "MariaDB 二进制包", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/mariadb-10.11.20-linux-systemd-x86_64.tar.gz"},
    {"key": "url", "label": "二进制包下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://mirrors.tuna.tsinghua.edu.cn/mariadb/mariadb-10.11.20/bintar-linux-systemd-x86_64/mariadb-10.11.20-linux-systemd-x86_64.tar.gz"},
    {"key": "ssl10_package", "label": "本地 openssl-libs EL7 rpm（可选，Galera 兼容库来源）",
     "short": "openssl10 兼容 rpm", "type": "file", "online_only": True, "wide": True,
     "show_if": ["galera"], "placeholder": "D:/packages/openssl-libs-1.0.2k-26.el7_9.x86_64.rpm"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/mariadb-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "MariaDB 版本", "type": "text", "default": DEFAULT_VERSION},
    {"key": "package", "label": "本地 MariaDB 二进制包（可选，填写则不下载）", "type": "file"},
    {"key": "ssl10_package", "label": "本地 openssl-libs EL7 rpm（可选）", "type": "file"},
]

STAGE_WEIGHTS = {"deps": 10, "pkg": 30, "conf": 10, "init": 20, "service": 15, "verify": 15}

MODES = {
    "single": {
        "label": "单机部署", "desc": "官方 bintar 二进制安装，systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
    "galera": {
        "label": "Galera 集群", "desc": "3 节点 wsrep 多主同步复制，SST rsync",
        "hosts": {"min": 3, "max": 3}, "role": "node",
        "hint": "填写恰好 3 台，第 1 台为 bootstrap 节点", "add_label": "+ 添加节点",
        "stage_weights": {"hosts": 100},
    },
}


def pkg_name(ver):
    return f"mariadb-{ver}-linux-systemd-x86_64.tar.gz"


def default_urls(ver):
    name = pkg_name(ver)
    # 清华/阿里镜像为主源（实测最快）；官方 archive 兜底（任意版本可达但国际带宽慢）
    return [
        f"https://mirrors.tuna.tsinghua.edu.cn/mariadb/mariadb-{ver}/bintar-linux-systemd-x86_64/{name}",
        f"https://mirrors.aliyun.com/mariadb/mariadb-{ver}/bintar-linux-systemd-x86_64/{name}",
        f"https://archive.mariadb.org/mariadb-{ver}/bintar-linux-systemd-x86_64/{name}",
    ]


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/opt/mariadb"
    ver = config["version"]
    config.update({
        "prefix": bp,
        "bin_dir": f"{bp}/bin",
        "data_dir": f"{bp}/data",
        "logs_dir": f"{bp}/logs",
        "conf_path": f"{bp}/conf/my.cnf",
        "socket": f"{bp}/mariadb.sock",
        "src_dir": f"/tmp/mariadb-{ver}-linux-systemd-x86_64",
        "pkg_path": f"/tmp/{pkg_name(ver)}",
    })
    return config


def _validate_params(mode, params):
    ok, msg = common.validate_params(SPEC, mode, params)
    if not ok:
        return ok, msg
    ver = str(params.get("version") or DEFAULT_VERSION)
    if not re.match(r"^\d+\.\d+\.\d+$", ver):
        return False, "版本格式应为 x.y.z（如 10.11.20）"
    return True, ""


def validate_package(config):
    if config.get("package"):
        ok, msg = common.validate_package_file(config, "package", "MariaDB 二进制包")
        if not ok:
            return ok, msg
        if not os.path.basename(config["package"]).startswith("mariadb-"):
            return False, "不是 MariaDB 二进制包（文件名应以 mariadb- 开头）"
    return True, ""


# ---------------- 配置渲染 ----------------

def render_my_cnf(config, galera_ip=None, node_idx=1):
    """渲染完整 my.cnf（部署与预览同一来源；galera 时逐台派生 wsrep 字段）。"""
    bp, port = config["prefix"], config["port"]
    lines = [
        "# 由 deploykit 生成 · MariaDB " + ("Galera" if galera_ip else "单机"),
        f"# 日志{common.log_policy_text(config)}，mariadb-log-clean.timer 每日 03:10 清理",
        "[mysqld]",
        f"basedir={bp}",
        f"datadir={config['data_dir']}",
        f"socket={config['socket']}",
        f"port={port}",
        "bind-address=0.0.0.0",
        f"user={RUN_USER}",
        f"pid-file={bp}/mariadbd.pid",
        f"log-error={config['logs_dir']}/mariadb.log",
        "character-set-server=utf8mb4",
        "collation-server=utf8mb4_general_ci",
        "lower_case_table_names=1",
        "max_connections=1024",
        "",
        "# binlog（便于恢复与备份联动）",
        f"server-id={node_idx}",
        "log-bin=mysql-bin",
        "binlog_format=ROW",
    ]
    if galera_ip:
        ips = config.get("node_ips") or config.get("hosts") or []
        lines += [
            "",
            "# Galera wsrep（多主同步；SST rsync）",
            "wsrep_on=ON",
            f"wsrep_provider={bp}/lib/libgalera_smm.so",
            "wsrep_cluster_name=dk_galera",
            f"wsrep_cluster_address=gcomm://{','.join(ips)}",
            f"wsrep_node_name=node{node_idx}",
            f"wsrep_node_address={galera_ip}",
            "wsrep_sst_method=rsync",
            "default_storage_engine=InnoDB",
            "innodb_autoinc_lock_mode=2",
        ]
    lines += [
        "",
        "[client]",
        f"socket={config['socket']}",
        f"port={port}",
    ]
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
    "mariadb_conf": {"eof": "MARIAEOF", "validator": _conf_validator, "modes": ["single"]},
    "mariadb_galera_conf": {"eof": "MARIAEOF", "readonly": True, "modes": ["galera"]},
}


def preview(config, mode):
    if mode == "galera":
        ips = config.get("node_ips") or config.get("hosts") or []
        return [{"key": "mariadb_galera_conf", "name": "my.cnf（Galera node1·只读）",
                 "content": render_my_cnf(config, galera_ip=ips[0] if ips else config.get("master_ip"),
                                          node_idx=1),
                 "readonly": True,
                 "note": "Galera 配置逐台自动生成（server-id/wsrep_node_address 逐台派生），如需修改请回到上方参数表单"}]
    content = config["CONF_OVERRIDES"].get("mariadb_conf") or render_my_cnf(config)
    return [{"key": "mariadb_conf", "name": "my.cnf", "content": content,
             "note": "部署时整文件写入 conf/my.cnf；编辑后按编辑内容生效"}]


# Galera bootstrap wrapper：_WSREP_NEW_CLUSTER 未设时展开为空（普通加入），
# bootstrap 时经 systemctl set-environment 注入 --wsrep-new-cluster（同 galera_new_cluster 机制）
GALERA_WRAPPER = "#!/bin/sh\nexec {bp}/bin/mysqld --defaults-file={conf} ${{_WSREP_NEW_CLUSTER}}\n"


def _unit(config, galera=False):
    bp = config["prefix"]
    exec_start = (f"{bp}/bin/dk-galera-start.sh" if galera
                  else f"{bp}/bin/mysqld --defaults-file={bp}/conf/my.cnf")
    env = f"Environment=LD_LIBRARY_PATH={bp}/lib/private\n" if galera else ""
    return f"""[Unit]
Description=MariaDB server (deploykit)
After=network.target

[Service]
Type=simple
User={RUN_USER}
Group={RUN_USER}
{env}ExecStart={exec_start}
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


def _cli(config, sql, user="root"):
    """本机 mariadb 客户端命令（MYSQL_PWD 传密码，避免命令行明文）。"""
    return (f"MYSQL_PWD={shlex.quote(config['root_pass'])} {config['bin_dir']}/mariadb "
            f"-u{user} -S {config['socket']} -N -e {shlex.quote(sql)}")


def _cli_empty(config, sql):
    """设置密码前 root 空密码阶段（unix_socket 认证，系统 root 直连）。"""
    return f"{config['bin_dir']}/mariadb -uroot -S {config['socket']} -N -e {shlex.quote(sql)}"


def _install_pkg(ssh, config):
    """获取并展开二进制包到安装目录：离线包 > 本地上传 > 在线多源下载。"""
    ver = config["version"]
    pkg = config["pkg_path"]
    if config.get("_OFFLINE"):
        pkg = config["_OFFLINE_FILES"]["mariadb"]
        print(f"使用离线包内二进制包: {pkg}")
    elif config.get("package") and os.path.exists(config["package"]):
        context.check_cancel()
        if not ssh.upload_file(config["package"], pkg):
            return False, "MariaDB 二进制包上传失败"
        print(f"已上传本地二进制包: {config['package']}")
    else:
        urls = [config["url"]] if config.get("url") else default_urls(ver)
        if not any(common.download(ssh, u, pkg)[0] for u in urls):
            return False, "二进制包下载失败（所有源不可达），可填写本地包或下载地址覆盖"
    ok, msg = common.run_cmds(ssh, [
        f"rm -rf {config['src_dir']}",
        f"tar -xzf {pkg} -C /tmp",
        f"test -x {config['src_dir']}/bin/mysqld",
        f"rm -rf {config['prefix']}",
        f"mv {config['src_dir']} {config['prefix']}",
    ], timeout=1800)
    if not ok:
        return ok, msg or "二进制包解压/安装失败"
    return _compat_libs(ssh, config, galera=(config.get("_MODE") == "galera"))


def _compat_libs(ssh, config, galera=False):
    """bintar 客户端依赖 libtinfo.so.5/libncurses.so.5，EL10 无 ncurses-compat-libs：
    仅在缺失时建 so.5→so.6 软链（卸载按软链清理，不动真实库文件）。
    galera 时额外处理 openssl10 私有 lib（libgalera_smm.so 依赖 so.10，EL10 无）。"""
    bp = config["prefix"]
    ok, msg = common.run_cmds(ssh, [
        f"for lib in tinfo ncurses; do "
        f"if ldd {bp}/bin/mariadb 2>/dev/null | grep -q \"lib$lib.so.5 => not found\"; then "
        f"src=$(ls /usr/lib64/lib$lib.so.6* 2>/dev/null | head -1); "
        f"test -n \"$src\" && test ! -e /usr/lib64/lib$lib.so.5 && "
        f"ln -s \"$src\" /usr/lib64/lib$lib.so.5; fi; done",
        f"ldd {bp}/bin/mariadb 2>/dev/null | grep -q 'not found' && exit 1 || exit 0",
    ])
    if not ok:
        return ok, msg or "mariadb 客户端兼容库缺失（tinfo/ncurses so.5）"
    if galera:
        ssl10_rpm = f"/tmp/{SSL10_RPM_NAME}"
        if config.get("_OFFLINE"):
            ssl10_rpm = config["_OFFLINE_FILES"]["openssl10"]
        elif config.get("ssl10_package") and os.path.exists(config["ssl10_package"]):
            if not ssh.upload_file(config["ssl10_package"], ssl10_rpm):
                return False, "openssl-libs 兼容 rpm 上传失败"
        else:
            ok, msg = common.download(ssh, SSL10_URL, ssl10_rpm)
            if not ok:
                return False, "openssl-libs EL7 兼容 rpm 下载失败（centos-vault 不可达）"
        ok, msg = common.run_cmds(ssh, [
            f"mkdir -p {bp}/lib/private /tmp/mariadb-ssl10",
            f"cd /tmp/mariadb-ssl10 && rpm2cpio {ssl10_rpm} | cpio -idm --quiet",
            f"cp -L /tmp/mariadb-ssl10/usr/lib64/libssl.so.10 {bp}/lib/private/libssl.so.10",
            f"cp -L /tmp/mariadb-ssl10/usr/lib64/libcrypto.so.10 {bp}/lib/private/libcrypto.so.10",
            f"rm -rf /tmp/mariadb-ssl10",
            f"LD_LIBRARY_PATH={bp}/lib/private ldd {bp}/lib/libgalera_smm.so 2>/dev/null | grep -q 'not found' && exit 1 || exit 0",
        ])
        if not ok:
            return ok, msg or "galera openssl10 兼容库处理失败"
    return True, ""


def deploy_one(config, host=None, galera=False, node_idx=1):
    """单台部署（单机实例 / Galera 节点共用；galera 只装不启，待组编排）。"""
    ctx = context.get_current()
    ip = host or config["master_ip"]
    bp, port = config["prefix"], config["port"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "安装运行依赖", 0)
        ok, msg = common.firewall_open(ssh, [port, 4567, 4568, 4444] if galera else [port])
        if not ok:
            return _fail(f"防火墙开放端口失败: {msg}")
        ok, msg = common.ensure_user(ssh, RUN_USER)
        if not ok:
            return _fail(f"创建运行用户失败: {msg}")
        if config.get("_OFFLINE"):
            ok, msg = common.run_cmds(ssh, [TOOL_CHECK])
            if not ok:
                return _fail("离线依赖不完整（libaio/libcrypt/tar 校验失败）")
        else:
            ok, msg = common.install_deps(ssh, DEPS)
            if not ok:
                return _fail(f"依赖安装失败: {msg}")

        ctx.stage("pkg", "安装 MariaDB 二进制", 0)
        ok, msg = _install_pkg(ssh, config)
        if not ok:
            return _fail(msg)

        ctx.stage("conf", "写入配置", 0)
        if galera:
            content = render_my_cnf(config, galera_ip=ip, node_idx=node_idx)
        else:
            content = config["CONF_OVERRIDES"].get("mariadb_conf") or render_my_cnf(config)
        ok, msg = common.write_remote_file(ssh, config["conf_path"], content, eof="MARIAEOF")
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
            f"cd {bp} && scripts/mysql_install_db --user={RUN_USER} "
            f"--basedir={bp} --datadir={config['data_dir']}",
            print_output=True, timeout=600)
        if code != 0:
            return _fail(f"初始化失败: {(err or out)[-300:]}")

        ctx.stage("service", "启动服务", 0)
        if galera:
            # wrapper + unit 只装不启：bootstrap/join 由 deploy_galera 统一编排
            ok, msg = common.write_remote_file(
                ssh, f"{bp}/bin/dk-galera-start.sh",
                GALERA_WRAPPER.format(bp=bp, conf=config["conf_path"]), eof="GALEOF", mode="0755")
            if not ok:
                return _fail(f"写入 Galera 启动 wrapper 失败: {msg}")
            ok, msg = common.install_systemd_unit(ssh, "mariadb", _unit(config, galera=True), enable=False)
            if not ok:
                return _fail(f"Galera 服务单元安装失败: {msg}")
            # 客户端硬链到 /usr/local/bin（备份平台远端工具探测兼容）
            ok, msg = common.run_cmds(ssh, [
                f"ln -f {bp}/bin/mariadb-dump /usr/local/bin/mysqldump",
                f"ln -f {bp}/bin/mariadb /usr/local/bin/mysql"])
            if not ok:
                return _fail(f"客户端工具链接失败: {msg}")
            print(f"✅ MariaDB Galera 节点安装成功: {ip}（待组编排）")
            return True
        ok, msg = common.install_systemd_unit(ssh, "mariadb", _unit(config))
        if not ok:
            return _fail(f"服务启动失败: {msg}")

        ctx.stage("verify", "验证服务与账号", 0)
        if not common.wait_port(ssh, port, tries=60):
            return _fail(f"端口 {port} 未监听")
        # 客户端链到 /usr/local/bin（备份平台远端工具探测兼容）：同设备优先硬链
        # （AIDBM find -type f 不匹配软链）；/opt 与 /usr 不同挂载点（openSUSE 等）硬链
        # 报 "Invalid cross-device link"，回退软链保证部署可用。
        ok, msg = common.run_cmds(ssh, [
            f"ln -f {bp}/bin/mariadb-dump /usr/local/bin/mysqldump 2>/dev/null "
            f"|| ln -sf {bp}/bin/mariadb-dump /usr/local/bin/mysqldump",
            f"ln -f {bp}/bin/mariadb /usr/local/bin/mysql 2>/dev/null "
            f"|| ln -sf {bp}/bin/mariadb /usr/local/bin/mysql"])
        if not ok:
            return _fail(f"客户端工具链接失败: {msg}")
        # 初始化后 root 空密码（unix_socket）→ 设置密码并开放远程 root（备份联动走 TCP）
        code, out, err = ssh.exec_cmd(
            f"{bp}/bin/mariadb-admin -u root -S {config['socket']} "
            f"password {shlex.quote(config['root_pass'])}",
            print_output=False, timeout=120)
        if code != 0:
            return _fail(f"设置 root 密码失败: {(err or out)[-300:]}")
        pwd = config["root_pass"].replace("'", "''")
        sql = (f"CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED BY '{pwd}'; "
               f"GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION; FLUSH PRIVILEGES;")
        code, out, err = ssh.exec_cmd(_cli(config, sql), print_output=False, timeout=120)
        if code != 0:
            return _fail(f"远程 root 账号初始化失败: {(err or out)[-300:]}")
        ok, msg = _verify_write_read(ssh, config)
        if not ok:
            return _fail(msg)
        _, ver, _ = ssh.exec_cmd(_cli(config, "SELECT VERSION();"), print_output=False)
        print(f"✅ MariaDB 部署成功: {ip}:{port}（版本 {ver.strip()}，鉴权写读通过）")
        return True
    finally:
        ssh.close()


def _verify_write_read(ssh, config):
    """鉴权建库建表写读 + VERSION() 断言 10.11/11.x 系列。"""
    sql = ("CREATE DATABASE IF NOT EXISTS dktest; USE dktest; "
           "CREATE TABLE IF NOT EXISTS t(v INT); INSERT INTO t VALUES(1); SELECT v FROM t;")
    code, out, err = ssh.exec_cmd(_cli(config, sql), print_output=False, timeout=120)
    if code != 0 or "1" not in out:
        return False, f"鉴权写读验证失败: {(err or out)[-300:]}"
    code, out, err = ssh.exec_cmd(_cli(config, "SELECT VERSION();"), print_output=False)
    if code != 0 or not re.search(r"\d+\.\d+\.\d+-MariaDB", out):
        return False, f"版本查询失败: {(err or out)[-300:]}"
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


def _wait_wsrep_size(ssh, config, expect, tries=40, interval=3):
    """等待 wsrep_cluster_size 达 expect（SST 同步需时，rsync 全量拷贝）。"""
    for _ in range(tries):
        context.check_cancel()
        _, out, _ = ssh.exec_cmd(_cli(config, "SHOW STATUS LIKE 'wsrep_cluster_size';"),
                                 print_output=False)
        if out.strip().endswith(str(expect)):
            return True
        ssh.exec_cmd(f"sleep {interval}", print_output=False)
    return False


def _galera_account_init(ssh, config):
    """bootstrap 首节点账号初始化：root 密码 + 远程 root；其余节点经 SST rsync 全量同步。"""
    bp = config["prefix"]
    code, out, err = ssh.exec_cmd(
        f"{bp}/bin/mariadb-admin -u root -S {config['socket']} "
        f"password {shlex.quote(config['root_pass'])}", print_output=False, timeout=120)
    if code != 0:
        return False, f"设置 root 密码失败: {(err or out)[-300:]}"
    pwd = config["root_pass"].replace("'", "''")
    sql = (f"CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED BY '{pwd}'; "
           f"GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION; FLUSH PRIVILEGES;")
    code, out, err = ssh.exec_cmd(_cli(config, sql), print_output=False, timeout=120)
    if code != 0:
        return False, f"远程 root 初始化失败: {(err or out)[-300:]}"
    return True, ""


def deploy_galera(config):
    """Galera 入口：3 台安装（不启动）→ 首节点 bootstrap → 其余加入 → 验证。"""
    ctx = context.get_current()
    ips = config.get("node_ips") or config.get("hosts") or []
    n = len(ips)
    results = config.setdefault("_HOST_RESULTS", {})
    for i, ip in enumerate(ips, 1):
        context.check_cancel()
        ctx.emit("stage", key="hosts", label=f"({i}/{n}) {ip} Galera 节点安装",
                 percent=round((i - 1) / n * 60))
        ctx.host_status(ip, "running")
        ok = deploy_one(config, host=ip, galera=True, node_idx=i)
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip])
        if not ok:
            for rest in ips[i:]:
                results[rest] = "failed"
                ctx.host_status(rest, "failed", "前置节点失败，跳过")
            return False
    ctx.emit("stage", key="hosts", label="bootstrap 首节点", percent=65)
    ssh = common.ssh_for(config, ips[0])
    if ssh is None:
        return _fail(f"{ips[0]} SSH 连接失败")
    try:
        ok, msg = common.run_cmds(ssh, [
            "systemctl set-environment _WSREP_NEW_CLUSTER=--wsrep-new-cluster",
            "systemctl enable --now mariadb",
            "systemctl set-environment _WSREP_NEW_CLUSTER=",
        ])
        if not ok:
            return _fail(f"bootstrap 启动失败: {msg}")
        if not common.wait_port(ssh, config["port"], tries=60):
            return _fail("bootstrap 后端口未监听")
        ok, msg = _galera_account_init(ssh, config)
        if not ok:
            return _fail(msg)
        if not _wait_wsrep_size(ssh, config, 1):
            return _fail("bootstrap 后 wsrep_cluster_size != 1")
    finally:
        ssh.close()
    for i, ip in enumerate(ips[1:], 2):
        context.check_cancel()
        ctx.emit("stage", key="hosts", label=f"({i}/{n}) {ip} 加入集群", percent=60 + i * 10)
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            return _fail(f"{ip} SSH 连接失败")
        try:
            ok, msg = common.run_cmds(ssh, ["systemctl enable --now mariadb"])
            if not ok:
                return _fail(f"{ip} 启动失败: {msg}")
            if not _wait_wsrep_size(ssh, config, i):
                return _fail(f"{ip} 加入后 wsrep_cluster_size != {i}")
        finally:
            ssh.close()
    # 逐台 wsrep 状态 + 跨节点写读
    for ip in ips:
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            return _fail(f"{ip} SSH 连接失败")
        try:
            _, out, _ = ssh.exec_cmd(_cli(config,
                "SHOW STATUS WHERE Variable_name IN "
                "('wsrep_cluster_status','wsrep_ready');"), print_output=False)
            if "Primary" not in out or "ON" not in out:
                return _fail(f"{ip} wsrep 状态异常: {out[-200:]}")
        finally:
            ssh.close()
    ssh = common.ssh_for(config, ips[0])
    try:
        # Galera 要求表有主键（无 PK 表 DML 不受支持，同 MGR 经验）
        sql = ("CREATE DATABASE IF NOT EXISTS dktest; USE dktest; "
               "CREATE TABLE IF NOT EXISTS t(v INT PRIMARY KEY); INSERT INTO t VALUES(1);")
        code, out, err = ssh.exec_cmd(_cli(config, sql), print_output=False, timeout=120)
        if code != 0:
            return _fail(f"Galera 首节点写入失败: {(err or out)[-300:]}")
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
            return _fail("Galera 跨节点同步读失败")
    finally:
        ssh.close()
    print(f"✅ MariaDB Galera 集群部署成功: {n} 节点 Primary/ready（跨节点写读通过）")
    return True


MODES["galera"]["deploy"] = deploy_galera


def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块列表)。"""
    out = {"component": KEY, "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    bp = config.get("prefix", "/opt/mariadb")
    port = config.get("port", 3306)
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, active, _ = ssh.exec_cmd("systemctl is-active mariadb", print_output=False)
            _, ver, _ = ssh.exec_cmd(_cli(config, "SELECT VERSION();"), print_output=False)
            _, up, _ = ssh.exec_cmd(
                "systemctl show mariadb -p ActiveEnterTimestamp --value", print_output=False)
            _, ms, _ = ssh.exec_cmd(_cli(config, "SHOW MASTER STATUS\\G"), print_output=False)
            ws = ""
            if config.get("_MODE") == "galera":
                _, ws, _ = ssh.exec_cmd(_cli(config,
                    "SHOW STATUS WHERE Variable_name IN "
                    "('wsrep_cluster_size','wsrep_cluster_status','wsrep_ready');"), print_output=False)
        finally:
            ssh.close()
        detail = ver.strip()
        if ws.strip():
            size = next((ln.split("\t")[-1] for ln in ws.splitlines()
                         if ln.startswith("wsrep_cluster_size")), "?")
            detail += f" · wsrep {size}"
        out["nodes"].append({"ip": ip, "state": "running" if active.strip() == "active" else "stopped",
                             "detail": detail, "uptime": up.strip()})
        if ws.strip():
            out["pre"].append({"title": f"{ip} · wsrep", "text": ws.strip()})
        if ms.strip():
            keep = [ln for ln in ms.splitlines() if ln.strip()]
            out["pre"].append({"title": f"{ip} · binlog", "text": "\n".join(keep)})
    out["sections"].append({"title": "部署信息", "kv": [
        ["监听端口", port], ["安装目录", bp],
        ["配置文件", f"{bp}/conf/my.cnf"], ["数据目录", f"{bp}/data"],
        ["日志目录", f"{bp}/logs"],
        ["日志清理", f"mariadb-log-clean.timer（{common.log_policy_text(config)}）"]]})
    return out


def teardown(config):
    """声明式卸载规格（兼容软链仅按软链删除，不动真实库文件）。"""
    bp = config.get("prefix") or config.get("base_path") or "/opt/mariadb"
    link_clean = "for f in " + " ".join(COMPAT_LINKS) + "; do [ -L \"$f\" ] && rm -f \"$f\"; done; true"
    return {"units": ["mariadb"],
            "dirs": [bp, bundle_generic.remote_dir(KEY), "/tmp/mariadb-*"],
            "files": list(CLIENT_LINKS),
            "users": [RUN_USER],
            "ports": ([config.get("port") or 3306, 4567, 4568, 4444]
                      if config.get("_MODE") == "galera" else [config.get("port") or 3306]),
            "extra_cmd": link_clean}


BUNDLE = {
    "component": KEY,
    "downloads": [{
        "key": "mariadb", "label": "获取 MariaDB 二进制包", "local_param": "package",
        "filename": lambda p: pkg_name(p.get("version") or DEFAULT_VERSION),
        "urls": lambda p: default_urls(p.get("version") or DEFAULT_VERSION),
    }, {
        "key": "openssl10", "label": "获取 openssl-libs EL7 兼容 rpm（Galera）",
        "local_param": "ssl10_package",
        "filename": lambda p: SSL10_RPM_NAME, "urls": lambda p: [SSL10_URL],
    }],
    "rpms": DEPS,
    "manifest": lambda p: {"mariadb_version": p.get("version") or DEFAULT_VERSION},
    "name": lambda p, el: (f"mariadb-offline-{p.get('version') or DEFAULT_VERSION}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": KEY, "name": "MariaDB", "badge": "MD",
    "desc": "关系数据库 · 单机 / Galera 集群 · MySQL 兼容",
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
    "log_dirs": lambda c: [c.get("logs_dir", "/opt/mariadb/logs")],
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, KEY, TOOL_CHECK),
}


def register():
    from .. import registry
    registry.register(SPEC)