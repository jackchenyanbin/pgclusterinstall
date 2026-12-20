# -*- coding: utf-8 -*-
"""openGauss 组件：单机（1~8 台独立实例），官方 CentOS-64bit tar.bz2 极简安装。

- 默认 5.0.0（华为云 OBS 实测可达 ~26MB/s；6.0.0/7.0.0-RC1 OBS 返回 403，如实记录）
- Rocky 10 兼容（真机已验证）：libnsl 走 dnf；readline/tinfo/ncurses 旧 so 版本建兼容软链；
  libssl.so.10/libcrypto.so.10 从 centos-vault openssl-libs 1.0.2k rpm 解包提取，
  放入安装目录私有 lib（不动系统 openssl3），卸载随安装目录一并清理
- omm 运行用户 + gs_initdb/gs_ctl -Z single_node，systemd 托管（Type=forking）
- openGauss 初始用户禁止远程登录：另建 dkadmin（SYSADMIN）供备份联动走 TCP sha256
仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
"""
import os
import re
import shlex
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

KEY = "opengauss"
RUN_USER = "omm"
REMOTE_USER = "dkadmin"
DEFAULT_VERSION = "5.0.0"
DEPS = "libnsl libaio bzip2 glibc-langpack-en tar wget cpio rpm2cpio"
TOOL_CHECK = ("ldconfig -p | grep -q libnsl.so.1 && command -v bzip2 >/dev/null 2>&1 "
              "&& command -v cpio >/dev/null 2>&1 && tar --version >/dev/null 2>&1")
# EL10 无旧 so 版本：仅在缺失时建兼容软链（卸载按软链清理，不动真实库文件）
COMPAT_LINKS = ("/usr/lib64/libreadline.so.6", "/usr/lib64/libtinfo.so.5",
                "/usr/lib64/libncurses.so.5")
# openssl 1.0 兼容库来源（EL7 vault rpm，仅解包提取 so.10 入私有 lib，不安装）
SSL10_RPM_NAME = "openssl-libs-1.0.2k-26.el7_9.x86_64.rpm"
SSL10_URL = f"https://mirrors.aliyun.com/centos-vault/7.9.2009/updates/x86_64/Packages/{SSL10_RPM_NAME}"
# libnsl.so.1 兼容库来源（EL8 vault rpm）：openSUSE Tumbleweed 仅提供 libnsl3/libnsl.so.3
# （独立 libnsl 工程，ABI 与 openGauss 所需经典 Sun RPC libnsl.so.1 不兼容，find 全盘无 so.1）。
# 与 openssl10 同策略，仅 suse 分支从 EL8 rpm 解包真实 libnsl.so.1 入私有 lib，不动系统库。
NSS_RPM_NAME = "libnsl-2.28-164.el8.x86_64.rpm"
NSS_URL = f"https://mirrors.aliyun.com/centos-vault/8.5.2111/BaseOS/x86_64/os/Packages/{NSS_RPM_NAME}"

