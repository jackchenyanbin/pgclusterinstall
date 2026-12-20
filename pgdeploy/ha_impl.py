#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Patroni + etcd + 同步复制 高可用集群部署脚本
功能：3节点全栈部署（etcd + Patroni + PostgreSQL）
支持自动故障转移、同步复制（synchronous_standby_names）
"""
import warnings
warnings.filterwarnings("ignore")

import os
import sys
import getpass
import socket
import subprocess
import re
import shlex
import time
from datetime import datetime

# paramiko 延迟导入保护：在没有预装的环境下避免顶层 import 崩溃
try:
    import paramiko
except ImportError:
    paramiko = None

# ============================================================
# 全局配置
# ============================================================
LOG_BASE_DIR = os.environ.get("PG_DEPLOY_LOG_DIR", "/var/log/pg_deploy")
try:
    os.makedirs(LOG_BASE_DIR, exist_ok=True)
except OSError:
    LOG_BASE_DIR = os.path.join(os.getcwd(), "pg_deploy_logs")
    os.makedirs(LOG_BASE_DIR, exist_ok=True)

from . import context as _ctx
from . import os_family

# 离线部署开关与逐机凭据表（由引擎在部署前注入）
OFFLINE = False
HOST_CREDS = {}
CONF_OVERRIDES = {}   # 用户编辑的配置段（engine 注入，预览/部署单一数据源）
LOG_POLICY = {}       # 日志保留策略（engine 注入：keep_days/max_mb，缺省用 pg_impl 默认值）
# 离线包在目标机的解压目录（offline.prepare_host 建立）
OFFLINE_DIR = "/soft/pg_offline"

SSH_TIMEOUT = 300

DEFAULT_CONFIG = {
    "SSH_USER": "root",
    "SSH_PASS": "",
    "SSH_PORT": 22,
    "SSH_DIR": "/root/.ssh",
    "LOCAL_REPO_MOUNT": "/mnt",
    "YUM_REPO_FILE": "/etc/yum.repos.d/centos.repo",
    "PG_PORT": 5785,
    "PG_BASE_PATH": "/pgdb",
    "PG_DATA_PATH": "/pgdb/data",
    "PG_HOME": "/pgdb/pgsql",
    "PG_ARCHIVE_PATH": "/pgdb/pg_archive",
    "PG_SCRIPT_PATH": "/pgdb/scripts",
    "PG_TMP_PATH": "/pgdb/tmp",
    "PG_BACKUP_PATH": "/pgdb/pg_backup",
    "PG_LOG_PATH": "/pgdb/data/log",
    "PG_USER": "postgres",
    "PG_PASS": "",
    "REPLICATOR_USER": "replicator",
    "REPLICATOR_PASS": "",
    "PG_VERSION": "14.12",
    "PG_INSTALL_PACKAGE": "",
    "SOFT_DIR": "/soft",
    "MASTER_IP": "",
    "SLAVE_IPS": [],
    "FIREWALL_PORTS": [22, 5785],
    "PG_COMPILE_DEPS": "zlib-devel libaio cmake make gcc gcc-c++ readline readline-devel perl bison flex libyaml net-tools expect openssh-clients tcl openssl openssl-devel ncurses-devel python python-devel openldap pam systemtap-sdt-devel perl-ExtUtils-Embed libxml2 libxml2-devel libxslt libxslt-devel uuid-devel",
    # HA 专用配置
    "NODE_IPS": [],           # 3个节点IP
    "NODE_NAMES": [],         # 节点名称列表
    "ETCD_VERSION": "3.5.12",
    "ETCD_LOCAL_PACKAGE": "",  # 本地 etcd 离线包路径（节点无法访问外网时使用）
    "ETCD_CLIENT_PORT": 2379,
    "ETCD_PEER_PORT": 2380,
    "PATRONI_API_PORT": 8008,
    "CLUSTER_SCOPE": "pg-ha-cluster",
}

# EL8+ 编译依赖（python/python-devel/uuid-devel 已从发行版移除，改用 python3-devel/libuuid-devel/libicu-devel）
PG_COMPILE_DEPS_EL8 = (
    "zlib-devel libaio cmake make gcc gcc-c++ readline-devel perl bison flex libyaml net-tools "
    "expect openssh-clients tcl openssl openssl-devel ncurses-devel python3-devel libuuid-devel "
    "openldap pam systemtap-sdt-devel perl-ExtUtils-Embed libxml2 libxml2-devel libxslt "
    "libxslt-devel libicu-devel"
)

# ============================================================
# 日志系统
# ============================================================
def setup_logging():
    log_file = os.path.join(LOG_BASE_DIR, f"pg_deploy_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
    class Logger:
        def __init__(self, log_file):
            self.log_file = log_file
            self.terminal = sys.stdout
        def write(self, message):
            self.terminal.write(message)
            with open(self.log_file, 'a', encoding='utf-8') as f:
                f.write(message)
        def flush(self):
            self.terminal.flush()
    sys.stdout = Logger(log_file)
    sys.stderr = sys.stdout
    print(f"[LOG] 部署日志已记录到: {log_file}")

# ============================================================
# 环境检查
# ============================================================
def check_system_requirements():
    print("[CHECK] 检查系统环境要求...")
    if os.geteuid() != 0:
        print("[ERROR] 请使用root用户执行此脚本！")
        sys.exit(1)
    required_cmds = ["ssh", "scp", "tar", "lz4"]
    missing_cmds = [cmd for cmd in required_cmds
                    if subprocess.call(f"which {cmd} >/dev/null 2>&1", shell=True) != 0]
    if missing_cmds:
        print(f"[WARN] 缺少命令: {', '.join(missing_cmds)}，正在尝试安装...")
        try:
            subprocess.check_call("yum install -y openssh-clients tar lz4", shell=True)
        except Exception:
            print("[ERROR] 自动安装失败，请手动安装: yum install -y openssh-clients tar lz4")
            sys.exit(1)
    return True

def check_and_install_dependencies():
    print("[CHECK] 检查Python依赖...")
    missing_modules = []
    for mod in ["paramiko", "colorama", "openpyxl"]:
        try:
            __import__(mod)
        except ImportError:
            missing_modules.append(mod)
    if missing_modules:
        print(f"[WARN] 缺少Python模块: {', '.join(missing_modules)}，正在安装...")
        for module in missing_modules:
            try:
                subprocess.check_call([sys.executable, "-m", "pip", "install", module,
                                       "-i", "https://pypi.tuna.tsinghua.edu.cn/simple"])
            except Exception as e:
                print(f"[ERROR] 安装 {module} 失败: {e}")
                sys.exit(1)
    return True

# 仅在独立运行时执行环境检查（被 main.py 导入时跳过，避免重复检查）
if __name__ == "__main__":
    setup_logging()
    check_system_requirements()
    check_and_install_dependencies()

# paramiko 子模块延迟导入（与顶层 import 保持一致，未安装时不崩溃）
try:
    from paramiko.ssh_exception import SSHException, NoValidConnectionsError
except ImportError:
    SSHException = Exception
    NoValidConnectionsError = Exception

# colorama 延迟导入保护
try:
    from colorama import init, Fore, Back, Style
    init(autoreset=True)
except ImportError:
    # 无 colorama 时使用空类兼容 Fore.XXX 调用
    class _DummyColor:
        def __getattr__(self, name): return ""
    Fore = _DummyColor()
    Back = _DummyColor()
    Style = _DummyColor()

# ============================================================
# 工具函数
# ============================================================
def get_input(prompt, default=None, is_pass=False):
    if is_pass:
        res = getpass.getpass(prompt)
    else:
        res = input(prompt)
    return res if res and str(res).strip() else default

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
        return local_ip
    except Exception:
        return "127.0.0.1"

def extract_pg_version_from_package(package_path):
    if not package_path:
        return DEFAULT_CONFIG["PG_VERSION"]
    filename = os.path.basename(package_path)
    patterns = [r'postgresql-(\d+\.\d+)\.tar\.gz', r'postgresql-(\d+\.\d+\.\d+)\.tar\.gz']
    for pat in patterns:
        match = re.search(pat, filename)
        if match:
            version = match.group(1)
            if version.count('.') == 2:
                parts = version.split('.')
                version = f"{parts[0]}.{parts[1]}"
            return version
    return DEFAULT_CONFIG["PG_VERSION"]

# ============================================================
# SSH 客户端（复用自 main.py）
# ============================================================
class SSHClient:
    def __init__(self, host, user, password, port=22, timeout=SSH_TIMEOUT):
        # 逐机凭据覆盖：界面允许每台机器不同的 SSH 账号/端口
        cred = HOST_CREDS.get(host)
        if cred:
            user = cred.get("user", user)
            password = cred.get("pass", password)
            port = cred.get("port", port)
        self.host = host
        self.user = user
        self.password = password
        self.port = port
        self.timeout = timeout
        # 非 root 账号透明提权（与 pg_impl.SSHClient 同语义）；root 行为不变。
        self._sudo = user != "root"
        self.ssh = None
        self.sftp = None
        self.log_file = os.path.join(LOG_BASE_DIR, f"{host}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")

    def connect(self):
        try:
            self.ssh = paramiko.SSHClient()
            self.ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            self.ssh.connect(
                hostname=self.host, port=self.port,
                username=self.user, password=self.password,
                timeout=self.timeout, look_for_keys=False, allow_agent=False
            )
            self.sftp = self.ssh.open_sftp()
            print(Fore.GREEN + f"  [OK] 已连接 {self.host}:{self.port}")
            return True
        except NoValidConnectionsError:
            print(Fore.RED + f"  [FAIL] 主机 {self.host}:{self.port} 不可达")
            return False
        except SSHException as e:
            print(Fore.RED + f"  [FAIL] SSH异常 {self.host}:{self.port}：{e}")
            return False
        except Exception as e:
            print(Fore.RED + f"  [FAIL] 连接 {self.host}:{self.port} 失败：{e}")
            return False

    def exec_cmd(self, cmd, sudo=False, print_output=True, log_to_file=True, timeout=None):
        if self._sudo:
            real_cmd = (f"echo {shlex.quote(self.password)} | "
                        f"sudo -S -p '' bash -c {shlex.quote(cmd)}")
        elif sudo:
            real_cmd = f"echo {shlex.quote(self.password)} | sudo -S {cmd}"
        else:
            real_cmd = cmd
        _ctx.check_cancel()
        log_msg = f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {self.host} CMD: {cmd}\n"
        if log_to_file:
            with open(self.log_file, 'a', encoding='utf-8') as f:
                f.write(log_msg)
        try:
            stdin, stdout, stderr = self.ssh.exec_command(real_cmd, timeout=timeout or self.timeout)
            stdout_data = stdout.read().decode("utf-8", errors="ignore").strip()
            stderr_data = stderr.read().decode("utf-8", errors="ignore").strip()
            exit_code = stdout.channel.recv_exit_status()
            if log_to_file:
                with open(self.log_file, 'a', encoding='utf-8') as f:
                    f.write(f"exit={exit_code} stdout={stdout_data[:500]} stderr={stderr_data[:500]}\n")
            if print_output:
                if exit_code != 0 and stderr_data:
                    print(Fore.RED + f"  [{self.host}] {stderr_data[:200]}")
            return (exit_code, stdout_data, stderr_data)
        except Exception as e:
            print(Fore.RED + f"  [{self.host}] 命令异常: {e}")
            return (-1, "", str(e))

    def upload_file(self, local_path, remote_path):
        _ctx.check_cancel()
        if not os.path.exists(local_path):
            print(Fore.RED + f"  [FAIL] 本地文件不存在: {local_path}")
            return False
        try:
            if self._sudo:
                tmp = f"/tmp/.dk-up-{os.getpid()}-{os.path.basename(remote_path)}"
                self.sftp.put(local_path, tmp)
                code, _, _ = self.exec_cmd(
                    f"mkdir -p {shlex.quote(os.path.dirname(remote_path))} "
                    f"&& mv -f {shlex.quote(tmp)} {shlex.quote(remote_path)}", print_output=False)
                if code != 0:
                    print(Fore.RED + f"  [FAIL] 上传 mv 失败 {self.host}:{remote_path}")
                    return False
            else:
                self.exec_cmd(f"mkdir -p {os.path.dirname(remote_path)}", print_output=False)
                self.sftp.put(local_path, remote_path)
            print(Fore.GREEN + f"  [OK] 已上传 {local_path} -> {self.host}:{remote_path}")
            return True
        except Exception as e:
            print(Fore.RED + f"  [FAIL] 上传失败 {self.host}: {e}")
            return False

    def close(self):
        if self.sftp: self.sftp.close()
        if self.ssh: self.ssh.close()

# ============================================================
# 复用基础环境配置函数（来自 main.py 精简版）
# ============================================================
def build_local_repo_cmd(local_repo_mount, yum_repo_file):
    """构造“挂载光盘并切换本地yum源”的命令；光盘无仓库数据时保留现有网络源"""
    return (
        f"mkdir -p {local_repo_mount} && mount -o ro /dev/sr0 {local_repo_mount} >/dev/null 2>&1 || true; "
        f"if [ -d {local_repo_mount}/repodata ]; then "
        f"rm -f /etc/yum.repos.d/*.repo; "
        f"printf '[local-cd]\\nname=Local CD Repo\\nbaseurl=file://{local_repo_mount}\\nenabled=1\\ngpgcheck=0\\n' > {yum_repo_file}; "
        f"elif [ -d {local_repo_mount}/BaseOS/repodata ] && [ -d {local_repo_mount}/AppStream/repodata ]; then "
        f"rm -f /etc/yum.repos.d/*.repo; "
        f"printf '[local-baseos]\\nname=Local BaseOS\\nbaseurl=file://{local_repo_mount}/BaseOS\\nenabled=1\\ngpgcheck=0\\n\\n"
        f"[local-appstream]\\nname=Local AppStream\\nbaseurl=file://{local_repo_mount}/AppStream\\nenabled=1\\ngpgcheck=0\\n' > {yum_repo_file}; "
        f"fi; "
        "yum clean all >/dev/null 2>&1 || true; "
        "yum makecache >/dev/null 2>&1 || true; "
        "yum install -y expect wget lz4 >/dev/null 2>&1 || true"
    )

def base_env_config(host, ssh_user, ssh_pass, ssh_port,
                    local_repo_mount=DEFAULT_CONFIG["LOCAL_REPO_MOUNT"],
                    yum_repo_file=DEFAULT_CONFIG["YUM_REPO_FILE"]):
    print(Fore.YELLOW + f"  [STEP] 配置 {host} 基础环境...")
    local_ip = get_local_ip()
    if host == "localhost" or host == local_ip:
        info = os_family.detect_local()
        if info and info["family"] == "unknown":
            print(Fore.RED + f"  [FAIL] 不支持的操作系统: {info['pretty']}")
            return False
        if info and info["family"] != "rhel":
            # debian/suse 本机：与远程分支同语义（无光盘 yum 源逻辑）
            fam = info["family"]
            lex = os_family.LocalExec()
            for cmd in os_family.security_relax_cmds(fam):
                lex.exec_cmd(cmd)
            if not OFFLINE:
                lex.exec_cmd(os_family.refresh_repo_cmd(fam))
                os_family.install_pkgs(lex, fam, "expect wget lz4 tar")
        else:
            cmds = [
                "setenforce 0 >/dev/null 2>&1 || true",
                "sed -i 's/SELINUX=enforcing/SELINUX=disabled/' /etc/selinux/config >/dev/null 2>&1 || true",
            ]
            # 离线模式：本地 RPM 源已由离线准备阶段建好，不再切换光盘源
            if not OFFLINE:
                cmds.append(build_local_repo_cmd(local_repo_mount, yum_repo_file))
            for cmd in cmds:
                if os.system(f"{cmd} >/dev/null 2>&1") != 0:
                    print(Fore.RED + f"  [FAIL] 本机命令失败: {cmd[:60]}")
                    return False
    else:
        ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
        if not ssh.connect(): return False
        info = os_family.detect(ssh)
        fam = info["family"]
        if fam == "unknown":
            ssh.close()
            print(Fore.RED + f"  [FAIL] 不支持的操作系统: {info['pretty']}")
            return False
        if fam == "rhel":
            cmds = [
                "setenforce 0 >/dev/null 2>&1 || true",
                "sed -i 's/SELINUX=enforcing/SELINUX=disabled/' /etc/selinux/config >/dev/null 2>&1 || true",
            ]
            if not OFFLINE:
                cmds.append(build_local_repo_cmd(local_repo_mount, yum_repo_file))
            for cmd in cmds:
                code, _, _ = ssh.exec_cmd(cmd, print_output=False)
                if code != 0:
                    ssh.close()
                    print(Fore.RED + f"  [FAIL] {host} 基础环境配置失败")
                    return False
        else:
            # debian/suse：无光盘 yum 源逻辑（RHEL 专属），放宽安全模块 + 刷新包缓存 + 基础工具
            for cmd in os_family.security_relax_cmds(fam):
                ssh.exec_cmd(cmd, print_output=False)
            if not OFFLINE:
                ssh.exec_cmd(os_family.refresh_repo_cmd(fam), print_output=False)
                os_family.install_pkgs(ssh, fam, "expect wget lz4 tar")
        ssh.close()
    print(Fore.GREEN + f"  [OK] {host} 基础环境配置完成")
    return True

def ssh_key_auth_config(node_ips, ssh_user, ssh_pass, ssh_port, ssh_dir=DEFAULT_CONFIG["SSH_DIR"]):
    print(Fore.YELLOW + f"  [STEP] 配置SSH互免密（节点：{','.join(node_ips)}）...")
    for host in node_ips:
        ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
        if not ssh.connect(): return False
        ssh.exec_cmd(f"rm -f {ssh_dir}/id_rsa {ssh_dir}/id_rsa.pub {ssh_dir}/authorized_keys", print_output=False)
        ssh.exec_cmd(f"mkdir -p {ssh_dir} && chmod 700 {ssh_dir} && ssh-keygen -t rsa -b 2048 -f {ssh_dir}/id_rsa -q -N ''", print_output=False)
        ssh.close()
    for src_host in node_ips:
        src_ssh = SSHClient(src_host, ssh_user, ssh_pass, port=ssh_port)
        if not src_ssh.connect(): return False
        _, pubkey, _ = src_ssh.exec_cmd(f"cat {ssh_dir}/id_rsa.pub", print_output=False)
        src_ssh.close()
        for dest_host in node_ips:
            dest_ssh = SSHClient(dest_host, ssh_user, ssh_pass, port=ssh_port)
            if not dest_ssh.connect(): return False
            dest_ssh.exec_cmd(f"echo '{pubkey}' >> {ssh_dir}/authorized_keys && chmod 600 {ssh_dir}/authorized_keys", print_output=False)
            dest_ssh.close()
    print(Fore.GREEN + f"  [OK] SSH互免密配置完成")
    return True

def system_optimize(host, ssh_user, ssh_pass, ssh_port,
                    pg_user=DEFAULT_CONFIG["PG_USER"],
                    firewall_ports=DEFAULT_CONFIG["FIREWALL_PORTS"]):
    print(Fore.YELLOW + f"  [STEP] 优化 {host} 系统参数...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect(): return False
    # sudoers 先查重，避免多次部署重复追加
    ssh.exec_cmd(f"grep -q '^{pg_user}    ALL=(ALL)' /etc/sudoers || sed -ri '/^root/a\\{pg_user}    ALL=(ALL)       NOPASSWD: ALL' /etc/sudoers", print_output=False)
    # sysctl 以标记行防重复追加（调优块内不含 postgres，旧 grep 判断永远不命中）
    sysctl_conf = """
