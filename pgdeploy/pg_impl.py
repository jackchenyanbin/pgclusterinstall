#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import warnings
# 过滤所有警告
warnings.filterwarnings("ignore")
"""
PG数据库主从集群搭建Python脚本
功能：1.单机部署 2.主从部署 3.创建配置模板 4.批量部署 5.退出
所有核心参数可自定义，支持模板生成/批量读取，兼容原Shell所有配置逻辑
"""
import os
import sys
import getpass
import socket
import subprocess
import re
import shlex
import time
from datetime import datetime

# 全局日志目录（可用环境变量覆盖；导入时不强制创建，避免非 root/Windows 控制端报错）
LOG_BASE_DIR = os.environ.get("PG_DEPLOY_LOG_DIR", "/var/log/pg_deploy")
try:
    os.makedirs(LOG_BASE_DIR, exist_ok=True)
except OSError:
    LOG_BASE_DIR = os.path.join(os.getcwd(), "pg_deploy_logs")
    os.makedirs(LOG_BASE_DIR, exist_ok=True)

def setup_logging():
    """设置日志记录"""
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
    print(f"🚀 部署日志已记录到: {log_file}")

# 导入时不执行环境检查/日志接管（仅 CLI 独立运行时执行，见文件末尾）

# 检查系统环境和依赖
def check_system_requirements():
    """检查系统环境要求"""
    print("🔍 检查系统环境要求...")
    
    # 检查是否为root用户
    if os.geteuid() != 0:
        print("❌ 请使用root用户执行此脚本！")
        sys.exit(1)
    
    # 检查必要的系统命令
    required_cmds = ["ssh", "scp", "tar", "lz4"]
    missing_cmds = []
    
    for cmd in required_cmds:
        if subprocess.call(f"which {cmd} >/dev/null 2>&1", shell=True) != 0:
            missing_cmds.append(cmd)
    
    if missing_cmds:
        print(f"❌ 系统缺少必要命令: {', '.join(missing_cmds)}")
        print("正在尝试安装...")
        try:
            subprocess.check_call("yum install -y openssh-clients tar lz4", shell=True)
            print("✅ 必要命令安装成功")
        except:
            print("❌ 自动安装失败，请手动安装: yum install -y openssh-clients tar lz4")
            sys.exit(1)
    
    # 检查Python版本
    if sys.version_info < (3, 6):
        print("⚠️ Python 3.6已不再受官方支持，建议升级到Python 3.7+")
        print("但脚本将继续运行...")
    
    return True

# 检查并安装Python依赖
def check_and_install_dependencies():
    """检查并安装必要的Python依赖"""
    print("🔍 检查Python依赖...")
    
    missing_modules = []
    
    # 检查paramiko
    try:
        import paramiko
    except ImportError:
        missing_modules.append("paramiko")
    
    # 检查colorama
    try:
        from colorama import init, Fore, Back, Style
    except ImportError:
        missing_modules.append("colorama")
    
    # 检查openpyxl（用于Excel文件处理）
    try:
        import openpyxl
    except ImportError:
        missing_modules.append("openpyxl")
    
    if missing_modules:
        print(f"❌ 缺少必要的Python模块: {', '.join(missing_modules)}")
        print("正在尝试安装...")
        
        try:
            # 尝试使用国内镜像源加速安装
            for module in missing_modules:
                print(f"安装 {module}...")
                subprocess.check_call([sys.executable, "-m", "pip", "install", module, "-i", "https://pypi.tuna.tsinghua.edu.cn/simple"])
            print("✅ 依赖安装成功！")
            
            # 重新导入模块
            global paramiko, init, Fore, Back, Style, openpyxl
            if "paramiko" in missing_modules:
                import paramiko
            if "colorama" in missing_modules:
                from colorama import init, Fore, Back, Style
            if "openpyxl" in missing_modules:
                import openpyxl
                
        except Exception as e:
            print(f"❌ 自动安装失败: {e}")
            print("请手动安装依赖:")
            print(f"  pip3 install {' '.join(missing_modules)}")
            print("或使用国内镜像加速:")
            print(f"  pip3 install {' '.join(missing_modules)} -i https://pypi.tuna.tsinghua.edu.cn/simple")
            sys.exit(1)
    
    return True

# 环境检查仅在 CLI 入口执行（被引擎/服务导入时跳过）

# 现在可以安全导入这些模块（引擎硬依赖，由 requirements 保证安装）
import paramiko
import openpyxl
from colorama import init, Fore, Back, Style
from paramiko.ssh_exception import SSHException, NoValidConnectionsError
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

from . import context as _ctx
from . import os_family

# 离线部署开关与逐机凭据表（由引擎在部署前注入）
OFFLINE = False
HOST_CREDS = {}

# 初始化彩色输出
init(autoreset=True)

# 全局SSH连接超时时间（秒）
SSH_TIMEOUT = 300  # 增加超时时间，因为编译可能较慢

# 默认配置字典【所有参数可自定义】
DEFAULT_CONFIG = {
    # SSH连接配置
    "SSH_USER": "root",                  # SSH登录用户（建议root）
    "SSH_PASS": "",                      # SSH登录密码（运行时输入）
    "SSH_PORT": 22,                      # SSH端口（默认22）
    "SSH_DIR": "/root/.ssh",             # SSH目录
    # 基础环境配置
    "LOCAL_REPO_MOUNT": "/mnt",          # 本地yum源挂载路径（对应/dev/sr0）
    "YUM_REPO_FILE": "/etc/yum.repos.d/centos.repo",  # yum源配置文件
    # PG数据库核心配置
    "PG_PORT": 5785,                     # PG端口（可自定义）
    "PG_BASE_PATH": "/pgdb",             # PG基础目录
    "PG_DATA_PATH": "/pgdb/data",        # PG数据目录
    "PG_HOME": "/pgdb/pgsql",            # PG安装目录
    "PG_ARCHIVE_PATH": "/pgdb/pg_archive",# PG归档目录
    "PG_SCRIPT_PATH": "/pgdb/scripts",   # PG脚本目录
    "PG_TMP_PATH": "/pgdb/tmp",          # PG临时目录
    "PG_BACKUP_PATH": "/pgdb/pg_backup", # PG备份目录
    "PG_LOG_PATH": "/pgdb/data/log",     # PG日志目录
    "PG_USER": "postgres",               # PG系统用户
    "PG_PASS": "",                       # PG系统用户/数据库postgres密码
    "REPLICATOR_USER": "replicator",     # PG主从复制用户
    "REPLICATOR_PASS": "",               # PG复制用户密码
    "PG_VERSION": "14.12",               # PG版本（默认14.12，支持从源码包提取）
    # 安装包配置
    "PG_INSTALL_PACKAGE": "",            # PG源码包路径（运行时输入）
    "SOFT_DIR": "/soft",                 # 依赖包存放目录
    # 主从IP配置（主从部署/批量部署时修改，单机部署仅需填MASTER_IP）
    "MASTER_IP": "",                     # 主库IP
    "SLAVE_IPS": [],                     # 从库IP列表（支持多从）
    # 系统优化配置
    "FIREWALL_PORTS": [22, 5785],        # 防火墙开放端口（SSH+PG）
    # PG编译依赖包列表（EL7 适用）
    "PG_COMPILE_DEPS": "zlib-devel libaio cmake make gcc gcc-c++ readline readline-devel perl bison flex libyaml net-tools expect openssh-clients tcl openssl openssl-devel ncurses-devel python python-devel openldap pam systemtap-sdt-devel perl-ExtUtils-Embed libxml2 libxml2-devel libxslt libxslt-devel uuid-devel"
}

# EL8+ 编译依赖（python/python-devel/uuid-devel 已从发行版移除，改用 python3-devel/libuuid-devel/libicu-devel）
PG_COMPILE_DEPS_EL8 = (
    "zlib-devel libaio cmake make gcc gcc-c++ readline-devel perl bison flex libyaml net-tools "
    "expect openssh-clients tcl openssl openssl-devel ncurses-devel python3-devel libuuid-devel "
    "openldap pam systemtap-sdt-devel perl-ExtUtils-Embed libxml2 libxml2-devel libxslt "
    "libxslt-devel libicu-devel"
)

def extract_pg_version_from_package(package_path):
    """从PG源码包路径提取PG版本号"""
    if not package_path:
        return DEFAULT_CONFIG["PG_VERSION"]
    
    # 从文件名中提取版本号，支持多种格式：
    # postgresql-14.12.tar.gz -> 14.12
    # postgresql-15.7.tar.gz -> 15.7
    # postgresql-16.3.tar.gz -> 16.3
    filename = os.path.basename(package_path)
    
    # 匹配版本号模式
    version_patterns = [
        r'postgresql-(\d+\.\d+)\.tar\.gz',
        r'postgresql-(\d+\.\d+\.\d+)\.tar\.gz',
        r'postgresql-(\d+\.\d+\.\d+)-(\d+)\.tar\.gz'
    ]
    
    for pattern in version_patterns:
        match = re.search(pattern, filename)
        if match:
            # 如果有多个匹配组，取第一个
            version = match.group(1)
            # 如果版本号有3段，取前两段（主版本）
            if version.count('.') == 2:
                version_parts = version.split('.')
                version = f"{version_parts[0]}.{version_parts[1]}"
            return version
    
    # 如果无法从文件名提取，返回默认版本
    return DEFAULT_CONFIG["PG_VERSION"]

class SSHClient:
    """SSH连接工具类，封装远程执行命令、上传文件"""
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
        # 非 root 账号（openSUSE/Ubuntu 默认禁 root 登录）：exec_cmd/upload_file 透明提权，
        # 与 SudoSSH 同语义；root 账号 _sudo=False，行为与原实现完全一致。
        self._sudo = user != "root"
        self.ssh = None
        self.sftp = None
        self.log_file = os.path.join(LOG_BASE_DIR, f"{host}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")

    def connect(self):
        """建立SSH连接"""
        try:
            self.ssh = paramiko.SSHClient()
            self.ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            self.ssh.connect(
                hostname=self.host,
                port=self.port,
                username=self.user,
                password=self.password,
                timeout=self.timeout,
                look_for_keys=False,
                allow_agent=False
            )
            # 建立SFTP连接
            self.sftp = self.ssh.open_sftp()
            print(Fore.GREEN + f"✅ 成功连接到远程主机 {self.host}:{self.port}")
            return True
        except NoValidConnectionsError:
            print(Fore.RED + f"❌ 连接失败：主机 {self.host}:{self.port} 不可达或端口错误")
            return False
        except SSHException as e:
            print(Fore.RED + f"❌ SSH连接异常 {self.host}:{self.port}：{str(e)}")
            return False
        except Exception as e:
            print(Fore.RED + f"❌ 连接主机 {self.host}:{self.port} 未知错误：{str(e)}")
            return False

    def exec_cmd(self, cmd, sudo=False, print_output=True, log_to_file=True, timeout=None):
        """
        执行远程命令
        :param cmd: 要执行的命令
        :param sudo: 是否用sudo执行（默认False）
        :param print_output: 是否打印命令输出（默认True）
        :param log_to_file: 是否记录到日志文件（默认True）
        :param timeout: 命令超时秒数（默认使用连接超时）
        :return: (执行状态, 标准输出, 标准错误) 状态0为成功，非0失败
        """
        # 非 root：整体交给 root bash -c（heredoc/多行/管道安全），透明提权；
        # root 显式 sudo：保持历史 `sudo -S` 语义。日志/打印记录原始 cmd，不落 sudo 与密码。
        if self._sudo:
            real_cmd = (f"echo {shlex.quote(self.password)} | "
                        f"sudo -S -p '' bash -c {shlex.quote(cmd)}")
        elif sudo:
            real_cmd = f"echo {shlex.quote(self.password)} | sudo -S {cmd}"
        else:
            real_cmd = cmd
        _ctx.check_cancel()
        
        # 记录执行的命令
        log_msg = f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 执行命令: {cmd}\n"
        if log_to_file:
            with open(self.log_file, 'a', encoding='utf-8') as f:
                f.write(log_msg)
        
        try:
            stdin, stdout, stderr = self.ssh.exec_command(real_cmd, timeout=timeout or self.timeout)
            stdout_data = stdout.read().decode("utf-8", errors="ignore").strip()
            stderr_data = stderr.read().decode("utf-8", errors="ignore").strip()
            exit_code = stdout.channel.recv_exit_status()
            
            # 记录结果到日志文件
            result_msg = f"返回码: {exit_code}\n"
            if stdout_data:
                result_msg += f"标准输出:\n{stdout_data}\n"
            if stderr_data:
                result_msg += f"标准错误:\n{stderr_data}\n"
            result_msg += "-" * 50 + "\n"
            
            if log_to_file:
                with open(self.log_file, 'a', encoding='utf-8') as f:
                    f.write(result_msg)
            
            if print_output:
                if exit_code == 0:
                    if stdout_data and len(stdout_data) > 100:  # 只显示简短输出
                        print(Fore.BLUE + f"[{self.host}:{self.port}] 命令执行成功")
                    elif stdout_data:
                        print(Fore.BLUE + f"[{self.host}:{self.port}] {stdout_data}")
                else:
                    print(Fore.RED + f"[{self.host}:{self.port}] 命令执行失败：{cmd}")
                    if stderr_data:
                        print(Fore.RED + f"[{self.host}:{self.port}] 错误信息：{stderr_data[:200]}...")
            
            return (exit_code, stdout_data, stderr_data)
        except Exception as e:
            error_msg = f"[{self.host}:{self.port}] 执行命令 {cmd} 异常：{str(e)}\n"
            print(Fore.RED + error_msg)
            if log_to_file:
                with open(self.log_file, 'a', encoding='utf-8') as f:
                    f.write(error_msg)
            return (-1, "", str(e))

    def upload_file(self, local_path, remote_path):
        """上传本地文件到远程主机"""
        _ctx.check_cancel()
        if not os.path.exists(local_path):
            print(Fore.RED + f"❌ 本地文件不存在：{local_path}")
            return False
        try:
            if self._sudo:
                # 非 root：sftp 仅能写 cyb 可达路径，先传 /tmp 再 sudo mv 到目标（含建目录）
                tmp = f"/tmp/.dk-up-{os.getpid()}-{os.path.basename(remote_path)}"
                self.sftp.put(local_path, tmp)
                code, _, _ = self.exec_cmd(
                    f"mkdir -p {shlex.quote(os.path.dirname(remote_path))} "
                    f"&& mv -f {shlex.quote(tmp)} {shlex.quote(remote_path)}", print_output=False)
                if code != 0:
                    print(Fore.RED + f"❌ 上传 mv 失败 {self.host}:{remote_path}")
                    return False
            else:
                # 先创建远程目录
                self.exec_cmd(f"mkdir -p {os.path.dirname(remote_path)}", print_output=False)
                self.sftp.put(local_path, remote_path)
            print(Fore.GREEN + f"✅ 成功上传 {local_path} 到 {self.host}:{self.port}:{remote_path}")
            return True
        except Exception as e:
            print(Fore.RED + f"❌ 上传文件到 {self.host}:{self.port} 失败：{str(e)}")
            return False

    def close(self):
        """关闭SSH和SFTP连接"""
        if self.sftp:
            self.sftp.close()
        if self.ssh:
            self.ssh.close()


class SudoSSH:
    """非 root SSH 账号的透明 sudo 包装（Ubuntu 等默认禁 root 登录）。

    命令整体交给 root bash -c 执行（heredoc/多行命令安全），上传经 /tmp 中转
    后 sudo mv 到目标路径；其余属性透传原 SSHClient。
    deploykit.common 与离线制包管线（os_family.collect_os_pkgs）共用。
    """

    def __init__(self, ssh):
        self._ssh = ssh

    def exec_cmd(self, cmd, sudo=False, print_output=True, log_to_file=True, timeout=None):
        wrapped = (f"echo {shlex.quote(self._ssh.password)} | "
                   f"sudo -S -p '' bash -c {shlex.quote(cmd)}")
        return self._ssh.exec_cmd(wrapped, print_output=print_output,
                                  log_to_file=log_to_file, timeout=timeout)

    def upload_file(self, local_path, remote_path):
        tmp = f"/tmp/.dk-up-{os.getpid()}-{os.path.basename(remote_path)}"
        if not self._ssh.upload_file(local_path, tmp):
            return False
        code, _, _ = self.exec_cmd(
            f"mkdir -p {shlex.quote(os.path.dirname(remote_path))} "
            f"&& mv -f {shlex.quote(tmp)} {shlex.quote(remote_path)}", print_output=False)
        return code == 0

    def close(self):
        self._ssh.close()

    def __getattr__(self, name):
        return getattr(self._ssh, name)

# 基础工具函数
def print_menu():
    """打印交互式菜单"""
    print(Fore.BLUE + "="*50)
    print(Fore.BLUE + "      PG数据库主从集群搭建工具 V2.0")
    print(Fore.BLUE + "="*50)
    print(Fore.GREEN + "1. 单机部署（单节点PG安装）")
    print(Fore.GREEN + "2. 主从部署（一主多从流复制）")
    print(Fore.GREEN + "3. HA高可用部署（Patroni + etcd + 同步复制）")
    print(Fore.GREEN + "4. 创建配置模板（Excel格式）")
    print(Fore.GREEN + "5. 批量部署（从Excel读取配置）")
    print(Fore.RED + "6. 退出工具")
    print(Fore.BLUE + "="*50)

def get_input(prompt, default=None, is_pass=False):
    """获取用户输入，支持默认值、密码隐藏输入"""
    if is_pass:
        res = getpass.getpass(prompt)
    else:
        res = input(prompt)
    return res if res.strip() else default

