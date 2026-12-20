# -*- coding: utf-8 -*-
"""在线依赖「下载一次、分发复用」：集群逐机安装不再各自在线下载。

控制端按 (OS 家族+标签) 维护依赖包池（data/packages/deps/pool/）：
  * 首台目标机收集依赖闭包（rhel dnf download / debian apt-get download /
    suse zypper --download-only），回拉控制端入池；
  * 其余目标机直接上传闭包 tar 本地安装（复用离线管线的 NVR/deb 过滤脚本）；
  * 跨组件/跨任务共同依赖复用：新包集先按目标机 repoquery/apt-cache 算闭包名，
    池中已有的包不再下载，只补缺失部分；包集已被历史闭包覆盖时直接组装免下载。
任一环节失败返回 False，调用方回退原有逐机在线安装，不阻断部署。
"""
import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
import threading

from . import context, os_family

_LOCK = threading.Lock()
_REMOTE = "/tmp/dkdepshare"


def _root():
    return os.path.join(os.environ.get("PG_DEPLOY_DATA_DIR", "data"), "packages", "deps")


def _pool_dir(fam, tag):
    return os.path.join(_root(), "pool", f"{fam}-{tag}")


def _index_path(fam, tag):
    return os.path.join(_pool_dir(fam, tag), "index.json")


def _load_index(fam, tag):
    try:
        with open(_index_path(fam, tag), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"entries": [], "names": {}}


def _save_index(fam, tag, idx):
    os.makedirs(_pool_dir(fam, tag), exist_ok=True)
    tmp = _index_path(fam, tag) + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False)
    os.replace(tmp, _index_path(fam, tag))


def _pkg_name(fname):
    """从包文件名解析二进制包名（入池索引）；解析不出返回 None（宁缺勿错）。"""
    if fname.endswith(".rpm"):
        # NVR 结构 name-version-release.arch：末两段为版本与 release，版本首字符必为数字
        parts = fname[:-4].split("-")
        if len(parts) >= 3 and parts[-2][:1].isdigit():
            return "-".join(parts[:-2])
        return None
    if fname.endswith(".deb"):
        return fname.split("_")[0]
    return None


def _os_tag(ssh, fam, info):
    if fam == "rhel":
        code, out, _ = ssh.exec_cmd("rpm -E %{rhel}", print_output=False, timeout=30)
        el = out.strip() if code == 0 and out.strip().isdigit() else "8"
        return f"el{el}"
    return os_family.os_tag(info)


def _closure_names(ssh, fam, logical):
    """目标机解析逻辑包集的递归闭包二进制名；不支持/失败返回 None。"""
    if fam == "rhel":
        mapped = os_family.map_pkgs("rhel", " ".join(logical))
        for tool in ("dnf repoquery", "repoquery"):
            code, out, _ = ssh.exec_cmd(
                f"{tool} --requires --resolve --recursive --qf '%{{name}}' {mapped} "
                f"2>/dev/null | sort -u", print_output=False, timeout=300)
            if code == 0 and out.strip():
                return set(out.split()) | set(mapped.split())
        return None
    if fam == "debian":
        full = " ".join(c for p in logical for c in os_family._candidates("debian", p))
        code, out, _ = ssh.exec_cmd(
            f"apt-cache depends --recurse --no-recommends --no-suggests --no-conflicts "
            f"--no-breaks --no-replaces --no-enhances {full} "
            f"| grep -E '^[a-zA-Z0-9]' | sort -u", print_output=False, timeout=300)
        if code == 0 and out.strip():
            return set(out.split())
    return None


def _collect_into_pool(ssh, fam, tag, names, ctx):
    """在首台目标机下载指定二进制包集（闭包名已展开，无需 --resolve）回拉入池。

    返回新增文件名列表；失败抛 RuntimeError 由上层回退。
    """
    sub = "debs" if fam == "debian" else "rpms"
    rd = f"{_REMOTE}/collect"
    cmds = [f"rm -rf {rd} && mkdir -p {rd}/{sub}"]
    if fam == "rhel":
        cmds.append("dnf install -y dnf-plugins-core >/dev/null 2>&1 || "
                    "yum install -y yum-utils >/dev/null 2>&1 || true")
        code, out, _ = ssh.exec_cmd("rpm -E %{rhel}", print_output=False, timeout=30)
        el7 = code == 0 and out.strip() == "7"
        dl = "yumdownloader" if el7 else "dnf download"
        cmds.append(f"{dl} --destdir={rd}/{sub} {' '.join(sorted(names))} >/dev/null 2>&1")
    elif fam == "debian":
        cmds.append("apt-get update >/dev/null 2>&1 || true")
        cmds.append(f"cd {rd}/{sub} && apt-get download {' '.join(sorted(names))} >/dev/null 2>&1")
    else:
        raise RuntimeError("suse 不支持按闭包名补集收集")
    cmds.append(f"ls {rd}/{sub}/* >/dev/null 2>&1 && tar -czf {rd}/deps.tar.gz -C {rd} {sub}")
    for c in cmds:
        code, out, err = ssh.exec_cmd(c, print_output=False, timeout=1800)
        if code != 0:
            raise RuntimeError(f"依赖收集失败: {c[:80]} → {(err or out)[-200:]}")
    local = os.path.join(tempfile.mkdtemp(prefix="dkdep-"), "deps.tar.gz")
    ssh.sftp.get(f"{rd}/deps.tar.gz", local)
    ssh.exec_cmd(f"rm -rf {_REMOTE}/collect", print_output=False)
    return _extract_into_pool(fam, tag, sub, local)