# add by pgclusterinstall-ha
kernel.sysrq = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.all.accept_source_route = 0
net.ipv4.conf.all.accept_redirects = 0
net.ipv6.conf.all.disable_ipv6 = 1
net.ipv4.tcp_syn_retries = 2
net.ipv4.tcp_keepalive_time = 600
net.ipv4.tcp_keepalive_probes = 3
net.ipv4.tcp_keepalive_intvl = 15
net.ipv4.tcp_retries1 = 3
net.ipv4.tcp_fin_timeout = 10
net.ipv4.tcp_max_tw_buckets = 6000
net.ipv4.tcp_tw_reuse = 1
net.ipv4.tcp_syncookies = 1
net.ipv4.tcp_window_scaling = 1
net.ipv4.tcp_rmem = 4096 87380 4194304
net.ipv4.tcp_wmem = 4096 16384 4194304
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
fs.file-max = 1024000
net.ipv4.ip_local_port_range = 1024 65000
net.core.somaxconn = 1024
net.core.netdev_max_backlog = 262144
"""
    ssh.exec_cmd(f"grep -q 'add by pgclusterinstall-ha' /etc/sysctl.conf || echo '{sysctl_conf}' >> /etc/sysctl.conf", print_output=False)
    ssh.exec_cmd("sysctl -p >/dev/null 2>&1", print_output=False)
    limits_conf = f"""
{pg_user}    soft    nproc    16384
{pg_user}    hard    nproc    16384
{pg_user}    soft    nofile    65536
{pg_user}    hard    nofile    65536
{pg_user}    soft    stack    1024000
{pg_user}    hard    stack    1024000
"""
    ssh.exec_cmd(f"grep -q 'postgres' /etc/security/limits.conf || echo '{limits_conf}' >> /etc/security/limits.conf", print_output=False)
    ssh.exec_cmd("sed -i 's/#RemoveIPC=no/RemoveIPC=no/g' /etc/systemd/logind.conf", print_output=False)
    ssh.exec_cmd("systemctl daemon-reload && systemctl restart systemd-logind", print_output=False)
    # 防火墙按 OS 家族分发（rhel/suse firewalld，debian ufw）
    fam = os_family.detect(ssh)["family"]
    for cmd in os_family.firewall_open_cmds(fam, firewall_ports):
        ssh.exec_cmd(cmd, print_output=False)
    ssh.close()
    print(Fore.GREEN + f"  [OK] {host} 系统参数优化完成")
    return True

def install_pg_deps(host, ssh_user, ssh_pass, ssh_port, soft_dir=DEFAULT_CONFIG["SOFT_DIR"]):
    print(Fore.YELLOW + f"  [STEP] 安装 {host} PG编译依赖...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect(): return False
    ssh.exec_cmd(f"mkdir -p {soft_dir}", print_output=False)
    # 按 OS 家族选择依赖包列表（rhel 保留 EL7/EL8+ 区分，deb/suse 自动映射包名）
    info = os_family.detect(ssh)
    fam = info["family"]
    if fam == "unknown":
        ssh.close()
        print(Fore.RED + f"  [FAIL] 不支持的操作系统: {info['pretty']}")
        return False
    deps = os_family.pg_compile_deps(fam, info["major"])
    # 离线模式：依赖已由离线准备阶段从本地包源安装，此处仅校验工具链
    if not OFFLINE:
        os_family.install_pkgs(ssh, fam, deps)
    code, _, _ = ssh.exec_cmd("gcc --version >/dev/null 2>&1 && make --version >/dev/null 2>&1", print_output=False)
    if code != 0:
        ssh.close()
        print(Fore.RED + f"  [FAIL] {host} 编译依赖安装失败（gcc/make 缺失），请检查系统包源是否可用")
        return False
    ssh.close()
    print(Fore.GREEN + f"  [OK] {host} PG依赖包安装完成")
    return True

def create_pg_user_and_dir(host, ssh_user, ssh_pass, ssh_port,
                            pg_user=DEFAULT_CONFIG["PG_USER"],
                            pg_pass=DEFAULT_CONFIG["PG_PASS"],
                            pg_base_path=DEFAULT_CONFIG["PG_BASE_PATH"]):
    print(Fore.YELLOW + f"  [STEP] 创建 {host} PG用户和目录...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect(): return False
    # chpasswd 三家族通用，RHEL 上与原 passwd --stdin 等价
    ssh.exec_cmd(os_family.create_user_cmd(pg_user, pg_pass), print_output=False)
    dirs = [f"{pg_base_path}/data", f"{pg_base_path}/pg_archive", f"{pg_base_path}/pg_backup",
            f"{pg_base_path}/scripts", f"{pg_base_path}/tmp"]
    for d in dirs:
        ssh.exec_cmd(f"mkdir -p {d}", print_output=False)
    ssh.exec_cmd(f"chown -R {pg_user}:{pg_user} {pg_base_path} && chmod -R 755 {pg_base_path}", print_output=False)
    ssh.close()
    print(Fore.GREEN + f"  [OK] {host} PG用户和目录创建完成")
    return True

def compile_install_pg(host, ssh_user, ssh_pass, ssh_port, pg_install_package,
                        pg_home=DEFAULT_CONFIG["PG_HOME"],
                        pg_port=DEFAULT_CONFIG["PG_PORT"],
                        pg_user=DEFAULT_CONFIG["PG_USER"]):
    print(Fore.YELLOW + f"  [STEP] 编译安装 {host} PG...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect(): return False
    _, cpu_cores, _ = ssh.exec_cmd("nproc", print_output=False)
    cpu_cores = cpu_cores.strip() or "2"
    if os.path.exists(pg_install_package):
        remote_path = f"/tmp/{os.path.basename(pg_install_package)}"
        if not ssh.upload_file(pg_install_package, remote_path):
            ssh.close(); return False
    else:
        ssh.close()
        print(Fore.RED + f"  [FAIL] PG源码包不存在: {pg_install_package}")
        return False
    ssh.exec_cmd(f"mkdir -p {pg_home}", print_output=False)
    temp_dir = f"/tmp/pg_src_{int(time.time())}"
    ssh.exec_cmd(f"mkdir -p {temp_dir}", print_output=False)
    ssh.exec_cmd(f"tar -zxf {remote_path} -C {temp_dir} >/dev/null 2>&1", print_output=False)
    _, src_dir, _ = ssh.exec_cmd(f"find {temp_dir} -maxdepth 1 -type d -name 'postgresql-*' | head -1", print_output=False)
    if not src_dir:
        ssh.close()
        print(Fore.RED + "  [FAIL] 无法找到解压后的PG源码目录")
        return False
    src_dir = src_dir.strip()
    print(Fore.CYAN + f"  [INFO] PG源码目录: {src_dir}")
    # 构建输出落盘到节点 /tmp，失败时回看日志尾部（源码编译输出量大，避免错误信息被截断）
    def run_build(step_cmd, log_name):
        log_path = f"/tmp/{log_name}"
        code, _, _ = ssh.exec_cmd(f"{step_cmd} > {log_path} 2>&1", print_output=False, timeout=1800)
        if code != 0:
            _, tail, _ = ssh.exec_cmd(f"tail -n 30 {log_path}", print_output=False)
            return code, tail
        return code, ""

    configure_cmd = f"cd {src_dir} && ./configure --prefix={pg_home} --with-pgport={pg_port} --with-openssl --with-perl --with-python --with-blocksize=32 --with-readline --with-libxml --with-libxslt"
    code, tail = run_build(configure_cmd, "pg_build_configure.log")
    # 多节点并发编译时 configure 偶发非零退出（SSH/exec 抖动，日志实际已完整收尾）：与 make 同策略重试一次
    if code != 0:
        print(Fore.YELLOW + "  [WARN] PG配置返回非零，重试一次...")
        code, tail = run_build(configure_cmd, "pg_build_configure_retry.log")
    if code != 0:
        ssh.close()
        print(Fore.RED + f"  [FAIL] PG配置失败: {tail}")
        return False

    # 并行编译偶发瞬时失败，失败后重试一次（make 会从断点继续）
    make_cmd = f"cd {src_dir} && make world -j {cpu_cores}"
    code, tail = run_build(make_cmd, "pg_build_make.log")
    if code != 0:
        print(Fore.YELLOW + "  [WARN] PG编译失败，重试一次...")
        code, tail = run_build(make_cmd, "pg_build_make_retry.log")
    if code != 0:
        ssh.close()
        print(Fore.RED + f"  [FAIL] PG编译失败: {tail}")
        return False

    code, tail = run_build(f"cd {src_dir} && make install-world -j {cpu_cores}", "pg_build_install.log")
    if code != 0:
        ssh.close()
        print(Fore.RED + f"  [FAIL] PG安装失败: {tail}")
        return False
    ssh.exec_cmd(f"rm -rf {temp_dir} {remote_path}", print_output=False)
    ssh.exec_cmd(f"chown -R {pg_user}:{pg_user} {pg_home} && chmod -R 755 {pg_home}", print_output=False)
    code, _, _ = ssh.exec_cmd(f"ls -la {pg_home}/bin/initdb", print_output=False)
    if code != 0:
        ssh.close()
        print(Fore.RED + "  [FAIL] initdb命令不存在，PG安装失败")
        return False
    # 设置环境变量
    env_conf = f"""
