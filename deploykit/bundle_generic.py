# -*- coding: utf-8 -*-
"""通用离线包：制作 / 解压校验 / 目标机离线准备（新组件共用）。

复用 pgdeploy.bundle 已验证的多源下载与 pgdeploy.offline 的 NVR 过滤脚本，
发行包清单 / RPM 依赖列表 / 远程目录全部由组件的 bspec 声明参数化。

bspec（组件声明的离线包规格）：
  component   组件 key
  downloads   [{key, label, local_param, filename(params), urls(params)}]
  rpms        辅助机收集的依赖包列表（空格分隔）
  manifest(params) -> dict   manifest 附加字段（可选）
  name(params, el) -> str    离线包文件名
"""
import json
import os
import shutil
import tarfile
import traceback
from datetime import datetime

from pgdeploy import context
from pgdeploy import context as _ctx
from pgdeploy import os_family
from pgdeploy.bundle import _download
from pgdeploy.offline import sha256_of, FILTER_SCRIPT, FILTER_SCRIPT_DEB

from . import common


def remote_dir(component):
    """目标机离线工作目录。"""
    return f"/soft/{component}_offline"


def collect_rpms(helper, pkgs, work_dir, ctx, repo_setup=None, repo_cleanup=None):
    """SSH 辅助机收集依赖闭包（三家族），返回 (本地tar路径, os_tag, family)。

    逻辑委托 pgdeploy.os_family.collect_os_pkgs：rhel 保持 dnf download 现状，
    debian 收 deb 闭包，suse 收 rpm 闭包；非 rhel 自动做包名映射。
    repo_setup/repo_cleanup 钩子仅 rhel 生效（如注入第三方 yum repo）。
    """
    return os_family.collect_os_pkgs(helper, pkgs, work_dir, ctx,
                                     repo_setup=repo_setup, repo_cleanup=repo_cleanup)


def _helper_family(helper):
    """制包前轻探辅助机 OS 家族（供发行包/依赖按家族分支）；失败返回 None。"""
    from pgdeploy import pg_impl
    try:
        ssh = pg_impl.SSHClient(helper["ip"], helper.get("ssh_user", "root"),
                                helper.get("ssh_pass", ""),
                                port=int(helper.get("ssh_port") or 22))
        if not ssh.connect():
            return None
        try:
            info = os_family.detect(ssh)
            return info if info["family"] != "unknown" else None
        finally:
            ssh.close()
    except Exception:
        return None


def _downloads(bspec, params):
    ds = bspec["downloads"]
    return ds(params) if callable(ds) else ds


