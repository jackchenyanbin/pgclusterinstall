# -*- coding: utf-8 -*-
"""JDK 组件：BellSoft Liberica full JDK（含 jps/jstat 等开发工具），单机部署。

参考 jdk17_auto_config_install.sh 的安装流程：tarball 解压 → JAVA_HOME/PATH/
CLASSPATH 环境变量 → update-alternatives 注册 java/javac（优先级 20000 并强制
--set，压过系统 RPM 版 openjdk）→ 校验 java/jps。环境变量改用 /etc/profile.d/jdk.sh（登录 shell 自动加载，
卸载可整文件移除，不改动 /etc/profile 本体）。

仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
"""
import os
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

# 各大版本当前最新 Liberica full 构建（BellSoft API latestInFeatureVersion 核实）
VERSIONS = {"17": "17.0.21.1+5", "21": "21.0.13.1+5", "25": "25.0.5.1+5"}
DEFAULT_MAJOR = "17"
DEPS = "tar wget"
TOOL_CHECK = "tar --version >/dev/null 2>&1"
ENV_FILE = "/etc/profile.d/jdk.sh"
# 高于发行版 RPM openjdk 的 alternatives 优先级（通常 ≤ 2100），确保成为系统默认
ALT_PRIORITY = 20000

FORM = [
    {"key": "version", "label": "JDK 大版本", "type": "select",
     "options": ["17", "21", "25"], "default": DEFAULT_MAJOR,
     "watch": True, "summary": True,
     "hint": "Liberica full 最新构建：17 → 17.0.21.1+5 / 21 → 21.0.13.1+5 / 25 → 25.0.5.1+5"},
    {"key": "base_path", "label": "安装目录", "type": "text",
     "default": "/usr/local/soft/java", "placeholder": "/usr/local/soft/java",
     "watch": True, "summary": True},
    {"key": "package", "label": "本地 JDK tar.gz 包（可选，留空则在线下载）",
     "short": "JDK 安装包", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/bellsoft-jdk17.0.21.1+5-linux-amd64-full.tar.gz"},
    {"key": "url", "label": "安装包下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://download.bell-sw.com/java/17.0.21.1+5/bellsoft-jdk17.0.21.1+5-linux-amd64-full.tar.gz"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/jdk-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "JDK 大版本", "type": "select",
     "options": ["17", "21", "25"], "default": DEFAULT_MAJOR},
    {"key": "package", "label": "本地 JDK tar.gz 包（可选，填写则不下载）", "type": "file"},
]

STAGE_WEIGHTS = {"deps": 10, "src": 45, "env": 25, "verify": 20}

MODES = {
    "single": {
        "label": "单机部署", "desc": "Liberica full JDK 解压安装，配置 JAVA_HOME 与系统默认 java；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台独立安装；同机重复部署不同大版本会切换系统默认 java",
        "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
}


def pkg_name(full):
    return f"bellsoft-jdk{full}-linux-amd64-full.tar.gz"


def default_urls(full):
    gh = f"https://github.com/bell-sw/Liberica/releases/download/{full}/{pkg_name(full)}"
    return [
        f"https://download.bell-sw.com/java/{full}/{pkg_name(full)}",
        gh,
        f"https://ghfast.top/{gh}",
    ]


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    major = str(config["version"])
    if major not in VERSIONS:
        raise ValueError(f"不支持的 JDK 大版本: {major}（可选 17/21/25）")
    full = VERSIONS[major]
    bp = str(config["base_path"]).rstrip("/") or "/usr/local/soft/java"
    config["full_version"] = full
    config["prefix"] = bp
    # Liberica full tarball 顶层目录为 jdk-<版本不带构建号>-full（实测核实）
    config["java_home"] = f"{bp}/jdk-{full.split('+')[0]}-full"
    config["pkg_name"] = pkg_name(full)
    config["pkg_path"] = f"/tmp/{pkg_name(full)}"
    config["env_file"] = ENV_FILE
    return config


def _validate_params(mode, params):
    ok, msg = common.validate_params(SPEC, mode, params)
    if not ok:
        return ok, msg
    if str(params.get("version") or DEFAULT_MAJOR) not in VERSIONS:
        return False, "JDK 大版本仅支持 17 / 21 / 25"
    return True, ""


def validate_package(config):
    if config.get("package"):
        ok, msg = common.validate_package_file(config, "package", "JDK 安装包")
        if not ok:
            return ok, msg
        if not os.path.basename(config["package"]).startswith("bellsoft-jdk"):
            return False, "不是 Liberica JDK 安装包（文件名应以 bellsoft-jdk 开头）"
    return True, ""


# ---------------- 配置渲染 ----------------

def render_env(config):
    """渲染 /etc/profile.d/jdk.sh（部署与预览同一来源）。"""
    jh = config["java_home"]
    return f"""# 由 deploykit 生成 · Liberica JDK {config['full_version']}
export JAVA_HOME={jh}
export PATH=$PATH:$JAVA_HOME/bin
export CLASSPATH=.:$JAVA_HOME/lib/dt.jar:$JAVA_HOME/lib/tools.jar
"""


def _env_validator(content):
    if "export JAVA_HOME=" not in content:
        return False, "jdk.sh 缺少 export JAVA_HOME= 行"
    for i, ln in enumerate(content.splitlines(), 1):
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if not s.startswith("export "):
            return False, f"第 {i} 行应为 export 语句: {s[:60]}"
    return True, ""


CONF_RULES = {"jdk_env": {"eof": "JDKENVEOF", "validator": _env_validator}}


def preview(config, mode):
    content = config["CONF_OVERRIDES"].get("jdk_env") or render_env(config)
    return [{"key": "jdk_env", "name": "jdk.sh（环境变量）",
             "content": content,
             "note": "部署时写入 /etc/profile.d/jdk.sh（登录 shell 自动加载）；编辑后按编辑内容生效"}]


def _fail(msg):
    print(f"❌ {msg}")
    return False


# ---------------- 部署 ----------------

def _old_java_home(ssh):
    """读取上一次部署的 JAVA_HOME（须在覆写 env 文件前调用）。"""
    _, out, _ = ssh.exec_cmd(
        f"sed -n 's/^export JAVA_HOME=//p' {ENV_FILE} 2>/dev/null", print_output=False)
    return out.strip()


def _switch_alternatives(ssh, config, old_jh):
    """注册 java/javac 到 update-alternatives；若此前部署过其他版本先摘除旧条目。"""
    jh = config["java_home"]
    cmds = []
    if old_jh and old_jh != jh:
        cmds.append(
            f"update-alternatives --remove java {old_jh}/bin/java >/dev/null 2>&1 || true; "
            f"update-alternatives --remove javac {old_jh}/bin/javac >/dev/null 2>&1 || true")
    cmds += [
        f"update-alternatives --install /usr/bin/java java {jh}/bin/java {ALT_PRIORITY}",
        f"update-alternatives --install /usr/bin/javac javac {jh}/bin/javac {ALT_PRIORITY}",
        # 目标机可能残留更高优先级的 RPM java（如 kafka/nacos 依赖），强制切到本版本
        f"update-alternatives --set java {jh}/bin/java",
        f"update-alternatives --set javac {jh}/bin/javac",
    ]
    return common.run_cmds(ssh, cmds)


def deploy_single(config):
    ctx = context.get_current()
    ip = config["master_ip"]
    bp, jh, full = config["prefix"], config["java_home"], config["full_version"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "检查基础工具", 0)
        if config.get("_OFFLINE"):
            ok, msg = common.run_cmds(ssh, [TOOL_CHECK])
            if not ok:
                return _fail("离线工具链不完整（tar 校验失败）")
        else:
            ok, msg = common.install_deps(ssh, DEPS)
            if not ok:
                return _fail(f"基础依赖安装失败: {msg}")

        ctx.stage("src", "获取并解压 JDK", 0)
        pkg = config["pkg_path"]
        if config.get("_OFFLINE"):
            pkg = config["_OFFLINE_FILES"]["jdk"]
            print(f"使用离线包内 JDK: {pkg}")
        elif config.get("package") and os.path.exists(config["package"]):
            if not ssh.upload_file(config["package"], pkg):
                return _fail("本地 JDK 安装包上传失败")
            print(f"已上传本地安装包: {config['package']}")
        else:
            urls = [config["url"]] if config.get("url") else default_urls(full)
            if not any(common.download(ssh, u, pkg)[0] for u in urls):
                return _fail("JDK 下载失败（所有源不可达），可填写本地包或下载地址覆盖")
        # 先核对 tarball 顶层目录与预期 JAVA_HOME 一致，再解压（防版本串目录）
        code, top, _ = ssh.exec_cmd(
            f"tar -tzf {pkg} | head -n 1 | cut -d/ -f1", print_output=False)
        top = top.strip()
        if code != 0 or top != os.path.basename(jh):
            return _fail(f"安装包顶层目录 {top or '(读取失败)'} 与预期 {os.path.basename(jh)} 不符")
        ok, msg = common.run_cmds(ssh, [
            f"mkdir -p {bp}", f"rm -rf {jh}", f"tar -xzf {pkg} -C {bp}"])
        if not ok:
            return _fail(f"JDK 解压失败: {msg}")

        ctx.stage("env", "配置环境变量与默认 java", 0)
        old_jh = _old_java_home(ssh)   # 先读旧值，再覆写 env 文件
        content = config["CONF_OVERRIDES"].get("jdk_env") or render_env(config)
        ok, msg = common.write_remote_file(ssh, ENV_FILE, content, eof="JDKENVEOF")
        if not ok:
            return _fail(f"写入 {ENV_FILE} 失败: {msg}")
        ok, msg = _switch_alternatives(ssh, config, old_jh)
        if not ok:
            return _fail(f"update-alternatives 注册失败: {msg}")

        ctx.stage("verify", "验证 JDK", 0)
        ver_no_build = full.split("+")[0]
        code, out, _ = ssh.exec_cmd("java -version 2>&1", print_output=False)
        if code != 0 or ver_no_build not in out:
            return _fail(f"java -version 校验失败（期望 {ver_no_build}）: {out[-200:]}")
        code, out, _ = ssh.exec_cmd("javac -version 2>&1", print_output=False)
        if code != 0 or ver_no_build not in out:
            return _fail(f"javac -version 校验失败: {out[-200:]}")
        code, _, _ = ssh.exec_cmd(f"{jh}/bin/jps -l", print_output=False)
        if code != 0:
            return _fail("jps 不可用（full JDK 工具包校验失败）")
        code, out, _ = ssh.exec_cmd("bash -lc 'echo $JAVA_HOME'", print_output=False)
        if code != 0 or out.strip() != jh:
            return _fail(f"登录 shell JAVA_HOME 校验失败: {out.strip() or '(空)'}")
        print(f"✅ JDK 部署成功: {ip} · {full} · JAVA_HOME={jh}（java/javac/jps 就绪）")
        return True
    finally:
        ssh.close()


def deploy(config):
    """单机入口：多台时逐机独立部署（同参数、互不关联），失败不影响其余机器。"""
    hosts = config.get("hosts") or []
    if len(hosts) <= 1:
        return deploy_single(config)
    ctx = context.get_current()
    n = len(hosts)
    ok_all = True
    results = config.setdefault("_HOST_RESULTS", {})
    for i, ip in enumerate(hosts, 1):
        context.check_cancel()
        ctx.emit("stage", key="hosts",
                 label=f"({i}/{n}) {ip} 单机部署", percent=round((i - 1) / n * 100))
        ctx.host_status(ip, "running")
        ok = deploy_single(dict(config, master_ip=ip))
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip])
        ok_all = ok_all and ok
    return ok_all