#add by postgres HA
export PGHOME={pg_home}
export PGDATA={DEFAULT_CONFIG['PG_DATA_PATH']}
export PGPORT={pg_port}
export PATH=$PGHOME/bin:$PATH
export LD_LIBRARY_PATH=$PGHOME/lib:$LD_LIBRARY_PATH
export LANG=en_US.UTF-8
"""
    ssh.exec_cmd(f"grep -q 'PGHOME' /home/{pg_user}/.bash_profile || echo '{env_conf}' >> /home/{pg_user}/.bash_profile", print_output=False)
    ssh.close()
    print(Fore.GREEN + f"  [OK] {host} PG编译安装完成")
    return True

# ============================================================
# etcd 安装与配置
# ============================================================
def install_etcd(host, ssh_user, ssh_pass, ssh_port, etcd_version="3.5.12", local_package=""):
    """下载并安装 etcd 二进制文件"""
    print(Fore.YELLOW + f"  [STEP] 安装 {host} etcd v{etcd_version}...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False

    etcd_tar = f"/tmp/etcd-v{etcd_version}-linux-amd64.tar.gz"

    # 优先使用本地离线包（若提供），避免节点无法访问外网时部署失败
    downloaded = False
    if local_package and os.path.exists(local_package):
        print(Fore.CYAN + f"  [INFO] 使用本地 etcd 离线包: {local_package}")
        if ssh.upload_file(local_package, etcd_tar) and \
                ssh.exec_cmd(f"tar -tzf {etcd_tar} >/dev/null 2>&1", print_output=False)[0] == 0:
            downloaded = True

    # 下载 etcd：优先国内镜像，逐个尝试并校验压缩包完整性（每个源重试 2 次，避免瞬时抖动拖死部署）
    mirrors = [
        f"https://mirrors.huaweicloud.com/etcd/v{etcd_version}/etcd-v{etcd_version}-linux-amd64.tar.gz",
        f"https://github.com/etcd-io/etcd/releases/download/v{etcd_version}/etcd-v{etcd_version}-linux-amd64.tar.gz",
        f"https://storage.googleapis.com/etcd/v{etcd_version}/etcd-v{etcd_version}-linux-amd64.tar.gz",
    ]

    if not downloaded:
        print(Fore.CYAN + f"  [INFO] 正在下载 etcd v{etcd_version}...")
    for url in ([] if downloaded else mirrors):
        for attempt in (1, 2):
            ssh.exec_cmd(f"rm -f {etcd_tar}", print_output=False)
            code, _, _ = ssh.exec_cmd(
                f"curl -L --connect-timeout 10 --max-time 180 -o {etcd_tar} {url} 2>/dev/null",
                print_output=False,
                timeout=240
            )
            if code == 0 and ssh.exec_cmd(f"tar -tzf {etcd_tar} >/dev/null 2>&1", print_output=False)[0] == 0:
                print(Fore.GREEN + f"  [OK] etcd 下载成功: {url}")
                downloaded = True
                break
            print(Fore.YELLOW + f"  [WARN] 下载失败(第{attempt}次): {url}")
        if downloaded:
            break
    if not downloaded:
        ssh.close()
        print(Fore.RED + f"  [FAIL] etcd下载失败，请手动下载并上传到 {host}:{etcd_tar}")
        return False

    # 解压安装
    ssh.exec_cmd(f"tar -zxf {etcd_tar} -C /tmp/", print_output=False)
    ssh.exec_cmd(f"cp -f /tmp/etcd-v{etcd_version}-linux-amd64/etcd /usr/local/bin/", print_output=False)
    ssh.exec_cmd(f"cp -f /tmp/etcd-v{etcd_version}-linux-amd64/etcdctl /usr/local/bin/", print_output=False)
    ssh.exec_cmd(f"cp -f /tmp/etcd-v{etcd_version}-linux-amd64/etcdutl /usr/local/bin/ 2>/dev/null || true", print_output=False)
    ssh.exec_cmd(f"chmod +x /usr/local/bin/etcd /usr/local/bin/etcdctl", print_output=False)
    ssh.exec_cmd(f"rm -rf /tmp/etcd-v{etcd_version}-linux-amd64* ", print_output=False)

    # 创建 etcd 用户和数据目录
    ssh.exec_cmd("id etcd >/dev/null 2>&1 || (groupadd etcd && useradd -g etcd etcd -s /sbin/nologin)", print_output=False)
    ssh.exec_cmd("mkdir -p /var/lib/etcd && chown -R etcd:etcd /var/lib/etcd", print_output=False)

    # 验证安装
    code, ver_out, _ = ssh.exec_cmd("/usr/local/bin/etcd --version | head -1", print_output=False)
    if code == 0:
        print(Fore.GREEN + f"  [OK] {host} etcd 安装成功: {ver_out}")
    else:
        ssh.close()
        print(Fore.RED + f"  [FAIL] {host} etcd 安装验证失败")
        return False

    ssh.close()
    return True


def config_etcd_cluster(host, node_name, cluster_nodes, ssh_user, ssh_pass, ssh_port,
                        etcd_client_port=2379, etcd_peer_port=2380):
    """配置并启动 etcd 集群节点"""
    print(Fore.YELLOW + f"  [STEP] 配置 {host}({node_name}) etcd 集群...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False

    # 构造 --initial-cluster 参数
    initial_cluster = ",".join(
        [f"{n['name']}=http://{n['ip']}:{etcd_peer_port}" for n in cluster_nodes]
    )

    # 生成 etcd systemd service 文件（数据目录/节点名已通过命令行参数传入，
    # 不能再设 ETCD_DATA_DIR/ETCD_NAME 环境变量，否则 etcd 3.5 会报“冲突的环境变量”直接退出；
    # patroni[etcd] 使用 etcd v2 API，etcd 3.5 默认关闭 v2，需显式 --enable-v2=true）
    service_content = f"""[Unit]