def make_bundle(bspec, params, ctx):
    """制作离线包主流程，返回 (ok, bundle_path_or_error)。"""
    helper = params.get("helper") or {}
    if not helper.get("ip") or not helper.get("ssh_pass"):
        return False, "未填写辅助机（需与目标机同 OS 家族与版本且可安装软件）"
    # 家族感知：注入 _family/_os_info 供 downloads/rpms/repo_setup 按家族分支
    if "_family" not in params:
        info = _helper_family(helper)
        if info:
            params = dict(params, _family=info["family"], _os_info=info)
    # 输出目录：服务层注入的默认离线包路径优先（与 pgdeploy.bundle 同语义）
    out_dir = params.get("output_dir") or os.path.join(
        os.environ.get("PG_DEPLOY_DATA_DIR", "data"), "bundles")
    os.makedirs(out_dir, exist_ok=True)
    work = os.path.join(out_dir, f".work_{datetime.now().strftime('%Y%m%d%H%M%S')}")
    os.makedirs(work, exist_ok=True)
    try:
        components = []
        files = {}
        for d in _downloads(bspec, params):
            _ctx.check_cancel()
            ctx.stage(d["key"], d["label"], 0)
            local = params.get(d["local_param"])
            if local and os.path.exists(local):
                path = os.path.join(work, os.path.basename(local))
                shutil.copy2(local, path)
                ctx.log(f"使用本地包: {local}")
            else:
                path = os.path.join(work, d["filename"](params))
                if not _download(d["urls"](params), path, ctx):
                    return False, f"{d['label']}失败（所有源不可达），可改用本地包"
            components.append(path)
            files[d["key"]] = os.path.basename(path)

        ctx.stage("rpms", "辅助机收集依赖闭包", 0)
        rs = bspec.get("repo_setup")
        rc = bspec.get("repo_cleanup")
        pkgs = bspec["rpms"](params) if callable(bspec["rpms"]) else bspec["rpms"]
        rpms_path, tag, family = collect_rpms(helper, pkgs, work, ctx,
                                              repo_setup=rs(params) if callable(rs) else rs,
                                              repo_cleanup=rc(params) if callable(rc) else rc)
        components.append(rpms_path)
        if bspec.get("extras"):
            ctx.stage("extras", "辅助机收集附加产物", 0)
            for key, path in bspec["extras"](helper, params, work, ctx):
                components.append(path)
                files[key] = os.path.basename(path)

        ctx.stage("pack", "生成 manifest 并打包", 0)
        manifest = {
            "component": bspec["component"],
            **(bspec.get("manifest") or (lambda p: {}))(params),
            "os_family": family, "os_major": tag, "files": files,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "sha256": {os.path.basename(p): sha256_of(p) for p in components},
        }
        with open(os.path.join(work, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        # name 第二参为 os_tag（rhel 为 el{N}，与历史命名一致；非 rhel 自带家族标签）
        bundle_path = os.path.join(out_dir, bspec["name"](params, tag))
        with tarfile.open(bundle_path, "w:gz") as tf:
            for p in components + [os.path.join(work, "manifest.json")]:
                tf.add(p, arcname=os.path.basename(p))
        ctx.log(f"离线包生成: {bundle_path} ({os.path.getsize(bundle_path) >> 20}MB)")
        ctx.stage("done", "离线包制作完成", 100)
        return True, bundle_path
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_bundle(bspec, params, ctx):
    """任务线程入口（结构对齐 pgdeploy.engine.run_bundle，自行发射 done）。"""
    if "_family" not in params:
        info = _helper_family(params.get("helper") or {})
        if info:
            params = dict(params, _family=info["family"], _os_info=info)
    weights = {d["key"]: 15 for d in _downloads(bspec, params)}
    weights["rpms"] = 50
    if bspec.get("extras"):
        weights["rpms"] = 30
        weights["extras"] = 40
    weights["pack"] = 10
    ctx.set_stage_weights(weights)
    context.set_current(ctx)
    try:
        with context.capture_stdout(ctx):
            ok, result = make_bundle(bspec, params, ctx)
        if ctx.cancelled:
            ctx.emit("done", success=False, cancelled=True)
            return False
        if ok:
            ctx.emit("done", success=True, bundle=result)
        else:
            ctx.emit("done", success=False, error=result)
        return ok
    except context.DeployCancelled:
        ctx.emit("done", success=False, cancelled=True)
        return False
    except Exception as e:
        ctx.log(traceback.format_exc(), level="error")
        ctx.emit("done", success=False, error=str(e))
        return False
    finally:
        context.set_current(None)


def extract(bundle_path, component):
    """解压离线包并校验 manifest/sha256，返回 {dir, manifest, rpms, files:{key:路径}}。"""
    if not os.path.exists(bundle_path):
        raise FileNotFoundError(f"离线包不存在: {bundle_path}")
    dest_root = os.path.join(os.environ.get("PG_DEPLOY_DATA_DIR", "data"), "bundles")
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
    if manifest.get("component") != component:
        raise ValueError(f"离线包组件不匹配: 期望 {component}，实际 {manifest.get('component')}")
    paths = {"dir": dest, "manifest": manifest, "files": {}}
    # 旧包无 os_family 字段默认 rhel（历史兼容）；debian 包依赖闭包为 debs.tar.gz
    family = manifest.get("os_family") or "rhel"
    dep_tar = "debs.tar.gz" if family == "debian" else "rpms.tar.gz"
    rpms = os.path.join(dest, dep_tar)
    if not os.path.exists(rpms):
        raise ValueError(f"离线包缺少 {dep_tar}")
    paths["rpms"] = rpms
    for key, fname in (manifest.get("files") or {}).items():
        p = os.path.join(dest, fname)
        if not os.path.exists(p):
            raise ValueError(f"离线包缺少 {fname}")
        paths["files"][key] = p
    for p in [rpms] + list(paths["files"].values()):
        expect = (manifest.get("sha256") or {}).get(os.path.basename(p))
        if expect and sha256_of(p) != expect:
            raise ValueError(f"离线包组件校验失败: {os.path.basename(p)}")
    return paths


def prepare_hosts(config, ctx, component, tool_check):
    """逐机离线准备：上传依赖闭包与发行包 → 过滤已装更新版 → 本地安装 → 工具链校验。

    成功后写 config["_OFFLINE_FILES"] = {key: 目标机发行包路径}。
    """
    bundle = extract(config["_OFFLINE_BUNDLE"], component)
    rd = remote_dir(component)
    config["_OFFLINE_FILES"] = {k: f"{rd}/{os.path.basename(p)}"
                                for k, p in bundle["files"].items()}
    for h in config.get("hosts") or []:
        _ctx.check_cancel()
        ctx.host_status(h, "running", "离线准备")
        ssh = common.ssh_for(config, h)
        if ssh is None:
            ctx.host_status(h, "failed", "SSH 连接失败")
            return False
        try:
            ok, msg = _prepare_one(ssh, rd, bundle, tool_check)
        finally:
            ssh.close()
        ctx.host_status(h, "ok" if ok else "failed", msg)
        if not ok:
            ctx.log(f"❌ {h} 离线准备失败: {msg}", level="error")
            return False
        print(f"✅ {h} 离线环境就绪")
    return True


def _prepare_one(ssh, rd, bundle, tool_check):
    # 家族匹配闸门：目标机 OS 家族必须与离线包制作家族一致
    info = os_family.detect(ssh)
    fam = info["family"]
    if fam == "unknown":
        return False, f"不支持的操作系统: {info['pretty']}"
    pkg_family = bundle["manifest"].get("os_family") or "rhel"
    if fam != pkg_family:
        return False, (f"离线包为 {pkg_family} 系制作，目标机为 {fam} 系"
                       f"（{info['pretty']}），不匹配")
    ok, msg = common.run_cmds(ssh, [f"mkdir -p {rd}"])
    if not ok:
        return False, msg
    uploads = [("rpms", bundle["rpms"])] + list(bundle["files"].items())
    for key, local in uploads:
        remote = f"{rd}/{os.path.basename(local)}"
        if not ssh.upload_file(local, remote):
            return False, f"上传 {key} 失败"
        if key == "rpms":
            ok, msg = common.run_cmds(ssh, [f"tar -xzf {remote} -C {rd}"])
            if not ok:
                return False, f"解压依赖闭包失败: {msg}"
    if fam == "debian":
        # dpkg 版本过滤（与 rpm 版 NVR 过滤同语义）
        script = FILTER_SCRIPT_DEB.replace("/soft/pg_offline/debs", f"{rd}/debs")
        ok, msg = common.write_remote_file(ssh, f"{rd}/filter_debs.py", script)
        if not ok:
            return False, msg
        ssh.exec_cmd(f"python3 {rd}/filter_debs.py", print_output=False, timeout=300)
        code, out, err = ssh.exec_cmd(
            f"cd {rd}/debs && DEBIAN_FRONTEND=noninteractive apt-get install -y ./*.deb",
            print_output=False, timeout=900)
        if code != 0:
            # apt 整体事务失败时兜底 dpkg 直装，工具链校验为最终闸门
            ssh.exec_cmd(f"cd {rd}/debs && dpkg -i ./*.deb >/dev/null 2>&1 || true",
                         print_output=False, timeout=900)
            chk, _, _ = ssh.exec_cmd(tool_check, print_output=False)
            if chk != 0:
                return False, f"离线依赖安装失败: {(err or out)[-300:]}"
    else:
        # 复用 PG 已实测的 NVR 过滤脚本，仅替换 RPM 目录
        script = FILTER_SCRIPT.replace("/soft/pg_offline/rpms", f"{rd}/rpms")
        ok, msg = common.write_remote_file(ssh, f"{rd}/filter_rpms.py", script)
        if not ok:
            return False, msg
        code, _, _ = ssh.exec_cmd(f"python3 {rd}/filter_rpms.py", print_output=False, timeout=300)
        if code != 0:
            # 无 python3-rpm 时兜底：按包名剔除已安装的 RPM
            ssh.exec_cmd(
                f"cd {rd}/rpms && for f in *.rpm; do "
                f"n=$(rpm -qp --qf '%{{NAME}}' \"$f\" 2>/dev/null); "
                f"rpm -q \"$n\" >/dev/null 2>&1 && rm -f \"$f\"; done",
                print_output=False, timeout=600)
        if fam == "suse":
            install = f"zypper --non-interactive --no-gpg-checks install {rd}/rpms/*.rpm"
        else:
            install = f"yum install -y --disablerepo='*' {rd}/rpms/*.rpm"
        code, out, err = ssh.exec_cmd(install, print_output=False, timeout=900)
        if code != 0:
            # 全部已装时 glob 无匹配也会报错，校验工具链存在即可
            chk, _, _ = ssh.exec_cmd(tool_check, print_output=False)
            if chk != 0:
                return False, f"离线依赖安装失败: {(err or out)[-300:]}"
    chk, _, _ = ssh.exec_cmd(tool_check, print_output=False)
    if chk != 0:
        return False, "离线依赖不完整（工具链校验失败）"
    return True, "离线环境就绪"