MODES["single"]["deploy"] = deploy


# ---------------- 状态 / 卸载 ----------------

def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块)。"""
    out = {"component": "jdk", "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    jh = config.get("java_home", "/usr/local/soft/java/jdk-17")
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            code, ver, _ = ssh.exec_cmd("java -version 2>&1", print_output=False)
            _, jps, _ = ssh.exec_cmd(f"{jh}/bin/jps -l 2>/dev/null", print_output=False)
            _, env, _ = ssh.exec_cmd(f"cat {ENV_FILE} 2>/dev/null", print_output=False)
        finally:
            ssh.close()
        first = ver.strip().splitlines()[0] if ver.strip() else "未安装"
        out["nodes"].append({
            "ip": ip, "state": "running" if code == 0 else "stopped",
            "detail": first, "uptime": ""})
        if code == 0:
            out["pre"].append({"title": f"{ip} · java -version", "text": ver.strip()})
        if jps.strip():
            out["pre"].append({"title": f"{ip} · jps -l", "text": jps.strip()})
        if env.strip():
            out["pre"].append({"title": f"{ip} · {ENV_FILE}", "text": env.strip()})
    out["sections"].append({"title": "部署信息", "kv": [
        ["JDK 版本", config.get("full_version", "")],
        ["JAVA_HOME", jh], ["安装目录", config.get("prefix", "/usr/local/soft/java")],
        ["环境变量文件", ENV_FILE],
        ["系统默认 java", f"update-alternatives 优先级 {ALT_PRIORITY}"]]})
    return out


def teardown(config):
    """声明式卸载：删本版本目录；env 文件与 alternatives 仅当指向本版本时摘除。"""
    bp = config.get("prefix") or config.get("base_path") or "/usr/local/soft/java"
    jh = config.get("java_home") or f"{bp}/jdk-{VERSIONS[DEFAULT_MAJOR].split('+')[0]}-full"
    extra = (
        f"cur=$(sed -n 's/^export JAVA_HOME=//p' {ENV_FILE} 2>/dev/null); "
        f"if [ \"$cur\" = \"{jh}\" ]; then "
        f"update-alternatives --remove java {jh}/bin/java >/dev/null 2>&1 || true; "
        f"update-alternatives --remove javac {jh}/bin/javac >/dev/null 2>&1 || true; "
        f"rm -f {ENV_FILE}; fi; rmdir {bp} 2>/dev/null || true")
    return {"units": [],
            "dirs": [jh, bundle_generic.remote_dir("jdk"), "/tmp/bellsoft-jdk*.tar.gz"],
            "users": [], "ports": [], "extra_cmd": extra}


BUNDLE = {
    "component": "jdk",
    "downloads": [{
        "key": "jdk", "label": "获取 Liberica JDK 安装包", "local_param": "package",
        "filename": lambda p: pkg_name(VERSIONS[str(p.get("version") or DEFAULT_MAJOR)]),
        "urls": lambda p: default_urls(VERSIONS[str(p.get("version") or DEFAULT_MAJOR)]),
    }],
    "rpms": "tar",
    "manifest": lambda p: {"jdk_version": VERSIONS[str(p.get("version") or DEFAULT_MAJOR)]},
    "name": lambda p, el: (f"jdk-offline-{VERSIONS[str(p.get('version') or DEFAULT_MAJOR)]}-"
                           f"{el}-{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": "jdk", "name": "JDK", "badge": "JK",
    "desc": "Java 开发套件（Liberica full）· 单机",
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
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, "jdk", TOOL_CHECK),
}


def register():
    from .. import registry
    registry.register(SPEC)