Description=etcd key-value store
Documentation=https://etcd.io
After=network.target

[Service]
Type=simple
User=etcd
Group=etcd
ExecStart=/usr/local/bin/etcd \\
  --name={node_name} \\
  --data-dir=/var/lib/etcd \\
  --enable-v2=true \\
  --listen-client-urls=http://0.0.0.0:{etcd_client_port} \\
  --advertise-client-urls=http://{host}:{etcd_client_port} \\
  --listen-peer-urls=http://0.0.0.0:{etcd_peer_port} \\
  --initial-advertise-peer-urls=http://{host}:{etcd_peer_port} \\
  --initial-cluster={initial_cluster} \\
  --initial-cluster-token=pg-ha-etcd-cluster \\
  --initial-cluster-state=new \\
  --auto-compaction-mode=periodic \\
  --auto-compaction-retention=1 \\
  --quota-backend-bytes=8589934592
Restart=on-failure
RestartSec=5
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
"""

    ssh.exec_cmd(f"cat > /usr/lib/systemd/system/etcd.service << 'EOF'\n{service_content}\nEOF", print_output=False)

    # 清理旧数据（如果是全新部署）
    ssh.exec_cmd("systemctl stop etcd.service >/dev/null 2>&1 || true", print_output=False)
    ssh.exec_cmd("rm -rf /var/lib/etcd/*", print_output=False)
    ssh.exec_cmd("chown -R etcd:etcd /var/lib/etcd", print_output=False)

    # 启动 etcd
    ssh.exec_cmd("systemctl daemon-reload", print_output=False)
    ssh.exec_cmd("systemctl start etcd.service", print_output=False)
    ssh.exec_cmd("systemctl enable etcd.service", print_output=False)

    time.sleep(5)

    # 验证 etcd 进程
    code, proc, _ = ssh.exec_cmd("ps -ef | grep '[e]tcd' | grep -v grep | head -1", print_output=False)
    if code == 0 and proc.strip():
        print(Fore.GREEN + f"  [OK] {host} etcd 进程已启动")
    else:
        ssh.exec_cmd("journalctl -u etcd.service -n 30 --no-pager", print_output=True)
        ssh.close()
        print(Fore.RED + f"  [FAIL] {host} etcd 启动失败")
        return False

    ssh.close()
    return True


def verify_etcd_cluster(cluster_nodes, ssh_user, ssh_pass, ssh_port, etcd_client_port=2379):
    """验证 etcd 集群整体健康状态"""
    print(Fore.YELLOW + "  [STEP] 验证 etcd 集群健康状态...")
    endpoints = ",".join([f"http://{n['ip']}:{etcd_client_port}" for n in cluster_nodes])

    # 在第一个节点上检查
    host = cluster_nodes[0]['ip']
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False

    # 等待集群稳定
    max_retries = 6
    for i in range(max_retries):
        code, out, _ = ssh.exec_cmd(
            f"ETCDCTL_API=3 /usr/local/bin/etcdctl endpoint health --endpoints={endpoints}",
            print_output=True
        )
        if code == 0 and "is healthy" in out:
            print(Fore.GREEN + "  [OK] etcd 集群健康")
            break
        if i < max_retries - 1:
            print(Fore.YELLOW + f"  [WARN] 等待 etcd 集群就绪 ({i+1}/{max_retries})...")
            time.sleep(5)
    else:
        print(Fore.YELLOW + "  [WARN] etcd 集群可能尚未完全就绪，继续部署...")

    # 查看集群成员
    ssh.exec_cmd(
        f"ETCDCTL_API=3 /usr/local/bin/etcdctl member list --endpoints={endpoints} -w table",
        print_output=True
    )

    ssh.close()
    return True

# ============================================================
# Patroni 安装与配置
# ============================================================
def render_patroni_params(cluster_nodes, archive_path="/pgdb/pg_archive",
                          keep_days=None, max_mb=None):
    """渲染 patroni.yml 的 PG 参数段（bootstrap.dcs.postgresql.parameters 内容）。"""
    from . import pg_impl
    keep = int(keep_days or LOG_POLICY.get("keep_days") or pg_impl.LOG_KEEP_DAYS)
    cap = int(max_mb or LOG_POLICY.get("max_mb") or pg_impl.LOG_MAX_MB)
    names = ",".join(n["name"] for n in cluster_nodes)
    params = {
        "listen_addresses": '"*"',
        "max_connections": 200,
        "superuser_reserved_connections": 10,
        "shared_buffers": "1024MB",
        "effective_cache_size": "3GB",
        "work_mem": "30MB",
        "maintenance_work_mem": "256MB",
        "temp_buffers": "256MB",
        "max_prepared_transactions": 500,
        "max_parallel_workers": 8,
        "max_parallel_workers_per_gather": 4,
        "max_parallel_maintenance_workers": 4,
        "max_worker_processes": 8,
        "wal_level": "replica",
        "hot_standby": '"on"',
        "max_wal_senders": 10,
        "wal_keep_size": "1GB",
        "min_wal_size": "1GB",
        "max_wal_size": "2GB",
        "synchronous_commit": '"on"',
        "synchronous_standby_names": f'"ANY 1 ({names})"',
        "wal_sender_timeout": "60s",
        "archive_mode": '"on"',
        "archive_command": f'"test ! -f {archive_path}/%f && cp %p {archive_path}/%f"',
        "checkpoint_timeout": "10min",
        "vacuum_cost_limit": 500,
        "log_destination": "csvlog",
        "logging_collector": '"on"',
        "log_disconnections": '"on"',
        "log_connections": '"on"',
        "authentication_timeout": "59s",
        "log_directory": "log",
        "log_filename": '"postgresql-%Y-%m-%d_%H%M%S.log"',
        "log_rotation_age": "1d",
        "log_rotation_size": "100MB",
        "tcp_keepalives_idle": 600,
        "tcp_keepalives_interval": 15,
        "tcp_keepalives_count": 3,
    }
    lines = ["# pgdeploy PG 参数段（合入 patroni.yml 的 bootstrap.dcs.postgresql.parameters）",
             "# 此段由 Patroni 统一下发，最终写入各节点的 postgresql.conf（直接改文件会被覆盖）",
             f"# 日志清理：保留 {keep} 天、总量上限 {cap}MB（pg-log-clean.timer 每日 03:10 自动执行）",
             "# 字符串值请加引号（尤其纯数字密码/开关量）；节点名/IP 由系统自动生成无需填写"]
    lines += [f"{k}: {v}" for k, v in params.items()]
    return "\n".join(lines) + "\n"


def render_patroni_hba(replicator_user="replicator"):
    """渲染 patroni.yml 的 pg_hba 规则段（postgresql.pg_hba，生成各节点 pg_hba.conf）。"""
    lines = ["# pgdeploy pg_hba 规则段（合入 patroni.yml 的 postgresql.pg_hba）",
             "# 此段由 Patroni 写入各节点的 pg_hba.conf（直接改文件会被覆盖）",
             "# 每行一条规则：类型 数据库 用户 地址 认证方式；删除复制规则会导致副本无法同步"]
    lines += ["- local all all trust",
              f"- host replication {replicator_user} 0.0.0.0/0 md5",
              "- host all all 0.0.0.0/0 md5"]
    return "\n".join(lines) + "\n"


def install_patroni(host, ssh_user, ssh_pass, ssh_port):
    """安装 Patroni 及其依赖"""
    print(Fore.YELLOW + f"  [STEP] 安装 {host} Patroni...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False

    fam = os_family.detect(ssh)["family"]

    # 确保 pip 可用（离线模式下来自本地包源；deb 需 python3-dev/python3-venv）
    os_family.install_pkgs(ssh, fam, os_family.pip_prereqs(fam))
    # openSUSE 无 pip3 脚本（用 python3 -m pip）；若仍不可用则 ensurepip 引导
    PIP = os_family.pip_cmd(fam)
    if ssh.exec_cmd(f"{PIP} --version", print_output=False, timeout=30)[0] != 0:
        ssh.exec_cmd("python3 -m ensurepip --upgrade >/dev/null 2>&1 || true", print_output=False, timeout=120)

    # debian 系 PEP 668：仅存在 EXTERNALLY-MANAGED 标记时加 --break-system-packages
    # （pip 23.0+ 才有该选项，Ubuntu 22.04 等旧 pip 无标记也不能加）
    # flags 放在包名之后，保持下方 "pip3 install 'patroni" 子串判断与 RHEL 命令不变
    flag = os_family.pip_install_flags(fam, ssh)
    flag = (" " + flag) if flag else ""

    # 安装 Patroni 和 psycopg2：离线用本地 wheels，在线用国内镜像+默认源兑底
    if OFFLINE:
        # --no-build-isolation：sdist 构建用系统 setuptools，避免构建隔离联网下载；
        # 先装 wheel/setuptools，EL10 系统 setuptools 缺 bdist_wheel 命令
        wf = f"--no-index --no-build-isolation --find-links={OFFLINE_DIR}/wheels"
        install_cmds = [
            f"{PIP} install --no-index --find-links={OFFLINE_DIR}/wheels wheel setuptools{flag}",
            f"{PIP} install {wf} 'patroni[etcd]' psycopg2-binary{flag}",
        ]
    else:
        wf = ""
        install_cmds = [
            f"{PIP} install --upgrade pip{flag} -i https://pypi.tuna.tsinghua.edu.cn/simple 2>/dev/null",
            f"{PIP} install 'patroni[etcd]'{flag} -i https://pypi.tuna.tsinghua.edu.cn/simple",
            f"{PIP} install psycopg2-binary{flag} -i https://pypi.tuna.tsinghua.edu.cn/simple",
        ]
    for cmd in install_cmds:
        code, _, err = ssh.exec_cmd(cmd, print_output=False)
        if code != 0 and OFFLINE:
            ssh.close()
            print(Fore.RED + f"  [FAIL] 离线安装 Patroni 失败（wheels 不全或 python 版本不匹配）: {err[:200]}")
            return False
        if code != 0 and "install 'patroni" in cmd:
            # 尝试使用默认源
            print(Fore.YELLOW + f"  [WARN] 国内镜像安装失败，尝试默认源...")
            code, _, err = ssh.exec_cmd(cmd.replace("-i https://pypi.tuna.tsinghua.edu.cn/simple", ""), print_output=False)
            if code != 0:
                ssh.close()
                print(Fore.RED + f"  [FAIL] Patroni安装失败: {err[:200]}")
                return False

    # pip 认为包已安装时不会重新生成 console script（/usr/local/bin/patroni），
    # 若可执行文件缺失（如重建环境后残留 site-packages），强制重装以重新生成
    code, _, _ = ssh.exec_cmd("command -v patroni >/dev/null 2>&1", print_output=False)
    if code != 0:
        print(Fore.YELLOW + "  [WARN] patroni 命令缺失，强制重装以生成可执行文件...")
        if OFFLINE:
            ssh.exec_cmd(f"{PIP} install --force-reinstall --no-deps {wf} 'patroni[etcd]'{flag}", print_output=False)
        else:
            ssh.exec_cmd(
                f"{PIP} install --force-reinstall --no-deps 'patroni[etcd]'{flag} -i https://pypi.tuna.tsinghua.edu.cn/simple 2>/dev/null "
                f"|| {PIP} install --force-reinstall --no-deps 'patroni[etcd]'{flag} 2>/dev/null",
                print_output=False
            )

    # 验证关键依赖是否安装成功
    code, _, _ = ssh.exec_cmd("python3 -c 'import psycopg2' 2>/dev/null", print_output=False)
    if code != 0:
        # psycopg2-binary 可能安装失败，尝试补装
        print(Fore.YELLOW + "  [WARN] psycopg2 未就绪，尝试补装...")
        if OFFLINE:
            ssh.exec_cmd(f"{PIP} install {wf} psycopg2-binary{flag}", print_output=False)
        else:
            ssh.exec_cmd(f"{PIP} install psycopg2-binary{flag} -i https://pypi.tuna.tsinghua.edu.cn/simple 2>/dev/null || {PIP} install psycopg2-binary{flag} 2>/dev/null", print_output=False)
        code2, _, _ = ssh.exec_cmd("python3 -c 'import psycopg2' 2>/dev/null", print_output=False)
        if code2 != 0:
            ssh.close()
            print(Fore.RED + "  [FAIL] psycopg2 安装失败，Patroni 无法运行，请手动执行: pip3 install psycopg2-binary")
            return False

    # 验证安装
    code, ver, _ = ssh.exec_cmd("patroni --version 2>/dev/null || python3 -c 'import patroni; print(patroni.__version__)' 2>/dev/null || echo 'unknown'", print_output=False)
    print(Fore.GREEN + f"  [OK] {host} Patroni 已安装 (version: {ver.strip()})")

    # 创建配置目录
    ssh.exec_cmd("mkdir -p /etc/patroni", print_output=False)

    ssh.close()
    return True


def config_patroni_full(host, ssh_user, ssh_pass, ssh_port,
                        node_name, cluster_nodes, pg_port, pg_home, pg_data_path,
                        pg_user, replicator_user, replicator_pass, superuser_pass,
                        etcd_client_port=2379, patroni_api_port=8008,
                        cluster_scope="pg-ha-cluster"):
    """生成 Patroni YAML 配置并创建 systemd service（完整版）"""
    print(Fore.YELLOW + f"  [STEP] 配置 {host}({node_name}) Patroni...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False

    # 构造 etcd hosts 列表
    etcd_hosts = ",".join([f"{n['ip']}:{etcd_client_port}" for n in cluster_nodes])

    # 构造 synchronous_standby_names 中的节点名称列表
    node_names_list = ",".join([n['name'] for n in cluster_nodes])

    # PG 参数段：用户编辑优先，否则渲染默认值（与预览同一数据源）
    archive_path = os.path.dirname(pg_data_path.rstrip("/")) + "/pg_archive"
    params_text = CONF_OVERRIDES.get("patroni_params") or render_patroni_params(cluster_nodes, archive_path)
    pg_params_block = "\n".join("        " + ln for ln in params_text.strip().splitlines())
    # pg_hba 规则段：同样用户编辑优先（最终写入各节点 pg_hba.conf）
    hba_text = CONF_OVERRIDES.get("patroni_hba") or render_patroni_hba(replicator_user)
    pg_hba_block = "\n".join("    " + ln for ln in hba_text.strip().splitlines())

    # 生成 Patroni YAML 配置
    patroni_yml = f"""scope: {cluster_scope}