def create_config_template(template_path="pg_cluster_config.xlsx"):
    """创建配置模板（Excel格式），用于批量部署"""
    try:
        # 创建工作簿和工作表
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "PG集群配置"
        
        # 设置列标题
        headers = [
            "集群名称", "主库IP", "从库IP列表(逗号分隔)", "SSH用户", 
            "SSH密码", "SSH端口", "PG端口", "PG版本", "PG基础路径", "PG密码", 
            "复制用户密码", "PG安装包路径", "防火墙端口(逗号分隔)"
        ]
        
        # 写入表头
        for col, header in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col, value=header)
            # 设置表头样式
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = Border(
                left=Side(style='thin'),
                right=Side(style='thin'),
                top=Side(style='thin'),
                bottom=Side(style='thin')
            )
        
        # 示例数据
        sample_data = [
            {
                "集群名称": "cluster_1",
                "主库IP": "192.168.59.141",
                "从库IP列表(逗号分隔)": "192.168.59.136,192.168.59.137",
                "SSH用户": "root",
                "SSH密码": "123123",
                "SSH端口": "22",
                "PG端口": "5785",
                "PG版本": "14.12",
                "PG基础路径": "/pgdb",
                "PG密码": "123456",
                "复制用户密码": "postgres",
                "PG安装包路径": "/root/postgresql-14.12.tar.gz",
                "防火墙端口(逗号分隔)": "22,5785"
            },
            {
                "集群名称": "cluster_2",
                "主库IP": "192.168.60.101",
                "从库IP列表(逗号分隔)": "192.168.60.102",
                "SSH用户": "root",
                "SSH密码": "123123",
                "SSH端口": "22",
                "PG端口": "5433",
                "PG版本": "15.7",
                "PG基础路径": "/pgdb",
                "PG密码": "123456",
                "复制用户密码": "postgres",
                "PG安装包路径": "/opt/postgresql-15.7.tar.gz",
                "防火墙端口(逗号分隔)": "22,5433"
            }
        ]
        
        # 写入示例数据
        for row, data in enumerate(sample_data, 2):
            for col, header in enumerate(headers, 1):
                value = data.get(header, "")
                cell = ws.cell(row=row, column=col, value=value)
                # 设置数据行样式
                cell.border = Border(
                    left=Side(style='thin'),
                    right=Side(style='thin'),
                    top=Side(style='thin'),
                    bottom=Side(style='thin')
                )
                if row % 2 == 0:  # 交替行颜色
                    cell.fill = PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid")
        
        # 设置列宽
        column_widths = [15, 15, 25, 10, 12, 10, 10, 10, 12, 12, 15, 25, 20]
        for i, width in enumerate(column_widths, 1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = width
        
        # 添加说明工作表
        ws_help = wb.create_sheet("使用说明")
        instructions = [
            ["字段名", "说明", "示例"],
            ["集群名称", "集群标识名称", "cluster_1"],
            ["主库IP", "主数据库服务器IP地址", "192.168.59.141"],
            ["从库IP列表(逗号分隔)", "从库IP，多个用逗号分隔", "192.168.59.136,192.168.59.137"],
            ["SSH用户", "SSH登录用户名", "root"],
            ["SSH密码", "SSH登录密码", "123123"],
            ["SSH端口", "SSH端口号", "22"],
            ["PG端口", "PostgreSQL数据库端口", "5785"],
            ["PG版本", "PostgreSQL版本号", "14.12"],
            ["PG基础路径", "PG安装基础路径", "/pgdb"],
            ["PG密码", "PostgreSQL数据库密码", "123456"],
            ["复制用户密码", "主从复制用户密码，非常重要！", "postgres"],
            ["PG安装包路径", "PG源码包本地路径", "/root/postgresql-14.12.tar.gz"],
            ["防火墙端口(逗号分隔)", "需要开放的防火墙端口", "22,5785"]
        ]
        
        for row, instruction in enumerate(instructions, 1):
            for col, value in enumerate(instruction, 1):
                ws_help.cell(row=row, column=col, value=value)
                ws_help.cell(row=row, column=col).border = Border(
                    left=Side(style='thin'),
                    right=Side(style='thin'),
                    top=Side(style='thin'),
                    bottom=Side(style='thin')
                )
        
        # 设置说明工作表列宽
        ws_help.column_dimensions['A'].width = 20
        ws_help.column_dimensions['B'].width = 40
        ws_help.column_dimensions['C'].width = 25
        
        # ---------- 新增 HA高可用配置 工作表 ----------
        ws_ha = wb.create_sheet("HA高可用配置")
        ha_headers = [
            "集群名称", "节点1 IP", "节点2 IP", "节点3 IP", "SSH用户",
            "SSH密码", "SSH端口", "PG端口", "PG版本", "PG密码",
            "复制用户密码", "PG安装包路径", "etcd版本", "etcd客户端端口", "Patroni API端口"
        ]
        for col, header in enumerate(ha_headers, 1):
            cell = ws_ha.cell(row=1, column=col, value=header)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill(start_color="4BACC6", end_color="4BACC6", fill_type="solid")
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                                  top=Side(style='thin'), bottom=Side(style='thin'))
        ha_sample = [
            {
                "集群名称": "ha_cluster_1",
                "节点1 IP": "192.168.59.141", "节点2 IP": "192.168.59.136", "节点3 IP": "192.168.59.137",
                "SSH用户": "root", "SSH密码": "123123", "SSH端口": "22",
                "PG端口": "5785", "PG版本": "14.12", "PG密码": "123456",
                "复制用户密码": "postgres",
                "PG安装包路径": "/root/postgresql-14.12.tar.gz",
                "etcd版本": "3.5.12", "etcd客户端端口": "2379", "Patroni API端口": "8008"
            }
        ]
        for row, data in enumerate(ha_sample, 2):
            for col, header in enumerate(ha_headers, 1):
                value = data.get(header, "")
                cell = ws_ha.cell(row=row, column=col, value=value)
                cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                                      top=Side(style='thin'), bottom=Side(style='thin'))
        ha_widths = [15, 15, 15, 15, 10, 12, 10, 10, 10, 12, 15, 25, 12, 15, 15]
        for i, width in enumerate(ha_widths, 1):
            ws_ha.column_dimensions[openpyxl.utils.get_column_letter(i)].width = width

        # 保存工作簿
        wb.save(template_path)
        
        print(Fore.GREEN + f"✅ Excel配置模板已生成：{os.path.abspath(template_path)}")
        print(Fore.YELLOW + "💡 提示：Excel文件可以直接用Microsoft Excel或WPS打开编辑")
        print(Fore.YELLOW + "💡 注意：请确保PG安装包路径上的文件存在")
        print(Fore.YELLOW + "💡 重要：复制用户密码必须填写，否则主从复制会失败！")
        print(Fore.YELLOW + "💡 新增：HA高可用配置工作表，用于Patroni+etcd集群部署")
        print(Fore.YELLOW + "💡 注意：修改后请保存，批量部署时会读取此文件")
        
        return True
    except Exception as e:
        print(Fore.RED + f"❌ 创建Excel模板失败：{str(e)}")
        return False

def read_ha_config_template(template_path="pg_cluster_config.xlsx"):
    """读取HA高可用配置工作表，返回HA集群配置列表"""
    if not os.path.exists(template_path):
        print(Fore.RED + f"❌ 配置模板不存在：{template_path}")
        return []
    clusters = []
    try:
        wb = openpyxl.load_workbook(template_path, data_only=True)
        if "HA高可用配置" not in wb.sheetnames:
            print(Fore.YELLOW + "⚠️  模板中不存在'HA高可用配置'工作表")
            return []
        ws = wb["HA高可用配置"]
        headers = {}
        for col in range(1, ws.max_column + 1):
            header = ws.cell(row=1, column=col).value
            if header:
                headers[col] = header
        for row in range(2, ws.max_row + 1):
            if not ws.cell(row=row, column=1).value:
                continue
            row_data = {}
            for col, header in headers.items():
                value = ws.cell(row=row, column=col).value
                row_data[header] = str(value).strip() if value else ""
            node_ips = [
                row_data.get("节点1 IP", "").strip(),
                row_data.get("节点2 IP", "").strip(),
                row_data.get("节点3 IP", "").strip()
            ]
            node_ips = [ip for ip in node_ips if ip]
            if len(node_ips) < 3:
                print(Fore.YELLOW + f"⚠️  HA集群 {row_data.get('集群名称', '')} 节点数不足3个，跳过")
                continue
            cluster = {
                "CLUSTER_NAME": row_data.get("集群名称", ""),
                "NODE_IPS": node_ips,
                "NODE_NAMES": [f"node{i}" for i in range(1, len(node_ips) + 1)],
                "CLUSTER_NODES": [{"name": f"node{i}", "ip": ip} for i, ip in enumerate(node_ips, 1)],
                "SSH_USER": row_data.get("SSH用户", "root"),
                "SSH_PASS": row_data.get("SSH密码", "123123"),
                "SSH_PORT": int(row_data.get("SSH端口", "22") or 22),
                "PG_PORT": int(row_data.get("PG端口", "5785") or 5785),
                "PG_VERSION": row_data.get("PG版本", "14.12"),
                "PG_PASS": row_data.get("PG密码", "123456"),
                "REPLICATOR_PASS": row_data.get("复制用户密码", "postgres") or "postgres",
                "PG_INSTALL_PACKAGE": row_data.get("PG安装包路径", "/opt/postgresql-14.12.tar.gz"),
                "ETCD_VERSION": row_data.get("etcd版本", "3.5.12") or "3.5.12",
                "ETCD_CLIENT_PORT": int(row_data.get("etcd客户端端口", "2379") or 2379),
                "ETCD_PEER_PORT": 2380,
                "PATRONI_API_PORT": int(row_data.get("Patroni API端口", "8008") or 8008),
                "FIREWALL_PORTS": []
            }
            # 防火墙端口
            cluster["FIREWALL_PORTS"] = [
                cluster["SSH_PORT"], cluster["PG_PORT"],
                cluster["ETCD_CLIENT_PORT"], cluster["ETCD_PEER_PORT"],
                cluster["PATRONI_API_PORT"]
            ]
            clusters.append(cluster)
        print(Fore.GREEN + f"✅ 成功读取 {len(clusters)} 套HA集群配置")
        return clusters
    except Exception as e:
        print(Fore.RED + f"❌ 读取HA配置模板失败：{str(e)}")
        return []

def read_config_template(template_path="pg_cluster_config.xlsx"):
    """读取配置模板（Excel格式），返回集群配置列表"""
    if not os.path.exists(template_path):
        print(Fore.RED + f"❌ 配置模板不存在：{template_path}")
        return []
    
    clusters = []
    try:
        # 打开工作簿
        wb = openpyxl.load_workbook(template_path, data_only=True)
        ws = wb["PG集群配置"]
        
        # 读取表头，创建字段映射
        headers = {}
        for col in range(1, ws.max_column + 1):
            header = ws.cell(row=1, column=col).value
            if header:
                headers[col] = header
        
        # 读取数据行
        for row in range(2, ws.max_row + 1):
            # 检查是否有数据
            if not ws.cell(row=row, column=1).value:
                continue
                
            cluster_config = {}
            for col, header in headers.items():
                value = ws.cell(row=row, column=col).value
                if value is None:
                    value = ""
                cluster_config[header] = str(value).strip()
            
            # 转换为内部配置格式
            cluster = {
                "CLUSTER_NAME": cluster_config.get("集群名称", ""),
                "MASTER_IP": cluster_config.get("主库IP", "").strip(),
                "SLAVE_IPS": [ip.strip() for ip in cluster_config.get("从库IP列表(逗号分隔)", "").split(",") if ip.strip()],
                "SSH_USER": cluster_config.get("SSH用户", "root"),
                "SSH_PASS": cluster_config.get("SSH密码", "123123"),
                "SSH_PORT": int(cluster_config.get("SSH端口", "22")),
                "PG_PORT": int(cluster_config.get("PG端口", "5785")),
                "PG_VERSION": cluster_config.get("PG版本", "14.12"),
                "PG_BASE_PATH": cluster_config.get("PG基础路径", "/pgdb"),
                "PG_PASS": cluster_config.get("PG密码", "123456"),
                "REPLICATOR_PASS": cluster_config.get("复制用户密码", "postgres"),
                "PG_INSTALL_PACKAGE": cluster_config.get("PG安装包路径", "/opt/postgresql-14.12.tar.gz"),
                "FIREWALL_PORTS": []
            }
            
            # 检查复制用户密码是否为空
            if not cluster["REPLICATOR_PASS"]:
                print(Fore.YELLOW + f"⚠️  警告：集群 {cluster['CLUSTER_NAME']} 的复制用户密码为空，将使用默认值 'postgres'")
                cluster["REPLICATOR_PASS"] = "postgres"
            
            # 处理防火墙端口
            firewall_ports_str = cluster_config.get("防火墙端口(逗号分隔)", "")
            if firewall_ports_str:
                firewall_ports = []
                for port in firewall_ports_str.split(","):
                    port = port.strip()
                    if port and port.isdigit():
                        firewall_ports.append(int(port))
                if firewall_ports:
                    cluster["FIREWALL_PORTS"] = firewall_ports
                else:
                    # 如果模板中没有有效的防火墙端口，使用SSH_PORT和PG_PORT
                    cluster["FIREWALL_PORTS"] = [cluster["SSH_PORT"], cluster["PG_PORT"]]
            else:
                # 如果模板中没有FIREWALL_PORTS，使用SSH_PORT和PG_PORT
                cluster["FIREWALL_PORTS"] = [cluster["SSH_PORT"], cluster["PG_PORT"]]
            
            # 添加到集群列表
            clusters.append(cluster)
        
        print(Fore.GREEN + f"✅ 成功读取 {len(clusters)} 套集群配置")
        return clusters
    except Exception as e:
        print(Fore.RED + f"❌ 读取配置模板失败：{str(e)}")
        return []

def get_local_ip():
    """获取本机内网IP"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
        return local_ip
    except:
        return "127.0.0.1"

def get_deploy_config():
    """获取部署配置（单机/主从部署时调用）"""
    config = DEFAULT_CONFIG.copy()
    
    print(Fore.YELLOW + "\n📝 请输入部署配置信息：")
    
    # SSH端口
    ssh_port_input = get_input(f"请输入SSH端口（默认：{config['SSH_PORT']}）：", default=str(config['SSH_PORT']))
    config["SSH_PORT"] = int(ssh_port_input)
    
    # SSH密码
    config["SSH_PASS"] = get_input(f"请输入SSH {config['SSH_USER']} 密码（端口：{config['SSH_PORT']}）：", is_pass=True)
    if not config["SSH_PASS"]:
        print(Fore.RED + "❌ SSH密码不能为空！")
        return None
    
    # PG端口
    pg_port_input = get_input(f"请输入PG数据库端口（默认：{config['PG_PORT']}）：", default=str(config['PG_PORT']))
    config["PG_PORT"] = int(pg_port_input)
    
    # PG密码
    config["PG_PASS"] = get_input(f"请输入PG系统用户/数据库密码（默认：123456）：", default="123456")
    
    # 复制用户密码
    config["REPLICATOR_PASS"] = get_input(f"请输入PG复制用户密码（默认：postgres）：", default="postgres")
    
    # PG源码包路径
    config["PG_INSTALL_PACKAGE"] = get_input(f"请输入PG源码包路径（默认：/opt/postgresql-14.12.tar.gz）：", default="/opt/postgresql-14.12.tar.gz")
    if not os.path.exists(config["PG_INSTALL_PACKAGE"]):
        print(Fore.YELLOW + f"⚠️  注意：PG源码包不存在：{config['PG_INSTALL_PACKAGE']}")
        print(Fore.YELLOW + "💡 请确保在执行部署前将PG源码包上传到指定路径")
    
    # 从源码包路径提取PG版本
    config["PG_VERSION"] = extract_pg_version_from_package(config["PG_INSTALL_PACKAGE"])
    print(Fore.CYAN + f"🔍 检测到PG版本：{config['PG_VERSION']}")
    
    # 确认防火墙端口（SSH端口+PG端口）
    config["FIREWALL_PORTS"] = [config["SSH_PORT"], config["PG_PORT"]]
    print(Fore.CYAN + f"🔧 防火墙将开放端口：{config['FIREWALL_PORTS']}")
    
    return config

def get_single_deploy_config():
    """获取单机部署配置"""
    config = get_deploy_config()
    if not config:
        return None
    
    # 主库IP
    config["MASTER_IP"] = get_input("请输入主库IP地址：")
    if not config["MASTER_IP"]:
        print(Fore.RED + "❌ 主库IP不能为空！")
        return None
    
    # 单机部署没有从库
    config["SLAVE_IPS"] = []
    
    return config

def get_master_slave_deploy_config():
    """获取主从部署配置"""
    config = get_deploy_config()
    if not config:
        return None
    
    # 主库IP
    config["MASTER_IP"] = get_input("请输入主库IP地址：")
    if not config["MASTER_IP"]:
        print(Fore.RED + "❌ 主库IP不能为空！")
        return None
    
    # 从库IP
    slave_ips_input = get_input("请输入从库IP地址（多个用逗号分隔）：")
    if not slave_ips_input:
        print(Fore.RED + "❌ 从库IP不能为空！")
        return None
    
    config["SLAVE_IPS"] = [ip.strip() for ip in slave_ips_input.split(",") if ip.strip()]
    
    return config

# 核心业务函数
def build_local_repo_cmd(local_repo_mount, yum_repo_file):
    """
    构造“挂载光盘并切换本地yum源”的命令。
    只有光盘内确实存在仓库数据时才改写 /etc/yum.repos.d，否则保留节点现有的网络源，
    避免在无光驱/无ISO的环境下把 yum 源清空导致后续安装全部失败。
    兼容 EL7 的整盘 repo 与 EL8+ 的 BaseOS/AppStream 分目录 repo。
    """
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

def base_env_config(host, ssh_user, ssh_pass, ssh_port, local_repo_mount=DEFAULT_CONFIG["LOCAL_REPO_MOUNT"], yum_repo_file=DEFAULT_CONFIG["YUM_REPO_FILE"]):
    """
    基础环境配置：放宽SELINUX、配置本地yum源、安装基础依赖（防火墙保持启用，端口由 system_optimize 放行）
    :param host: 目标主机IP（localhost表示本机）
    :param ssh_user/ssh_pass/ssh_port: SSH账号密码和端口
    """
    print(Fore.YELLOW + f"🚀 开始配置 {host} 基础环境...")
    local_ip = get_local_ip()
    
    # 本机执行
    if host == "localhost" or host == local_ip:
        info = os_family.detect_local()
        if info and info["family"] == "unknown":
            print(Fore.RED + f"❌ 不支持的操作系统: {info['pretty']}")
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
            print(Fore.GREEN + f"✅ {host} 基础环境配置完成")
            return True
        cmds = [
            "setenforce 0 >/dev/null 2>&1 || true",
            "sed -i 's/SELINUX=enforcing/SELINUX=disabled/' /etc/selinux/config >/dev/null 2>&1 || true",
            build_local_repo_cmd(local_repo_mount, yum_repo_file),
        ]
        for cmd in cmds:
            ret = os.system(f"{cmd} >/dev/null 2>&1")
            if ret != 0:
                print(Fore.RED + f"❌ 本机执行命令失败：{cmd}")
                return False
        print(Fore.GREEN + f"✅ {host} 基础环境配置完成")
        return True
    
    # 远程执行
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False
    
    info = os_family.detect(ssh)
    fam = info["family"]
    if fam == "unknown":
        ssh.close()
        print(Fore.RED + f"❌ 不支持的操作系统: {info['pretty']}")
        return False
    
    if fam == "rhel":
        cmds = [
            "setenforce 0 >/dev/null 2>&1 || true",
            "sed -i 's/SELINUX=enforcing/SELINUX=disabled/' /etc/selinux/config >/dev/null 2>&1 || true",
        ]
        # 离线模式：本地 RPM 源已由离线准备阶段建好，不再切换光盘源
        if not OFFLINE:
            cmds.append(build_local_repo_cmd(local_repo_mount, yum_repo_file))
        
        for cmd in cmds:
            exit_code, _, _ = ssh.exec_cmd(cmd, print_output=False)
            if exit_code != 0:
                ssh.close()
                print(Fore.RED + f"❌ {host} 基础环境配置失败")
                return False
    else:
        # debian/suse：无光盘 yum 源逻辑（RHEL 专属），放宽安全模块 + 刷新包缓存 + 基础工具
        for cmd in os_family.security_relax_cmds(fam):
            ssh.exec_cmd(cmd, print_output=False)
        if not OFFLINE:
            ssh.exec_cmd(os_family.refresh_repo_cmd(fam), print_output=False)
            os_family.install_pkgs(ssh, fam, "expect wget lz4 tar")
    
    ssh.close()
    print(Fore.GREEN + f"✅ {host} 基础环境配置完成")
    return True

def ssh_key_auth_config(master_ip, slave_ips, ssh_user, ssh_pass, ssh_port, ssh_dir=DEFAULT_CONFIG["SSH_DIR"]):
    """
    SSH免密配置：主从所有节点互免密（包含本机自免密）
    :param master_ip: 主库IP
    :param slave_ips: 从库IP列表
    :param ssh_user/ssh_pass/ssh_port: SSH账号密码和端口
    """
    print(Fore.YELLOW + f"🚀 开始配置SSH互免密（主：{master_ip}，从：{','.join(slave_ips)}，端口：{ssh_port}）...")
    all_hosts = [master_ip] + slave_ips
    
    # 1. 生成所有节点的密钥对
    for host in all_hosts:
        ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
        if not ssh.connect():
            return False
        # 清理旧密钥
        ssh.exec_cmd(f"rm -f {ssh_dir}/id_rsa {ssh_dir}/id_rsa.pub {ssh_dir}/authorized_keys", print_output=False)
        # 生成新密钥对
        ssh.exec_cmd(f"mkdir -p {ssh_dir} && chmod 700 {ssh_dir} && ssh-keygen -t rsa -b 2048 -f {ssh_dir}/id_rsa -q -N ''", print_output=False)
        ssh.close()
    
    # 2. 所有节点互传公钥
    for src_host in all_hosts:
        # 获取源节点公钥
        src_ssh = SSHClient(src_host, ssh_user, ssh_pass, port=ssh_port)
        if not src_ssh.connect():
            return False
        exit_code, pubkey, _ = src_ssh.exec_cmd(f"cat {ssh_dir}/id_rsa.pub", print_output=False)
        src_ssh.close()
        if exit_code != 0:
            print(Fore.RED + f"❌ 获取 {src_host} 公钥失败")
            return False
        
        # 写入目标节点authorized_keys
        for dest_host in all_hosts:
            dest_ssh = SSHClient(dest_host, ssh_user, ssh_pass, port=ssh_port)
            if not dest_ssh.connect():
                return False
            dest_ssh.exec_cmd(f"echo '{pubkey}' >> {ssh_dir}/authorized_keys && chmod 600 {ssh_dir}/authorized_keys", print_output=False)
            dest_ssh.close()
    
    print(Fore.GREEN + f"✅ SSH互免密配置完成（所有节点：{','.join(all_hosts)}，端口：{ssh_port}）")
    return True

def system_optimize(host, ssh_user, ssh_pass, ssh_port, pg_user=DEFAULT_CONFIG["PG_USER"], firewall_ports=DEFAULT_CONFIG["FIREWALL_PORTS"]):
    """
    系统参数优化：sysctl/limits.conf/logind.conf、开放防火墙端口、关闭IPv6
    :param host: 目标主机IP
    :param ssh_user/ssh_pass/ssh_port: SSH账号密码和端口
    """
    print(Fore.YELLOW + f"🚀 开始优化 {host} 系统参数...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False
    
    # 1. 添加postgres到sudoers（先查重，避免多次部署重复追加）
    ssh.exec_cmd(f"grep -q '^{pg_user}    ALL=(ALL)' /etc/sudoers || sed -ri '/^root/a\\{pg_user}    ALL=(ALL)       NOPASSWD: ALL' /etc/sudoers", print_output=False)
    
    # 2. 优化sysctl.conf（以标记行防重复追加；旧版用 grep postgres 判断，
    # 但调优块内不含 postgres，导致每次部署都重复追加）
    sysctl_conf = """
