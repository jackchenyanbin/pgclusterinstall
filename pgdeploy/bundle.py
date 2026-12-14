# -*- coding: utf-8 -*-
"""离线包制作：在可联网的控制端收集全部组件，打成单个 tar.gz。

组件与来源：
  PG 源码     本地包 或 TUNA/华为云/官方 ftp 多源下载
  etcd        本地包 或 华为云/GitHub/Google 多源下载（与 ha_impl 一致）
  wheels      本机 pip download（按辅助机 python 版本取 manylinux 二进制 wheel，
              纯 Python 依赖允许 sdist，目标机离线可构建）
  rpms        SSH 到辅助机（与目标机同 OS 大版本、可联网/有光盘源）
              dnf download --resolve --alldeps 收集编译依赖闭包
"""
import json
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from datetime import datetime

from . import context as _ctx
from . import pg_impl
from .offline import sha256_of, EXTRA_RPMS

# 二进制扩展依赖：必须按目标平台/解释器版本下载 wheel
BINARY_PKGS = ("psycopg2-binary", "psutil", "PyYAML")
MANYLINUX = ("manylinux2014_x86_64", "manylinux2010_x86_64", "manylinux1_x86_64")


def _download(urls, dest, ctx):
    """多源下载，任一成功即返回 True。禁用系统代理，直连下载源。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for url in urls:
        _ctx.check_cancel()
        ctx.log(f"下载: {url}")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "pgdeploy"})
            with opener.open(req, timeout=60) as r, open(dest, "wb") as f:
                total = int(r.headers.get("Content-Length") or 0)
                got = 0
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if total:
                        ctx.log(f"  进度 {got * 100 // total}% ({got >> 20}MB/{total >> 20}MB)")
            if os.path.getsize(dest) > 0:
                ctx.log(f"下载完成: {os.path.basename(dest)} ({os.path.getsize(dest) >> 20}MB)")
                return True
        except Exception as e:
            ctx.log(f"下载失败: {e}", level="warn")
            if os.path.exists(dest):
                os.remove(dest)
    return False


def pg_source_urls(ver):
    """PG 源码包多源地址（在线部署与离线包制作共用）。"""
    return [
        f"https://mirrors.tuna.tsinghua.edu.cn/postgresql/source/v{ver}/postgresql-{ver}.tar.gz",
        f"https://mirrors.huaweicloud.com/postgresql/source/v{ver}/postgresql-{ver}.tar.gz",
        f"https://ftp.postgresql.org/pub/source/v{ver}/postgresql-{ver}.tar.gz",
    ]


def fetch_pg_source(ver, dest, ctx):
    """下载 PG 源码包到控制端 dest，任一源成功即 True。"""
    return _download(pg_source_urls(ver), dest, ctx)


def _run_local(cmd, ctx, timeout=1800):
    """控制端本地命令（pip download 等），输出转事件流。"""
    _ctx.check_cancel()
    ctx.log(f"执行: {' '.join(cmd) if isinstance(cmd, list) else cmd}")
    p = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True,
                       text=True, timeout=timeout, encoding="utf-8", errors="ignore")
    tail = (p.stdout or "")[-2000:] + (p.stderr or "")[-2000:]
    for line in tail.splitlines():
        if line.strip():
            ctx.log(line, level="warn" if p.returncode else "info")
    return p.returncode == 0


def _pip_download(args, ctx):
    return _run_local([sys.executable, "-m", "pip", "download",
                       "-i", "https://pypi.tuna.tsinghua.edu.cn/simple"] + args, ctx)


def collect_wheels(wheels_dir, pyver, ctx):
    """下载 patroni[etcd] + psycopg2-binary 全依赖到 wheels_dir。"""
    os.makedirs(wheels_dir, exist_ok=True)
    major, minor = (pyver.split(".") + ["6"])[:2]
    abis = [f"cp{major}{minor}", "abi3", "none"]
    if int(minor) <= 7:
        abis.insert(0, f"cp{major}{minor}m")
    plat_args = []
    for p in MANYLINUX:
        plat_args += ["--platform", p]
    for a in abis:
        plat_args += ["--abi", a]
    common = plat_args + ["--python-version", f"{major}.{minor}",
                          "--implementation", "cp", "--only-binary=:all:",
                          "-d", wheels_dir]
    # 首选：全部按目标平台取 wheel
    if not _pip_download(["patroni[etcd]", "psycopg2-binary"] + common, ctx):
        ctx.log("整体 wheel 下载失败，改用 二进制wheel + 纯Python源码包 组合", level="warn")
        # 二进制扩展按平台取 wheel
        if not _pip_download(list(BINARY_PKGS) + common, ctx):
            return False
        # 纯 Python 依赖允许 sdist（目标机有 gcc/setuptools 可离线构建）
        tmp = wheels_dir + "_src"
        if not _pip_download(["patroni[etcd]", "-d", tmp], ctx):
            return False
        for f in os.listdir(tmp):
            # 剔除控制端平台（win/mac）的 wheel，避免混入离线包
            if f.endswith(".whl") and ("win_" in f or "macosx" in f):
                continue
            shutil.copy2(os.path.join(tmp, f), os.path.join(wheels_dir, f))
        shutil.rmtree(tmp, ignore_errors=True)
    # sdist 离线构建需要 wheel/setuptools（EL10 源已无 python3-wheel，
    # 系统 setuptools 缺 bdist_wheel 命令会导致 metadata-generation-failed）
    if not _pip_download(["wheel", "setuptools", "--no-deps", "-d", wheels_dir], ctx):
        return False
    return True


def collect_rpms(helper, work_dir, ctx):
    """SSH 辅助机收集 RPM 闭包，返回本地 rpms.tar.gz 路径。"""
    ssh = pg_impl.SSHClient(helper["ip"], helper.get("ssh_user", "root"),
                            helper.get("ssh_pass", ""),
                            port=int(helper.get("ssh_port") or 22))
    if not ssh.connect():
        raise RuntimeError(f"辅助机 {helper['ip']} SSH 连接失败")
    try:
        code, out, _ = ssh.exec_cmd("rpm -E %{rhel}", print_output=False)
        el = out.strip() if code == 0 and out.strip().isdigit() else "8"
        ctx.log(f"辅助机 OS 大版本: EL{el}")
        deps = pg_impl.PG_COMPILE_DEPS_EL8 if el != "7" else pg_impl.DEFAULT_CONFIG["PG_COMPILE_DEPS"]
        pkgs = f"{deps} {EXTRA_RPMS} python3-setuptools python3-wheel wget lz4 tar"
        remote = "/tmp/pgbundle"
        cmds = [
            f"rm -rf {remote} && mkdir -p {remote}/rpms",
            f"dnf install -y dnf-plugins-core >/dev/null 2>&1 || yum install -y yum-utils >/dev/null 2>&1 || true",
        ]
        if el == "7":
            cmds.append(f"yumdownloader --resolve --destdir={remote}/rpms {pkgs} 2>&1 | tail -5")
        else:
            # --skip-broken：个别包名在新发行版不存在时不阻断整体收集
            cmds.append(f"dnf download --resolve --alldeps --skip-broken --destdir={remote}/rpms {pkgs} 2>&1 | tail -5")
        cmds.append(f"ls {remote}/rpms/*.rpm >/dev/null 2>&1 && tar -czf {remote}/rpms.tar.gz -C {remote} rpms")
        for c in cmds:
            code, out, err = ssh.exec_cmd(c, print_output=False, timeout=1800)
            if code != 0:
                raise RuntimeError(f"辅助机 RPM 收集失败: {c[:80]} → {(err or out)[-300:]}")
        _, count_out, _ = ssh.exec_cmd(f"ls {remote}/rpms | wc -l", print_output=False)
        ctx.log(f"辅助机收集 RPM 数量: {count_out.strip()}")
        local = os.path.join(work_dir, "rpms.tar.gz")
        ssh.sftp.get(f"{remote}/rpms.tar.gz", local)
        ssh.exec_cmd(f"rm -rf {remote}", print_output=False)
        return local, el
    finally:
        ssh.close()


def make_bundle(params, ctx):
    """制作离线包主流程（任务线程内调用），阶段: pg/etcd/wheels/rpms/pack。

    params: pg_version/etcd_version/pg_package?/etcd_package?/
            helper{ip,ssh_user,ssh_pass,ssh_port}/output_dir?
    返回 (ok, bundle_path_or_error)。
    """
    pg_ver = params.get("pg_version") or "16.16"
    etcd_ver = params.get("etcd_version") or "3.5.12"
    helper = params.get("helper") or {}
    if not helper.get("ip") or not helper.get("ssh_pass"):
        return False, "未填写 RPM 辅助机（需与目标机同 OS 大版本且可安装软件）"
    out_dir = params.get("output_dir") or os.path.join(
        os.environ.get("PG_DEPLOY_DATA_DIR", "data"), "bundles")
    os.makedirs(out_dir, exist_ok=True)
    work = os.path.join(out_dir, f".work_{datetime.now().strftime('%Y%m%d%H%M%S')}")
    os.makedirs(work, exist_ok=True)
    try:
        # ---- PG 源码 ----
        ctx.stage("pg", "获取 PG 源码包", 0)
        pg_local = params.get("pg_package")
        if pg_local and os.path.exists(pg_local):
            pg_path = os.path.join(work, os.path.basename(pg_local))
            shutil.copy2(pg_local, pg_path)
            ctx.log(f"使用本地 PG 源码包: {pg_local}")
        else:
            pg_path = os.path.join(work, f"postgresql-{pg_ver}.tar.gz")
            if not fetch_pg_source(pg_ver, pg_path, ctx):
                return False, "PG 源码包下载失败（所有源不可达），可改用本地包"
        pg_ver = pg_impl.extract_pg_version_from_package(pg_path)

        # ---- etcd ----
        ctx.stage("etcd", "获取 etcd 二进制包", 0)
        etcd_name = f"etcd-v{etcd_ver}-linux-amd64.tar.gz"
        etcd_local = params.get("etcd_package")
        if etcd_local and os.path.exists(etcd_local):
            etcd_path = os.path.join(work, os.path.basename(etcd_local))
            shutil.copy2(etcd_local, etcd_path)
            ctx.log(f"使用本地 etcd 包: {etcd_local}")
        else:
            etcd_path = os.path.join(work, etcd_name)
            urls = [
                f"https://mirrors.huaweicloud.com/etcd/v{etcd_ver}/{etcd_name}",
                f"https://github.com/etcd-io/etcd/releases/download/v{etcd_ver}/{etcd_name}",
                f"https://storage.googleapis.com/etcd/v{etcd_ver}/{etcd_name}",
            ]
            if not _download(urls, etcd_path, ctx):
                return False, "etcd 下载失败（所有源不可达），可改用本地包"

        # ---- wheels ----
        ctx.stage("wheels", "下载 Python 依赖 wheels", 0)
        ssh = pg_impl.SSHClient(helper["ip"], helper.get("ssh_user", "root"),
                                helper.get("ssh_pass", ""),
                                port=int(helper.get("ssh_port") or 22))
        pyver = "3.6"
        if ssh.connect():
            code, out, _ = ssh.exec_cmd(
                "python3 -c 'import sys;print(\"%d.%d\"%sys.version_info[:2])'",
                print_output=False)
            if code == 0 and out.strip():
                pyver = out.strip()
            ssh.close()
        ctx.log(f"目标 python 版本（取自辅助机）: {pyver}")
        wheels_dir = os.path.join(work, "wheels")
        if not collect_wheels(wheels_dir, pyver, ctx):
            return False, "Python 依赖下载失败"
        wheels_path = os.path.join(work, "wheels.tar.gz")
        with tarfile.open(wheels_path, "w:gz") as tf:
            tf.add(wheels_dir, arcname="wheels")

        # ---- RPM 闭包 ----
        ctx.stage("rpms", "辅助机收集 RPM 依赖闭包", 0)
        rpms_path, el = collect_rpms(helper, work, ctx)

        # ---- 打包 ----
        ctx.stage("pack", "生成 manifest 并打包", 0)
        components = [pg_path, etcd_path, wheels_path, rpms_path]
        manifest = {
            "pg_version": pg_ver, "etcd_version": etcd_ver, "os_major": f"el{el}",
            "python_version": pyver,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "sha256": {os.path.basename(p): sha256_of(p) for p in components},
        }
        with open(os.path.join(work, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        bundle_name = (f"pg-offline-pg{pg_ver}-etcd{etcd_ver}-el{el}-"
                       f"{datetime.now().strftime('%Y%m%d')}.tar.gz")
        bundle_path = os.path.join(out_dir, bundle_name)
        with tarfile.open(bundle_path, "w:gz") as tf:
            for p in components + [os.path.join(work, "manifest.json")]:
                tf.add(p, arcname=os.path.basename(p))
        size_mb = os.path.getsize(bundle_path) >> 20
        ctx.log(f"离线包生成: {bundle_path} ({size_mb}MB)")
        ctx.stage("done", "离线包制作完成", 100)
        return True, bundle_path
    finally:
        shutil.rmtree(work, ignore_errors=True)