FORM = [
    {"key": "version", "label": "openGauss 版本", "type": "text", "default": DEFAULT_VERSION,
     "placeholder": "5.0.0", "watch": True, "summary": True,
     "hint": "默认 5.0.0（OBS 实测可达）；6.0.0/7.0.0-RC1 OBS 已 403，其他版本可填本地包"},
    {"key": "port", "label": "监听端口", "type": "number", "default": 5432,
     "watch": True, "summary": True, "port": True},
    {"key": "base_path", "label": "安装目录（GAUSSHOME）", "type": "text", "default": "/opt/opengauss",
     "placeholder": "/opt/opengauss", "watch": True, "summary": True},
    {"key": "admin_pass", "label": "数据库密码（omm 初始用户与 dkadmin 远程用户共用）",
     "short": "数据库密码", "type": "password", "required": True, "min_len": 8, "watch": True,
     "placeholder": "至少 8 位且含大写/小写/数字/特殊字符中至少三类",
     "hint": "openGauss 初始用户 omm 禁止远程登录；自动创建 dkadmin（SYSADMIN）供远程连接与备份联动"},
    {"key": "package", "label": "本地 openGauss 安装包（可选，留空则在线下载）",
     "short": "openGauss 安装包", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/openGauss-5.0.0-CentOS-64bit.tar.bz2"},
    {"key": "url", "label": "安装包下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://opengauss.obs.cn-south-1.myhuaweicloud.com/5.0.0/x86/openGauss-5.0.0-CentOS-64bit.tar.bz2"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/opengauss-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "openGauss 版本", "type": "text", "default": DEFAULT_VERSION},
    {"key": "package", "label": "本地 openGauss 安装包（可选，填写则不下载）", "type": "file"},
    {"key": "ssl10_package", "label": "本地 openssl-libs EL7 rpm（可选，兼容库来源）", "type": "file"},
]

STAGE_WEIGHTS = {"deps": 10, "pkg": 25, "init": 20, "conf": 10, "service": 15, "verify": 20}

MODES = {
    "single": {
        "label": "单机部署", "desc": "官方 tar.bz2 极简安装（gs_initdb + gs_ctl），systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
}


def pkg_name(ver):
    return f"openGauss-{ver}-CentOS-64bit.tar.bz2"


def default_urls(ver):
    # 华为云 OBS 官方源（5.0.0 实测可达且极快；6.0.0+ 已 403）
    return [f"https://opengauss.obs.cn-south-1.myhuaweicloud.com/{ver}/x86/{pkg_name(ver)}"]


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/opt/opengauss"
    ver = config["version"]
    config.update({
        "prefix": bp,
        "bin_dir": f"{bp}/bin",
        "lib_dir": f"{bp}/lib",
        "data_dir": f"{bp}/data",
        "logs_dir": f"{bp}/logs",
        "pkg_path": f"/tmp/{pkg_name(ver)}",
        "ssl10_rpm_path": f"/tmp/{SSL10_RPM_NAME}",
    })
    return config


def _pass_complexity(pw):
    """openGauss 密码复杂度：至少 8 位且含大写/小写/数字/特殊字符中至少三类。"""
    if len(pw) < 8:
        return False
    kinds = sum(bool(re.search(p, pw)) for p in (r"[A-Z]", r"[a-z]", r"\d", r"[^A-Za-z0-9]"))
    return kinds >= 3


def _validate_params(mode, params):
    ok, msg = common.validate_params(SPEC, mode, params)
    if not ok:
        return ok, msg
    ver = str(params.get("version") or DEFAULT_VERSION)
    if not re.match(r"^\d+\.\d+\.\d+$", ver):
        return False, "版本格式应为 x.y.z（如 5.0.0）"
    pw = str(params.get("admin_pass") or "")
    if pw and not _pass_complexity(pw):
        return False, "密码须至少 8 位且含大写/小写/数字/特殊字符中至少三类（openGauss 复杂度要求）"
    return True, ""


def validate_package(config):
    if config.get("package"):
        ok, msg = common.validate_package_file(config, "package", "openGauss 安装包")
        if not ok:
            return ok, msg
        if not os.path.basename(config["package"]).startswith("openGauss-"):
            return False, "不是 openGauss 安装包（文件名应以 openGauss- 开头）"
    return True, ""


# ---------------- 配置渲染 ----------------

def render_conf(config):
    """postgresql.conf 追加项（部署时逐条 gs_guc set 生效）。"""
    return "\n".join([
        "# 由 deploykit 生成 · openGauss 单机（逐条 gs_guc set 写入 postgresql.conf）",
        "listen_addresses='*'",
        f"port={config['port']}",
        "password_encryption_type=2",
        "max_connections=1024",
    ]) + "\n"


def render_hba(config):
    """pg_hba.conf 追加行（远程 TCP sha256，供 dkadmin 备份联动）。"""
    return "\n".join([
        "# 由 deploykit 生成 · 追加到 pg_hba.conf（远程 TCP sha256）",
        "host all all 0.0.0.0/0 sha256",
    ]) + "\n"


def _conf_validator(content):
    base = common.lines_validator(r"^[A-Za-z_][A-Za-z0-9_]*\s*=\s*\S.*$", "key=value")(content)
    if not base[0]:
        return base
    if not re.search(r"^\s*port\s*=\s*\d+", content, re.M):
        return False, "配置缺少 port"
    if not re.search(r"^\s*listen_addresses\s*=", content, re.M):
        return False, "配置缺少 listen_addresses"
    return True, ""


def _hba_validator(content):
    ok, msg = common.lines_validator(
        r"^(host|hostssl|hostnossl|local)\s+\S+\s+\S+(\s+\S+)?\s+\S+(\s+\S+)?$",
        "pg_hba 行")(content)
    if not ok:
        return ok, msg
    if "sha256" not in content and "md5" not in content:
        return False, "pg_hba 追加行须含 sha256/md5 认证（远程备份联动依赖）"
    return True, ""


CONF_RULES = {
    "opengauss_conf": {"eof": "OGCONFEOF", "validator": _conf_validator},
    "opengauss_hba": {"eof": "OGHBAEOF", "validator": _hba_validator},
}


def preview(config, mode):
    ov = config["CONF_OVERRIDES"]
    return [
        {"key": "opengauss_conf", "name": "postgresql.conf 追加项",
         "content": ov.get("opengauss_conf") or render_conf(config),
         "note": "部署时逐条 gs_guc set 写入；编辑后按编辑内容生效"},
        {"key": "opengauss_hba", "name": "pg_hba.conf 追加行",
         "content": ov.get("opengauss_hba") or render_hba(config),
         "note": "部署时追加到 pg_hba.conf（远程 TCP 认证）"},
    ]


def _unit(config):
    bp, data = config["prefix"], config["data_dir"]
    return f"""[Unit]
Description=openGauss server (deploykit)
After=network.target

[Service]
Type=forking
User={RUN_USER}
Group={RUN_USER}
Environment=GAUSSHOME={bp}
Environment=LD_LIBRARY_PATH={bp}/lib
Environment=PATH={bp}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin
PIDFile={data}/postmaster.pid
ExecStart={bp}/bin/gs_ctl start -D {data} -Z single_node -l {config['logs_dir']}/opengauss.log
ExecStop={bp}/bin/gs_ctl stop -D {data} -Z single_node -m fast
Restart=on-failure
RestartSec=5
LimitNOFILE=65535
TimeoutStartSec=300
TimeoutStopSec=120

[Install]
WantedBy=multi-user.target
"""


def _fail(msg):
    print(f"❌ {msg}")
    return False


def _env(config):
    bp = config["prefix"]
    return f"GAUSSHOME={bp} LD_LIBRARY_PATH={bp}/lib"


def _as_omm(config, cmd):
    return f"runuser -u {RUN_USER} -- env {_env(config)} {cmd}"


def _gsql(config, sql, user=None, host=None):
    """gsql 命令（sha256 认证不读 PGPASSWORD，-W 显式传密码）。"""
    user = user or RUN_USER
    h = f"-h {host} " if host else ""
    return _as_omm(config, f"{config['bin_dir']}/gsql {h}-d postgres -p {config['port']} "
                           f"-U {user} -W {shlex.quote(config['admin_pass'])} "
                           f"-c {shlex.quote(sql)}")


def _install_pkg(ssh, config):
    """获取并展开安装包到 GAUSSHOME：离线包 > 本地上传 > 在线下载。"""
    bp = config["prefix"]
    if config.get("_OFFLINE"):
        pkg = config["_OFFLINE_FILES"]["opengauss"]
        ssl10_rpm = config["_OFFLINE_FILES"]["openssl10"]
        print(f"使用离线包内安装包: {pkg}")
    else:
        pkg = config["pkg_path"]
        if config.get("package") and os.path.exists(config["package"]):
            context.check_cancel()
            if not ssh.upload_file(config["package"], pkg):
                return False, "openGauss 安装包上传失败"
            print(f"已上传本地安装包: {config['package']}")
        else:
            urls = [config["url"]] if config.get("url") else default_urls(config["version"])
            if not any(common.download(ssh, u, pkg)[0] for u in urls):
                return False, "安装包下载失败（OBS 源不可达或该版本已下架），可填写本地包或下载地址覆盖"
        ssl10_rpm = config["ssl10_rpm_path"]
        if config.get("ssl10_package") and os.path.exists(config["ssl10_package"]):
            if not ssh.upload_file(config["ssl10_package"], ssl10_rpm):
                return False, "openssl-libs 兼容 rpm 上传失败"
        elif not common.download(ssh, SSL10_URL, ssl10_rpm)[0]:
            return False, "openssl-libs EL7 兼容 rpm 下载失败（centos-vault 不可达）"
    ok, msg = common.run_cmds(ssh, [
        f"rm -rf {bp}",
        f"mkdir -p {bp}",
        f"tar -xjf {pkg} -C {bp}",
        f"test -x {bp}/bin/gaussdb",
    ], timeout=1800)
    if not ok:
        return ok, msg or "安装包解压失败（tar.bz2）"
    return _compat_libs(ssh, config, ssl10_rpm)


def _compat_libs(ssh, config, ssl10_rpm):
    """新系统兼容：旧 so 软链（仅缺失时建）+ openssl10 私有 lib + ldd 全量校验。

    rhel 保持 /usr/lib64 系统软链历史行为；debian 多架构目录无 /usr/lib64，
    改在私有 {bp}/lib 建链（unit/gs 命令均带 LD_LIBRARY_PATH={bp}/lib）。
    存在性判断统一 test -e（跟随软链），避免悬空链接被误判为已有旧库。
    """
    bp = config["prefix"]
    family = common.os_family.detect(ssh)["family"]
    dirs = "/usr/lib64 /usr/lib/x86_64-linux-gnu /lib/x86_64-linux-gnu"
    cmds = []
    if family == "rhel":
        # readline.so.6 / tinfo.so.5 / ncurses.so.5 → 系统现有新版（仅软链，rhel 路径）
        cmds.append(
            "for p in readline:8:6 tinfo:6:5 ncurses:6:5; do n=${p%%:*}; r=${p#*:}; "
            "new=${r%%:*}; old=${r##*:}; "
            "test ! -e /usr/lib64/lib$n.so.$old && "
            "ln -s /usr/lib64/lib$n.so.$new /usr/lib64/lib$n.so.$old; done; true")
    cmds += [
        # debian/通用：系统无旧 so 时在私有 lib 建链（多架构目录搜索，不动系统库）
        f"for p in readline:8:6 tinfo:6:5 ncurses:6:5 nsl:2:1; do n=${{p%%:*}}; r=${{p#*:}}; "
        f"new=${{r%%:*}}; old=${{r##*:}}; have=; "
        f"for d in {dirs}; do [ -e \"$d/lib$n.so.$old\" ] && have=1 && break; done; "
        f"if [ -z \"$have\" ] && [ ! -e {bp}/lib/lib$n.so.$old ]; then src=; "
        f"for d in {dirs}; do for f in \"$d\"/lib$n.so.$new*; do "
        f"[ -e \"$f\" ] && src=\"$f\" && break 2; done; done; "
        f"if [ -n \"$src\" ]; then ln -sf \"$src\" {bp}/lib/lib$n.so.$old; fi; fi; done; true",
        # libaio：Ubuntu 24.04+ t64 仅提供 libaio.so.1t64
        f"have=; for d in {dirs}; do [ -e \"$d/libaio.so.1\" ] && have=1 && break; done; "
        f"if [ -z \"$have\" ]; then src=; "
        f"for d in {dirs}; do for f in \"$d\"/libaio.so.1*; do "
        f"[ -e \"$f\" ] && src=\"$f\" && break 2; done; done; "
        f"if [ -n \"$src\" ]; then ln -sf \"$src\" {bp}/lib/libaio.so.1; fi; fi; true",
        # gs_initdb 需 en_US.UTF8 locale（Ubuntu 最小安装可能未生成）
        "command -v locale-gen >/dev/null 2>&1 && locale-gen en_US.UTF-8 || true",
        # openssl 1.0：rpm 解包提取实体 so.10 入私有 lib（cp -L 解引用，不动系统 openssl3）
        f"rm -rf /tmp/opengauss-ssl10 && mkdir -p /tmp/opengauss-ssl10 && "
        f"cd /tmp/opengauss-ssl10 && rpm2cpio {ssl10_rpm} | cpio -idm --quiet",
        f"cp -L /tmp/opengauss-ssl10/usr/lib64/libssl.so.10 {bp}/lib/libssl.so.10",
        f"cp -L /tmp/opengauss-ssl10/usr/lib64/libcrypto.so.10 {bp}/lib/libcrypto.so.10",
        "rm -rf /tmp/opengauss-ssl10",
    ]
    # suse：openSUSE 无 libnsl.so.1（仅提供 ABI 不兼容的 libnsl.so.3），软链循环取不到 src，
    # 从 EL8 libnsl rpm 解包真实 libnsl.so.1 入私有 lib（同 openssl10 策略，不动系统库）。
    if family == "suse":
        nsl_rpm = "/tmp/opengauss-nsl.rpm"
        ok, msg = common.download(ssh, NSS_URL, nsl_rpm)
        if not ok:
            return False, f"libnsl 兼容 rpm 下载失败（centos-vault 不可达）: {msg}"
        cmds += [
            f"rm -rf /tmp/opengauss-nsl && mkdir -p /tmp/opengauss-nsl && "
            f"cd /tmp/opengauss-nsl && rpm2cpio {nsl_rpm} | cpio -idm --quiet",
            f"cp -L /tmp/opengauss-nsl/lib64/libnsl.so.1 {bp}/lib/libnsl.so.1",
            "rm -rf /tmp/opengauss-nsl /tmp/opengauss-nsl.rpm",
        ]
    cmds.append(
        f"LD_LIBRARY_PATH={bp}/lib ldd {bp}/bin/gaussdb 2>/dev/null | grep -q 'not found' && exit 1 || exit 0")
    ok, msg = common.run_cmds(ssh, cmds, timeout=600)
    return ok, msg or "openGauss 兼容库处理失败（readline/tinfo/ncurses/openssl10/libnsl）"


def _apply_conf(ssh, config):
    """gs_guc 逐条写入 postgresql.conf 追加项 + pg_hba.conf 追加行。"""
    data = config["data_dir"]
    conf = config["CONF_OVERRIDES"].get("opengauss_conf") or render_conf(config)
    cmds = []
    for ln in conf.splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        cmds.append(_as_omm(config, f"{config['bin_dir']}/gs_guc set -D {data} "
                                    f"-c {shlex.quote(k.strip() + '=' + v.strip())}"))
    ok, msg = common.run_cmds(ssh, cmds, timeout=300)
    if not ok:
        return False, f"gs_guc 写入配置失败: {msg}"
    hba = config["CONF_OVERRIDES"].get("opengauss_hba") or render_hba(config)
    ok, msg = common.run_cmds(ssh, [
        f"cat >> {data}/pg_hba.conf << 'OGHBAEOF'\n{hba}\nOGHBAEOF",
        f"chown {RUN_USER}:{RUN_USER} {data}/pg_hba.conf",
    ])
    return ok, msg or "pg_hba.conf 追加失败"


def deploy_one(config, host=None):
    """单台部署（单机实例）。"""
    ctx = context.get_current()
    ip = host or config["master_ip"]
    bp, port = config["prefix"], config["port"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "安装运行依赖", 0)
        ok, msg = common.firewall_open(ssh, [port])
        if not ok:
            return _fail(f"防火墙开放端口失败: {msg}")
        ok, msg = common.ensure_user(ssh, RUN_USER)
        if not ok:
            return _fail(f"创建运行用户失败: {msg}")
        if config.get("_OFFLINE"):
            ok, msg = common.run_cmds(ssh, [TOOL_CHECK])
            if not ok:
                return _fail("离线依赖不完整（libnsl/bzip2/cpio/tar 校验失败）")
        else:
            ok, msg = common.install_deps(ssh, DEPS)
            if not ok:
                return _fail(f"依赖安装失败: {msg}")

        ctx.stage("pkg", "安装 openGauss 二进制", 0)
        ok, msg = _install_pkg(ssh, config)
        if not ok:
            return _fail(msg)
        ok, msg = common.run_cmds(ssh, [
            f"mkdir -p {config['logs_dir']}",
            f"chown -R {RUN_USER}:{RUN_USER} {bp}",
        ])
        if not ok:
            return _fail(f"目录授权失败: {msg}")

        ctx.stage("init", "初始化数据目录（gs_initdb）", 0)
        code, out, err = ssh.exec_cmd(_as_omm(
            config, f"{bp}/bin/gs_initdb --nodename=dkog -D {config['data_dir']} "
                    f"-E UTF8 --locale=en_US.UTF8 -U {RUN_USER} "
                    f"--pwpasswd={shlex.quote(config['admin_pass'])}"),
            print_output=True, timeout=600)
        if code != 0:
            return _fail(f"gs_initdb 初始化失败: {(err or out)[-300:]}")

        ctx.stage("conf", "写入配置与远程认证", 0)
        ok, msg = _apply_conf(ssh, config)
        if not ok:
            return _fail(msg)
        # omm 登录环境（AIDBM 远端工具探测走 omm profile 的 GAUSSHOME/PATH）
        profile = (f"export GAUSSHOME={bp}\n"
                   f"export LD_LIBRARY_PATH={bp}/lib:$LD_LIBRARY_PATH\n"
                   f"export PATH={bp}/bin:$PATH\n")
        ok, msg = common.write_remote_file(ssh, f"/home/{RUN_USER}/.bash_profile",
                                           profile, eof="OGPROFEOF", owner=RUN_USER)
        if not ok:
            return _fail(f"写入 omm profile 失败: {msg}")

        ctx.stage("service", "启动服务", 0)
        ok, msg = common.install_systemd_unit(ssh, KEY, _unit(config))
        if not ok:
            return _fail(f"服务启动失败: {msg}")

        ctx.stage("verify", "验证服务与账号", 0)
        if not common.wait_port(ssh, port, tries=60):
            return _fail(f"端口 {port} 未监听")
        # 初始用户 omm 禁止远程登录 → 建 dkadmin（SYSADMIN）供 TCP 连接与备份联动
        pwd = config["admin_pass"].replace("'", "''")
        code, out, err = ssh.exec_cmd(_gsql(
            config, f"CREATE USER {REMOTE_USER} WITH SYSADMIN PASSWORD '{pwd}';"),
            print_output=False, timeout=120)
        if code != 0:
            return _fail(f"创建远程用户 {REMOTE_USER} 失败: {(err or out)[-300:]}")
        ok, msg = _verify_write_read(ssh, config)
        if not ok:
            return _fail(msg)
        print(f"✅ openGauss 部署成功: {ip}:{port}（omm 本地 + {REMOTE_USER} TCP 写读通过）")
        return True
    finally:
        ssh.close()


def _verify_write_read(ssh, config):
    """omm 本地建表写读 + dkadmin TCP 读 + version() 断言 openGauss。"""
    sql = ("CREATE TABLE IF NOT EXISTS dktest(v INT); "
           "INSERT INTO dktest VALUES(1); SELECT v FROM dktest;")
    code, out, err = ssh.exec_cmd(_gsql(config, sql), print_output=False, timeout=120)
    if code != 0 or "1" not in out:
        return False, f"本地写读验证失败: {(err or out)[-300:]}"
    code, out, err = ssh.exec_cmd(
        _gsql(config, "SELECT v FROM dktest;", user=REMOTE_USER, host="127.0.0.1"),
        print_output=False, timeout=120)
    if code != 0 or "1" not in out:
        return False, f"dkadmin TCP 写读验证失败: {(err or out)[-300:]}"
    code, out, err = ssh.exec_cmd(_gsql(config, "SELECT version();"), print_output=False)
    if code != 0 or not re.search(r"openGauss \d+\.\d+\.\d+", out):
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


def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块列表)。"""
    out = {"component": KEY, "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    bp = config.get("prefix", "/opt/opengauss")
    port = config.get("port", 5432)
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, active, _ = ssh.exec_cmd(f"systemctl is-active {KEY}", print_output=False)
            _, ver, _ = ssh.exec_cmd(_gsql(config, "SELECT version();"), print_output=False)
            _, up, _ = ssh.exec_cmd(
                f"systemctl show {KEY} -p ActiveEnterTimestamp --value", print_output=False)
        finally:
            ssh.close()
        vshort = ""
        m = re.search(r"openGauss \d+\.\d+\.\d+", ver)
        if m:
            vshort = m.group(0)
        out["nodes"].append({"ip": ip, "state": "running" if active.strip() == "active" else "stopped",
                             "detail": vshort or ver.strip()[:80], "uptime": up.strip()})
    out["sections"].append({"title": "部署信息", "kv": [
        ["监听端口", port], ["安装目录（GAUSSHOME）", bp],
        ["数据目录", f"{bp}/data"], ["日志目录", f"{bp}/logs"],
        ["运行用户", RUN_USER], ["远程用户", f"{REMOTE_USER}（SYSADMIN，TCP sha256）"],
        ["日志清理", f"opengauss-log-clean.timer（保留 {int(config.get('log_keep_days') or common.LOG_KEEP_DAYS)} 天 / "
                   f"上限 {int(config.get('log_max_mb') or common.LOG_MAX_MB)}MB）"]]})
    return out


def teardown(config):
    """声明式卸载规格（兼容软链仅按软链删除；openssl10 私有 lib 随安装目录清理）。"""
    bp = config.get("prefix") or config.get("base_path") or "/opt/opengauss"
    link_clean = "for f in " + " ".join(COMPAT_LINKS) + "; do [ -L \"$f\" ] && rm -f \"$f\"; done; true"
    return {"units": [KEY],
            "dirs": [bp, bundle_generic.remote_dir(KEY), "/tmp/openGauss-*", "/tmp/opengauss-*"],
            "files": [f"/tmp/{SSL10_RPM_NAME}"],
            "users": [RUN_USER], "ports": [config.get("port") or 5432],
            "extra_cmd": link_clean}


BUNDLE = {
    "component": KEY,
    "downloads": [
        {"key": "opengauss", "label": "获取 openGauss 安装包", "local_param": "package",
         "filename": lambda p: pkg_name(p.get("version") or DEFAULT_VERSION),
         "urls": lambda p: default_urls(p.get("version") or DEFAULT_VERSION)},
        {"key": "openssl10", "label": "获取 openssl-libs EL7 兼容 rpm", "local_param": "ssl10_package",
         "filename": lambda p: SSL10_RPM_NAME,
         "urls": lambda p: [SSL10_URL]},
    ],
    "rpms": DEPS,
    "manifest": lambda p: {"opengauss_version": p.get("version") or DEFAULT_VERSION},
    "name": lambda p, el: (f"opengauss-offline-{p.get('version') or DEFAULT_VERSION}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": KEY, "name": "openGauss", "badge": "OG",
    "desc": "关系数据库 · 单机 · PG 协议兼容（华为开源）",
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
    "log_dirs": lambda c: [c.get("logs_dir", "/opt/opengauss/logs"),
                           c.get("data_dir", "/opt/opengauss/data") + "/pg_log"],
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, KEY, TOOL_CHECK),
}


def register():
    from .. import registry
    registry.register(SPEC)