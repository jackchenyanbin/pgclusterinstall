# -*- coding: utf-8 -*-
"""OS 家族抽象层：探测 / 包管理器 / 包名映射 / 防火墙与安全模块。

三家族：rhel（RHEL/CentOS/Rocky/Alma…）、debian（Debian/Ubuntu…）、suse（SLES/openSUSE）。
rhel 路径完全保留已验证行为；debian/suse 为新增分支。
PG 引擎（pg_impl/ha_impl/offline/bundle）与 deploykit 通用层共用本模块。
"""
import os
import shlex
import subprocess

FAMILIES = ("rhel", "debian", "suse")

_RHEL_IDS = {"rhel", "centos", "rocky", "almalinux", "fedora", "ol", "amzn",
             "anolis", "openeuler", "scientific", "oracle"}
_DEBIAN_IDS = {"debian", "ubuntu", "linuxmint", "deepin", "uos", "pop", "elementary", "kali"}
_SUSE_IDS = {"sles", "sles_sap", "opensuse-leap", "opensuse-tumbleweed",
             "opensuse", "suse", "sled"}


def parse_os_release(text):
    """解析 /etc/os-release 文本为 dict（去引号）。"""
    info = {}
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#") or "=" not in ln:
            continue
        k, v = ln.split("=", 1)
        info[k.strip()] = v.strip().strip('"').strip("'")
    return info


def classify(info):
    """按 ID/ID_LIKE 归类家族；无法识别返回 unknown。"""
    ident = (info.get("ID") or "").lower()
    like = (info.get("ID_LIKE") or "").lower().split()
    if ident in _RHEL_IDS or any(x in _RHEL_IDS for x in like):
        return "rhel"
    if ident in _DEBIAN_IDS or "debian" in like:
        return "debian"
    if ident in _SUSE_IDS or any(x in _SUSE_IDS for x in like):
        return "suse"
    return "unknown"


def _info_from_text(text):
    info = parse_os_release(text)
    ver = info.get("VERSION_ID") or ""
    try:
        major = int(ver.split(".")[0])
    except ValueError:
        major = 0
    return {"family": classify(info), "id": (info.get("ID") or "").lower(),
            "version_id": ver, "major": major,
            "pretty": info.get("PRETTY_NAME") or info.get("ID") or "未知"}


def detect(ssh):
    """读目标机 /etc/os-release，返回 {family, id, version_id, major, pretty}。

    family 为 unknown 时由调用方决定报错文案（不在此抛异常，保持各函数 bool 返回语义）。
    """
    code, out, _ = ssh.exec_cmd("cat /etc/os-release", print_output=False, timeout=15)
    return _info_from_text(out if code == 0 else "")


def detect_local():
    """本机 OS 探测（localhost 部署分支）；无 /etc/os-release（如 Windows 控制端）返回 None。"""
    try:
        with open("/etc/os-release", encoding="utf-8") as f:
            return _info_from_text(f.read())
    except OSError:
        return None


class LocalExec:
    """本机命令执行器，exec_cmd 接口与 SSHClient 对齐（localhost 分支复用 install_pkgs）。"""

    def exec_cmd(self, cmd, sudo=False, print_output=True, log_to_file=True, timeout=None):
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr


def os_tag(info):
    """离线包/manifest 的 OS 标签：rhel 保持 el{N}（历史兼容），其余 {id}{version}。"""
    if info["family"] == "rhel":
        return f"el{info['major'] or 8}"
    ident = info["id"]
    if ident.startswith("opensuse-"):
        ident = ident[len("opensuse-"):]
    return f"{ident}{info['version_id']}"


