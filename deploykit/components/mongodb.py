# -*- coding: utf-8 -*-
"""MongoDB 组件：单机（1~8 台独立实例）/ 副本集（3 节点），官方 tarball，systemd 托管。

仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
配置为整文件渲染（mongod.conf YAML）：单机段可编辑，副本集段自动生成（只读）。
强制 auth：启动后利用 localhost exception 创建 admin（root 角色），验证走鉴权写读。
"""
import os
import re
import time
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

RUN_USER = "mongod"
DEPS = "tar wget openssl"
TOOL_CHECK = "tar --version >/dev/null 2>&1 && openssl version >/dev/null 2>&1"
MONGOSH_VER = "2.3.8"

FORM = [
    {"key": "version", "label": "MongoDB 版本", "type": "text", "default": "7.0.14",
     "placeholder": "7.0.14", "watch": True, "summary": True},
    {"key": "port", "label": "监听端口", "type": "number", "default": 27017,
     "watch": True, "summary": True, "port": True},
    {"key": "base_path", "label": "安装目录", "type": "text", "default": "/opt/mongodb",
     "placeholder": "/opt/mongodb", "watch": True, "summary": True},
    {"key": "admin_pass", "label": "admin 密码（root 角色，强制鉴权）", "short": "admin 密码",
     "type": "password", "required": True, "min_len": 6, "watch": True,
     "placeholder": "至少 6 位"},
    {"key": "package", "label": "本地 MongoDB 安装包（可选，留空则在线下载）",
     "short": "MongoDB 安装包", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/mongodb-linux-x86_64-rhel90-7.0.14.tgz"},
    {"key": "url", "label": "安装包下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://fastdl.mongodb.org/linux/mongodb-linux-x86_64-rhel90-7.0.14.tgz"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/mongodb-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "MongoDB 版本", "type": "text", "default": "7.0.14"},
    {"key": "package", "label": "本地 MongoDB 安装包（可选，填写则不下载）", "type": "file"},
]

STAGE_WEIGHTS = {"deps": 10, "pkg": 30, "conf": 15, "service": 20, "verify": 25}

MODES = {
    "single": {
        "label": "单机部署", "desc": "官方 tarball 安装，强制鉴权，systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
    "replica": {
        "label": "副本集部署", "desc": "3 节点副本集（rs0），keyFile 内部鉴权 + 强制 auth，自动 rs.initiate（首机优先 PRIMARY）",
        "hosts": {"min": 3, "max": 3}, "role": "node",
        "hint": "填写 3 台机器组成副本集 rs0（首机优先成为 PRIMARY）",
        "stage_weights": {"hosts": 100},
    },
}


def default_urls(ver):
    return [f"https://fastdl.mongodb.org/linux/mongodb-linux-x86_64-rhel90-{ver}.tgz"]


def mongosh_urls():
    return [f"https://downloads.mongodb.com/compass/mongosh-{MONGOSH_VER}-linux-x64.tgz"]


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/opt/mongodb"
    config["prefix"] = bp
    config["conf_path"] = f"{bp}/conf/mongod.conf"
    config["data_dir"] = f"{bp}/data"
    config["logs_dir"] = f"{bp}/logs"
    config["keyfile_path"] = f"{bp}/conf/keyfile"
    return config


def validate_package(config):
    if config.get("package"):
        return common.validate_package_file(config, "package", "MongoDB 安装包")
    return True, ""


def render_mongod_conf(config, replica=False, auth=True):
    """渲染完整 mongod.conf（部署与预览同一来源）；replica=True 追加副本集段。

    auth=False 仅用于副本集成员首次启动（rs.initiate 前无 PRIMARY，
    localhost exception 不生效，须先免鉴权起成员、选主建 admin 后再开 auth）。
    """
    prefix, port = config["prefix"], config["port"]
    lines = [
        "# 由 deploykit 生成 · MongoDB " + ("副本集" if replica else "单机"),
        f"# 日志{common.log_policy_text(config)}，mongodb-log-clean.timer 每日 03:10 清理",
        "storage:",
        f"  dbPath: {config['data_dir']}",
        "systemLog:",
        "  destination: file",
        f"  path: {config['logs_dir']}/mongod.log",
        "  logAppend: true",
        "net:",
        f"  port: {port}",
        "  bindIp: 0.0.0.0",
        "processManagement:",
        "  fork: false",
        "security:",
        "  authorization: " + ("enabled" if auth else "disabled"),
    ]
    if replica:
        lines.append("  keyFile: " + config["keyfile_path"])
    lines += [
        "setParameter:",
        "  diagnosticDataCollectionEnabled: false",
    ]
    if replica:
        lines += [
            "replication:",
            "  replSetName: rs0",
        ]
    return "\n".join(lines) + "\n"


def _conf_validator(content):
    if not content.strip():
        return False, "mongod.conf 不能为空"
    if not re.search(r"^\s*port:\s*\d+", content, re.M):
        return False, "mongod.conf 缺少 net.port 配置"
    if "authorization: enabled" not in content:
        return False, "mongod.conf 必须保持 security.authorization: enabled（强制鉴权）"
    return True, ""


CONF_RULES = {
    "mongodb_conf": {"eof": "MONGEOF", "validator": _conf_validator},
    "mongodb_replica_conf": {"eof": "MONGEOF", "readonly": True, "modes": ["replica"]},
}


def preview(config, mode):
    replica = mode == "replica"
    content = (render_mongod_conf(config, replica=True) if replica
               else config["CONF_OVERRIDES"].get("mongodb_conf") or render_mongod_conf(config))
    files = [{"key": "mongodb_replica_conf" if replica else "mongodb_conf",
              "name": "mongod.conf（副本集·只读）" if replica else "mongod.conf",
              "content": content,
              **({"readonly": True,
                  "note": "副本集配置由引擎按表单参数自动生成（含 keyFile/replSetName），如需修改请回到上方参数表单"}
                 if replica else
                 {"note": "部署时整文件写入 conf/mongod.conf；编辑后按编辑内容生效（须保持强制鉴权）"})}]
    return files


def _unit(config):
    prefix = config["prefix"]
    return f"""[Unit]
Description=MongoDB (deploykit)
After=network.target

[Service]
Type=simple
User={RUN_USER}
Group={RUN_USER}
ExecStart={prefix}/bin/mongod -f {config['conf_path']}
Restart=on-failure
LimitNOFILE=65535
LimitNPROC=65535
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
"""


def _fail(msg):
    print(f"❌ {msg}")
    return False


def _sh(config, auth=False):
    """本机 mongosh 命令前缀（鉴权走 admin 库）。

    openSUSE /etc/ssl/openssl.cnf 含 rh-allow-sha1-signatures 等 mongosh 内嵌 OpenSSL
    不识别的选项，启动即报 "OpenSSL configuration error"。置 OPENSSL_CONF=/dev/null
    跳过系统配置解析（组件走本地非 TLS 连接，无副作用，三家族通用）。
    """
    base = (f"OPENSSL_CONF=/dev/null {config['prefix']}/bin/mongosh "
            f"--host 127.0.0.1 --port {config['port']} --quiet")
    if auth:
        base += (f" -u admin -p '{config['admin_pass']}' --authenticationDatabase admin")
    return base


def _fetch(ssh, config, key, dest, urls, label):
    """获取发行包：离线包内 → 本地上传 → 多源下载。"""
    if config.get("_OFFLINE"):
        return True, config["_OFFLINE_FILES"][key]
    if key == "mongodb" and config.get("package") and os.path.exists(config["package"]):
        if not ssh.upload_file(config["package"], dest):
            return False, f"本地{label}上传失败"
        return True, dest
    if key == "mongodb" and config.get("url"):
        urls = [config["url"]]
    if not any(common.download(ssh, u, dest)[0] for u in urls):
        return False, f"{label}下载失败（所有源不可达），可填写本地包或下载地址覆盖"
    return True, dest


def deploy_one(config, host=None, replica=False):
    """单台部署（单机实例 / 副本集成员共用）。"""
    ctx = context.get_current()
    ip = host or config["master_ip"]
    prefix, port, ver = config["prefix"], config["port"], config["version"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "安装基础依赖", 0)
        ok, msg = common.firewall_open(ssh, [port])
        if not ok:
            return _fail(f"防火墙开放端口失败: {msg}")
        ok, msg = common.ensure_user(ssh, RUN_USER)
        if not ok:
            return _fail(f"创建运行用户失败: {msg}")
        if config.get("_OFFLINE"):
            ok, msg = common.run_cmds(ssh, [TOOL_CHECK])
            if not ok:
                return _fail("离线工具链不完整（tar/openssl 校验失败）")
        else:
            ok, msg = common.install_deps(ssh, DEPS)
            if not ok:
                return _fail(f"依赖安装失败: {msg}")

        ctx.stage("pkg", "获取 MongoDB 发行包", 0)
        pkg = f"/tmp/mongodb-{ver}.tgz"
        ok, got = _fetch(ssh, config, "mongodb", pkg, default_urls(ver), "MongoDB 安装包")
        if not ok:
            return _fail(got)
        src = f"/tmp/mongodb-linux-x86_64-rhel90-{ver}"
        ok, msg = common.run_cmds(ssh, [f"rm -rf {src}", f"tar -xzf {got} -C /tmp",
                                        f"mkdir -p {prefix}/bin",
                                        f"cp -r {src}/bin/* {prefix}/bin/"])
        if not ok:
            return _fail(f"MongoDB 解包失败: {msg}")
        sh_pkg = f"/tmp/mongosh-{MONGOSH_VER}.tgz"
        ok, got = _fetch(ssh, config, "mongosh", sh_pkg, mongosh_urls(), "mongosh")
        if not ok:
            return _fail(got)
        sh_src = f"/tmp/mongosh-{MONGOSH_VER}-linux-x64"
        ok, msg = common.run_cmds(ssh, [f"rm -rf {sh_src}", f"tar -xzf {got} -C /tmp",
                                        f"cp {sh_src}/bin/mongosh {prefix}/bin/mongosh",
                                        f"chmod +x {prefix}/bin/mongosh"])
        if not ok:
            return _fail(f"mongosh 解包失败: {msg}")

        ctx.stage("conf", "写入配置", 0)
        if replica:
            ok, msg = common.write_remote_file(ssh, config["keyfile_path"],
                                               config["_KEYFILE_CONTENT"], eof="MONGEOF",
                                               owner=RUN_USER, mode="400")
            if not ok:
                return _fail(f"写入 keyFile 失败: {msg}")
            # 成员首启免鉴权（rs.initiate 前无 PRIMARY，无法建用户）；
            # admin 创建与开 auth 由 deploy_replica 编排阶段完成
            content = render_mongod_conf(config, replica=True, auth=False)
        else:
            content = config["CONF_OVERRIDES"].get("mongodb_conf") or render_mongod_conf(config)
        ok, msg = common.write_remote_file(ssh, config["conf_path"], content, eof="MONGEOF")
        if not ok:
            return _fail(f"写入 mongod.conf 失败: {msg}")
        ok, msg = common.run_cmds(ssh, [f"mkdir -p {config['data_dir']} {config['logs_dir']}",
                                        f"chown -R {RUN_USER}:{RUN_USER} {prefix}"])
        if not ok:
            return _fail(f"目录授权失败: {msg}")

        ctx.stage("service", "启动服务", 0)
        ok, msg = common.install_systemd_unit(ssh, "mongodb", _unit(config))
        if not ok:
            return _fail(f"服务启动失败: {msg}")

        ctx.stage("verify", "验证服务", 0)
        if not common.wait_port(ssh, port):
            return _fail(f"端口 {port} 未监听")
        if replica:
            print(f"✅ MongoDB 副本集成员就绪: {ip}:{port}（待 rs.initiate）")
            return True
        # localhost exception：无任何用户时本机可建首个用户；已有 admin（重部署）则跳过
        _, out, _ = ssh.exec_cmd(
            _sh(config) + ' --eval \'db.getSiblingDB("admin").getUser("admin")\'',
            print_output=False)
        if out.strip() in ("null", ""):
            code, out, err = ssh.exec_cmd(
                _sh(config) + ' --eval \'db.getSiblingDB("admin").createUser('
                '{user:"admin",pwd:"' + config["admin_pass"] + '",roles:["root"]})\'',
                print_output=False)
            if code != 0:
                return _fail(f"创建 admin 用户失败: {(err or out)[-300:]}")
        code, out, err = ssh.exec_cmd(
            _sh(config, auth=True) + ' --eval \'db.getSiblingDB("dktest").t.insertOne({v:1});'
            ' print(db.getSiblingDB("dktest").t.findOne().v)\'', print_output=False)
        if code != 0 or "1" not in out:
            return _fail(f"鉴权写读验证失败: {(err or out)[-300:]}")
        print(f"✅ MongoDB 部署成功: {ip}:{port}（admin 鉴权写读通过）")
        return True
    finally:
        ssh.close()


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


def _gen_keyfile(config, first_ip):
    """首机生成 keyFile（openssl rand -base64 756）并读回内容，供逐机分发。"""
    ssh = common.ssh_for(config, first_ip)
    if ssh is None:
        return False, f"{first_ip} SSH 连接失败"
    try:
        ok, msg = common.install_deps(ssh, DEPS)
        if not ok:
            return False, f"依赖安装失败: {msg}"
        ok, msg = common.ensure_user(ssh, RUN_USER)
        if not ok:
            return False, f"创建运行用户失败: {msg}"
        kf = config["keyfile_path"]
        ok, msg = common.run_cmds(ssh, [
            f"mkdir -p {config['prefix']}/conf",
            f"openssl rand -base64 756 > {kf}",
            f"chmod 400 {kf}", f"chown {RUN_USER}:{RUN_USER} {kf}"])
        if not ok:
            return False, f"keyFile 生成失败: {msg}"
        code, content, err = ssh.exec_cmd(f"cat {kf}", print_output=False)
        if code != 0 or not content.strip():
            return False, "keyFile 内容读取失败"
        return True, content
    finally:
        ssh.close()


def deploy_replica(config):
    """副本集入口：逐机部署成员 → 首机 rs.initiate → 轮询 1 PRIMARY + 2 SECONDARY → 主写从读。"""
    ctx = context.get_current()
    hosts = config.get("hosts") or []
    port = config["port"]
    ok, content = _gen_keyfile(config, hosts[0])
    if not ok:
        return _fail(f"keyFile 准备失败: {content}")
    config["_KEYFILE_CONTENT"] = content
    n = len(hosts)
    results = config.setdefault("_HOST_RESULTS", {})
    for i, ip in enumerate(hosts, 1):
        context.check_cancel()
        ctx.emit("stage", key="hosts",
                 label=f"({i}/{n}) {ip} 副本集成员部署", percent=round((i - 1) / n * 70))
        ctx.host_status(ip, "running")
        ok = deploy_one(dict(config, master_ip=ip), replica=True)
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip])
        if not ok:
            return False

    ctx.emit("stage", key="hosts", label="初始化副本集 rs.initiate", percent=75)
    primary = hosts[0]
    ssh = common.ssh_for(config, primary)
    if ssh is None:
        return _fail(f"{primary} SSH 连接失败（rs.initiate）")
    try:
        members = ",".join(
            '{_id:%d,host:"%s:%d"%s}' % (i, ip, port, ",priority:2" if i == 0 else "")
            for i, ip in enumerate(hosts))
        code, out, err = ssh.exec_cmd(
            _sh(config) + f' --eval \'rs.initiate({{_id:"rs0",members:[{members}]}})\'',
            print_output=False)
        if code != 0 and "already initialized" not in (out + err):
            return _fail(f"rs.initiate 失败: {(err or out)[-300:]}")
        # 此时尚未建 admin（免鉴权阶段），状态轮询不带凭据
        status_cmd = (_sh(config) +
                      ' --eval \'const s=rs.status(); print(s.members.map(m=>m.stateStr).join(","))\'')
        ready = False
        for _ in range(60):
            context.check_cancel()
            _, sout, _ = ssh.exec_cmd(status_cmd, print_output=False)
            if "PRIMARY" in sout and sout.count("SECONDARY") >= 2:
                ready = True
                break
            time.sleep(2)
        if not ready:
            return _fail("副本集未在限定时间内达成 1 PRIMARY + 2 SECONDARY")
    finally:
        ssh.close()

    ctx.emit("stage", key="hosts", label="创建 admin 并逐机启用鉴权", percent=82)
    # 此时各成员仍免鉴权：在 PRIMARY 建 admin（经 oplog 复制到从节点），
    # 再逐机重写 conf 开 auth 并重启（逐台重启保持多数派，避免同时失联）
    ssh_p = common.ssh_for(config, primary)
    if ssh_p is None:
        return _fail(f"{primary} SSH 连接失败（创建 admin）")
    try:
        code, out, err = ssh_p.exec_cmd(
            _sh(config) + ' --eval \'db.getSiblingDB("admin").createUser('
            '{user:"admin",pwd:"' + config["admin_pass"] + '",roles:["root"]})\'',
            print_output=False)
        if code != 0 and "already exists" not in (out + err):
            return _fail(f"创建 admin 用户失败: {(err or out)[-300:]}")
    finally:
        ssh_p.close()
    conf_auth = render_mongod_conf(config, replica=True, auth=True)
    for ip in hosts:
        context.check_cancel()
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            return _fail(f"{ip} SSH 连接失败（启用鉴权）")
        try:
            ok, msg = common.write_remote_file(ssh, config["conf_path"], conf_auth, eof="MONGEOF")
            if not ok:
                return _fail(f"{ip} 写入鉴权配置失败: {msg}")
            ok, msg = common.run_cmds(ssh, ["systemctl restart mongodb"])
            if not ok:
                return _fail(f"{ip} 重启服务失败: {msg}")
            if not common.wait_port(ssh, port):
                return _fail(f"{ip} 启用鉴权后端口 {port} 未监听")
        finally:
            ssh.close()
    ssh = common.ssh_for(config, primary)
    if ssh is None:
        return _fail(f"{primary} SSH 连接失败（鉴权后状态复查）")
    try:
        status_auth = (_sh(config, auth=True) +
                       ' --eval \'const s=rs.status(); print(s.members.map(m=>m.stateStr).join(","))\'')
        ready = False
        for _ in range(60):
            context.check_cancel()
            _, sout, _ = ssh.exec_cmd(status_auth, print_output=False)
            if "PRIMARY" in sout and sout.count("SECONDARY") >= 2:
                ready = True
                break
            time.sleep(2)
        if not ready:
            return _fail("启用鉴权后副本集未恢复 1 PRIMARY + 2 SECONDARY")
    finally:
        ssh.close()

    ctx.emit("stage", key="hosts", label="验证主写从读", percent=90)
    ssh_p = common.ssh_for(config, primary)
    if ssh_p is None:
        return _fail(f"{primary} SSH 连接失败（主写验证）")
    try:
        code, out, err = ssh_p.exec_cmd(
            _sh(config, auth=True) +
            ' --eval \'db.getSiblingDB("dktest").rs.insertOne({v:1})\'', print_output=False)
        if code != 0:
            return _fail(f"主节点写入失败: {(err or out)[-300:]}")
    finally:
        ssh_p.close()
    secondary = hosts[1]
    ssh_s = common.ssh_for(config, secondary)
    if ssh_s is None:
        return _fail(f"{secondary} SSH 连接失败（从读验证）")
    try:
        code, out, err = ssh_s.exec_cmd(
            _sh(config, auth=True) +
            ' --eval \'db.getMongo().setReadPref("secondary");'
            ' print(db.getSiblingDB("dktest").rs.findOne().v)\'', print_output=False)
        if code != 0 or "1" not in out:
            return _fail(f"从节点读回失败: {(err or out)[-300:]}")
    finally:
        ssh_s.close()
    print(f"✅ MongoDB 副本集 rs0 部署成功：1 PRIMARY + 2 SECONDARY，主写从读通过")
    return True