def _extract_into_pool(fam, tag, sub, local_tar):
    """闭包 tar 解入控制端包池（同名覆盖），返回文件名列表。"""
    pool = os.path.join(_pool_dir(fam, tag), sub)
    os.makedirs(pool, exist_ok=True)
    added = []
    with tarfile.open(local_tar, "r:gz") as tf:
        for m in tf.getmembers():
            base = os.path.basename(m.name)
            if not m.isfile() or not base.endswith((".rpm", ".deb")):
                continue
            with tf.extractfile(m) as src, open(os.path.join(pool, base), "wb") as dst:
                shutil.copyfileobj(src, dst)
            added.append(base)
    return added


def _assemble_tar(fam, tag, files, key):
    """从包池组装指定文件集的闭包 tar（sets 缓存），返回本地路径。"""
    sub = "debs" if fam == "debian" else "rpms"
    pool = os.path.join(_pool_dir(fam, tag), sub)
    sets_dir = os.path.join(_root(), "sets")
    os.makedirs(sets_dir, exist_ok=True)
    dest = os.path.join(sets_dir, f"{key}.tar.gz")
    tmp = dest + ".part"
    with tarfile.open(tmp, "w:gz") as tf:
        for fname in sorted(set(files)):
            p = os.path.join(pool, fname)
            if os.path.isfile(p):
                tf.add(p, arcname=f"{sub}/{fname}")
    os.replace(tmp, dest)
    return dest


def _ensure_set_tar(ssh, fam, tag, logical, ctx):
    """包集闭包 tar：sets 缓存命中 → 池覆盖组装 → 补缺失下载 → 全量收集兜底。"""
    key = hashlib.sha1(f"{fam}|{tag}|{' '.join(logical)}".encode()).hexdigest()[:20]
    cached = os.path.join(_root(), "sets", f"{key}.tar.gz")
    if os.path.isfile(cached) and os.path.getsize(cached) > 0:
        return cached
    with _LOCK:
        idx = _load_index(fam, tag)
        covered = set()
        for e in idx["entries"]:
            covered |= set(e["pkgs"])
        missing = [p for p in logical if p not in covered]
        files = []
        if not missing:
            # 包集被历史闭包覆盖：闭包(子集) ⊆ 闭包(超集)，直接取覆盖条目文件组装
            need = set(logical)
            for e in idx["entries"]:
                hit = need & set(e["pkgs"])
                if hit:
                    files += e["files"]
                    need -= hit
            ctx.log(f"依赖闭包命中控制端缓存（{fam}/{tag}，{len(logical)} 个逻辑包），免下载直接分发")
        else:
            names = _closure_names(ssh, fam, missing)
            if names is not None:
                need_names = names - set(idx["names"])
                if need_names:
                    ctx.log(f"首台收集缺失依赖 {len(need_names)} 个包（共同依赖复用池内已有包）…")
                    added = _collect_into_pool(ssh, fam, tag, need_names, ctx)
                    for fn in added:
                        n = _pkg_name(fn)
                        if n:
                            idx["names"][n] = fn
                    files += added
                else:
                    ctx.log("依赖闭包全部命中控制端包池，免下载直接分发")
                # 覆盖部分取历史条目文件 + 闭包名命中池内文件
                need = set(logical) - set(missing)
                for e in idx["entries"]:
                    hit = need & set(e["pkgs"])
                    if hit:
                        files += e["files"]
                        need -= hit
                files += [idx["names"][n] for n in names if n in idx["names"]]
            else:
                # suse / repoquery 不可用：整集一次性收集（批内去重下载）
                from . import os_family as of
                helper = {"ip": ssh.host, "ssh_user": ssh.user,
                          "ssh_pass": ssh.password, "ssh_port": ssh.port}
                work = tempfile.mkdtemp(prefix="dkdep-")
                ctx.log(f"首台收集依赖闭包（{fam}/{tag}，{len(logical)} 个逻辑包，下载一次全集群复用）…")
                local, _tag, _fam = of.collect_os_pkgs(helper, " ".join(logical), work, ctx)
                sub = "debs" if fam == "debian" else "rpms"
                try:
                    added = _extract_into_pool(fam, tag, sub, local)
                finally:
                    shutil.rmtree(work, ignore_errors=True)
                for fn in added:
                    n = _pkg_name(fn)
                    if n:
                        idx["names"][n] = fn
                files += added
        if not files:
            raise RuntimeError("依赖闭包组装为空")
        idx["entries"].append({"pkgs": logical, "files": sorted(set(files))})
        _save_index(fam, tag, idx)
        return _assemble_tar(fam, tag, files, key)