# ============================================================
# 包名映射（逻辑名 → 各家族候选包名，候选按序尝试）
# ============================================================
# 以 EL8+ 编译依赖为逻辑基准；rhel EL7 单独保留历史列表
PG_COMPILE_DEPS_MAP = {
    "zlib-devel":         {"rhel": "zlib-devel", "debian": "zlib1g-dev", "suse": "zlib-devel"},
    "libaio":             {"rhel": "libaio", "debian": ("libaio1t64", "libaio1"), "suse": ("libaio1", "libaio")},
    "cmake":              {"rhel": "cmake", "debian": "cmake", "suse": "cmake"},
    "make":               {"rhel": "make", "debian": "make", "suse": "make"},
    "gcc":                {"rhel": "gcc", "debian": "gcc", "suse": "gcc"},
    "gcc-c++":            {"rhel": "gcc-c++", "debian": "g++", "suse": "gcc-c++"},
    "readline-devel":     {"rhel": "readline-devel", "debian": "libreadline-dev", "suse": "readline-devel"},
    "perl":               {"rhel": "perl", "debian": "perl", "suse": "perl"},
    "bison":              {"rhel": "bison", "debian": "bison", "suse": "bison"},
    "flex":               {"rhel": "flex", "debian": "flex", "suse": "flex"},
    "libyaml":            {"rhel": "libyaml", "debian": "libyaml-0-2", "suse": "libyaml-0-2"},
    "net-tools":          {"rhel": "net-tools", "debian": "net-tools", "suse": "net-tools"},
    "expect":             {"rhel": "expect", "debian": "expect", "suse": "expect"},
    "openssh-clients":    {"rhel": "openssh-clients", "debian": "openssh-client", "suse": "openssh-clients"},
    "tcl":                {"rhel": "tcl", "debian": "tcl", "suse": "tcl"},
    "openssl":            {"rhel": "openssl", "debian": "openssl", "suse": "openssl"},
    "openssl-devel":      {"rhel": "openssl-devel", "debian": "libssl-dev", "suse": "libopenssl-devel"},
    "ncurses-devel":      {"rhel": "ncurses-devel", "debian": "libncurses-dev", "suse": "ncurses-devel"},
    "python3-devel":      {"rhel": "python3-devel", "debian": "python3-dev", "suse": "python3-devel"},
    "libuuid-devel":      {"rhel": "libuuid-devel", "debian": "uuid-dev", "suse": "libuuid-devel"},
    "openldap":           {"rhel": "openldap", "debian": ("libldap-common", "libldap-2.5-0"), "suse": ("openldap2", "openldap")},
    "pam":                {"rhel": "pam", "debian": "libpam0g", "suse": "pam"},
    "systemtap-sdt-devel": {"rhel": "systemtap-sdt-devel", "debian": "systemtap-sdt-dev", "suse": "systemtap-sdt-devel"},
    # deb/suse 的 perl 核心包已含 ExtUtils::Embed；plperl 编译需 libperl-dev（deb）
    "perl-ExtUtils-Embed": {"rhel": "perl-ExtUtils-Embed", "debian": ("libperl-dev", "perl"), "suse": "perl"},
    "libxml2":            {"rhel": "libxml2", "debian": "libxml2", "suse": "libxml2"},
    "libxml2-devel":      {"rhel": "libxml2-devel", "debian": "libxml2-dev", "suse": "libxml2-devel"},
    "libxslt":            {"rhel": "libxslt", "debian": "libxslt1.1", "suse": "libxslt1"},
    "libxslt-devel":      {"rhel": "libxslt-devel", "debian": "libxslt1-dev", "suse": "libxslt-devel"},
    "libicu-devel":       {"rhel": "libicu-devel", "debian": "libicu-dev", "suse": "libicu-devel"},
}

# rhel EL7 历史列表（python/python-devel/uuid-devel 等旧包名，原样保留）
PG_COMPILE_DEPS_EL7 = (
    "zlib-devel libaio cmake make gcc gcc-c++ readline readline-devel perl bison flex libyaml "
    "net-tools expect openssh-clients tcl openssl openssl-devel ncurses-devel python python-devel "
    "openldap pam systemtap-sdt-devel perl-ExtUtils-Embed libxml2 libxml2-devel libxslt "
    "libxslt-devel uuid-devel"
)

