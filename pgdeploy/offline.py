# -*- coding: utf-8 -*-
"""离线部署支持：离线包解压校验、目标机离线环境准备。

离线包结构（tar.gz）：
  manifest.json               版本清单 + sha256
  postgresql-<ver>.tar.gz     PG 源码包
  etcd-v<ver>-linux-amd64.tar.gz
  wheels.tar.gz               patroni[etcd] + psycopg2-binary 全依赖 wheels
  rpms.tar.gz / debs.tar.gz   目标 OS 家族的编译依赖闭包（rhel/suse 用 rpm，debian 用 deb）
"""
import hashlib
import json
import os
import tarfile
import tempfile

from . import context as _ctx
from . import os_family
from . import pg_impl

REMOTE_DIR = "/soft/pg_offline"

# 离线准备阶段安装的工具（RPM 闭包内必须包含）
EXTRA_RPMS = "python3-pip python3-devel"

# 目标机过滤脚本：剔除“已安装且版本不低于闭包”的 RPM，
# 避免辅助机与目标机补丁版本不一致时 dnf 拒绝降级导致整体失败
FILTER_SCRIPT = r'''
import os, rpm
installed = {}
ts = rpm.TransactionSet()
for h in ts.dbMatch():
    installed[(h[rpm.RPMTAG_NAME], h[rpm.RPMTAG_ARCH])] = (
        str(h[rpm.RPMTAG_EPOCHNUM] or 0), h[rpm.RPMTAG_VERSION], h[rpm.RPMTAG_RELEASE])
d = "/soft/pg_offline/rpms"
removed = 0
for f in sorted(os.listdir(d)):
    if not f.endswith(".rpm"):
        continue
    try:
        with open(os.path.join(d, f), "rb") as fh:
            hdr = ts.hdrFromFdno(fh.fileno())
    except Exception:
        continue
    key = (hdr[rpm.RPMTAG_NAME], hdr[rpm.RPMTAG_ARCH])
    cur = installed.get(key)
    if cur:
        new = (str(hdr[rpm.RPMTAG_EPOCHNUM] or 0), hdr[rpm.RPMTAG_VERSION], hdr[rpm.RPMTAG_RELEASE])
        if rpm.labelCompare(cur, new) >= 0:
            os.remove(os.path.join(d, f))
            removed += 1
print("FILTERED", removed)
'''