MODES["replica"]["deploy"] = deploy_replica


def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块)。"""
    out = {"component": "mongodb", "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    prefix = config.get("prefix", "/opt/mongodb")
    port = config.get("port", 27017)
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, active, _ = ssh.exec_cmd("systemctl is-active mongodb", print_output=False)
            _, ver, _ = ssh.exec_cmd(f"{prefix}/bin/mongod --version | head -1", print_output=False)
            _, up, _ = ssh.exec_cmd(
                "systemctl show mongodb -p ActiveEnterTimestamp --value", print_output=False)
        finally:
            ssh.close()
        out["nodes"].append({"ip": ip, "state": "running" if active.strip() == "active" else "stopped",
                             "detail": ver.strip(), "uptime": up.strip()})
    out["sections"].append({"title": "部署信息", "kv": [
        ["监听端口", port], ["安装目录", prefix],
        ["配置文件", f"{prefix}/conf/mongod.conf"], ["数据目录", f"{prefix}/data"],
        ["日志目录", f"{prefix}/logs"], ["鉴权", "强制开启（admin/root）"],
        ["日志清理", f"mongodb-log-clean.timer（{common.log_policy_text(config)}）"]]})
    if config.get("_MODE") == "replica" and config.get("hosts"):
        ssh = common.ssh_for(config, config["hosts"][0])
        if ssh is not None:
            try:
                _, rs_out, _ = ssh.exec_cmd(
                    f"OPENSSL_CONF=/dev/null {prefix}/bin/mongosh --host 127.0.0.1 --port {port} "
                    f"-u admin -p '{config.get('admin_pass', '')}' --authenticationDatabase admin --quiet "
                    '--eval \'const s=rs.status(); print(s.set+" "+s.members.map(m=>m.name+"="+m.stateStr).join(", "))\'',
                    print_output=False)
                out["sections"].append({"title": "副本集状态", "kv": [["rs0", rs_out.strip()]]})
            finally:
                ssh.close()
    return out


def teardown(config):
    """声明式卸载规格（手动卸载无表单参数时用默认路径）。"""
    bp = config.get("prefix") or config.get("base_path") or "/opt/mongodb"
    return {"units": ["mongodb"],
            "dirs": [bp, bundle_generic.remote_dir("mongodb"), "/tmp/mongodb-*", "/tmp/mongosh-*"],
            "users": [RUN_USER], "ports": [config.get("port") or 27017]}


BUNDLE = {
    "component": "mongodb",
    "downloads": [
        {"key": "mongodb", "label": "获取 MongoDB 安装包", "local_param": "package",
         "filename": lambda p: f"mongodb-linux-x86_64-rhel90-{p.get('version') or '7.0.14'}.tgz",
         "urls": lambda p: default_urls(p.get("version") or "7.0.14")},
        {"key": "mongosh", "label": "获取 mongosh 客户端", "local_param": "mongosh_package",
         "filename": lambda p: f"mongosh-{MONGOSH_VER}-linux-x64.tgz",
         "urls": lambda p: mongosh_urls()},
    ],
    "rpms": DEPS,
    "manifest": lambda p: {"mongodb_version": p.get("version") or "7.0.14",
                           "mongosh_version": MONGOSH_VER},
    "name": lambda p, el: (f"mongodb-offline-{p.get('version') or '7.0.14'}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": "mongodb", "name": "MongoDB", "badge": "MG",
    "desc": "文档数据库 · 单机 / 副本集 · 强制鉴权",
    "modes": MODES,
    "form": FORM,
    "bundle_form": BUNDLE_FORM,
    "build_config": build_config,
    "validate_params": lambda mode, params: common.validate_params(SPEC, mode, params),
    "validate_overrides": lambda mode, ov: common.validate_overrides(SPEC, mode, ov),
    "validate_package": validate_package,
    "conf_rules": CONF_RULES,
    "preview": preview,
    "status": query_status,
    "run_deploy": lambda mode, config, ctx: runner.run_deploy(SPEC, mode, config, ctx),
    "run_teardown": lambda config, ctx: runner.run_teardown(SPEC, config, ctx),
    "run_bundle": lambda params, ctx: bundle_generic.run_bundle(BUNDLE, params, ctx),
    "teardown": teardown,
    "log_dirs": lambda c: [c.get("logs_dir", "/opt/mongodb/logs")],
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, "mongodb", TOOL_CHECK),
}


def register():
    from .. import registry
    registry.register(SPEC)