# 组件编译依赖补充映射（不参与 PG 编译基线，仅供 map_pkgs/_candidates 查询）
EXTRA_DEPS_MAP = {
    "pcre2-devel": {"rhel": "pcre2-devel", "debian": "libpcre2-dev", "suse": "pcre2-devel"},
    "libcrypt-dev": {"rhel": "libcrypt-devel", "debian": "libcrypt-dev", "suse": "libcrypt-devel"},
    "java-21-openjdk-headless": {"rhel": "java-21-openjdk-headless",
                                "debian": "openjdk-21-jre-headless", "suse": "java-21-openjdk-headless"},
    "ncurses-libs": {"rhel": "ncurses-libs", "debian": "libncurses6", "suse": "libncurses6"},
    "libxcrypt-compat": {"rhel": "libxcrypt-compat", "debian": "libcrypt1", "suse": "libcrypt1"},
    "numactl-libs": {"rhel": "numactl-libs", "debian": "libnuma1", "suse": "libnuma1"},
    "libnsl": {"rhel": "libnsl", "debian": "libnsl2", "suse": "libnsl2"},
    # Debian/Ubuntu 把 venv 拆成独立包；EL/SUSE 的 python3 自带，映射为空跳过
    "python3-venv": {"rhel": "", "debian": "python3-venv", "suse": ""},
    # rpm2cpio：EL/SUSE 由 rpm 包自带；debian 独立包
    "rpm2cpio": {"rhel": "rpm", "debian": "rpm2cpio", "suse": "rpm"},
    # EL 语言包；debian/suse 无此包（locale 由 locale-gen 处理），映射为空跳过
    "glibc-langpack-en": {"rhel": "glibc-langpack-en", "debian": "", "suse": ""},
    # k8s/数据库组件依赖：EL 逻辑名 → debian 对应包
    "conntrack-tools": {"rhel": "conntrack-tools", "debian": "conntrack", "suse": "conntrack-tools"},
    "iproute-tc": {"rhel": "iproute-tc", "debian": "iproute2", "suse": "iproute2"},
    "iptables-nft": {"rhel": "iptables-nft", "debian": "iptables", "suse": "iptables"},
    "mariadb": {"rhel": "mariadb", "debian": "mariadb-client", "suse": "mariadb-client"},
}


def _first(cand):
    return cand[0] if isinstance(cand, (tuple, list)) else cand


def _candidates(family, pkg):
    """某包在指定家族的候选名列表（支持逻辑名或已映射名，多候选按序尝试）。"""
    m = PG_COMPILE_DEPS_MAP.get(pkg) or EXTRA_DEPS_MAP.get(pkg)
    if m:
        v = m[family]
        return list(v) if isinstance(v, (tuple, list)) else [v]
    for v in list(PG_COMPILE_DEPS_MAP.values()) + list(EXTRA_DEPS_MAP.values()):
        fv = v.get(family)
        if isinstance(fv, (tuple, list)) and pkg in fv:
            return list(fv)
    return [pkg]


def pg_compile_deps(family, major=0):
    """按家族返回 PG 编译依赖包列表（空格分隔）；rhel 保留 EL7/EL8+ 区分。"""
    if family == "rhel":
        if major and major <= 7:
            return PG_COMPILE_DEPS_EL7
        return " ".join(_first(v["rhel"]) for v in PG_COMPILE_DEPS_MAP.values())
    return " ".join(_first(v[family]) for v in PG_COMPILE_DEPS_MAP.values())


def map_pkgs(family, pkgs):
    """通用包名映射：已知逻辑名按家族替换（多候选取首个），未知名原样透传。

    rhel 保持历史行为不变，仅对 EXTRA_DEPS_MAP 的补充逻辑名做映射。
    """
    if family == "rhel":
        return " ".join(m for m in (EXTRA_DEPS_MAP[p]["rhel"] if p in EXTRA_DEPS_MAP else p
                                    for p in pkgs.split()) if m)
    out = []
    for p in pkgs.split():
        m = PG_COMPILE_DEPS_MAP.get(p) or EXTRA_DEPS_MAP.get(p)
        out.append(_first(m[family]) if m else p)
    return " ".join(out)


# ============================================================
# 包管理器命令
# ============================================================
def install_cmd(family, pkgs):
    if family == "debian":
        return f"DEBIAN_FRONTEND=noninteractive apt-get install -y {pkgs}"
    if family == "suse":
        return f"zypper --non-interactive install {pkgs}"
    return f"yum install -y --skip-broken {pkgs}"


def install_pkgs(ssh, family, pkgs, timeout=900):
    """安装依赖：整批优先；apt/zypper 无 skip-broken，整批失败时逐包跳过失败包。

    与现有 RHEL 语义一致：最终成败交给调用方的工具链校验（gcc/make 等）。
    在线任务上下文优先走控制端共享分发（下载一次、全集群复用），失败回退逐机在线安装。
    """
    from . import depshare
    if depshare.install_shared(ssh, family, pkgs, timeout):
        return
    code, _, _ = ssh.exec_cmd(install_cmd(family, map_pkgs(family, pkgs)) + " >/dev/null 2>&1",
                              print_output=False, timeout=timeout)
    if code != 0 and family != "rhel":
        for p in pkgs.split():
            for cand in _candidates(family, p):
                c, _, _ = ssh.exec_cmd(install_cmd(family, cand) + " >/dev/null 2>&1",
                                       print_output=False, timeout=timeout)
                if c == 0:
                    break