# debian 系过滤脚本：按 deb 文件名 name_version_arch 解析，dpkg-query 取已装版本，
# dpkg --compare-versions 剔除已装更新版（与 rpm 版 NVR 过滤同语义，避免降级冲突）
FILTER_SCRIPT_DEB = r'''
import os, re, subprocess
d = "/soft/pg_offline/debs"
removed = 0
for f in sorted(os.listdir(d)):
    if not f.endswith(".deb"):
        continue
    try:
        name, ver, _arch = f[:-4].rsplit("_", 2)
    except ValueError:
        continue
    ver = ver.replace("%3a", ":")  # 文件名中 epoch 的冒号被编码
    try:
        cur = subprocess.check_output(
            ["dpkg-query", "-W", "-f=${db:Status-Status} ${Version}", name],
            stderr=subprocess.DEVNULL).decode().strip()
    except Exception:
        continue
    status, _, ver_cur = cur.partition(" ")
    # 仅 installed 状态才算已装；rc（卸载未 purge）也返回旧版本号，不能据此过滤
    if status != "installed":
        continue
    if ver_cur and subprocess.call(["dpkg", "--compare-versions", ver_cur, "ge", ver]) == 0:
        os.remove(os.path.join(d, f))
        removed += 1

# 冲突剪枝：apt-cache depends --recurse 会收入 OR 依赖的全部备选（如 runc 与
# runc-stable 互 Conflicts），整批 apt 安装会因冲突全事务失败（真机确证）。
# 保留被其它包依赖的一方，剔除纯备选；两者皆被/皆不被依赖时按名序保留前者。
def _field(path, name):
    try:
        return subprocess.check_output(["dpkg-deb", "-f", path, name],
               stderr=subprocess.DEVNULL).decode().strip()
    except Exception:
        return ""
def _names(s):
    out = []
    for part in re.split(r"[,|]", s):
        m = re.match(r"\s*([a-zA-Z0-9][a-zA-Z0-9+.-]*)", part)
        if m:
            out.append(m.group(1))
    return out
infos = {}
for f in sorted(os.listdir(d)):
    if not f.endswith(".deb"):
        continue
    p = os.path.join(d, f)
    name = _field(p, "Package")
    if not name:
        continue
    infos[name] = {"file": f,
                   "conflicts": _names(_field(p, "Conflicts")),
                   "depends": _names(_field(p, "Depends") + "," + _field(p, "Pre-Depends"))}
depended = set()
for info in infos.values():
    depended.update(info["depends"])
drop = set()
for a in sorted(infos):
    for b in infos[a]["conflicts"]:
        if b == a or b not in infos or a in drop or b in drop:
            continue
        if a in depended and b not in depended:
            drop.add(b)
        elif b in depended and a not in depended:
            drop.add(a)
        else:
            drop.add(max(a, b))
for name in drop:
    os.remove(os.path.join(d, infos[name]["file"]))
    removed += 1
print("FILTERED", removed)
'''


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def extract_bundle(bundle_path, dest_root=None):
    """解压离线包到控制端工作目录，校验 manifest，返回各组件本地路径。"""
    if dest_root is None:
        dest_root = os.path.join(os.environ.get("PG_DEPLOY_DATA_DIR", "data"), "bundles")
    if not os.path.exists(bundle_path):
        raise FileNotFoundError(f"离线包不存在: {bundle_path}")
    name = os.path.splitext(os.path.basename(bundle_path))[0]
    if name.endswith(".tar"):
        name = name[:-4]
    dest = os.path.join(dest_root, name)
    os.makedirs(dest, exist_ok=True)
    marker = os.path.join(dest, ".extracted")
    # 离线包重新制作后（mtime 更新）需重新解压，避免沿用旧组件
    if not os.path.exists(marker) or os.path.getmtime(marker) < os.path.getmtime(bundle_path):
        with tarfile.open(bundle_path, "r:gz") as tf:
            tf.extractall(dest)
        with open(marker, "w") as f:
            f.write("ok")
    manifest_path = os.path.join(dest, "manifest.json")
    if not os.path.exists(manifest_path):
        raise ValueError("离线包缺少 manifest.json，不是有效的离线包")
    with open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)
    paths = {"dir": dest, "manifest": manifest}
    # 旧包无 os_family 字段默认 rhel（历史兼容）；debian 包依赖闭包为 debs.tar.gz
    family = manifest.get("os_family") or "rhel"
    dep_tar = "debs.tar.gz" if family == "debian" else "rpms.tar.gz"
    for key, pattern in (("pg", "postgresql-"), ("etcd", "etcd-v"),
                         ("wheels", "wheels.tar.gz"), ("rpms", dep_tar)):
        if key in ("wheels", "rpms"):
            p = os.path.join(dest, pattern)
            if not os.path.exists(p):
                raise ValueError(f"离线包缺少 {pattern}")
            paths[key] = p
        else:
            found = [f for f in os.listdir(dest) if f.startswith(pattern) and f.endswith(".tar.gz")]
            if not found:
                raise ValueError(f"离线包缺少 {pattern}*.tar.gz")
            paths[key] = os.path.join(dest, found[0])
    # 校验 sha256（manifest 中记录了各组件摘要）
    for key in ("pg", "etcd", "wheels", "rpms"):
        expect = (manifest.get("sha256") or {}).get(os.path.basename(paths[key]))
        if expect and sha256_of(paths[key]) != expect:
            raise ValueError(f"离线包组件校验失败: {os.path.basename(paths[key])}")
    return paths