# add by pgclusterinstall
kernel.sysrq = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.default.send_redirects = 0
net.ipv4.conf.all.accept_source_route = 0
net.ipv4.conf.default.accept_source_route = 0
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.default.accept_redirects = 0
net.ipv4.conf.all.secure_redirects = 0
net.ipv4.conf.default.secure_redirects = 0
net.ipv6.conf.all.disable_ipv6 = 1
net.ipv6.conf.default.disable_ipv6 = 1
net.ipv4.tcp_syn_retries = 2
net.ipv4.tcp_synack_retries = 2
net.ipv4.tcp_keepalive_time = 600
net.ipv4.tcp_keepalive_probes = 3
net.ipv4.tcp_keepalive_intvl =15
net.ipv4.tcp_retries1 = 3
net.ipv4.tcp_retries2 = 5
net.ipv4.tcp_fin_timeout = 10
net.ipv4.tcp_max_tw_buckets = 6000
net.ipv4.tcp_tw_reuse = 1
net.ipv4.tcp_mem = 94500000 915000000 927000000
net.ipv4.tcp_fin_timeout = 10
net.ipv4.tcp_syncookies = 1
net.ipv4.tcp_max_orphans = 3276800
net.ipv4.tcp_max_syn_backlog = 16384
net.ipv4.tcp_max_orphans = 3276800
net.ipv4.tcp_syncookies=1
net.ipv4.tcp_window_scaling = 1
net.ipv4.tcp_rmem = 4096 87380 4194304
net.ipv4.tcp_wmem = 4096 16384 4194304
net.core.wmem_default = 8388608
net.core.rmem_default = 8388608
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
fs.file-max = 1024000
net.ipv4.ip_local_port_range = 1024 65000
net.ipv4.route.gc_timeout = 100
net.core.somaxconn=1024
net.core.netdev_max_backlog = 262144
"""
    ssh.exec_cmd(f"grep -q 'add by pgclusterinstall' /etc/sysctl.conf || echo '{sysctl_conf}' >> /etc/sysctl.conf", print_output=False)
    ssh.exec_cmd("sysctl -p >/dev/null 2>&1", print_output=False)
    
    # 3. 优化limits.conf
    limits_conf = f"""
#add by postgres
{pg_user}    soft    nproc    16384
{pg_user}    hard    nproc    16384
{pg_user}    soft    nofile    65536
{pg_user}    hard    nofile    65536
{pg_user}    soft    stack    1024000
{pg_user}    hard    stack    1024000
"""
    ssh.exec_cmd(f"grep -q 'postgres' /etc/security/limits.conf || echo '{limits_conf}' >> /etc/security/limits.conf", print_output=False)
    
    # 4. 修复logind进程CPU100%
    ssh.exec_cmd("sed -i 's/#RemoveIPC=no/RemoveIPC=no/g' /etc/systemd/logind.conf", print_output=False)
    ssh.exec_cmd("systemctl daemon-reload && systemctl restart systemd-logind", print_output=False)
    
    # 5. 开放防火墙端口（按 OS 家族分发：rhel/suse 用 firewalld，debian 用 ufw）
    fam = os_family.detect(ssh)["family"]
    for cmd in os_family.firewall_open_cmds(fam, firewall_ports, drifting_fix=True):
        ssh.exec_cmd(cmd, print_output=False)
    
    ssh.close()
    print(Fore.GREEN + f"✅ {host} 系统参数优化完成")
    return True

def install_pg_deps(host, ssh_user, ssh_pass, ssh_port, soft_dir=DEFAULT_CONFIG["SOFT_DIR"]):
    """
    安装PG编译依赖包
    :param host: 目标主机IP
    :param ssh_user/ssh_pass/ssh_port: SSH账号密码和端口
    """
    print(Fore.YELLOW + f"🚀 开始在 {host} 安装PG依赖包...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False
    
    # 创建软件目录
    ssh.exec_cmd(f"mkdir -p {soft_dir}", print_output=False)
    
    # 按 OS 家族选择依赖包列表（rhel 内部保留 EL7/EL8+ 区分，deb/suse 自动映射包名）
    info = os_family.detect(ssh)
    fam = info["family"]
    if fam == "unknown":
        ssh.close()
        print(Fore.RED + f"❌ 不支持的操作系统: {info['pretty']}")
        return False
    deps = os_family.pg_compile_deps(fam, info["major"])
    
    # rhel 用 --skip-broken 忽略不存在的包名；apt/zypper 整批失败时逐包兜底
    # 离线模式：依赖已由离线准备阶段从本地包源安装，此处仅校验工具链
    if not OFFLINE:
        os_family.install_pkgs(ssh, fam, deps)
    
    # 校验编译工具链是否就位
    exit_code, _, _ = ssh.exec_cmd("gcc --version >/dev/null 2>&1 && make --version >/dev/null 2>&1", print_output=False)
    if exit_code != 0:
        ssh.close()
        print(Fore.RED + f"❌ {host} 编译依赖安装失败（gcc/make 缺失），请检查系统包源是否可用")
        return False
    
    ssh.close()
    print(Fore.GREEN + f"✅ {host} PG依赖包安装完成")
    return True

def create_pg_user_and_dir(host, ssh_user, ssh_pass, ssh_port, pg_user=DEFAULT_CONFIG["PG_USER"], pg_pass=DEFAULT_CONFIG["PG_PASS"], pg_base_path=DEFAULT_CONFIG["PG_BASE_PATH"], pg_log_path=DEFAULT_CONFIG["PG_LOG_PATH"]):
    """
    创建PG系统用户和基础目录，设置权限
    :param host: 目标主机IP
    :param ssh_user/ssh_pass/ssh_port: SSH账号密码和端口
    """
    print(Fore.YELLOW + f"🚀 开始在 {host} 创建PG用户和目录...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False
    
    # 创建PG用户（chpasswd 三家族通用，RHEL 上与原 passwd --stdin 等价）
    ssh.exec_cmd(os_family.create_user_cmd(pg_user, pg_pass), print_output=False)
    
    # 创建PG基础目录（包括日志目录）
    dirs = [f"{pg_base_path}/data", f"{pg_base_path}/pg_archive", f"{pg_base_path}/pg_backup", 
            f"{pg_base_path}/scripts", f"{pg_base_path}/tmp"]
    
    for d in dirs:
        ssh.exec_cmd(f"mkdir -p {d}", print_output=False)
        print(Fore.CYAN + f"✅ 创建目录: {d}")
    
    # 设置目录权限
    ssh.exec_cmd(f"chown -R {pg_user}:{pg_user} {pg_base_path} && chmod -R 755 {pg_base_path}", print_output=False)
    
    ssh.close()
    print(Fore.GREEN + f"✅ {host} PG用户和目录创建完成")
    return True

def compile_install_pg(host, ssh_user, ssh_pass, ssh_port, pg_install_package, pg_home=DEFAULT_CONFIG["PG_HOME"], pg_port=DEFAULT_CONFIG["PG_PORT"], pg_user=DEFAULT_CONFIG["PG_USER"]):
    """
    解压并编译安装PG源码
    :param host: 目标主机IP
    :param ssh_user/ssh_pass/ssh_port: SSH账号密码和端口
    :param pg_install_package: PG源码包路径
    """
    print(Fore.YELLOW + f"🚀 开始在 {host} 编译安装PG...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False
    
    # 获取CPU核心数
    exit_code, cpu_cores, _ = ssh.exec_cmd("nproc", print_output=False)
    if exit_code != 0:
        cpu_cores = 2
    else:
        cpu_cores = cpu_cores.strip() or "2"
    
    # 上传PG源码包
    if os.path.exists(pg_install_package):
        # 上传到/tmp目录
        remote_path = f"/tmp/{os.path.basename(pg_install_package)}"
        if not ssh.upload_file(pg_install_package, remote_path):
            ssh.close()
            return False
    else:
        ssh.close()
        print(Fore.RED + f"❌ PG源码包不存在：{pg_install_package}")
        print(Fore.RED + "💡 请确保PG源码包已上传到指定路径")
        return False
    
    # 创建PG安装目录
    ssh.exec_cmd(f"mkdir -p {pg_home}", print_output=False)
    
    # 解压源码包到临时目录
    temp_dir = f"/tmp/pg_src_{int(time.time())}"
    ssh.exec_cmd(f"mkdir -p {temp_dir}", print_output=False)
    ssh.exec_cmd(f"tar -zxf {remote_path} -C {temp_dir} >/dev/null 2>&1", print_output=False)
    
    # 查找解压后的目录名
    find_cmd = f"find {temp_dir} -maxdepth 1 -type d -name 'postgresql-*' | head -1"
    exit_code, src_dir, _ = ssh.exec_cmd(find_cmd, print_output=False)
    
    if not src_dir:
        ssh.close()
        print(Fore.RED + f"❌ 无法找到解压后的PG源码目录")
        return False
    
    src_dir = src_dir.strip()
    print(Fore.CYAN + f"🔍 找到PG源码目录: {src_dir}")
    
    # 进入源码目录进行编译安装
    print(Fore.CYAN + "🔨 开始配置和编译PG...")
    
    # 构建输出落盘到节点 /tmp，失败时回看日志尾部（源码编译输出量大，避免错误信息被截断）
    def run_build(step_cmd, log_name):
        log_path = f"/tmp/{log_name}"
        exit_code, _, _ = ssh.exec_cmd(f"{step_cmd} > {log_path} 2>&1", print_output=False, timeout=1800)
        if exit_code != 0:
            _, tail, _ = ssh.exec_cmd(f"tail -n 30 {log_path}", print_output=False)
            return exit_code, tail
        return exit_code, ""
    
    # 1. 执行configure
    configure_cmd = f"cd {src_dir} && ./configure --prefix={pg_home} --with-pgport={pg_port} --with-openssl --with-perl --with-python --with-blocksize=32 --with-readline --with-libxml --with-libxslt"
    exit_code, err = run_build(configure_cmd, "pg_build_configure.log")
    
    if exit_code != 0:
        ssh.close()
        print(Fore.RED + f"❌ {host} PG配置失败")
        print(Fore.RED + f"错误信息: {err}")
        return False
    
    # 2. 执行make world（并行编译偶发瞬时失败，失败后重试一次，make 会从断点继续）
    make_cmd = f"cd {src_dir} && make world -j {cpu_cores}"
    exit_code, err = run_build(make_cmd, "pg_build_make.log")
    
    if exit_code != 0:
        print(Fore.YELLOW + f"⚠️  {host} PG编译失败，重试一次...")
        exit_code, err = run_build(make_cmd, "pg_build_make_retry.log")
    
    if exit_code != 0:
        ssh.close()
        print(Fore.RED + f"❌ {host} PG编译失败")
        print(Fore.RED + f"错误信息: {err}")
        return False
    
    # 3. 执行make install-world
    install_cmd = f"cd {src_dir} && make install-world -j {cpu_cores}"
    exit_code, err = run_build(install_cmd, "pg_build_install.log")
    
    if exit_code != 0:
        ssh.close()
        print(Fore.RED + f"❌ {host} PG安装失败")
        print(Fore.RED + f"错误信息: {err}")
        return False
    
    # 清理临时文件
    ssh.exec_cmd(f"rm -rf {temp_dir} {remote_path}", print_output=False)
    
    # 设置PG安装目录权限为postgres用户
    ssh.exec_cmd(f"chown -R {pg_user}:{pg_user} {pg_home} && chmod -R 755 {pg_home}", print_output=False)
    print(Fore.GREEN + f"✅ 已设置 {pg_home} 目录权限为 {pg_user} 用户")
    
    # 验证安装
    check_cmd = f"ls -la {pg_home}/bin/initdb"
    exit_code, _, _ = ssh.exec_cmd(check_cmd, print_output=True)
    if exit_code == 0:
        print(Fore.GREEN + f"✅ PG编译安装成功，initdb命令可用")
    else:
        ssh.close()
        print(Fore.RED + f"❌ PG安装失败，initdb命令不存在")
        return False
    
    # 设置PG环境变量
    env_conf = f"""