def pip_prereqs(family):
    """pip3 可用所需系统包（在线安装与离线闭包共用）。"""
    if family == "debian":
        return "python3-pip python3-dev python3-venv"
    if family == "suse":
        # openSUSE 的 pip 包名版本化（如 python313-pip），python3-pip 不一定可解析；
        # pip 通常已随基础系统可用（python3 -m pip），装不上也无害（另有 ensurepip 兜底）。
        return "python3-pip python3-devel"
    return "python3-pip python3-devel"


def pip_cmd(family):
    """pip 调用命令：openSUSE 不提供 pip3 脚本，须用 python3 -m pip；rhel/debian 保持 pip3。

    Tumbleweed 上 pip 装在 /usr/local/.../site-packages 且无 pip3 入口，裸 pip3 报
    command not found；python3 -m pip 三家族通用，仅对 suse 切换以保证最小差异。
    """
    return "python3 -m pip" if family == "suse" else "pip3"


def pip_install_flags(family, ssh=None):
    """debian/suse PEP 668：仅当目标机存在 EXTERNALLY-MANAGED 标记时才加 --break-system-packages。

    openSUSE Tumbleweed（Python 3.13）与 Debian/Ubuntu 一样启用了 PEP 668，无标记时
    pip3 install 会报 externally-managed-environment。该选项 pip 23.0 才引入：旧发行版
    无此选项也无标记文件，无条件追加会报 no such option，故按标记文件探测。rhel 无此机制，保持空串。
    """
    if family == "rhel":
        return ""
    if ssh is not None:
        code, _, _ = ssh.exec_cmd(
            'python3 -c "import sysconfig,os,sys; sys.exit(0 if os.path.exists('
            "os.path.join(sysconfig.get_path('stdlib'),'EXTERNALLY-MANAGED')) else 1)\"",
            print_output=False, timeout=30)
        return "--break-system-packages" if code == 0 else ""
    return "--break-system-packages"


def refresh_repo_cmd(family):
    if family == "debian":
        return "apt-get update >/dev/null 2>&1 || true"
    if family == "suse":
        return "zypper --non-interactive refresh >/dev/null 2>&1 || true"
    return "yum makecache >/dev/null 2>&1 || true"


# ============================================================
# 安全模块 / 防火墙 / 用户
# ============================================================
def security_relax_cmds(family):
    """放宽强制访问控制（SELinux/AppArmor，均容错）；不再关闭防火墙。

    集群所需端口改由 firewall_open_cmds 逐端口放行（firewalld/ufw 规则），
    防火墙保持启用以保留主机基线防护。
    """
    if family == "debian":
        return ["systemctl stop apparmor >/dev/null 2>&1 || true",
                "systemctl disable apparmor >/dev/null 2>&1 || true"]
    cmds = ["setenforce 0 >/dev/null 2>&1 || true"]
    if family == "rhel":
        cmds.append("sed -i 's/SELINUX=enforcing/SELINUX=disabled/' /etc/selinux/config >/dev/null 2>&1 || true")
    else:  # suse：SELinux（若启用）+ AppArmor
        # openSUSE 默认强制访问控制为 AppArmor；但 Tumbleweed / 安全基线部署可能启用
        # SELinux Enforcing——它会阻止源码编译的二进制（如 /pgdb/pgsql/bin/pg_ctl）以
        # systemd 服务上下文 execve（203/EXEC Permission denied）。两者都尽力放宽，均容错。
        cmds.append("sed -i 's/^SELINUX=enforcing/SELINUX=permissive/' /etc/selinux/config >/dev/null 2>&1 || true")
        cmds += ["systemctl stop apparmor >/dev/null 2>&1 || true",
                 "systemctl disable apparmor >/dev/null 2>&1 || true"]
    return cmds