namespace: /db/
name: {node_name}

restapi:
  listen: 0.0.0.0:{patroni_api_port}
  connect_address: {host}:{patroni_api_port}

etcd:
  hosts: {etcd_hosts}

bootstrap:
  dcs:
    ttl: 30
    loop_wait: 10
    retry_timeout: 10
    maximum_lag_on_failover: 1048576
    synchronous_mode: true
    synchronous_mode_strict: false
    postgresql:
      use_pg_rewind: true
      use_slots: true
      parameters:
{pg_params_block}

  initdb:
    - encoding: UTF8
    - data-checksums
    - locale: en_US.UTF-8

  pg_hba:
    - local all all trust
    - host replication {replicator_user} 0.0.0.0/0 md5
    - host all all 0.0.0.0/0 md5

postgresql:
  listen: 0.0.0.0:{pg_port}
  connect_address: {host}:{pg_port}
  data_dir: {pg_data_path}
  bin_dir: {pg_home}/bin
  config_dir: {pg_data_path}
  # 密码必须加引号保持 YAML 字符串，否则纯数字密码会被解析成 int，
  # Patroni 不会把它传给 initdb --pwfile，导致 bootstrap 时 md5 认证失败
  authentication:
    superuser:
      username: {pg_user}
      password: "{superuser_pass}"
    replication:
      username: {replicator_user}
      password: "{replicator_pass}"
  parameters:
    unix_socket_directories: /tmp
  pg_hba:
{pg_hba_block}