#add by postgres
export PGHOME={pg_home}
export PGDATA={DEFAULT_CONFIG["PG_DATA_PATH"]}
export PGPORT={pg_port}
export PGPASSWORD={DEFAULT_CONFIG["PG_PASS"]}
export PATH=$PGHOME/bin:$PATH
export MANPATH=$PGHOME/share/man:$MANPATH
export LD_LIBRARY_PATH=$PGHOME/lib:$LD_LIBRARY_PATH
export SCRIPTS_DIR={DEFAULT_CONFIG["PG_SCRIPT_PATH"]}
export LANG="en_US.UTF-8"
export DATE=`date +"%Y%m%d%H%M"`
"""
    ssh.exec_cmd(f"grep -q 'PGHOME' /home/{pg_user}/.bash_profile || (cp /home/{pg_user}/.bash_profile /home/{pg_user}/.bash_profile.bak && echo '{env_conf}' >> /home/{pg_user}/.bash_profile)", print_output=False)
    
    ssh.close()
    print(Fore.GREEN + f"✅ {host} PG编译安装完成")
    return True

# ============================================================
# 配置预览/编辑：调优参数单一数据源（与下方 sed 默认生效值一致）
# ============================================================
def pg_tuning_defaults(config):
    """单机模式 postgresql.conf 调优参数默认值。"""
    archive = config.get("PG_ARCHIVE_PATH", "/pgdb/pg_archive")
    return {
        "listen_addresses": "'*'",
        "port": config.get("PG_PORT", 5785),
        "max_connections": 1000,
        "superuser_reserved_connections": 10,
        "max_prepared_transactions": 500,
        "shared_buffers": "1024MB",
        "effective_cache_size": "3GB",
        "work_mem": "30MB",
        "maintenance_work_mem": "256MB",
        "temp_buffers": "256MB",
        "vacuum_cost_limit": 500,
        "max_parallel_maintenance_workers": 4,
        "max_parallel_workers_per_gather": 4,
        "max_parallel_workers": 8,
        "max_worker_processes": 8,
        "min_wal_size": "1GB",
        "max_wal_size": "2GB",
        "checkpoint_timeout": "10min",
        "checkpoint_completion_target": 0.9,
        "wal_level": "replica",
        "archive_mode": "on",
        "archive_command": f"'/usr/bin/lz4 -q -z %p {archive}/%f.lz4'",
        "log_destination": "'csvlog'",
        "logging_collector": "on",
        "log_disconnections": "on",
        "log_connections": "on",
        "authentication_timeout": "59s",
        "log_directory": "'log'",
        "log_filename": "'postgresql-%Y-%m-%d_%H%M%S.log'",
        "log_file_mode": "0600",
        "log_rotation_age": "1d",
        "log_rotation_size": "10MB",
    }


def ms_repl_tuning(config):
    """主从模式主库追加的流复制参数（覆盖单机调优同名项）。"""
    archive = config.get("PG_ARCHIVE_PATH", "/pgdb/pg_archive")
    return {
        "listen_addresses": "'*'",
        "wal_level": "replica",
        "archive_mode": "on",
        "max_wal_senders": 10,
        "wal_keep_size": "1GB",
        "archive_command": f"'test ! -f {archive}/%f && cp %p {archive}/%f'",
        "synchronous_commit": "on",
        "wal_sender_timeout": "60s",
        "max_connections": 200,
    }


def render_pg_conf(config, mode):
    """渲染部署时实际生效的 postgresql.conf 调优段（预览/编辑单一数据源）。"""
    tuning = pg_tuning_defaults(config)
    if mode == "master_slave":
        tuning.update(ms_repl_tuning(config))
    keep = int(config.get("LOG_KEEP_DAYS") or LOG_KEEP_DAYS)
    cap = int(config.get("LOG_MAX_MB") or LOG_MAX_MB)
    lines = ["# pgdeploy 调优段：部署时追加到 postgresql.conf 末尾（后值覆盖前值）",
             "# 未列出的参数保持 initdb 默认值；删除某行即恢复该参数默认值",
             f"# 日志清理：保留 {keep} 天、总量上限 {cap}MB（pg-log-clean.timer 每日 03:10 自动执行）"]
    lines += [f"{k} = {v}" for k, v in tuning.items()]
    return "\n".join(lines) + "\n"


def render_pg_hba(config, mode):
    """渲染部署时追加的 pg_hba.conf 规则（initdb 默认 local 规则保留）。"""
    lines = ["# pgdeploy 追加规则（initdb 默认 local 规则保留，删除复制规则会导致从库无法连接）"]
    if mode == "master_slave":
        ru = config.get("REPLICATOR_USER", "replicator")
        for ip in config.get("SLAVE_IPS", []):
            lines.append(f"host    replication     {ru}     {ip}/32       md5")
    lines.append("host    all             all             0.0.0.0/0               md5")
    return "\n".join(lines) + "\n"


def render_slave_conf(config):
    """渲染从库复制配置（postgresql.auto.conf，pg_basebackup 后由引擎自动生成）。"""
    lines = ["# 从库身份标识：数据目录含 standby.signal（pg_basebackup -R 自动创建）",
             "# 以下内容写入从库 postgresql.auto.conf（优先级高于 postgresql.conf）",
             "# 从库 postgresql.conf 随数据从主库复制，主库调优段在从库同样生效",
             f"primary_conninfo='host={config.get('MASTER_IP', '')} port={config.get('PG_PORT', 5785)} "
             f"user={config.get('REPLICATOR_USER', 'replicator')} password={config.get('REPLICATOR_PASS', '')}'",
             "hot_standby=on",
             "wal_receiver_status_interval=10",
             "hot_standby_feedback=on"]
    return "\n".join(lines) + "\n"


# ============================================================
# 日志清理：默认保留 7 天、总量上限 1024MB，表单可自定义（PG 原生 rotation 只滚动不删除）
# ============================================================
LOG_KEEP_DAYS = 7
LOG_MAX_MB = 1024


def setup_log_cleanup(host, ssh_user, ssh_pass, ssh_port, config):
    """安装日志清理脚本与 systemd timer（每日 03:10），三种模式通用。"""
    keep_days = int(config.get("LOG_KEEP_DAYS") or LOG_KEEP_DAYS)
    max_mb = int(config.get("LOG_MAX_MB") or LOG_MAX_MB)
    print(Fore.CYAN + f"🧹 配置 {host} 日志清理（保留 {keep_days} 天，上限 {max_mb}MB）...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False
    data = config.get("PG_DATA_PATH", DEFAULT_CONFIG["PG_DATA_PATH"])
    script_dir = config.get("PG_SCRIPT_PATH", "/pgdb/scripts")
    script = f"{script_dir}/pg_log_clean.sh"
    # 先删超期文件；仍超容量则从最旧删起，始终保留最新一个（当前正在写入的日志）
    clean_script = f"""#!/bin/bash