def firewall_open_cmds(family, ports, drifting_fix=False):
    """开放端口（尽力而为）：rhel/suse 用 firewalld，debian 用 ufw（未启用则跳过）。

    firewalld 运行中才加规则并 reload；未运行时定向清理历史版本停防火墙
    残留的 'inet firewalld' nft 表（含 default REJECT，会拦跨节点端口），
    不做全量 flush、不停防火墙服务。
    drifting_fix 仅 pg_impl 单机路径使用（历史遗留 sed，HA 路径原本没有，保持字节级不变）。
    """
    if family == "debian":
        return [f"if systemctl is-active ufw >/dev/null 2>&1; then ufw allow {p}/tcp; fi >/dev/null 2>&1 || true"
                for p in ports]
    adds = " ".join(f"--zone=public --add-port={p}/tcp --permanent" for p in ports)
    cmds = ["if systemctl is-active firewalld >/dev/null 2>&1; then "
            f"firewall-cmd {adds} >/dev/null 2>&1 || true; "
            "firewall-cmd --reload >/dev/null 2>&1 || true; "
            "else nft delete table inet firewalld >/dev/null 2>&1 || true; fi"]
    if family == "rhel" and drifting_fix:
        cmds.append("sed -i 's/^AllowZoneDrifting=yes/AllowZoneDrifting=no/' /etc/firewalld/fireflld.conf || true")
    return cmds


def create_user_cmd(user, password):
    """创建系统用户并设密码（chpasswd 三家族通用，替代 RHEL 专属 passwd --stdin）。"""
    return (f"id {user} >/dev/null 2>&1 || (groupadd {user} && useradd -g {user} {user} "
            f"&& echo {shlex.quote(user + ':' + password)} | chpasswd)")