tags:
  nofailover: false
  noloadbalance: false
  clonefrom: false
  nosync: false
"""

    # 写入配置文件
    ssh.exec_cmd("mkdir -p /etc/patroni", print_output=False)
    ssh.exec_cmd(f"cat > /etc/patroni/patroni.yml << 'PATRONIEOF'\n{patroni_yml}\nPATRONIEOF", print_output=False)

    # 验证配置文件
    code, _, _ = ssh.exec_cmd("cat /etc/patroni/patroni.yml | head -5", print_output=False)
    if code != 0:
        ssh.close()
        print(Fore.RED + f"  [FAIL] Patroni 配置文件写入失败")
        return False

    # 找到 patroni 可执行文件路径
    _, patroni_bin, _ = ssh.exec_cmd("which patroni 2>/dev/null || echo '/usr/local/bin/patroni'", print_output=False)
    patroni_bin = patroni_bin.strip() or "/usr/local/bin/patroni"

    # 禁用手动 postgres systemd（Patroni 全权管理）
    ssh.exec_cmd("systemctl stop postgres.service >/dev/null 2>&1 || true", print_output=False)
    ssh.exec_cmd("systemctl disable postgres.service >/dev/null 2>&1 || true", print_output=False)

    # 创建 Patroni systemd service
    patroni_service = f"""[Unit]
Description=Patroni - PostgreSQL High Availability
Documentation=https://github.com/zalando/patroni
After=network.target etcd.service
Requires=etcd.service

[Service]
Type=simple
User={pg_user}
Group={pg_user}
ExecStart={patroni_bin} /etc/patroni/patroni.yml
ExecReload=/bin/kill -s HUP $MAINPID
KillMode=process
TimeoutSec=30
Restart=on-failure
RestartSec=5
StandardOutput=syslog
StandardError=syslog
SyslogIdentifier=patroni