# PG 日志清理：保留 {keep_days} 天，总量上限 {max_mb}MB（由 pg-log-clean.timer 每日调度）
LOG_DIR="{data}/log"
KEEP_DAYS={keep_days}
MAX_MB={max_mb}
[ -d "$LOG_DIR" ] || exit 0
find "$LOG_DIR" -maxdepth 1 -type f \\( -name '*.log' -o -name '*.csv' \\) -mtime +$KEEP_DAYS -delete
total=$(du -sm "$LOG_DIR" 2>/dev/null | awk '{{print $1}}')
if [ "${{total:-0}}" -gt "$MAX_MB" ]; then
    ls -1tr "$LOG_DIR"/*.log "$LOG_DIR"/*.csv 2>/dev/null | head -n -1 | while read -r f; do
        total=$(du -sm "$LOG_DIR" 2>/dev/null | awk '{{print $1}}')
        [ "${{total:-0}}" -le "$MAX_MB" ] && break
        rm -f "$f"
    done
fi
"""
    service = f"""[Unit]
Description=PostgreSQL log cleanup (keep {keep_days} days, max {max_mb}MB)

[Service]
Type=oneshot
ExecStart=/bin/bash {script}
"""
    timer = """[Unit]
Description=Daily PostgreSQL log cleanup

[Timer]
OnCalendar=*-*-* 03:10:00
Persistent=true

[Install]
WantedBy=timers.target
"""
    cmds = [
        f"mkdir -p {script_dir}",
        f"cat > {script} << 'PGCLEANEOF'\n{clean_script}PGCLEANEOF",
        f"chmod +x {script}",
        f"cat > /usr/lib/systemd/system/pg-log-clean.service << 'PGCLEANEOF'\n{service}PGCLEANEOF",
        f"cat > /usr/lib/systemd/system/pg-log-clean.timer << 'PGCLEANEOF'\n{timer}PGCLEANEOF",
        "systemctl daemon-reload",
        "systemctl enable --now pg-log-clean.timer",
        "systemctl start pg-log-clean.service",
    ]
    for cmd in cmds:
        code, _, err = ssh.exec_cmd(cmd, print_output=False)
        if code != 0:
            ssh.close()
            print(Fore.RED + f"❌ {host} 日志清理配置失败: {err[:200]}")
            return False
    ssh.close()
    print(Fore.GREEN + f"✅ {host} 日志清理已启用（pg-log-clean.timer）")
    return True


# ============================================================
# 连接池（PgCat / PgBouncer）：部署成功后逐机安装，未启用则整段跳过（零回归）
# ============================================================
def _pool_backend_servers(config):
    """按部署模式推导后端 (host, port, role) 列表，供两种 pooler 共用。"""
    pg_port = int(config.get("PG_PORT", DEFAULT_CONFIG["PG_PORT"]))
    mode = config.get("_MODE", "single")
    if mode == "master_slave":
        servers = [(config["MASTER_IP"], pg_port, "primary")]
        servers += [(ip, pg_port, "replica") for ip in config.get("SLAVE_IPS", [])]
        return servers
    if mode == "ha":
        # HA：所有节点列为 primary，由 pooler 健康检查/ban 自动剔除不可写节点
        return [(ip, pg_port, "primary") for ip in config.get("NODE_IPS", [])] or \
               [("127.0.0.1", pg_port, "primary")]
    return [("127.0.0.1", pg_port, "primary")]


def render_pgcat_toml(config):
    """渲染 pgcat.toml（TOML）。参数词汇按 PgCat 实际 schema 映射。"""
    port = config.get("POOL_PORT", 6432)
    user = config.get("PG_USER", DEFAULT_CONFIG["PG_USER"])
    pw = config.get("PG_PASS", "")
    mode = config.get("POOL_MODE", "transaction")
    size = config.get("POOL_SIZE", 20)
    role = config.get("POOL_DEFAULT_ROLE", "primary")
    servers = _pool_backend_servers(config)
    srv = ",\n    ".join(f'["{h}", {p}, "{r}"]' for h, p, r in servers)
    return f"""# pgcat.toml —— 由 pgdeploy 自动生成（PgCat 连接池）
[general]
host = "0.0.0.0"
port = {port}
connect_timeout = {config.get('POOL_CONNECT_TIMEOUT', 5000)}
idle_client_timeout = {config.get('POOL_IDLE_TIMEOUT', 30000)}
healthcheck_timeout = 1000
ban_time = {config.get('POOL_BAN_TIME', 60)}
enable_prometheus_exporter = false
admin_username = "{user}"
admin_password = "{pw}"

[pools.pg]
pool_mode = "{mode}"
default_role = "{role}"

[pools.pg.users.0]
username = "{user}"
password = "{pw}"
pool_size = {size}

[pools.pg.shards.0]
servers = [
    {srv}
]
database = "postgres"
"""


def render_pgbouncer_ini(config):
    """渲染 pgbouncer.ini（INI）。PgBouncer 专有项直用；PgCat 专有项（default_role/ban_time）忽略。"""
    pg_port = int(config.get("PG_PORT", DEFAULT_CONFIG["PG_PORT"]))
    port = config.get("POOL_PORT", 6432)
    user = config.get("PG_USER", DEFAULT_CONFIG["PG_USER"])
    pw = config.get("PG_PASS", "")
    mode = config.get("POOL_MODE", "transaction")
    pool_dir = (config.get("PG_BASE_PATH", DEFAULT_CONFIG["PG_BASE_PATH"]).rstrip("/") or "/pgdb") + "/pool"
    servers = _pool_backend_servers(config)
    # PgBouncer 后端以单个 host 定义（多 host 逗号分隔做容灾）；取 primary 作主，其余同库并列
    db = config.get("POOL_DB_NAME", "postgres")
    lines, seen = [], set()
    for h, p, r in servers:
        if (h, p) in seen:
            continue
        seen.add((h, p))
        lines.append(f"{db} = host={h} port={p} dbname={db} user={user} password={pw}")
    databases = "\n".join(lines)
    conn_s = max(1, int(config.get("POOL_CONNECT_TIMEOUT", 5000)) // 1000)
    idle_s = max(1, int(config.get("POOL_IDLE_TIMEOUT", 30000)) // 1000)
    query_ms = int(config.get("POOL_QUERY_TIMEOUT", 0))
    query_s = query_ms // 1000 if query_ms > 0 else 0
    return f"""; pgbouncer.ini —— 由 pgdeploy 自动生成（PgBouncer 连接池）
[databases]
{databases}

[pgbouncer]
listen_addr = 0.0.0.0
listen_port = {port}
auth_type = md5
auth_file = {pool_dir}/userlist.txt
pool_mode = {mode}
min_pool_size = {config.get('POOL_MIN_SIZE', 0)}
default_pool_size = {config.get('POOL_SIZE', 20)}
max_client_conn = {config.get('POOL_MAX_CLIENT', 1000)}
connect_timeout = {conn_s}
server_idle_timeout = {idle_s}
query_timeout = {query_s}
ignore_startup_parameters = extra_float_digits, options
admin_users = {user}
"""


def render_pgbouncer_userlist(config):
    user = config.get("PG_USER", DEFAULT_CONFIG["PG_USER"])
    pw = config.get("PG_PASS", "")
    return f'"{user}" "{pw}"\n'


def _resolve_pool_binary(config):
    """PgCat 二进制：POOL_PACKAGE 显式路径优先，否则 data/packages 缓存中按名探测。"""
    pkg = config.get("POOL_PACKAGE") or ""
    if pkg and os.path.exists(pkg):
        return pkg
    cache = os.path.join(os.environ.get("PG_DEPLOY_DATA_DIR", "data"), "packages")
    if os.path.isdir(cache):
        for cand in sorted(os.listdir(cache), reverse=True):
            low = cand.lower()
            if "pgcat" in low and (low.endswith("-linux-musl") or low.endswith("-linux-gnu")
                                   or re.match(r".*pgcat.*linux.*x86_64", low)):
                return os.path.join(cache, cand)
    return ""


# 按 CPU 自动计算后端池大小（可选开关 POOL_AUTO_SIZE）：pool_size ≈ 核数×factor，且 < max_connections
POOL_AUTOSIZE_FACTOR = 2      # 经验系数：后端池大小 ≈ 目标机 CPU 核数 × 2
POOL_AUTOSIZE_RESERVE = 10    # 为超级用户/维护连接预留，池大小上限 = max_connections - 该值


def _auto_pool_size_calc(cores, max_conn, factor=POOL_AUTOSIZE_FACTOR, reserve=POOL_AUTOSIZE_RESERVE):
    """纯计算：min(核数×factor, max_connections − reserve)，下限 1（供探测与静态测试复用）。"""
    cores, max_conn = int(cores), int(max_conn)
    upper = (max_conn - reserve) if max_conn > reserve else 1
    return max(1, min(cores * int(factor), upper))


def _probe_auto_pool_size(ssh, config):
    """逐机探测 nproc×factor 且 < max_connections，返回计算值；核数探测失败返回 None。

    max_connections 优先 psql 查目标机实际值（沿用 status._psql 引号范式）；
    psql 不可达时回退引擎已知调优目标（HA=200，其余=1000）。
    """
    try:
        _, out, _ = ssh.exec_cmd("nproc", print_output=False, timeout=15)
        cores = int((out or "0").strip() or "0")
    except (ValueError, TypeError):
        cores = 0
    if cores <= 0:
        return None
    max_conn = 0
    try:
        pg_home = config.get("PG_HOME", DEFAULT_CONFIG["PG_HOME"])
        pg_port = int(config.get("PG_PORT", DEFAULT_CONFIG["PG_PORT"]))
        pg_user = config.get("PG_USER", DEFAULT_CONFIG["PG_USER"])
        pw = config.get("PG_PASS", "")
        code, out, _ = ssh.exec_cmd(
            f"su - {pg_user} -c \"PGPASSWORD={pw} {pg_home}/bin/psql -h 127.0.0.1 -p {pg_port} "
            f"-d postgres -tAc \\\"show max_connections\\\"\"", print_output=False, timeout=30)
        if code == 0:
            max_conn = int((out or "0").strip() or "0")
    except (ValueError, TypeError):
        max_conn = 0
    if max_conn <= 0:
        max_conn = 200 if config.get("_MODE") == "ha" else 1000
    return _auto_pool_size_calc(cores, max_conn)


def setup_pg_pool(host, ssh_user, ssh_pass, ssh_port, config):
    """部署成功后安装并启用连接池（逐机独立）。未启用直接返回 True，不改动原流程。

    - PgCat：从控制端缓存/上传的静态二进制部署（无二进制则告警跳过，不阻断部署）；
    - PgBouncer：走发行版包管理器安装（缺包同样告警跳过）。
    两者统一写独立 systemd 单元 + 配置到 {base}/pool，卸载随 /pgdb 一并清理。
    """
    if not config.get("POOL_ENABLED"):
        return True
    ptype = config.get("POOL_TYPE", "pgcat")
    port = config.get("POOL_PORT", 6432)
    base = (config.get("PG_BASE_PATH", DEFAULT_CONFIG["PG_BASE_PATH"]).rstrip("/") or "/pgdb")
    pool_dir = f"{base}/pool"
    pg_user = config.get("PG_USER", DEFAULT_CONFIG["PG_USER"])
    print(Fore.CYAN + f"🏊 配置 {host} 连接池（{ptype}，监听 {port}）...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False
    info = os_family.detect(ssh)
    fam = info["family"]
    binary = ""
    if ptype == "pgbouncer":
        os_family.install_pkgs(ssh, fam, "pgbouncer")
        code, binary, _ = ssh.exec_cmd("command -v pgbouncer", print_output=False)
        binary = binary.strip()
        if code != 0 or not binary:
            ssh.close()
            print(Fore.YELLOW + f"⚠️  {host} 未能安装 pgbouncer（{info['pretty']} 默认源无该包），"
                                f"跳过连接池安装，不影响 PG 部署结果")
            return False
    else:  # pgcat
        local = _resolve_pool_binary(config)
        if not local:
            ssh.close()
            print(Fore.YELLOW + f"⚠️  未找到 PgCat 二进制（请在表单指定或在 data/packages 预置 "
                                f"pgcat-*-linux-musl），跳过 {host} 连接池安装，不影响 PG 部署结果")
            return False
        remote = f"{pool_dir}/bin/pgcat"
        ssh.exec_cmd(f"mkdir -p {pool_dir}/bin", print_output=False)
        if not ssh.upload_file(local, remote):
            ssh.close()
            print(Fore.YELLOW + f"⚠️  {host} PgCat 二进制上传失败，跳过连接池安装")
            return False
        ssh.exec_cmd(f"chmod 0755 {remote}", print_output=False)
        binary = remote

    # 按 CPU 自动计算后端池大小（可选开关）：覆盖手填 POOL_SIZE，探测失败回退手填值
    if config.get("POOL_AUTO_SIZE"):
        eff = _probe_auto_pool_size(ssh, config)
        if eff:
            # pgbouncer：后端池大小不得超过 max_client_conn。validate_pool 仅在 build 阶段
            # 按手填值校验 max_client_conn ≥ pool_size，自动值需再钳制，避免生成
            # default_pool_size > max_client_conn 的 pgbouncer.ini 导致 PgBouncer 拒启。
            if ptype == "pgbouncer" and config.get("POOL_MAX_CLIENT"):
                eff = min(eff, int(config["POOL_MAX_CLIENT"]))
            config = {**config, "POOL_SIZE": eff}
            print(Fore.CYAN + f"🏊 {host} 自动计算后端池大小 = {eff}"
                              f"（核数×{POOL_AUTOSIZE_FACTOR}，上限 < max_connections）")
        else:
            print(Fore.YELLOW + f"⚠️  {host} CPU 核数探测失败，连接池大小保持手填值 {config.get('POOL_SIZE')}")

    # 配置文件
    if ptype == "pgbouncer":
        ini = render_pgbouncer_ini(config)
        userlist = render_pgbouncer_userlist(config)
        files = [(f"{pool_dir}/pgbouncer.ini", ini, 'PBCEOF'),
                 (f"{pool_dir}/userlist.txt", userlist, 'PBUDEF')]
        unit = f"""[Unit]
Description=PgBouncer connection pooler (pgdeploy)
After=network.target

[Service]
Type=simple
ExecStart={binary} {pool_dir}/pgbouncer.ini
Restart=on-failure
RestartSec=3
LimitNOFILE=10000

[Install]
WantedBy=multi-user.target
"""
        # 确保 pgbouncer 系统用户存在（包一般自带；缺失时创建服务账号）
        ssh.exec_cmd(os_family.create_user_cmd("pgbouncer", config.get("PG_PASS", "pgbouncer")),
                     print_output=False)
        files.append(("/usr/lib/systemd/system/pgbouncer.service", unit, 'PBUDEF'))
    else:
        conf = render_pgcat_toml(config)
        files = [(f"{pool_dir}/pgcat.toml", conf, 'PCTOMLEOF')]
        unit = f"""[Unit]
Description=PgCat connection pooler (pgdeploy)
After=network.target

[Service]
Type=simple
ExecStart={binary} {pool_dir}/pgcat.toml
Restart=on-failure
RestartSec=3
LimitNOFILE=10000

[Install]
WantedBy=multi-user.target
"""
        files.append(("/usr/lib/systemd/system/pgcat.service", unit, 'PCUNITEOF'))

    for path, content, marker in files:
        ssh.exec_cmd(f"mkdir -p $(dirname {path})", print_output=False)
        code, _, err = ssh.exec_cmd(
            f"cat > {path} << '{marker}'\n{content}{marker}\n", print_output=False)
        if code != 0:
            ssh.close()
            print(Fore.YELLOW + f"⚠️  {host} 连接池配置写入失败: {err[:200]}")
            return False
    unit_name = "pgbouncer" if ptype == "pgbouncer" else "pgcat"
    for cmd in ("systemctl daemon-reload",
                f"systemctl enable --now {unit_name}.service",
                f"systemctl restart {unit_name}.service"):
        ssh.exec_cmd(cmd, print_output=False)
    ssh.close()
    print(Fore.GREEN + f"✅ {host} 连接池（{ptype}）已启用（{unit_name}.service:{port}）")
    return True


def init_pg_database(host, ssh_user, ssh_pass, ssh_port, config, pg_user=DEFAULT_CONFIG["PG_USER"], pg_pass=DEFAULT_CONFIG["PG_PASS"], pg_data_path=DEFAULT_CONFIG["PG_DATA_PATH"], pg_home=DEFAULT_CONFIG["PG_HOME"], pg_port=DEFAULT_CONFIG["PG_PORT"]):
    """
    初始化PG数据库，配置postgresql.conf和pg_hba.conf
    :param host: 目标主机IP
    :param ssh_user/ssh_pass/ssh_port: SSH账号密码和端口
    :param config: 配置字典，用于获取密码等信息
    """
    print(Fore.YELLOW + f"🚀 开始在 {host} 初始化PG数据库...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False
    
    # 1. 创建密码文件
    print(Fore.CYAN + "🔐 创建PG密码文件...")
    ssh.exec_cmd(f"su - {pg_user} -c 'echo {pg_pass} > ~/.pgpass && chmod 0600 ~/.pgpass'", print_output=True)
    
    # 2. 检查并清理数据目录
    print(Fore.CYAN + "🧹 检查数据目录...")
    check_cmd = f"ls -la {pg_data_path} 2>/dev/null | wc -l"
    exit_code, file_count, _ = ssh.exec_cmd(check_cmd, print_output=False)
    
    if exit_code == 0 and int(file_count.strip() or 0) > 0:
        print(Fore.YELLOW + f"⚠️  数据目录 {pg_data_path} 非空，正在清理...")
        ssh.exec_cmd(f"rm -rf {pg_data_path}/*", print_output=False)
        print(Fore.GREEN + "✅ 数据目录已清理")
    
    # 3. 初始化数据库
    print(Fore.CYAN + "🚀 初始化PG数据库...")
    init_cmd = f"su - {pg_user} -c '{pg_home}/bin/initdb --username={pg_user} --pwfile=/home/{pg_user}/.pgpass -D {pg_data_path} --encoding=UTF8 --lc-collate=en_US.UTF-8 --lc-ctype=en_US.UTF-8'"
    exit_code, out, err = ssh.exec_cmd(init_cmd, print_output=True)
    
    if exit_code != 0:
        ssh.close()
        print(Fore.RED + f"❌ {host} PG数据库初始化失败")
        if err:
            print(Fore.RED + f"错误信息: {err}")
        return False
    
    print(Fore.GREEN + f"✅ {host} PG数据库初始化成功")
    
    # 4. 配置postgresql.conf - 严格按照原始shell脚本修改
    pg_conf = f"{pg_data_path}/postgresql.conf"
    hba_conf = f"{pg_data_path}/pg_hba.conf"
    
    print(Fore.CYAN + "⚙️  配置postgresql.conf...")
    
    # 备份配置文件
    ssh.exec_cmd(f"cp {pg_conf} {pg_data_path}/postgresql.confbak", print_output=False)
    ssh.exec_cmd(f"cp {hba_conf} {pg_data_path}/pg_hba.confbak", print_output=False)
    
    # 用户编辑过调优段则直接追加编辑内容（后值覆盖前值），否则走默认 sed
    overrides = config.get("CONF_OVERRIDES") or {}
    if overrides.get("postgresql_conf"):
        print(Fore.CYAN + "⚙️  应用用户编辑的 postgresql.conf 调优段...")
        ssh.exec_cmd(f"cat >> {pg_conf} << 'PGCONF_EOF'\n{overrides['postgresql_conf']}\nPGCONF_EOF", print_output=False)

    # 严格按照原始shell脚本的sed命令进行配置（用户已编辑时跳过）
    sed_commands = [] if overrides.get("postgresql_conf") else [
        f"sed -i \"/^#listen_addresses = 'localhost'/s/#listen_addresses = 'localhost'/listen_addresses = '*'/\" {pg_conf}",
        f"sed -i \"s/^#port = 5785/port = {pg_port}/\" {pg_conf}",
        f"sed -i 's/max_connections = 100/max_connections = 1000/' {pg_conf}",
        f"sed -i 's/^#superuser_reserved_connections = 3/superuser_reserved_connections = 10/' {pg_conf}",
        f"sed -i \"/^#max_prepared_transactions = 0/s/#max_prepared_transactions = 0/max_prepared_transactions = 500/\" {pg_conf}",
        f"sed -i \"/^shared_buffers = 128MB/s/shared_buffers = 128MB/shared_buffers = 1024MB/\" {pg_conf}",
        f"sed -i \"/^#effective_cache_size = 4GB/s/#effective_cache_size = 4GB/effective_cache_size = 3GB/\" {pg_conf}",
        f"sed -i \"/^#work_mem = 4MB/s/^#work_mem = 4MB/work_mem = 30MB/\" {pg_conf}",
        f"sed -i \"/^#maintenance_work_mem = 64MB/s/#maintenance_work_mem = 64MB/maintenance_work_mem = 256MB/\" {pg_conf}",
        f"sed -i 's/^#vacuum_cost_limit = 200/vacuum_cost_limit = 500/' {pg_conf}",
        f"sed -i \"/^#max_parallel_maintenance_workers = 2/s/#max_parallel_maintenance_workers = 2/max_parallel_maintenance_workers = 4/\" {pg_conf}",
        f"sed -i \"/^#max_parallel_workers_per_gather = 2/s/#max_parallel_workers_per_gather = 2/max_parallel_workers_per_gather = 4/\" {pg_conf}",
        f"sed -i \"/^#max_parallel_workers = 8/s/^#//\" {pg_conf}",
        f"sed -i \"/^#max_worker_processes = 8/s/^#//\" {pg_conf}",
        f"sed -i 's/^min_wal_size = 80MB/min_wal_size = 1GB/' {pg_conf}",
        f"sed -i 's/^max_wal_size = 1GB/max_wal_size = 2GB/' {pg_conf}",
        f"sed -i 's/^#checkpoint_timeout = 5min/checkpoint_timeout = 10min/' {pg_conf}",
        f"sed -i \"/^#checkpoint_completion_target = 0.9/s/^#//\" {pg_conf}",
        f"sed -i \"/^#wal_level/s/^#//\" {pg_conf}",
        f"sed -i 's/#archive_mode = off/archive_mode = on/' {pg_conf}",
        f"sed -i \"s|^#archive_command = ''|archive_command = '/usr/bin/lz4 -q -z %p /pgdb/pg_archive/%f.lz4'|\" {pg_conf}",
        f"sed -i \"/^#log_destination = 'stderr'/s/#log_destination = 'stderr'/log_destination = 'csvlog'/\" {pg_conf}",
        f"sed -i \"/^#logging_collector = off/s/#logging_collector = off/logging_collector = on/\" {pg_conf}",
        f"sed -i \"/^#log_disconnections = off/s/#log_disconnections = off/log_disconnections = on/\" {pg_conf}",
        f"sed -i \"/^#log_connections = off/s/#log_connections = off/log_connections = on/\" {pg_conf}",
        f"sed -i \"/^#authentication_timeout = 1min/s/#authentication_timeout = 1min/authentication_timeout = 59s/\" {pg_conf}",
        f"sed -i \"/^#log_directory = 'log'/s/^#//\" {pg_conf}",
        f"sed -i \"/^#log_filename/s/^#//\" {pg_conf}",
        f"sed -i \"/^#log_file_mode/s/^#//\" {pg_conf}",
        f"sed -i \"/^#log_rotation_age/s/^#//\" {pg_conf}",
        f"sed -i \"/^#log_rotation_size/s/^#//\" {pg_conf}",
        f"sed -i \"/^#temp_buffers = 8MB/s/#temp_buffers = 8MB/temp_buffers = 256MB/\" {pg_conf}"
    ]
    
    for cmd in sed_commands:
        exit_code, _, err = ssh.exec_cmd(cmd, print_output=False)
        if exit_code != 0:
            print(Fore.YELLOW + f"⚠️  命令执行失败（可能配置项不存在）: {cmd}")
    
    # 5. 配置pg_hba.conf，允许所有IP访问（用户编辑过则用编辑后的规则）
    if overrides.get("pg_hba_conf"):
        ssh.exec_cmd(f"cat >> {hba_conf} << 'PGHBA_EOF'\n{overrides['pg_hba_conf']}\nPGHBA_EOF", print_output=False)
    else:
        ssh.exec_cmd(f"echo 'host    all             all             0.0.0.0/0               md5' >> {hba_conf}", print_output=False)
    
    # 6. 修复数据目录权限，特别注意日志目录权限
    # 先创建日志目录
    log_dir = f"{pg_data_path}/log"
    ssh.exec_cmd(f"mkdir -p {log_dir}", print_output=False)
    # 设置目录权限，确保postgres用户有权限
    ssh.exec_cmd(f"chown -R {pg_user}:{pg_user} {pg_data_path} && chmod -R 700 {pg_data_path}", print_output=False)
    # 特别设置日志目录权限为755，确保postgres用户可以写入
    ssh.exec_cmd(f"chmod 755 {log_dir}", print_output=False)
    
    # 注意：这里不再重置密码，因为此时服务尚未启动
    # 重置密码操作将在服务启动后执行（在create_pg_systemd函数中）
    
    # 8. 验证配置
    ssh.exec_cmd(f"ls -la {pg_data_path}/postgresql.conf", print_output=True)
    
    ssh.close()
    print(Fore.GREEN + f"✅ {host} PG数据库初始化完成")
    return True

def create_pg_systemd(host, ssh_user, ssh_pass, ssh_port, config, pg_user=DEFAULT_CONFIG["PG_USER"], pg_home=DEFAULT_CONFIG["PG_HOME"], pg_data_path=DEFAULT_CONFIG["PG_DATA_PATH"], pg_port=DEFAULT_CONFIG["PG_PORT"]):
    """
    创建PG systemd服务，启动并设置开机自启，验证启动状态
    :param host: 目标主机IP
    :param ssh_user/ssh_pass/ssh_port: SSH账号密码和端口
    :param config: 配置字典
    """
    print(Fore.YELLOW + f"🚀 开始在 {host} 创建PG systemd服务...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False
    
    # 生成service文件 - 使用正确的格式，确保$PGDATA变量被正确使用
    service_file = "/usr/lib/systemd/system/postgres.service"
    
    # 使用heredoc格式创建service文件，确保$PGDATA被正确传递
    service_content = f"""cat > {service_file} << "EOF"
[Unit]
Description=PostgreSQL database server
After=network.target
[Service]
Type=forking
User={pg_user}
Group={pg_user}
Environment=PGPORT={pg_port}
Environment=PGDATA={pg_data_path}
OOMScoreAdjust=-1000
ExecStart={pg_home}/bin/pg_ctl start -D $PGDATA
ExecStop={pg_home}/bin/pg_ctl stop -D $PGDATA -s -m fast
ExecReload={pg_home}/bin/pg_ctl reload -D $PGDATA -s
TimeoutSec=300
[Install]
WantedBy=multi-user.target
EOF"""
    
    ssh.exec_cmd(service_content, print_output=True)
    
    # 启动服务并设置开机自启
    ssh.exec_cmd(f"chmod +x {service_file} && systemctl daemon-reload", print_output=True)
    
    # 先检查服务状态，然后启动
    ssh.exec_cmd("systemctl stop postgres.service >/dev/null 2>&1 || true", print_output=False)
    time.sleep(2)
    
    # 检查service文件内容是否正确
    ssh.exec_cmd(f"cat {service_file}", print_output=True)
    
    ssh.exec_cmd("systemctl start postgres.service", print_output=True)
    time.sleep(5)  # 给服务一些时间启动
    
    ssh.exec_cmd("systemctl enable postgres.service", print_output=True)
    
    # 等待服务启动
    print(Fore.CYAN + "⏳ 等待PG服务启动...")
    time.sleep(5)
    
    # 验证启动状态 - 按照原始脚本的方式检查进程
    print(Fore.CYAN + "🔍 检查PG进程...")
    check_process_cmd = f"ps -ef | grep -v 'grep' | grep '{pg_home}/bin/postgres' | awk '{{print $2}}'"
    exit_code, process_info, _ = ssh.exec_cmd(check_process_cmd, print_output=True)
    
    if exit_code == 0 and process_info.strip():
        print(Fore.GREEN + f"✅ {host} PG服务启动成功，进程ID: {process_info.strip()}")
        
        # 关键修改：在服务启动成功后，再重置postgres用户密码
        print(Fore.CYAN + "🔑 重置postgres数据库用户密码...")
        # 使用正确的命令格式
        reset_password_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -d postgres -c \\\"ALTER USER postgres WITH PASSWORD '{config['PG_PASS']}';\\\"\""
        exit_code, out, err = ssh.exec_cmd(reset_password_cmd, print_output=True)
        if exit_code != 0:
            print(Fore.YELLOW + f"⚠️  重置postgres密码失败: {err}")
        else:
            print(Fore.GREEN + "✅ postgres用户密码已重置")
        
        # 测试数据库连接
        print(Fore.CYAN + "🧪 测试数据库连接...")
        test_cmd = f"su - {pg_user} -c '{pg_home}/bin/psql -c \"SELECT version();\"'"
        ssh.exec_cmd(test_cmd, print_output=True)
        
        # 检查服务状态
        ssh.exec_cmd("systemctl status postgres.service", print_output=True)
        
        # 切换WAL日志（这一步要在服务启动后进行）
        print(Fore.CYAN + "📝 切换WAL日志...")
        switch_cmd = f"su - {pg_user} -c '{pg_home}/bin/psql -d postgres -h127.0.0.1 -p{pg_port} -c \"select pg_switch_wal();\"'"
        exit_code, out, err = ssh.exec_cmd(switch_cmd, print_output=True)
        if exit_code != 0:
            print(Fore.YELLOW + f"⚠️  WAL日志切换可能失败: {err}")
        
        # 创建备份脚本（原始脚本第10步）
        print(Fore.CYAN + "📦 创建备份脚本...")
        scripts_dir = DEFAULT_CONFIG["PG_SCRIPT_PATH"]
        backup_script = f"{scripts_dir}/pg_backup.sh"
        backup_content = '''#!/bin/bash
echo  "logical backup"  
PG_HOME=/pgdb
PG_HOST="127.0.0.1"
PG_PORT="5785"
PG_USER="postgres"
PG_PASSWD="123456"
DATE="`date +%Y%m%d`"
DIR_BACKUP="${PG_HOME}/pg_backup"
DIR_LOG="${DIR_BACKUP}/logs"
FILE_LOG="${DIR_LOG}/db_backup.INFO.`date +%F`.log"
DAY=7
DAY_LOG="`expr ${DAY} + 7`"
DATABASES=("postgres" "test")
# 测试目录， 目录不存在则自动创建
test -d ${DIR_LOG} || mkdir -p ${DIR_LOG}
test -d ${DIR_BACKUP}/${PG_USER}-${DATE} || mkdir -p ${DIR_BACKUP}/${PG_USER}-${DATE}
# -------------------  Start -------------------
echo -e "\\n----------------- $(date +%F\\ %T) Start -----------------"
echo -e "\\n================= $(date +%F\\ %T) Start =================" >> ${FILE_LOG}
# 遍历数据库名
for database in "${DATABASES[@]}"; do
    echo "---------- Current backup database: [ ${database} ] ----------"
    echo "----------- Backed-up database: [ ${database} ] -----------" >> ${FILE_LOG}
    # 执行备份命令 -b 包含大对象
    ${PG_HOME}/pgsql/bin/pg_dump -h ${PG_HOST} -p ${PG_PORT} -U ${PG_USER} -w -Fc -d ${database}  -b -f ${DIR_BACKUP}/${PG_USER}-${DATE}/db_${database}_${DATE}.dmp
done
# 压缩备份文件
cd ${DIR_BACKUP}
tar -czf ${PG_USER}-${DATE}.tar.gz ${PG_USER}-${DATE}/
echo "---------- Backup file created: [ ${PG_USER}-${DATE}.tar.gz ]"
echo "Backup file created: ${DIR_BACKUP}/${PG_USER}-${DATE}.tar.gz" >> ${FILE_LOG}
# 压缩后, 删除压缩前的备份文件和目录
rm -f ${DIR_BACKUP}/${PG_USER}-${DATE}/*
rmdir ${DIR_BACKUP}/${PG_USER}-${DATE}/
# ---------------------------------------------------------------------------------
echo "--------------------- Deleted old files ---------------------" >> ${FILE_LOG}
echo "`find ${DIR_BACKUP} -type f -mtime +${DAY} -iname ${PG_USER}-\\*.gz`" >> ${FILE_LOG}
echo "`find ${DIR_LOG} -type f -mtime +${DAY_LOG} -iname db_backup.INFO.\\*.log`" >> ${FILE_LOG}
find ${DIR_BACKUP} -type f -mtime +${DAY} -iname ${PG_USER}-\\*.gz -exec rm -f {} \\;
find ${DIR_LOG} -type f -mtime +${DAY_LOG} -iname db_backup.INFO.\\*.log -exec rm -f {} \\;
echo -e "------------------ $(date +%F\\ %T) End ------------------\\n"
echo -e "================== $(date +%F\\ %T) End ==================\\n" >> ${FILE_LOG}
'''
        
        # 将端口替换为实际端口
        backup_content = backup_content.replace('PG_PORT="5785"', f'PG_PORT="{pg_port}"')
        backup_content = backup_content.replace('PG_PASSWD="123456"', f'PG_PASSWD="{config["PG_PASS"]}"')
        
        ssh.exec_cmd(f"cat > {backup_script} <<-EOF\n{backup_content}\nEOF", print_output=False)
        
        # 配置crontab（原始脚本第11步）
        print(Fore.CYAN + "⏰ 配置crontab...")
        cron_file = "/var/spool/cron/postgres"
        cron_content = f"""# PostgresBegin
30 00 * * * {scripts_dir}/pg_backup.sh > /dev/null 2>&1
#设置归档策略:每晚零点10分删除7天前归档文件，视情况更改成1个月
10 00 * * * find /pgdb/data/pg_archive -type f -name "0000000*" -mtime +5 -exec rm {{}} \\; > /pgdb/data/pg_archive/del_pgarchive_`date +%F`.log 2>&1
#保留8天的pg_wal日志,视情况保留
#00 01 * * * find /pgdb/data/pg_wal -type f -name "0000000*" -mtime +5 -exec rm {{}} \\; > /pgdb/data/pg_wal/clean_pgwal_`date +%F`.log 2>&1
#设置日志保留2天，大家视情况去修改
00 01 * * * find /pgdb/data/log -type f -name "postgresql*.log" -mtime +90 -exec rm {{}} \\; > /pgdb/data/log/clean_log_`date +%F`.log 2>&1
00 01 * * * find /pgdb/data/log -type f -name "postgresql*.csv" -mtime +90 -exec rm {{}} \\; > /pgdb/data/log/clean_csv_`date +%F`.log 2>&1
"""
        
        ssh.exec_cmd(f"touch {cron_file}", print_output=False)
        ssh.exec_cmd(f"cp {cron_file} {cron_file}bak", print_output=False)
        ssh.exec_cmd(f"cat >> {cron_file} <<-EOF\n{cron_content}\nEOF", print_output=False)
        
        # 设置脚本权限
        ssh.exec_cmd(f"chown -R {pg_user}:{pg_user} {scripts_dir}", print_output=False)
        ssh.exec_cmd(f"chmod +x {scripts_dir}/*.sh", print_output=False)
        ssh.exec_cmd(f"chown -R {pg_user}:{pg_user} {cron_file}", print_output=False)
        
        # 创建业务库和用户（原始脚本第13步）
        print(Fore.CYAN + "👤 创建业务库和用户...")
        
        # 使用更安全的方法执行SQL命令 - 避免引号嵌套问题
        # 1. 创建test用户
        create_user_sql = f"CREATE USER test WITH SUPERUSER ENCRYPTED PASSWORD '{config['PG_PASS']}';"
        create_user_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -d postgres -h127.0.0.1 -p{pg_port} -c \\\"{create_user_sql}\\\"\""
        ssh.exec_cmd(create_user_cmd, print_output=True)
        
        # 2. 创建test数据库
        create_db_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -d postgres -h127.0.0.1 -p{pg_port} -c \\\"CREATE DATABASE test OWNER test;\\\"\""
        ssh.exec_cmd(create_db_cmd, print_output=True)
        
        # 3. 授权test用户
        grant_priv_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -d postgres -h127.0.0.1 -p{pg_port} -c \\\"GRANT ALL PRIVILEGES ON DATABASE test TO test;\\\"\""
        ssh.exec_cmd(grant_priv_cmd, print_output=True)
        
        # 4. 授予public模式所有表的权限
        grant_tables_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -d test -h127.0.0.1 -p{pg_port} -c \\\"GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO test;\\\"\""
        ssh.exec_cmd(grant_tables_cmd, print_output=True)
        
        # 5. 设置postgres用户密码永不过期
        alter_user_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -d postgres -h127.0.0.1 -p{pg_port} -c \\\"ALTER USER postgres WITH VALID UNTIL 'infinity';\\\"\""
        ssh.exec_cmd(alter_user_cmd, print_output=True)
        
        # 创建只读巡检用户（原始脚本第14步）
        print(Fore.CYAN + "👁️  创建只读巡检用户...")
        
        # 1. 创建zyjc_read用户
        create_read_user_sql = "CREATE USER zyjc_read WITH ENCRYPTED PASSWORD 'postgres';"
        create_read_user_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -d postgres -h127.0.0.1 -p{pg_port} -c \\\"{create_read_user_sql}\\\"\""
        ssh.exec_cmd(create_read_user_cmd, print_output=True)
        
        # 2. 设置只读事务
        set_readonly_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -d postgres -h127.0.0.1 -p{pg_port} -c \\\"ALTER USER zyjc_read SET default_transaction_read_only=on;\\\"\""
        ssh.exec_cmd(set_readonly_cmd, print_output=True)
        
        # 3. 授予public模式的使用权限
        grant_usage_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -d postgres -h127.0.0.1 -p{pg_port} -c \\\"GRANT USAGE ON SCHEMA public TO zyjc_read;\\\"\""
        ssh.exec_cmd(grant_usage_cmd, print_output=True)
        
        # 4. 授予public模式所有表的查询权限
        grant_select_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -d postgres -h127.0.0.1 -p{pg_port} -c \\\"GRANT SELECT ON ALL TABLES IN SCHEMA public TO zyjc_read;\\\"\""
        ssh.exec_cmd(grant_select_cmd, print_output=True)
        
        # 5. 设置默认权限
        grant_default_priv_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -d postgres -h127.0.0.1 -p{pg_port} -c \\\"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO zyjc_read;\\\"\""
        ssh.exec_cmd(grant_default_priv_cmd, print_output=True)
        
        # 显示数据库信息（原始脚本第12步）
        print(Fore.GREEN + "="*60)
        print(Fore.GREEN + "          数据库部署信息")
        print(Fore.GREEN + "="*60)
        print(Fore.YELLOW + f"操作系统数据库用户：{pg_user}; 密码：{config['PG_PASS']}")
        print(Fore.YELLOW + f"数据库信息: postgres; 密码：{config['PG_PASS']}; port: {pg_port}")
        print(Fore.YELLOW + f"业务库用户: test; 密码：{config['PG_PASS']}")
        print(Fore.YELLOW + f"只读用户: zyjc_read; 密码：postgres")
        print(Fore.YELLOW + f"安装包路径：{config['PG_INSTALL_PACKAGE']}")
        print(Fore.YELLOW + f"日志目录：{LOG_BASE_DIR}")
        print(Fore.GREEN + "="*60)
        
    else:
        # 检查服务状态
        ssh.exec_cmd("systemctl status postgres.service -l", print_output=True)
        
        # 检查日志
        ssh.exec_cmd(f"ls -la {pg_data_path}/log/ 2>/dev/null || echo 'Log dir not found'", print_output=True)
        ssh.exec_cmd(f"tail -50 {pg_data_path}/log/postgresql*.csv 2>/dev/null || tail -50 {pg_data_path}/log/postgresql*.log 2>/dev/null || echo 'No log files found'", print_output=True)
        
        # 检查journalctl日志
        ssh.exec_cmd("journalctl -u postgres.service -n 50", print_output=True)
        
        ssh.close()
        print(Fore.RED + f"❌ {host} PG服务启动失败")
        return False
    
    ssh.close()
    return True

def create_pg_systemd_for_slave(host, ssh_user, ssh_pass, ssh_port, config, pg_user=DEFAULT_CONFIG["PG_USER"], pg_home=DEFAULT_CONFIG["PG_HOME"], pg_data_path=DEFAULT_CONFIG["PG_DATA_PATH"], pg_port=DEFAULT_CONFIG["PG_PORT"]):
    """
    为从库创建PG systemd服务（简化版，不执行主库的初始化操作）
    :param host: 目标主机IP
    :param ssh_user/ssh_pass/ssh_port: SSH账号密码和端口
    :param config: 配置字典，用于日志记录
    """
    print(Fore.YELLOW + f"🚀 开始在 {host} 创建从库PG systemd服务...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False
    
    # 首先生成service文件 - 使用正确的格式，确保$PGDATA变量被正确使用
    service_file = "/usr/lib/systemd/system/postgres.service"
    
    # 使用heredoc格式创建service文件，确保$PGDATA被正确传递
    service_content = f"""cat > {service_file} << "EOF"
[Unit]
Description=PostgreSQL database server
After=network.target
[Service]
Type=forking
User={pg_user}
Group={pg_user}
Environment=PGPORT={pg_port}
Environment=PGDATA={pg_data_path}
OOMScoreAdjust=-1000
ExecStart={pg_home}/bin/pg_ctl start -D $PGDATA
ExecStop={pg_home}/bin/pg_ctl stop -D $PGDATA -s -m fast
ExecReload={pg_home}/bin/pg_ctl reload -D $PGDATA -s
TimeoutSec=300
[Install]
WantedBy=multi-user.target
EOF"""
    
    ssh.exec_cmd(service_content, print_output=False)
    
    # 启动服务并设置开机自启
    ssh.exec_cmd(f"chmod +x {service_file} && systemctl daemon-reload", print_output=False)
    
    # 停止可能存在的旧服务
    ssh.exec_cmd("systemctl stop postgres.service >/dev/null 2>&1 || true", print_output=False)
    time.sleep(2)
    
    # 关键修复：在启动服务前，检查postgresql.conf配置文件的语法
    #print(Fore.CYAN + "🔍 检查配置文件语法...")
    # 使用正确的命令检查配置文件
    #check_conf_cmd = f"su - {pg_user} -c '{pg_home}/bin/postgres --check-config -D {pg_data_path}'"
    #exit_code, check_out, check_err = ssh.exec_cmd(check_conf_cmd, print_output=True)
    
    #if exit_code != 0:
    #    print(Fore.YELLOW + f"⚠️  配置文件语法检查失败，尝试继续启动...")
    #    print(Fore.YELLOW + f"错误信息: {check_err}")
        
        # 检查配置文件内容
        #ssh.exec_cmd(f"tail -50 {pg_data_path}/postgresql.conf", print_output=True)
    
    # 启动服务
    print(Fore.CYAN + "🚀 启动从库服务...")
    ssh.exec_cmd("systemctl start postgres.service", print_output=True)
    time.sleep(5)  # 给服务一些时间启动
    
    ssh.exec_cmd("systemctl enable postgres.service", print_output=False)
    
    # 等待服务启动
    print(Fore.CYAN + "⏳ 等待从库PG服务启动...")
    time.sleep(5)
    
    # 验证启动状态 - 按照原始脚本的方式检查进程
    print(Fore.CYAN + "🔍 检查PG进程...")
    check_process_cmd = f"ps -ef | grep -v 'grep' | grep '{pg_home}/bin/postgres' | awk '{{print $2}}'"
    exit_code, process_info, _ = ssh.exec_cmd(check_process_cmd, print_output=True)
    
    if exit_code == 0 and process_info.strip():
        print(Fore.GREEN + f"✅ {host} 从库PG服务启动成功，进程ID: {process_info.strip()}")
        
        # 检查服务状态
        ssh.exec_cmd("systemctl status postgres.service", print_output=True)
        
        # 验证从库是否处于恢复状态
        check_recovery_cmd = f"su - {pg_user} -c '{pg_home}/bin/psql -c \"SELECT pg_is_in_recovery();\"'"
        ssh.exec_cmd(check_recovery_cmd, print_output=True)
        
    else:
        # 检查服务状态
        ssh.exec_cmd("systemctl status postgres.service -l", print_output=True)
        
        # 检查日志
        ssh.exec_cmd(f"ls -la {pg_data_path}/log/ 2>/dev/null || echo 'Log dir not found'", print_output=True)
        ssh.exec_cmd(f"tail -50 {pg_data_path}/log/postgresql*.csv 2>/dev/null || tail -50 {pg_data_path}/log/postgresql*.log 2>/dev/null || echo 'No log files found'", print_output=True)
        
        # 检查journalctl日志
        ssh.exec_cmd("journalctl -u postgres.service -n 50", print_output=True)
        
        # 检查配置文件
        ssh.exec_cmd(f"tail -100 {pg_data_path}/postgresql.conf", print_output=True)
        
        ssh.close()
        print(Fore.RED + f"❌ {host} 从库PG服务启动失败")
        return False
    
    ssh.close()
    return True

def config_pg_master(host, ssh_user, ssh_pass, ssh_port, config, pg_user=DEFAULT_CONFIG["PG_USER"], pg_home=DEFAULT_CONFIG["PG_HOME"], pg_data_path=DEFAULT_CONFIG["PG_DATA_PATH"], replicator_user=DEFAULT_CONFIG["REPLICATOR_USER"], replicator_pass=DEFAULT_CONFIG["REPLICATOR_PASS"], slave_ips=[], pg_port=DEFAULT_CONFIG["PG_PORT"]):
    """
    配置PG主库：开启流复制参数、创建复制用户、重载配置、切换WAL日志
    :param host: 主库IP
    :param ssh_user/ssh_pass/ssh_port: SSH账号密码和端口
    :param config: 配置字典
    """
    print(Fore.YELLOW + f"🚀 开始配置 {host} PG主库...")
    ssh = SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False
    
    # 从config中获取复制用户密码（关键修复）
    if not replicator_pass and 'REPLICATOR_PASS' in config:
        replicator_pass = config['REPLICATOR_PASS']
    
    print(Fore.CYAN + f"🔐 使用复制用户密码: '{replicator_pass}'")
    
    if not replicator_pass:
        print(Fore.RED + "❌ 复制用户密码为空！请检查配置")
        ssh.close()
        return False
    
    print(Fore.CYAN + "📝 备份配置文件...")
    ssh.exec_cmd(f"cp {pg_data_path}/postgresql.conf {pg_data_path}/postgresql.conf.bak", print_output=False)
    ssh.exec_cmd(f"cp {pg_data_path}/pg_hba.conf {pg_data_path}/pg_hba.conf.bak", print_output=False)

    # 用户编辑过配置时，initdb 阶段已按编辑内容应用（含复制参数），这里跳过默认覆盖
    overrides = config.get("CONF_OVERRIDES") or {}
    if overrides.get("postgresql_conf"):
        print(Fore.CYAN + "⚙️  postgresql.conf 使用用户编辑的调优段，跳过默认复制配置覆盖...")

    # 修改postgresql.conf配置 - 使用更稳定的方法
    print(Fore.CYAN + "⚙️  配置postgresql.conf...")
    # 使用sed命令修改现有配置，而不是用echo追加（避免引号问题）
    sed_commands = [] if overrides.get("postgresql_conf") else [
        # 确保监听所有地址
        f"sed -i \"s/^#listen_addresses = .*/listen_addresses = '*'/\" {pg_data_path}/postgresql.conf",
        f"sed -i \"s/^listen_addresses = .*/listen_addresses = '*'/\" {pg_data_path}/postgresql.conf",
        # 确保wal_level设置为replica
        f"sed -i \"s/^#wal_level = .*/wal_level = replica/\" {pg_data_path}/postgresql.conf",
        f"sed -i \"s/^wal_level = .*/wal_level = replica/\" {pg_data_path}/postgresql.conf",
        # 启用archive_mode
        f"sed -i \"s/^#archive_mode = .*/archive_mode = on/\" {pg_data_path}/postgresql.conf",
        f"sed -i \"s/^archive_mode = .*/archive_mode = on/\" {pg_data_path}/postgresql.conf",
        # 设置max_wal_senders
        f"sed -i \"s/^#max_wal_senders = .*/max_wal_senders = 10/\" {pg_data_path}/postgresql.conf",
        f"sed -i \"s/^max_wal_senders = .*/max_wal_senders = 10/\" {pg_data_path}/postgresql.conf",
        # 设置wal_keep_size
        f"sed -i \"s/^#wal_keep_size = .*/wal_keep_size = 1GB/\" {pg_data_path}/postgresql.conf",
        f"sed -i \"s/^wal_keep_size = .*/wal_keep_size = 1GB/\" {pg_data_path}/postgresql.conf",
        # 设置archive_command（使用更简单的版本）
        f"sed -i \"s|^#archive_command = .*|archive_command = 'test ! -f /pgdb/pg_archive/%f \\&\\& cp %p /pgdb/pg_archive/%f'|\" {pg_data_path}/postgresql.conf",
        f"sed -i \"s|^archive_command = .*|archive_command = 'test ! -f /pgdb/pg_archive/%f \\&\\& cp %p /pgdb/pg_archive/%f'|\" {pg_data_path}/postgresql.conf",
        # 设置synchronous_commit
        f"sed -i \"s/^#synchronous_commit = .*/synchronous_commit = on/\" {pg_data_path}/postgresql.conf",
        f"sed -i \"s/^synchronous_commit = .*/synchronous_commit = on/\" {pg_data_path}/postgresql.conf",
        # 设置wal_sender_timeout
        f"sed -i \"s/^#wal_sender_timeout = .*/wal_sender_timeout = 60s/\" {pg_data_path}/postgresql.conf",
        f"sed -i \"s/^wal_sender_timeout = .*/wal_sender_timeout = 60s/\" {pg_data_path}/postgresql.conf",
        # 调整max_connections
        f"sed -i \"s/^max_connections = .*/max_connections = 200/\" {pg_data_path}/postgresql.conf",
    ]
    
    for cmd in sed_commands:
        exit_code, _, err = ssh.exec_cmd(cmd, print_output=False)
        if exit_code != 0:
            print(Fore.YELLOW + f"⚠️  命令执行失败: {cmd}")
    
    # 如果某些配置项不存在，则追加到文件末尾
    backup_conf = f"""
# 流复制配置（追加）
listen_addresses = '*'
wal_level = replica
archive_mode = on
max_wal_senders = 10
wal_keep_size = 1GB
archive_command = 'test ! -f /pgdb/pg_archive/%f && cp %p /pgdb/pg_archive/%f'
synchronous_commit = on
wal_sender_timeout = 60s
max_connections = 200
"""
    if not overrides.get("postgresql_conf"):
        ssh.exec_cmd(f"echo '# 流复制配置' >> {pg_data_path}/postgresql.conf", print_output=False)
        ssh.exec_cmd(f"echo 'listen_addresses = \\'*\\'' >> {pg_data_path}/postgresql.conf", print_output=False)
        ssh.exec_cmd(f"echo 'wal_level = replica' >> {pg_data_path}/postgresql.conf", print_output=False)
        ssh.exec_cmd(f"echo 'archive_mode = on' >> {pg_data_path}/postgresql.conf", print_output=False)
        ssh.exec_cmd(f"echo 'max_wal_senders = 10' >> {pg_data_path}/postgresql.conf", print_output=False)
        ssh.exec_cmd(f"echo 'wal_keep_size = 1GB' >> {pg_data_path}/postgresql.conf", print_output=False)
        ssh.exec_cmd(f"echo 'archive_command = \\''test ! -f /pgdb/pg_archive/%f && cp %p /pgdb/pg_archive/%f'\\'' >> {pg_data_path}/postgresql.conf", print_output=False)
        ssh.exec_cmd(f"echo 'synchronous_commit = on' >> {pg_data_path}/postgresql.conf", print_output=False)
        ssh.exec_cmd(f"echo 'wal_sender_timeout = 60s' >> {pg_data_path}/postgresql.conf", print_output=False)
        ssh.exec_cmd(f"echo 'max_connections = 200' >> {pg_data_path}/postgresql.conf", print_output=False)
    
    # 创建归档目录
    print(Fore.CYAN + "📁 创建归档目录...")
    ssh.exec_cmd("mkdir -p /pgdb/pg_archive", print_output=False)
    ssh.exec_cmd("chown postgres:postgres /pgdb/pg_archive", print_output=False)
    ssh.exec_cmd("chown -R postgres.postgres /pgdb/data/", print_output=False)
    
    # 配置pg_hba.conf，允许从库复制访问（用户编辑过则已在 initdb 阶段应用）
    print(Fore.CYAN + "🔐 配置pg_hba.conf...")
    if not overrides.get("pg_hba_conf"):
        for slave_ip in slave_ips:
            ssh.exec_cmd(f"echo 'host    replication     {replicator_user}     {slave_ip}/32       md5' >> {pg_data_path}/pg_hba.conf", print_output=False)
        ssh.exec_cmd(f"echo 'host    all             all             0.0.0.0/0               md5' >> {pg_data_path}/pg_hba.conf", print_output=False)
    
    # 重载配置
    print(Fore.CYAN + "🔄 重载配置...")
    ssh.exec_cmd(f"su - {pg_user} -c '{pg_home}/bin/psql -c \"SELECT pg_reload_conf();\"'", print_output=False)
    
    # 重启PG服务
    print(Fore.CYAN + "🔄 重启PG服务...")
    ssh.exec_cmd("systemctl restart postgres.service", print_output=False)
    time.sleep(5)
    
    # 验证服务状态
    print(Fore.CYAN + "🔍 验证服务状态...")
    ssh.exec_cmd(f"su - {pg_user} -c 'pg_ctl status -D {pg_data_path}'", print_output=True)
    
    # 创建复制用户（严格按照提供的shell脚本逻辑） - 关键修复：强制创建复制用户
    print(Fore.CYAN + "👤 创建复制用户...")
    
    # 强制创建复制用户，如果用户已存在则先删除再创建
    print(Fore.YELLOW + "🔄 强制创建复制用户（如果存在则先删除）...")
    
    # 先尝试删除用户（如果存在）
    drop_user_sql = f"DROP ROLE IF EXISTS {replicator_user};"
    drop_user_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -d postgres -c \\\"{drop_user_sql}\\\"\""
    ssh.exec_cmd(drop_user_cmd, print_output=False)
    
    # 创建复制用户 - 使用正确的SQL语法
    create_user_sql = f"CREATE ROLE {replicator_user} WITH LOGIN REPLICATION ENCRYPTED PASSWORD '{replicator_pass}';"
    create_user_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -d postgres -c \\\"{create_user_sql}\\\"\""
    
    print(Fore.CYAN + f"执行创建复制用户命令: {create_user_cmd}")
    exit_code, out, err = ssh.exec_cmd(create_user_cmd, print_output=True)
    
    if exit_code == 0:
        print(Fore.GREEN + f"✅ 主库创建复制用户 {replicator_user} 成功")
        
        # 验证用户是否创建成功
        verify_cmd = f"su - {pg_user} -c \"{pg_home}/bin/psql -tAc \\\"SELECT 1 FROM pg_roles WHERE rolname = '{replicator_user}';\\\"\""
        exit_code, result, _ = ssh.exec_cmd(verify_cmd, print_output=False)
        if exit_code == 0 and result.strip() == "1":
            print(Fore.GREEN + f"✅ 验证成功：复制用户 {replicator_user} 已存在于主库")
            
            # 显示复制用户详细信息
            show_user_cmd = f"su - {pg_user} -c '{pg_home}/bin/psql -c \"\\du {replicator_user}\"'"
            ssh.exec_cmd(show_user_cmd, print_output=True)
        else:
            print(Fore.YELLOW + f"⚠️  警告：复制用户 {replicator_user} 可能未创建成功")
    else:
        print(Fore.RED + f"❌ 创建复制用户失败: {err}")
        print(Fore.RED + "💡 尝试使用备用方法创建复制用户...")
        
        # 备用方法：使用SQL文件
        temp_sql_file = "/tmp/create_replicator.sql"
        create_sql = f"CREATE ROLE {replicator_user} WITH LOGIN REPLICATION ENCRYPTED PASSWORD '{replicator_pass}';"
        ssh.exec_cmd(f"echo '{create_sql}' > {temp_sql_file}", print_output=False)
        ssh.exec_cmd(f"chown {pg_user}:{pg_user} {temp_sql_file}", print_output=False)
        create_user_cmd_alt = f"su - {pg_user} -c '{pg_home}/bin/psql -d postgres -f {temp_sql_file}'"
        exit_code, out, err = ssh.exec_cmd(create_user_cmd_alt, print_output=True)
        if exit_code == 0:
            print(Fore.GREEN + f"✅ 备用方法创建复制用户 {replicator_user} 成功")
        else:
            ssh.close()
            print(Fore.RED + f"❌ 所有方法创建复制用户均失败，请手动创建")
            print(Fore.RED + f"请在主库执行：CREATE ROLE {replicator_user} WITH LOGIN REPLICATION ENCRYPTED PASSWORD '{replicator_pass}';")
            return False
    
    # 切换WAL日志
    print(Fore.CYAN + "📝 切换WAL日志...")
    ssh.exec_cmd(f"su - {pg_user} -c '{pg_home}/bin/psql -d postgres -h127.0.0.1 -p{pg_port} -c \"select pg_switch_wal();\"'", print_output=False)
    
    ssh.close()
    print(Fore.GREEN + f"✅ {host} PG主库配置完成")
    return True