# ============================================================
# 辅助机依赖闭包收集（PG 与 deploykit 通用离线管线共用）
# ============================================================
def collect_os_pkgs(helper, pkgs, work_dir, ctx, repo_setup=None, repo_cleanup=None):
    """SSH 辅助机收集依赖闭包，返回 (本地tar路径, os_tag, family)。

    pkgs：空格分隔的逻辑包名（以 rhel 名为基准），或 callable(info)->str（按辅助机
    家族/版本动态生成，如 PG 的 EL7/EL8 区分）。非 rhel 家族自动做包名映射。
    rhel：dnf download --resolve --alldeps（EL7 用 yumdownloader），repo_setup/cleanup 钩子生效；
    debian：apt-cache depends --recurse 全闭包 + apt-get download → debs.tar.gz；
    suse：zypper install --download-only 缓存收集 → rpms.tar.gz（整批失败逐包兜底）。
    """
    from . import pg_impl
    ssh = pg_impl.SSHClient(helper["ip"], helper.get("ssh_user", "root"),
                            helper.get("ssh_pass", ""),
                            port=int(helper.get("ssh_port") or 22))
    if not ssh.connect():
        raise RuntimeError(f"辅助机 {helper['ip']} SSH 连接失败")
    # Ubuntu/openSUSE 等默认禁 root 登录：非 root 由 SSHClient._sudo 透明提权（apt/zypper 源钩子/下载需 root）
    fam = None
    try:
        info = detect(ssh)
        fam = info["family"]
        if fam == "unknown":
            raise RuntimeError(f"辅助机操作系统不支持: {info['pretty']}")
        el = None
        if fam == "rhel":
            code, out, _ = ssh.exec_cmd("rpm -E %{rhel}", print_output=False)
            el = out.strip() if code == 0 and out.strip().isdigit() else "8"
            # 依赖选择与标签同源（rpm -E），避免 VERSION_ID 缺失/异常时 EL7/EL8 错配
            info["major"] = int(el)
        if callable(pkgs):
            pkgs = pkgs(info)
        if fam == "rhel":
            pkgs = map_pkgs("rhel", pkgs)
        tag = os_tag(info)
        ctx.log(f"辅助机 OS: {info['pretty']}（{fam} 系，标签 {tag}）")
        remote = "/tmp/pgbundle"
        if fam == "rhel":
            tag = f"el{el}"
            cmds = [
                f"rm -rf {remote} && mkdir -p {remote}/rpms",
                "dnf install -y dnf-plugins-core >/dev/null 2>&1 || yum install -y yum-utils >/dev/null 2>&1 || true",
            ]
            for c in repo_setup or []:
                code, out, err = ssh.exec_cmd(c, print_output=False, timeout=300)
                if code != 0:
                    raise RuntimeError(f"辅助机 repo 准备失败: {c[:80]} → {(err or out)[-300:]}")
            if el == "7":
                cmds.append(f"yumdownloader --resolve --destdir={remote}/rpms {pkgs} 2>&1 | tail -5")
            else:
                cmds.append(f"dnf download --resolve --alldeps --skip-broken --destdir={remote}/rpms {pkgs} 2>&1 | tail -5")
            cmds.append(f"ls {remote}/rpms/*.rpm >/dev/null 2>&1 && tar -czf {remote}/rpms.tar.gz -C {remote} rpms")
            sub, tarname = "rpms", "rpms.tar.gz"
        elif fam == "debian":
            # 第三方 apt 源钩子（如 k8s deb 源）：与 rhel repo_setup 同语义
            for c in repo_setup or []:
                code, out, err = ssh.exec_cmd(c, print_output=False, timeout=300)
                if code != 0:
                    raise RuntimeError(f"辅助机 apt 源准备失败: {c[:80]} → {(err or out)[-300:]}")
            # 多候选包名全部列入（如 libaio1t64/libaio1），不存在的下载失败自动跳过
            full = " ".join(c for p in pkgs.split() for c in _candidates("debian", p))
            cmds = [
                f"rm -rf {remote} && mkdir -p {remote}/debs",
                "apt-get update >/dev/null 2>&1 || true",
                # 递归展开全闭包（含已装依赖，保证最小化目标机可用），逐个下载容忍个别缺失
                f"cd {remote}/debs && apt-cache depends --recurse --no-recommends --no-suggests "
                f"--no-conflicts --no-breaks --no-replaces --no-enhances {full} "
                f"| grep -E '^[a-zA-Z0-9]' | sort -u | xargs -r -n1 sh -c 'apt-get download \"$0\" >/dev/null 2>&1 || true'",
                f"ls {remote}/debs/*.deb >/dev/null 2>&1 && tar -czf {remote}/debs.tar.gz -C {remote} debs",
            ]
            sub, tarname = "debs", "debs.tar.gz"
        else:  # suse
            # 第三方 zypper 源钩子（如 k8s Ali kubernetes-new rpm 源，本身即 OBS rpm-md）：
            # 与 rhel/debian repo_setup 同语义，先写源文件再 refresh，zypper 才能解析到闭包
            for c in repo_setup or []:
                code, out, err = ssh.exec_cmd(c, print_output=False, timeout=300)
                if code != 0:
                    raise RuntimeError(f"辅助机 zypper 源准备失败: {c[:80]} → {(err or out)[-300:]}")
            full = map_pkgs("suse", pkgs)
            cmds = [
                f"rm -rf {remote} && mkdir -p {remote}/rpms",
                "zypper --non-interactive refresh >/dev/null 2>&1 || true",
            ]
            for c in cmds:
                code, out, err = ssh.exec_cmd(c, print_output=False, timeout=1800)
                if code != 0:
                    raise RuntimeError(f"辅助机依赖收集失败: {c[:80]} → {(err or out)[-300:]}")
            # zypper 无 skip-broken：整批失败（个别包缺失）时逐包下载兜底
            # 注意不能接管道（tail 会吞掉 zypper 退出码），直接重定向输出
            code, _, _ = ssh.exec_cmd(
                f"zypper --non-interactive install --download-only --force {full} >/dev/null 2>&1",
                print_output=False, timeout=1800)
            if code != 0:
                ctx.log("zypper 整批下载失败，改逐包收集（跳过缺失包）", level="warn")
                for p in pkgs.split():
                    for cand in _candidates("suse", p):
                        c, _, _ = ssh.exec_cmd(
                            f"zypper --non-interactive install --download-only --force {cand} >/dev/null 2>&1",
                            print_output=False, timeout=600)
                        if c == 0:
                            break
            cmds = [
                f"find /var/cache/zypp/packages -name '*.rpm' -exec cp {{}} {remote}/rpms/ \\; 2>/dev/null || true",
                f"ls {remote}/rpms/*.rpm >/dev/null 2>&1 && tar -czf {remote}/rpms.tar.gz -C {remote} rpms",
            ]
            sub, tarname = "rpms", "rpms.tar.gz"
        for c in cmds:
            code, out, err = ssh.exec_cmd(c, print_output=False, timeout=1800)
            if code != 0:
                raise RuntimeError(f"辅助机依赖收集失败: {c[:80]} → {(err or out)[-300:]}")
        _, count_out, _ = ssh.exec_cmd(f"ls {remote}/{sub} | wc -l", print_output=False)
        ctx.log(f"辅助机收集依赖包数量: {count_out.strip()}")
        local = os.path.join(work_dir, tarname)
        ssh.sftp.get(f"{remote}/{tarname}", local)
        ssh.exec_cmd(f"rm -rf {remote}", print_output=False)
        return local, tag, fam
    finally:
        if fam in ("rhel", "debian", "suse"):
            for c in repo_cleanup or []:
                ssh.exec_cmd(c, print_output=False, timeout=120)
        ssh.close()