def prepare_host(host, ssh_user, ssh_pass, ssh_port, bundle):
    """在目标机建立离线环境：上传依赖闭包/wheels → 过滤已装更新版 → 本地安装 → 校验工具链。

    返回 (ok, message)。安装前逐机探测 OS 家族，与离线包 manifest.os_family 不符硬拦截。
    rhel 用 --disablerepo='*' 直接装本地 RPM，不依赖目标机任何现有 yum 源；
    debian 用 apt-get 本地 ./*.deb 离线解依赖（dpkg -i 兜底）；suse 用 zypper 本地 RPM。
    """
    ssh = pg_impl.SSHClient(host, ssh_user, ssh_pass, port=ssh_port)
    if not ssh.connect():
        return False, f"{host} SSH 连接失败"
    try:
        info = os_family.detect(ssh)
        fam = info["family"]
        if fam == "unknown":
            return False, f"不支持的操作系统: {info['pretty']}"
        pkg_family = bundle["manifest"].get("os_family") or "rhel"
        if fam != pkg_family:
            return False, (f"离线包为 {pkg_family} 系制作，目标机 {host} 为 {fam} 系"
                           f"（{info['pretty']}），不匹配")
        ssh.exec_cmd(f"mkdir -p {REMOTE_DIR}", print_output=False)
        for key in ("rpms", "wheels"):
            local = bundle[key]
            remote = f"{REMOTE_DIR}/{os.path.basename(local)}"
            if not ssh.upload_file(local, remote):
                return False, f"{host} 上传 {key} 失败"
            code, _, err = ssh.exec_cmd(f"tar -xzf {remote} -C {REMOTE_DIR}", print_output=False)
            if code != 0:
                return False, f"{host} 解压 {key} 失败: {err[:150]}"
        if fam == "debian":
            ok, msg = _prepare_debian(ssh, host)
        else:
            ok, msg = _prepare_rpm(ssh, host, fam)
        if not ok:
            return False, msg
        code, _, _ = ssh.exec_cmd(
            "gcc --version >/dev/null 2>&1 && make --version >/dev/null 2>&1 "
            "&& python3 --version >/dev/null 2>&1 && pip3 --version >/dev/null 2>&1",
            print_output=False)
        if code != 0:
            return False, f"{host} 离线依赖不完整（gcc/make/python3/pip3 校验失败）"
        return True, "离线环境就绪"
    finally:
        ssh.close()


def _upload_filter_script(ssh, script_text, remote_name):
    """上传过滤脚本到目标机，返回远程路径。"""
    script = f"{REMOTE_DIR}/{remote_name}"
    fd, local_script = tempfile.mkstemp(suffix=".py")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(script_text)
    try:
        ssh.upload_file(local_script, script)
    finally:
        os.remove(local_script)
    return script


def _prepare_rpm(ssh, host, fam):
    """rhel/suse：NVR 过滤已装更新版 → 本地 RPM 闭包安装。"""
    # 过滤已装且版本不低于闭包的 RPM（python3 为 EL 系统自带）
    script = _upload_filter_script(ssh, FILTER_SCRIPT, "filter_rpms.py")
    code, _, _ = ssh.exec_cmd(f"python3 {script}", print_output=False, timeout=300)
    if code != 0:
        # 无 python3-rpm 时兑底：按包名剔除已安装的 RPM
        ssh.exec_cmd(
            f"cd {REMOTE_DIR}/rpms && for f in *.rpm; do "
            f"n=$(rpm -qp --qf '%{{NAME}}' \"$f\" 2>/dev/null); "
            f"rpm -q \"$n\" >/dev/null 2>&1 && rm -f \"$f\"; done",
            print_output=False, timeout=600)
    # 本地 RPM 闭包安装（含 pip3/开发头文件）；已安装的包自动跳过
    if fam == "suse":
        install = (f"zypper --non-interactive --no-gpg-checks install "
                   f"{REMOTE_DIR}/rpms/*.rpm")
    else:
        install = f"yum install -y --disablerepo='*' {REMOTE_DIR}/rpms/*.rpm"
    code, out, err = ssh.exec_cmd(install, print_output=False, timeout=900)
    if code != 0:
        # 全部已装时 glob 无匹配也会报错，校验工具链存在即可
        chk, _, _ = ssh.exec_cmd(
            "gcc --version >/dev/null 2>&1 && make --version >/dev/null 2>&1",
            print_output=False)
        if chk != 0:
            return False, f"{host} 离线依赖安装失败: {(err or out)[-300:]}"
    return True, ""


def _prepare_debian(ssh, host):
    """debian：dpkg 版本过滤 → apt-get 本地 ./*.deb 离线解依赖（dpkg -i 兜底）。"""
    script = _upload_filter_script(ssh, FILTER_SCRIPT_DEB, "filter_debs.py")
    ssh.exec_cmd(f"python3 {script}", print_output=False, timeout=300)
    code, out, err = ssh.exec_cmd(
        f"cd {REMOTE_DIR}/debs && DEBIAN_FRONTEND=noninteractive apt-get install -y ./*.deb",
        print_output=False, timeout=900)
    if code != 0:
        # apt 整体事务失败（个别包冲突）时兜底 dpkg 直装，工具链校验为最终闸门
        ssh.exec_cmd(f"cd {REMOTE_DIR}/debs && dpkg -i ./*.deb >/dev/null 2>&1 || true",
                     print_output=False, timeout=900)
        chk, _, _ = ssh.exec_cmd(
            "gcc --version >/dev/null 2>&1 && make --version >/dev/null 2>&1",
            print_output=False)
        if chk != 0:
            return False, f"{host} 离线依赖安装失败: {(err or out)[-300:]}"
    return True, ""