[Install]
WantedBy=multi-user.target
"""

    ssh.exec_cmd(f"cat > /usr/lib/systemd/system/patroni.service << 'EOF'\n{patroni_service}\nEOF", print_output=False)

    # 确保数据目录和归档目录存在且权限正确
    ssh.exec_cmd(f"mkdir -p {pg_data_path} /pgdb/pg_archive", print_output=False)
    ssh.exec_cmd(f"chown -R {pg_user}:{pg_user} /pgdb /etc/patroni", print_output=False)
    ssh.exec_cmd(f"chmod -R 700 {pg_data_path}", print_output=False)

    # 如果数据目录非空（Patroni 需要空目录来初始化），清理它
    _, file_count, _ = ssh.exec_cmd(f"ls -A {pg_data_path} 2>/dev/null | wc -l", print_output=False)
    if int(file_count.strip() or 0) > 0:
        print(Fore.YELLOW + f"  [WARN] 清理 {host} 数据目录（Patroni 需要空目录初始化）...")
        ssh.exec_cmd(f"rm -rf {pg_data_path}/*", print_output=False)

    ssh.close()
    print(Fore.GREEN + f"  [OK] {host}({node_name}) Patroni 配置完成")
    return True


def start_patroni_service(host, ssh_user, ssh_pass, ssh_port, pg_user="postgres", pg_home="/pgdb/pgsql", pg_data_path="/pgdb/data", api_port=None):
    """启动 Patroni 服务并验证"""
    print(Fore.YELLOW + f"  [STEP] 启动 {host} Patroni 服务...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False

    ssh.exec_cmd("systemctl daemon-reload", print_output=False)
    ssh.exec_cmd("systemctl start patroni.service", print_output=False)
    ssh.exec_cmd("systemctl enable patroni.service", print_output=False)

    # 等待 Patroni 启动并初始化 PG
    print(Fore.CYAN + f"  [INFO] 等待 {host} Patroni 初始化 PostgreSQL...")
    max_wait = 60
    started = False
    for i in range(max_wait // 5):
        time.sleep(5)
        # 检查 Patroni 进程
        code, proc, _ = ssh.exec_cmd("ps -ef | grep '[p]atroni' | grep -v grep | head -1", print_output=False)
        if code == 0 and proc.strip():
            # 检查 PG 进程
            code2, pg_proc, _ = ssh.exec_cmd(f"ps -ef | grep '{pg_home}/bin/postgres' | grep -v grep | head -1", print_output=False)
            if code2 == 0 and pg_proc.strip():
                # 进程存在不代表稳定（bootstrap 失败时 Patroni 会反复重启），
                # 再用 REST API 状态确认集群已正常运行
                if api_port:
                    _, api_state, _ = ssh.exec_cmd(
                        f"curl -s -m 3 http://127.0.0.1:{api_port}/ 2>/dev/null | grep -oE '\"state\":[[:space:]]*\"running\"' | head -1",
                        print_output=False
                    )
                    if 'running' not in api_state:
                        print(Fore.CYAN + f"  [INFO] Patroni REST 状态未就绪({api_state or '无响应'}) ({(i+1)*5}s)...")
                        continue
                print(Fore.GREEN + f"  [OK] {host} Patroni 和 PostgreSQL 均已启动")
                started = True
                break
            else:
                print(Fore.CYAN + f"  [INFO] Patroni 已启动，等待 PG 初始化 ({(i+1)*5}s)...")
        else:
            print(Fore.CYAN + f"  [INFO] 等待 Patroni 启动 ({(i+1)*5}s)...")

    if not started:
        # 查看日志
        ssh.exec_cmd("journalctl -u patroni.service -n 30 --no-pager", print_output=True)
        ssh.close()
        print(Fore.RED + f"  [FAIL] {host} Patroni 启动超时")
        return False

    ssh.close()
    return True


# ============================================================
# HA 集群状态验证
# ============================================================
def check_ha_cluster_status(config):
    """全面验证 HA 集群状态"""
    print(Fore.YELLOW + "="*60)
    print(Fore.YELLOW + "          HA 集群状态验证")
    print(Fore.YELLOW + "="*60)

    node_ips = config["NODE_IPS"]
    ssh_user = config["SSH_USER"]
    ssh_pass = config["SSH_PASS"]
    ssh_port = config["SSH_PORT"]
    etcd_client_port = config.get("ETCD_CLIENT_PORT", 2379)
    pg_port = config["PG_PORT"]
    pg_home = config.get("PG_HOME", "/pgdb/pgsql")
    pg_user = config.get("PG_USER", "postgres")
    superuser_pass = config.get("PG_PASS", "")
    cluster_nodes = config.get("CLUSTER_NODES", [])

    # 1. 验证 etcd 集群
    print(Fore.CYAN + "\n  [CHECK] 1. etcd 集群状态...")
    endpoints = ",".join([f"http://{ip}:{etcd_client_port}" for ip in node_ips])
    ssh = SSHClient(node_ips[0], ssh_user, ssh_pass, port=ssh_port)
    if ssh.connect():
        ssh.exec_cmd(
            f"ETCDCTL_API=3 /usr/local/bin/etcdctl endpoint health --endpoints={endpoints} -w table",
            print_output=True
        )
        ssh.exec_cmd(
            f"ETCDCTL_API=3 /usr/local/bin/etcdctl endpoint status --endpoints={endpoints} -w table",
            print_output=True
        )
        ssh.close()

    # 2. 验证 Patroni 集群
    print(Fore.CYAN + "\n  [CHECK] 2. Patroni 集群状态...")
    ssh = SSHClient(node_ips[0], ssh_user, ssh_pass, port=ssh_port)
    if ssh.connect():
        ssh.exec_cmd("patronictl -c /etc/patroni/patroni.yml list", print_output=True)
        ssh.close()

    # 3. 验证同步复制状态（Patroni 实例的 unix socket 不在默认路径，统一走 TCP 连接）
    print(Fore.CYAN + "\n  [CHECK] 3. 同步复制状态...")
    leader_found = False
    for node_ip in node_ips:
        ssh = SSHClient(node_ip, ssh_user, ssh_pass, port=ssh_port)
        if not ssh.connect():
            continue
        # 检查是否是主库
        code, is_primary, _ = ssh.exec_cmd(
            f"su - {pg_user} -c 'PGPASSWORD={superuser_pass} {pg_home}/bin/psql -h 127.0.0.1 -p {pg_port} -tAc \"SELECT NOT pg_is_in_recovery();\"' 2>/dev/null",
            print_output=False
        )
        if code == 0 and is_primary.strip() == "t":
            leader_found = True
            print(Fore.GREEN + f"  [INFO] {node_ip} 是主库")
            # 查看同步复制状态
            ssh.exec_cmd(
                f"su - {pg_user} -c 'PGPASSWORD={superuser_pass} {pg_home}/bin/psql -h 127.0.0.1 -p {pg_port} -c \"SELECT client_addr, state, sync_state, sent_lsn, write_lsn, flush_lsn, replay_lsn FROM pg_stat_replication;\"'",
                print_output=True
            )
            # 查看 synchronous_standby_names
            ssh.exec_cmd(
                f"su - {pg_user} -c 'PGPASSWORD={superuser_pass} {pg_home}/bin/psql -h 127.0.0.1 -p {pg_port} -tAc \"SHOW synchronous_standby_names;\"'",
                print_output=True
            )
        else:
            print(Fore.CYAN + f"  [INFO] {node_ip} 是从库")
            ssh.exec_cmd(
                f"su - {pg_user} -c 'PGPASSWORD={superuser_pass} {pg_home}/bin/psql -h 127.0.0.1 -p {pg_port} -c \"SELECT pg_is_in_recovery(), now() - pg_last_xact_replay_timestamp() AS delay;\"'",
                print_output=True
            )
        ssh.close()

    if not leader_found:
        print(Fore.RED + "\n  [FAIL] 未发现任何主库，请检查 Patroni 日志: journalctl -u patroni -n 50")
        return False
    print(Fore.GREEN + "\n  [OK] HA 集群状态验证完成")
    return True


# ============================================================
# HA 部署配置获取
# ============================================================
def get_ha_deploy_config():
    """交互式获取 HA 集群部署配置"""
    config = DEFAULT_CONFIG.copy()

    print(Fore.YELLOW + "\n" + "="*60)
    print(Fore.YELLOW + "  Patroni + etcd + 同步复制 HA 高可用部署配置")
    print(Fore.YELLOW + "="*60)

    # SSH 配置
    ssh_port_input = get_input(f"  请输入SSH端口（默认：{config['SSH_PORT']}）：", default=str(config['SSH_PORT']))
    config["SSH_PORT"] = int(ssh_port_input)
    config["SSH_PASS"] = get_input(f"  请输入SSH {config['SSH_USER']} 密码（端口：{config['SSH_PORT']}）：", is_pass=True)
    if not config["SSH_PASS"]:
        print(Fore.RED + "  [FAIL] SSH密码不能为空！")
        return None

    # 3个节点IP
    print(Fore.CYAN + "\n  请输入3个节点IP（etcd + PG 混合部署）：")
    node_ips = []
    for i in range(1, 4):
        ip = get_input(f"  节点{i} IP地址：")
        if not ip:
            print(Fore.RED + f"  [FAIL] 节点{i} IP不能为空！")
            return None
        node_ips.append(ip.strip())
    config["NODE_IPS"] = node_ips
    config["NODE_NAMES"] = [f"node{i}" for i in range(1, 4)]
    config["CLUSTER_NODES"] = [
        {"name": f"node{i}", "ip": ip} for i, ip in enumerate(node_ips, 1)
    ]

    # PG 配置
    pg_port_input = get_input(f"\n  请输入PG数据库端口（默认：{config['PG_PORT']}）：", default=str(config['PG_PORT']))
    config["PG_PORT"] = int(pg_port_input)
    config["PG_PASS"] = get_input("  请输入PG超级用户(postgres)密码（默认：123456）：", default="123456")
    config["REPLICATOR_PASS"] = get_input("  请输入PG复制用户密码（默认：postgres）：", default="postgres")

    # PG 源码包
    config["PG_INSTALL_PACKAGE"] = get_input("  请输入PG源码包路径（默认：/opt/postgresql-14.12.tar.gz）：",
                                              default="/opt/postgresql-14.12.tar.gz")
    if not os.path.exists(config["PG_INSTALL_PACKAGE"]):
        print(Fore.YELLOW + f"  [WARN] PG源码包不存在: {config['PG_INSTALL_PACKAGE']}")

    config["PG_VERSION"] = extract_pg_version_from_package(config["PG_INSTALL_PACKAGE"])

    # etcd 配置
    etcd_ver = get_input(f"\n  请输入etcd版本（默认：{config['ETCD_VERSION']}）：", default=config['ETCD_VERSION'])
    config["ETCD_VERSION"] = etcd_ver
    etcd_port = get_input(f"  请输入etcd客户端端口（默认：{config['ETCD_CLIENT_PORT']}）：", default=str(config['ETCD_CLIENT_PORT']))
    config["ETCD_CLIENT_PORT"] = int(etcd_port)

    # Patroni API 端口
    api_port = get_input(f"  请输入Patroni REST API端口（默认：{config['PATRONI_API_PORT']}）：", default=str(config['PATRONI_API_PORT']))
    config["PATRONI_API_PORT"] = int(api_port)

    # 防火墙端口
    config["FIREWALL_PORTS"] = [
        config["SSH_PORT"], config["PG_PORT"],
        config["ETCD_CLIENT_PORT"], config["ETCD_PEER_PORT"],
        config["PATRONI_API_PORT"]
    ]

    # 确认信息
    print(Fore.CYAN + "\n" + "-"*60)
    print(Fore.CYAN + "  部署配置确认：")
    print(Fore.CYAN + f"    节点列表: {', '.join(node_ips)}")
    print(Fore.CYAN + f"    SSH端口: {config['SSH_PORT']}")
    print(Fore.CYAN + f"    PG端口: {config['PG_PORT']}  版本: {config['PG_VERSION']}")
    print(Fore.CYAN + f"    etcd版本: {config['ETCD_VERSION']}  客户端端口: {config['ETCD_CLIENT_PORT']}")
    print(Fore.CYAN + f"    Patroni API端口: {config['PATRONI_API_PORT']}")
    print(Fore.CYAN + f"    防火墙端口: {config['FIREWALL_PORTS']}")
    print(Fore.CYAN + "-"*60)

    return config


# ============================================================
# HA 集群部署编排（主流程）
# ============================================================
def pg_ha_cluster_deploy(config):
    """Patroni + etcd + 同步复制 HA 集群部署主流程"""
    print(Fore.BLUE + "="*60)
    print(Fore.BLUE + "  Patroni + etcd + 同步复制 HA 高可用部署")
    print(Fore.BLUE + "="*60)

    node_ips = config["NODE_IPS"]
    node_names = config["NODE_NAMES"]
    cluster_nodes = config["CLUSTER_NODES"]
    ssh_user = config["SSH_USER"]
    ssh_pass = config["SSH_PASS"]
    ssh_port = config["SSH_PORT"]
    pg_port = config["PG_PORT"]
    pg_home = config.get("PG_HOME", "/pgdb/pgsql")
    pg_data_path = config.get("PG_DATA_PATH", "/pgdb/data")
    pg_user = config.get("PG_USER", "postgres")
    replicator_user = config.get("REPLICATOR_USER", "replicator")
    replicator_pass = config["REPLICATOR_PASS"]
    superuser_pass = config["PG_PASS"]
    etcd_version = config.get("ETCD_VERSION", "3.5.12")
    etcd_client_port = config.get("ETCD_CLIENT_PORT", 2379)
    etcd_peer_port = config.get("ETCD_PEER_PORT", 2380)
    patroni_api_port = config.get("PATRONI_API_PORT", 8008)
    cluster_scope = config.get("CLUSTER_SCOPE", "pg-ha-cluster")

    # 检查安装包
    if not os.path.exists(config["PG_INSTALL_PACKAGE"]):
        print(Fore.RED + f"  [FAIL] PG源码包不存在: {config['PG_INSTALL_PACKAGE']}")
        return False

    try:
        # ---- 阶段1：基础环境 ----
        _ctx.stage("env", "基础环境配置", 0)
        print(Fore.CYAN + f"\n{'='*40} 阶段1/6: 基础环境配置 {'='*40}")
        for ip in node_ips:
            if not base_env_config(ip, ssh_user, ssh_pass, ssh_port):
                return False

        # ---- 阶段2：SSH互免密 ----
        _ctx.stage("sshkey", "SSH 互免密", 0)
        print(Fore.CYAN + f"\n{'='*40} 阶段2/6: SSH互免密配置 {'='*40}")
        if not ssh_key_auth_config(node_ips, ssh_user, ssh_pass, ssh_port):
            return False

        # ---- 阶段3：系统优化 ----
        _ctx.stage("optimize", "系统参数优化", 0)
        print(Fore.CYAN + f"\n{'='*40} 阶段3/6: 系统参数优化 {'='*40}")
        for ip in node_ips:
            if not system_optimize(ip, ssh_user, ssh_pass, ssh_port, firewall_ports=config["FIREWALL_PORTS"]):
                return False

        # ---- 阶段4：PG编译安装 ----
        _ctx.stage("compile", "PG 编译安装", 0)
        print(Fore.CYAN + f"\n{'='*40} 阶段4/6: PG编译安装 {'='*40}")
        for ip in node_ips:
            if not install_pg_deps(ip, ssh_user, ssh_pass, ssh_port):
                return False
            if not create_pg_user_and_dir(ip, ssh_user, ssh_pass, ssh_port, pg_pass=config["PG_PASS"]):
                return False
            if not compile_install_pg(ip, ssh_user, ssh_pass, ssh_port,
                                       pg_install_package=config["PG_INSTALL_PACKAGE"],
                                       pg_port=pg_port):
                return False

        # ---- 阶段5：etcd集群 ----
        _ctx.stage("etcd", "etcd 集群安装配置", 0)
        print(Fore.CYAN + f"\n{'='*40} 阶段5/6: etcd集群安装配置 {'='*40}")
        for ip in node_ips:
            if not install_etcd(ip, ssh_user, ssh_pass, ssh_port, etcd_version=etcd_version,
                                local_package=config.get("ETCD_LOCAL_PACKAGE", "")):
                return False

        # 配置并启动所有节点的 etcd
        for i, ip in enumerate(node_ips):
            node_name = node_names[i]
            if not config_etcd_cluster(ip, node_name, cluster_nodes, ssh_user, ssh_pass, ssh_port,
                                        etcd_client_port=etcd_client_port, etcd_peer_port=etcd_peer_port):
                return False

        # 等待 etcd 集群稳定
        print(Fore.CYAN + "  [INFO] 等待 etcd 集群稳定...")
        time.sleep(10)
        verify_etcd_cluster(cluster_nodes, ssh_user, ssh_pass, ssh_port, etcd_client_port=etcd_client_port)

        # ---- 阶段6：Patroni安装配置与启动 ----
        _ctx.stage("patroni", "Patroni 安装配置与启动", 0)
        print(Fore.CYAN + f"\n{'='*40} 阶段6/6: Patroni安装配置与启动 {'='*40}")
        for ip in node_ips:
            if not install_patroni(ip, ssh_user, ssh_pass, ssh_port):
                return False

        # 配置所有节点的 Patroni
        for i, ip in enumerate(node_ips):
            node_name = node_names[i]
            if not config_patroni_full(ip, ssh_user, ssh_pass, ssh_port,
                                        node_name=node_name, cluster_nodes=cluster_nodes,
                                        pg_port=pg_port, pg_home=pg_home, pg_data_path=pg_data_path,
                                        pg_user=pg_user, replicator_user=replicator_user,
                                        replicator_pass=replicator_pass, superuser_pass=superuser_pass,
                                        etcd_client_port=etcd_client_port,
                                        patroni_api_port=patroni_api_port,
                                        cluster_scope=cluster_scope):
                return False

        # 逐个启动 Patroni（第一个节点先启动以初始化集群）
        for i, ip in enumerate(node_ips):
            if not start_patroni_service(ip, ssh_user, ssh_pass, ssh_port,
                                          pg_user=pg_user, pg_home=pg_home, pg_data_path=pg_data_path,
                                          api_port=patroni_api_port):
                if i == 0:
                    print(Fore.RED + f"  [FAIL] 首个节点 Patroni 启动失败，集群无法初始化")
                    return False
                else:
                    print(Fore.YELLOW + f"  [WARN] 节点 {ip} Patroni 启动可能延迟，继续...")
            if i == 0:
                # 等待第一个节点完成初始化后再启动其他节点
                print(Fore.CYAN + "  [INFO] 等待首个节点完成 PG 初始化...")
                time.sleep(15)

        # ---- 验证 ----
        _ctx.stage("verify", "验证 HA 集群状态", 0)
        print(Fore.CYAN + f"\n{'='*40} 验证 HA 集群状态 {'='*40}")
        time.sleep(10)  # 等待集群稳定
        if not check_ha_cluster_status(config):
            print(Fore.RED + "  [FAIL] HA 集群未达到预期状态（无主库或复制未建立）")
            return False
        
        # ---- 部署完成 ----
        _ctx.stage("done", "部署完成", 100)
        print(Fore.GREEN + "="*60)
        print(Fore.GREEN + "          HA 高可用集群部署成功！")
        print(Fore.GREEN + "="*60)
        print(Fore.YELLOW + f"  集群节点: {', '.join(node_ips)}")
        print(Fore.YELLOW + f"  PG端口: {pg_port}  版本: {config['PG_VERSION']}")
        print(Fore.YELLOW + f"  etcd端口: {etcd_client_port}  Patroni API: {patroni_api_port}")
        print(Fore.YELLOW + f"  复制模式: 同步复制 (synchronous_standby_names)")
        print(Fore.YELLOW + f"  账号: postgres / {superuser_pass}")
        print(Fore.YELLOW + f"  日志目录: {LOG_BASE_DIR}")
        print(Fore.YELLOW + "")
        print(Fore.YELLOW + "  常用管理命令:")
        print(Fore.YELLOW + "    patronictl -c /etc/patroni/patroni.yml list          # 查看集群状态")
        print(Fore.YELLOW + "    patronictl -c /etc/patroni/patroni.yml switchover    # 手动主从切换")
        print(Fore.YELLOW + "    patronictl -c /etc/patroni/patroni.yml failover      # 手动故障转移")
        print(Fore.YELLOW + "    patronictl -c /etc/patroni/patroni.yml reinit <node> # 重建从库")
        print(Fore.GREEN + "="*60)
        return True

    except Exception as e:
        print(Fore.RED + f"  [FAIL] 部署过程中出现异常: {e}")
        import traceback
        traceback.print_exc()
        return False


# ============================================================
# 入口函数（供 main.py 调用）
# ============================================================
def ha_deploy_entry():
    """HA 部署入口，供主菜单调用"""
    config = get_ha_deploy_config()
    if config:
        return pg_ha_cluster_deploy(config)
    else:
        print(Fore.RED + "  [FAIL] 配置获取失败，请重新操作")
        return False


if __name__ == "__main__":
    ha_deploy_entry()