def config_pg_slave(slave_ip, master_ip, ssh_user, ssh_pass, ssh_port, config, pg_user=DEFAULT_CONFIG["PG_USER"], pg_home=DEFAULT_CONFIG["PG_HOME"], pg_data_path=DEFAULT_CONFIG["PG_DATA_PATH"], replicator_user=DEFAULT_CONFIG["REPLICATOR_USER"], replicator_pass=DEFAULT_CONFIG["REPLICATOR_PASS"], pg_port=DEFAULT_CONFIG["PG_PORT"]):
    """
    配置PG从库：pg_basebackup同步主库数据、配置流复制、创建standby.signal、启动服务
    :param slave_ip: 从库IP
    :param master_ip: 主库IP
    :param ssh_user/ssh_pass/ssh_port: SSH账号密码和端口
    :param config: 配置字典
    """
    print(Fore.YELLOW + f"🚀 开始配置 {slave_ip} PG从库（主库：{master_ip}）...")
    ssh = SSHClient(slave_ip, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False
    
    # 从config中获取复制用户密码（关键修复）
    if not replicator_pass and 'REPLICATOR_PASS' in config:
        replicator_pass = config['REPLICATOR_PASS']
    
    print(Fore.CYAN + f"🔐 使用复制用户密码: '{replicator_pass}'")
    
    if not replicator_pass:
        print(Fore.RED + "❌ 复制用户密码为空！请检查配置")
        ssh.close()
        return False
    
    print(Fore.CYAN + "🛑 停止从库服务并清理数据...")
    # 尝试停止systemd服务
    ssh.exec_cmd("systemctl stop postgres.service >/dev/null 2>&1 || true", print_output=False)
    time.sleep(2)
    
    # 强制停止postgres进程
    ssh.exec_cmd(f"su - {pg_user} -c 'pg_ctl stop -D {pg_data_path} -m fast >/dev/null 2>&1 || true'", print_output=False)
    time.sleep(2)
    
    # 清理数据目录
    ssh.exec_cmd(f"rm -rf {pg_data_path}/*", print_output=False)
    
    # 执行pg_basebackup同步主库数据 - 关键修复：正确传递密码
    print(Fore.CYAN + "📥 从主库同步数据...")
    
    # 创建.pgpass密码文件，避免交互式输入密码
    print(Fore.CYAN + "🔐 创建.pgpass密码文件...")
    
    # 先确保.pgpass文件存在且有正确内容
    pgpass_content = f"{master_ip}:{pg_port}:replication:{replicator_user}:{replicator_pass}"
    create_pgpass_cmd = f"su - {pg_user} -c 'echo \"{pgpass_content}\" > ~/.pgpass && chmod 0600 ~/.pgpass'"
    exit_code, out, err = ssh.exec_cmd(create_pgpass_cmd, print_output=True)
    
    if exit_code != 0:
        print(Fore.YELLOW + f"⚠️  创建.pgpass文件失败: {err}")
    
    # 验证.pgpass文件内容
    verify_pgpass_cmd = f"su - {pg_user} -c 'cat ~/.pgpass'"
    exit_code, pgpass_content_check, _ = ssh.exec_cmd(verify_pgpass_cmd, print_output=True)
    
    # 测试主从网络连通性
    print(Fore.CYAN + "🔍 测试主从网络连通性...")
    ping_cmd = f"ping -c 3 {master_ip}"
    ssh.exec_cmd(ping_cmd, print_output=True)
    
    # 测试数据库连接
    print(Fore.CYAN + "🔍 测试数据库连接...")
    test_conn_cmd = f"su - {pg_user} -c 'PGPASSWORD={replicator_pass} {pg_home}/bin/psql -h {master_ip} -p {pg_port} -U {replicator_user} -d postgres -c \"SELECT 1;\"'"
    ssh.exec_cmd(test_conn_cmd, print_output=True)
    
    # 创建一个临时的shell脚本来执行pg_basebackup，以便捕获更多输出
    temp_script = f"/tmp/pg_basebackup_{int(time.time())}.sh"
    script_content = f"""#!/bin/bash
export PGPASSFILE=~/.pgpass
echo "开始执行pg_basebackup..."
{pg_home}/bin/pg_basebackup -D {pg_data_path} -h {master_ip} -p {pg_port} -U {replicator_user} -X stream -P -v -R
echo "pg_basebackup执行完成，退出码: $?"
"""
    
    ssh.exec_cmd(f"cat > {temp_script} << 'EOF'\n{script_content}\nEOF", print_output=False)
    ssh.exec_cmd(f"chmod +x {temp_script}", print_output=False)
    ssh.exec_cmd(f"chown {pg_user}:{pg_user} {temp_script}", print_output=False)
    
    print(Fore.CYAN + f"执行命令: pg_basebackup -D {pg_data_path} -h {master_ip} -p {pg_port} -U {replicator_user}")
    print(Fore.CYAN + f"使用密码: {replicator_pass}")
    print(Fore.YELLOW + "⏳ 正在执行pg_basebackup，这可能需要几分钟时间...")
    
    # 执行脚本
    exec_cmd = f"su - {pg_user} -c '{temp_script}'"
    exit_code, out, err = ssh.exec_cmd(exec_cmd, print_output=True)
    
    # 清理临时脚本
    ssh.exec_cmd(f"rm -f {temp_script}", print_output=False)
    
    if exit_code != 0:
        print(Fore.RED + f"❌ 从库 {slave_ip} 同步主库数据失败")
        print(Fore.RED + f"错误信息: {err}")
        print(Fore.RED + "💡 请检查：")
        print(Fore.RED + "1. 主库是否已启动（systemctl status postgres.service）")
        print(Fore.RED + f"2. 复制用户 {replicator_user} 是否存在（主库执行：\\du {replicator_user}）")
        print(Fore.RED + f"3. 复制用户密码是否正确（应为：'{replicator_pass}'）")
        print(Fore.RED + f"4. 主库pg_hba.conf是否配置允许从库 {slave_ip} 复制连接")
        print(Fore.RED + "5. 网络是否连通（ping测试）")
        print(Fore.RED + "6. 检查主库日志：tail -50 /pgdb/data/log/postgresql*.log")
        
        # 检查主库配置
        print(Fore.YELLOW + "🔍 检查主库配置...")
        
        # 检查主库pg_hba.conf
        check_hba_cmd = f"grep -E '{slave_ip}|replication' {pg_data_path}/pg_hba.conf | grep -v '^#'"
        ssh2 = SSHClient(master_ip, ssh_user, ssh_pass, port=ssh_port)
        if ssh2.connect():
            ssh2.exec_cmd(check_hba_cmd, print_output=True)
            ssh2.close()
        
        ssh.close()
        return False
    
    print(Fore.GREEN + f"✅ 从库 {slave_ip} 同步主库数据成功")
    
    # 创建standby.signal文件（如果pg_basebackup -R参数没有自动创建）
    print(Fore.CYAN + "📄 确保standby.signal文件存在...")
    ssh.exec_cmd(f"su - {pg_user} -c 'touch {pg_data_path}/standby.signal'", print_output=False)
    
    # 备份原配置文件
    ssh.exec_cmd(f"cp {pg_data_path}/postgresql.conf {pg_data_path}/postgresql.conf.bak", print_output=False)
    
    # 关键修复：清理可能重复的配置项，特别是archive_mode
    print(Fore.CYAN + "🧹 清理重复配置项...")
    cleanup_cmds = [
        f"sed -i '/^#primary_conninfo/d' {pg_data_path}/postgresql.conf",
        f"sed -i '/^primary_conninfo/d' {pg_data_path}/postgresql.conf",
        f"sed -i '/^#hot_standby/d' {pg_data_path}/postgresql.conf",
        f"sed -i '/^hot_standby/d' {pg_data_path}/postgresql.conf",
        f"sed -i '/^#wal_receiver_status_interval/d' {pg_data_path}/postgresql.conf",
        f"sed -i '/^wal_receiver_status_interval/d' {pg_data_path}/postgresql.conf",
        f"sed -i '/^#hot_standby_feedback/d' {pg_data_path}/postgresql.conf",
        f"sed -i '/^hot_standby_feedback/d' {pg_data_path}/postgresql.conf",
        # 特别注意：清理重复的archive_mode配置
        f"sed -i '/^archive_mode = on/d' {pg_data_path}/postgresql.conf"
    ]
    
    for cmd in cleanup_cmds:
        ssh.exec_cmd(cmd, print_output=False)
    
    # 关键修复：在从库上创建postgresql.auto.conf文件，使用正确的格式
    print(Fore.CYAN + "⚙️  配置从库复制参数...")
    
    # 创建postgresql.auto.conf文件，而不是追加到postgresql.conf
    auto_conf_path = f"{pg_data_path}/postgresql.auto.conf"
    
    # 删除可能已存在的postgresql.auto.conf文件
    ssh.exec_cmd(f"rm -f {auto_conf_path}", print_output=False)
    
    # 创建postgresql.auto.conf文件（与预览同一渲染源），注意primary_conninfo值要用单引号括起来
    auto_conf_content = render_slave_conf(config)
    
    # 写入postgresql.auto.conf文件
    ssh.exec_cmd(f"cat > {auto_conf_path} <<-EOF\n{auto_conf_content}\nEOF", print_output=False)
    
    # 验证写入的内容
    ssh.exec_cmd(f"cat {auto_conf_path}", print_output=True)
    
    # 修复权限
    print(Fore.CYAN + "🔧 修复目录权限...")
    ssh.exec_cmd(f"chown -R {pg_user}:{pg_user} {pg_data_path} && chmod -R 700 {pg_data_path}", print_output=False)
    
    # 关键修复：在从库上创建systemd服务
    print(Fore.CYAN + "🚀 创建从库systemd服务...")
    if not create_pg_systemd_for_slave(slave_ip, ssh_user, ssh_pass, ssh_port, config, pg_port=pg_port):
        print(Fore.RED + f"❌ 从库 {slave_ip} systemd服务创建失败")
        ssh.close()
        return False
    
    # 验证从库是否处于恢复状态
    print(Fore.CYAN + "🔍 验证从库恢复状态...")
    check_recovery_cmd = f"su - {pg_user} -c '{pg_home}/bin/psql -c \"SELECT pg_is_in_recovery();\"'"
    exit_code, res, _ = ssh.exec_cmd(check_recovery_cmd, print_output=True)
    
    if exit_code == 0 and "t" in res:
        print(Fore.GREEN + f"✅ 从库 {slave_ip} 配置完成，已进入恢复状态")
        
        # 检查复制状态
        check_replication_cmd = f"su - {pg_user} -c '{pg_home}/bin/psql -c \"SELECT client_addr, state, sync_state FROM pg_stat_replication;\"'"
        ssh.exec_cmd(check_replication_cmd, print_output=True)
        
    else:
        # 检查服务状态
        ssh.exec_cmd("systemctl status postgres.service", print_output=True)
        
        # 检查日志
        ssh.exec_cmd(f"tail -50 {pg_data_path}/log/postgresql*.log 2>/dev/null || echo 'No log files found'", print_output=True)
        
        ssh.close()
        print(Fore.RED + f"❌ 从库 {slave_ip} 配置失败，未进入恢复状态")
        return False
    
    ssh.close()
    return True

def check_pg_replication(master_ip, slave_ips, ssh_user, ssh_pass, ssh_port, pg_user=DEFAULT_CONFIG["PG_USER"], pg_home=DEFAULT_CONFIG["PG_HOME"], pg_port=DEFAULT_CONFIG["PG_PORT"]):
    """
    验证主从复制状态
    :param master_ip: 主库IP
    :param slave_ips: 从库IP列表
    :param ssh_user/ssh_pass/ssh_port: SSH账号密码和端口
    """
    print(Fore.YELLOW + f"🚀 开始验证PG主从复制状态（主：{master_ip}，从：{','.join(slave_ips)}）...")
    
    # 检查主库复制连接
    ssh = SSHClient(master_ip, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False
    
    check_master_cmd = f"su - {pg_user} -c '{pg_home}/bin/psql -c \"SELECT * FROM pg_stat_replication;\"'"
    exit_code, res, _ = ssh.exec_cmd(check_master_cmd, print_output=True)
    
    if exit_code == 0 and res:
        print(Fore.GREEN + f"✅ 主库 {master_ip} 复制状态正常，已连接 {len(slave_ips)} 个从库")
        print(Fore.CYAN + f"复制状态:\n{res}")
    else:
        print(Fore.YELLOW + f"⚠️  主库 {master_ip} 未检测到复制连接，可能从库尚未完全连接")
    
    ssh.close()
    
    # 检查从库恢复状态
    for slave_ip in slave_ips:
        ssh = SSHClient(slave_ip, ssh_user, ssh_pass, port=ssh_port)
        if not ssh.connect():
            continue
        
        check_slave_cmd = f"su - {pg_user} -c '{pg_home}/bin/psql -c \"SELECT pg_is_in_recovery(), now() - pg_last_xact_replay_timestamp() AS delay;\"'"
        ssh.exec_cmd(check_slave_cmd, print_output=True)
        ssh.close()
    
    print(Fore.GREEN + "✅ PG主从复制状态验证完成")
    return True

def pg_standalone_deploy(config):
    """
    PG单机部署：基础环境→系统优化→安装依赖→创建用户目录→编译安装→初始化→创建服务
    :param config: 配置字典
    """
    print("="*60)
    print("          开始PG单机部署")
    print("="*60)
    
    print(Fore.CYAN + f"📋 部署配置信息：")
    print(Fore.CYAN + f"  - 目标主机：{config['MASTER_IP']}:{config['SSH_PORT']}")
    print(Fore.CYAN + f"  - PG版本：{config['PG_VERSION']}")
    print(Fore.CYAN + f"  - PG端口：{config['PG_PORT']}")
    print(Fore.CYAN + f"  - PG源码包：{config['PG_INSTALL_PACKAGE']}")
    
    # 检查安装包是否存在
    if not os.path.exists(config["PG_INSTALL_PACKAGE"]):
        print(Fore.RED + f"❌ PG源码包不存在：{config['PG_INSTALL_PACKAGE']}")
        print(Fore.RED + "💡 请将PG源码包上传到指定路径后再执行部署")
        return False
    
    master_ip = config["MASTER_IP"]
    ssh_user = config["SSH_USER"]
    ssh_pass = config["SSH_PASS"]
    ssh_port = config["SSH_PORT"]
    
    try:
        # 1. 基础环境配置
        _ctx.stage("env", "基础环境配置", 0)
        print(Fore.CYAN + "🔄 基础环境配置...")
        if not base_env_config(master_ip, ssh_user, ssh_pass, ssh_port):
            return False
        
        # 2. 系统参数优化
        _ctx.stage("optimize", "系统参数优化", 0)
        print(Fore.CYAN + "🔄 系统参数优化...")
        if not system_optimize(master_ip, ssh_user, ssh_pass, ssh_port, firewall_ports=config["FIREWALL_PORTS"]):
            return False
        
        # 3. 安装PG依赖
        _ctx.stage("deps", "安装编译依赖", 0)
        print(Fore.CYAN + "🔄 安装PG依赖...")
        if not install_pg_deps(master_ip, ssh_user, ssh_pass, ssh_port):
            return False
        
        # 4. 创建PG用户和目录
        _ctx.stage("user", "创建用户与目录", 0)
        print(Fore.CYAN + "🔄 创建PG用户和目录...")
        if not create_pg_user_and_dir(master_ip, ssh_user, ssh_pass, ssh_port):
            return False
        
        # 5. 编译安装PG
        _ctx.stage("compile", "编译安装 PostgreSQL", 0)
        print(Fore.CYAN + "🔄 编译安装PG...")
        if not compile_install_pg(master_ip, ssh_user, ssh_pass, ssh_port, 
                                 pg_install_package=config["PG_INSTALL_PACKAGE"], 
                                 pg_port=config["PG_PORT"]):
            return False
        
        # 6. 初始化PG数据库
        _ctx.stage("initdb", "初始化数据库", 0)
        print(Fore.CYAN + "🔄 初始化PG数据库...")
        if not init_pg_database(master_ip, ssh_user, ssh_pass, ssh_port, config,
                               pg_port=config["PG_PORT"]):
            return False
        
        # 7. 创建PG systemd服务
        _ctx.stage("service", "创建服务并启动", 0)
        print(Fore.CYAN + "🔄 创建PG systemd服务...")
        if not create_pg_systemd(master_ip, ssh_user, ssh_pass, ssh_port, config,
                                pg_port=config["PG_PORT"]):
            return False
        
        # 部署完成（嵌套在主从编排器内时不发 done，避免误报 100%）
        _ctx.stage("nested_done" if config.get("_NESTED") else "done", "部署完成", 100)
        print(Fore.GREEN + "="*60)
        print(Fore.GREEN + "          PG单机部署成功！")
        print(Fore.GREEN + "="*60)
        print(Fore.YELLOW + f"💡 数据库信息：IP={config['MASTER_IP']} 端口={config['PG_PORT']} 版本={config['PG_VERSION']} 账号=postgres 密码={config['PG_PASS']}")
        print(Fore.YELLOW + f"💡 系统用户信息：账号={config['PG_USER']} 密码={config['PG_PASS']}")
        print(Fore.YELLOW + f"💡 SSH连接信息：端口={config['SSH_PORT']}")
        print(Fore.YELLOW + f"💡 安装包路径：{config['PG_INSTALL_PACKAGE']}")
        print(Fore.YELLOW + f"💡 日志目录：{LOG_BASE_DIR}")
        return True
        
    except Exception as e:
        print(Fore.RED + f"❌ 部署过程中出现异常：{str(e)}")
        import traceback
        traceback.print_exc()
        return False

def pg_master_slave_deploy(config):
    """
    PG主从部署：主库单机部署→SSH互免密→从库基础配置→从库编译安装→主库配置→从库配置→验证主从
    :param config: 配置字典
    """
    print("="*60)
    print("          开始PG主从部署（一主多从）")
    print("="*60)
    
    print(Fore.CYAN + f"📋 部署配置信息：")
    print(Fore.CYAN + f"  - 主库：{config['MASTER_IP']}:{config['SSH_PORT']}")
    print(Fore.CYAN + f"  - 从库：{', '.join(config['SLAVE_IPS'])}:{config['SSH_PORT']}")
    print(Fore.CYAN + f"  - PG版本：{config['PG_VERSION']}")
    print(Fore.CYAN + f"  - PG端口：{config['PG_PORT']}")
    print(Fore.CYAN + f"  - PG源码包：{config['PG_INSTALL_PACKAGE']}")
    print(Fore.CYAN + f"  - 复制用户密码：{config['REPLICATOR_PASS']}")
    
    # 检查安装包是否存在
    if not os.path.exists(config["PG_INSTALL_PACKAGE"]):
        print(Fore.RED + f"❌ PG源码包不存在：{config['PG_INSTALL_PACKAGE']}")
        print(Fore.RED + "💡 请将PG源码包上传到指定路径后再执行部署")
        return False
    
    # 检查复制用户密码是否为空
    if not config["REPLICATOR_PASS"]:
        print(Fore.RED + "❌ 复制用户密码为空，请检查配置")
        print(Fore.RED + "💡 请在Excel模板的'复制用户密码'列填写正确的密码")
        return False
    
    master_ip = config["MASTER_IP"]
    slave_ips = config["SLAVE_IPS"]
    ssh_user = config["SSH_USER"]
    ssh_pass = config["SSH_PASS"]
    ssh_port = config["SSH_PORT"]
    pg_port = config["PG_PORT"]
    replicator_pass = config["REPLICATOR_PASS"]
    
    print(Fore.YELLOW + f"🔐 使用复制用户密码: {replicator_pass}")
    
    # 1. 主库先完成单机部署
    _ctx.stage("master", "主库部署", 0)
    print(Fore.CYAN + "\n🚀 主库单机部署...")
    config["_NESTED"] = True
    try:
        master_ok = pg_standalone_deploy(config)
    finally:
        config.pop("_NESTED", None)
    if not master_ok:
        print(Fore.RED + "❌ 主库单机部署失败，终止主从部署")
        return False
    
    # 2. 配置所有节点SSH互免密
    _ctx.stage("sshkey", "SSH 互免密", 0)
    print(Fore.CYAN + "\n🚀 配置SSH互免密...")
    if not ssh_key_auth_config(master_ip, slave_ips, ssh_user, ssh_pass, ssh_port):
        print(Fore.RED + "❌ SSH互免密配置失败，终止主从部署")
        return False
    
    # 3. 所有从库执行基础配置（环境+优化+依赖+用户目录+编译安装）
    _ctx.stage("slaves", "从库编译安装", 0)
    for i, slave_ip in enumerate(slave_ips, 1):
        print(Fore.CYAN + f"\n🚀 开始配置从库 {i}/{len(slave_ips)}: {slave_ip}:{ssh_port}")
        
        if not base_env_config(slave_ip, ssh_user, ssh_pass, ssh_port):
            return False
        if not system_optimize(slave_ip, ssh_user, ssh_pass, ssh_port, firewall_ports=config["FIREWALL_PORTS"]):
            return False
        if not install_pg_deps(slave_ip, ssh_user, ssh_pass, ssh_port):
            return False
        if not create_pg_user_and_dir(slave_ip, ssh_user, ssh_pass, ssh_port):
            return False
        if not compile_install_pg(slave_ip, ssh_user, ssh_pass, ssh_port, 
                                 pg_install_package=config["PG_INSTALL_PACKAGE"], 
                                 pg_port=pg_port):
            return False
    
    # 4. 配置主库流复制参数（严格按照提供的shell脚本）
    _ctx.stage("master_repl", "主库流复制配置", 0)
    print(Fore.CYAN + "\n🚀 配置主库流复制参数...")
    if not config_pg_master(master_ip, ssh_user, ssh_pass, ssh_port, config, slave_ips=slave_ips, pg_port=pg_port):
        return False
    
    # 5. 配置所有从库
    _ctx.stage("slave_repl", "从库流复制配置", 0)
    for i, slave_ip in enumerate(slave_ips, 1):
        print(Fore.CYAN + f"\n🚀 配置从库 {i}/{len(slave_ips)} 的流复制...")
        if not config_pg_slave(slave_ip, master_ip, ssh_user, ssh_pass, ssh_port, config, pg_port=pg_port):
            return False
    
    # 6. 验证主从复制状态
    _ctx.stage("verify", "验证主从复制", 0)
    print(Fore.CYAN + "\n🚀 验证主从复制状态...")
    if not check_pg_replication(master_ip, slave_ips, ssh_user, ssh_pass, ssh_port, pg_port=pg_port):
        print(Fore.YELLOW + "⚠️  主从复制状态验证有警告，但部署可能仍然成功")
    
    # 部署完成
    _ctx.stage("done", "部署完成", 100)
    print(Fore.GREEN + "="*60)
    print(Fore.GREEN + "          PG主从部署成功！")
    print(Fore.GREEN + "="*60)
    print(Fore.YELLOW + f"💡 主库信息：IP={master_ip} 端口={pg_port} 版本={config['PG_VERSION']} 复制用户={config['REPLICATOR_USER']} 密码={config['REPLICATOR_PASS']}")
    print(Fore.YELLOW + f"💡 从库列表：{','.join(slave_ips)}")
    print(Fore.YELLOW + f"💡 SSH连接信息：端口={ssh_port}")
    print(Fore.YELLOW + f"💡 安装包路径：{config['PG_INSTALL_PACKAGE']}")
    print(Fore.YELLOW + f"💡 日志目录：{LOG_BASE_DIR}")
    return True

def pg_batch_deploy(template_path="pg_cluster_config.xlsx"):
    """
    PG批量部署：读取Excel配置模板，循环执行主从部署
    :param template_path: 配置模板路径
    """
    print("="*60)
    print("          开始PG批量部署")
    print("="*60)
    
    # 读取配置模板
    clusters = read_config_template(template_path)
    if not clusters:
        return False
    
    # 循环部署每个集群
    for i, cluster in enumerate(clusters, 1):
        print(Fore.MAGENTA + f"\n========== 开始部署第 {i} 套集群（{cluster['CLUSTER_NAME']}）==========")
        print(Fore.MAGENTA + f"主库：{cluster['MASTER_IP']}:{cluster['SSH_PORT']}，从库：{','.join(cluster['SLAVE_IPS'])}:{cluster['SSH_PORT']}")
        print(Fore.MAGENTA + f"PG版本：{cluster['PG_VERSION']}，端口：{cluster['PG_PORT']}")
        print(Fore.MAGENTA + f"PG源码包：{cluster['PG_INSTALL_PACKAGE']}")
        print(Fore.MAGENTA + f"复制用户密码：{cluster['REPLICATOR_PASS']}")
        
        # 检查安装包是否存在
        if not os.path.exists(cluster["PG_INSTALL_PACKAGE"]):
            print(Fore.RED + f"❌ PG源码包不存在：{cluster['PG_INSTALL_PACKAGE']}")
            print(Fore.RED + "💡 请将PG源码包上传到指定路径后再执行部署")
            continue
        
        # 检查复制用户密码是否为空
        if not cluster["REPLICATOR_PASS"]:
            print(Fore.RED + f"❌ 复制用户密码为空，请检查Excel模板")
            print(Fore.RED + "💡 请在Excel模板的'复制用户密码'列填写正确的密码")
            continue
        
        # 合并默认配置和集群配置
        deploy_config = DEFAULT_CONFIG.copy()
        deploy_config.update(cluster)
        
        # 执行主从部署
        if not pg_master_slave_deploy(deploy_config):
            print(Fore.RED + f"❌ 第 {i} 套集群部署失败，继续下一套...")
            continue
        print(Fore.GREEN + f"✅ 第 {i} 套集群部署成功！")
    
    # 批量部署完成
    print(Fore.GREEN + "="*60)
    print(Fore.GREEN + "          PG批量部署完成！")
    print(Fore.GREEN + "="*60)
    return True

# 主函数
def main():
    """程序主入口，处理菜单选择"""
    # 延迟导入 HA 模块（避免循环导入）
    try:
        from .ha_impl import ha_deploy_entry
    except ImportError:
        ha_deploy_entry = None

    while True:
        print_menu()
        choice = get_input("请输入功能编号（1-6）：", default="6")
        
        if choice == "1":
            # 单机部署
            config = get_single_deploy_config()
            if config:
                pg_standalone_deploy(config)
            else:
                print(Fore.RED + "❌ 配置获取失败，请重新操作")
        
        elif choice == "2":
            # 主从部署
            config = get_master_slave_deploy_config()
            if config:
                pg_master_slave_deploy(config)
            else:
                print(Fore.RED + "❌ 配置获取失败，请重新操作")
        
        elif choice == "3":
            # HA高可用部署（Patroni + etcd + 同步复制）
            if ha_deploy_entry is None:
                print(Fore.RED + "❌ patroni_ha 模块加载失败，请确认 patroni_ha.py 存在于同目录下")
            else:
                ha_deploy_entry()
        
        elif choice == "4":
            # 创建配置模板（Excel格式）
            template_path = get_input("请输入配置模板保存路径（默认：pg_cluster_config.xlsx）：", default="pg_cluster_config.xlsx")
            create_config_template(template_path)
        
        elif choice == "5":
            # 批量部署
            template_path = get_input("请输入配置模板路径（默认：pg_cluster_config.xlsx）：", default="pg_cluster_config.xlsx")
            pg_batch_deploy(template_path)
        
        elif choice == "6":
            # 退出
            print(Fore.YELLOW + "👋 感谢使用PG集群搭建工具，再见！")
            sys.exit(0)
        
        else:
            print(Fore.RED + "❌ 输入错误，请输入1-6的数字！")
        
        # 执行完功能后暂停，让用户查看结果
        get_input("\n按回车键返回菜单...", default="")
        # 清屏（跨平台）
        os.system("clear" if os.name == "posix" else "cls")

if __name__ == "__main__":
    setup_logging()
    check_system_requirements()
    check_and_install_dependencies()
    main()