def _install_local(ssh, fam, rd, timeout):
    """上传闭包后的本地安装（与离线管线 _prepare_one 同语义：过滤已装更新版）。"""
    from .offline import FILTER_SCRIPT, FILTER_SCRIPT_DEB
    sub = "debs" if fam == "debian" else "rpms"
    if fam == "debian":
        script = FILTER_SCRIPT_DEB.replace("/soft/pg_offline/debs", f"{rd}/debs")
        ssh.exec_cmd(f"mkdir -p {rd}", print_output=False)
        _write_script(ssh, f"{rd}/filter_debs.py", script)
        ssh.exec_cmd(f"python3 {rd}/filter_debs.py", print_output=False, timeout=300)
        code, out, err = ssh.exec_cmd(
            f"cd {rd}/debs && DEBIAN_FRONTEND=noninteractive apt-get install -y ./*.deb",
            print_output=False, timeout=timeout)
        if code != 0:
            ssh.exec_cmd(f"cd {rd}/debs && dpkg -i ./*.deb >/dev/null 2>&1 || true",
                         print_output=False, timeout=timeout)
        return True
    script = FILTER_SCRIPT.replace("/soft/pg_offline/rpms", f"{rd}/rpms")
    _write_script(ssh, f"{rd}/filter_rpms.py", script)
    code, _, _ = ssh.exec_cmd(f"python3 {rd}/filter_rpms.py", print_output=False, timeout=300)
    if code != 0:
        ssh.exec_cmd(f"cd {rd}/rpms && for f in *.rpm; do "
                     f"n=$(rpm -qp --qf '%{{NAME}}' \"$f\" 2>/dev/null); "
                     f"rpm -q \"$n\" >/dev/null 2>&1 && rm -f \"$f\"; done",
                     print_output=False, timeout=600)
    left, cnt, _ = ssh.exec_cmd(f"ls {rd}/{sub} 2>/dev/null | wc -l", print_output=False)
    if left == 0 and (cnt or "0").strip() == "0":
        return True   # 全部已装（过滤后无剩余），视为成功
    install = (f"zypper --non-interactive --no-gpg-checks install {rd}/rpms/*.rpm"
               if fam == "suse" else f"yum install -y --disablerepo='*' {rd}/rpms/*.rpm")
    code, out, err = ssh.exec_cmd(install, print_output=False, timeout=timeout)
    return code == 0


def _write_script(ssh, path, content):
    import shlex
    ssh.exec_cmd(f"mkdir -p {os.path.dirname(path)}", print_output=False)
    ssh.exec_cmd(f"cat > {path} << 'DKDEPEOF'\n{content}\nDKDEPEOF", print_output=False)


def install_shared(ssh, family, pkgs, timeout=900):
    """共享分发安装入口：成功返回 True；任何不适用/失败返回 False 回退在线安装。

    仅任务上下文（在线模式）生效；LocalExec 本机分支与离线模式不参与。
    """
    ctx = context.get_current()
    if ctx is None or getattr(ctx, "offline", False):
        return False
    if isinstance(ssh, os_family.LocalExec) or getattr(ssh, "sftp", None) is None:
        return False
    logical = sorted(set(pkgs.split()))
    if not logical:
        return False
    try:
        info = os_family.detect(ssh)
        if info["family"] != family:
            return False
        tag = _os_tag(ssh, family, info)
        tar = _ensure_set_tar(ssh, family, tag, logical, ctx)
        rd = _REMOTE
        ssh.exec_cmd(f"rm -rf {rd} && mkdir -p {rd}", print_output=False)
        if not ssh.upload_file(tar, f"{rd}/deps.tar.gz"):
            return False
        code, _, _ = ssh.exec_cmd(f"tar -xzf {rd}/deps.tar.gz -C {rd}", print_output=False)
        if code != 0:
            return False
        ok = _install_local(ssh, family, rd, timeout)
        ssh.exec_cmd(f"rm -rf {rd}", print_output=False)
        if ok:
            ctx.log(f"✅ {ssh.host} 依赖由控制端闭包分发安装完成（免在线下载）")
        return ok
    except Exception as e:
        ctx.log(f"⚠️ 依赖共享分发不可用（{e}），回退逐机在线安装", level="warn")
        try:
            ssh.exec_cmd(f"rm -rf {_REMOTE}", print_output=False)
        except Exception:
            pass
        return False