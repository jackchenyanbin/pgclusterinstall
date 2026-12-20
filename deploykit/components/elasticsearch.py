# -*- coding: utf-8 -*-
"""Elasticsearch 组件：单机（1~8 台独立实例）/ 集群（3 节点，Task 4），官方 tarball，systemd 托管。

仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
配置为整文件渲染（elasticsearch.yml）：单机段可编辑，集群段自动生成（只读）。
强制 security：启动后用 elasticsearch-reset-password 取临时密码，再改为表单密码，验证走鉴权写读。
"""
import os
import re
import shlex
import time
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

RUN_USER = "elastic"
DEPS = "tar wget curl unzip"
TOOL_CHECK = "tar --version >/dev/null 2>&1 && curl --version >/dev/null 2>&1"
TRANSPORT_PORT = 9300
SYSCTL_FILE = "/etc/sysctl.d/99-deploykit-es.conf"

FORM = [
    {"key": "version", "label": "Elasticsearch 版本", "type": "text", "default": "8.15.3",
     "placeholder": "8.15.3", "watch": True, "summary": True},
    {"key": "port", "label": "HTTP 端口", "type": "number", "default": 9200,
     "watch": True, "summary": True, "port": True},
    {"key": "base_path", "label": "安装目录", "type": "text", "default": "/opt/elasticsearch",
     "placeholder": "/opt/elasticsearch", "watch": True, "summary": True},
    {"key": "heap_mb", "label": "JVM 堆内存（MB，-Xms/-Xmx 同值）", "short": "堆内存 MB",
     "type": "number", "default": 2048, "watch": True, "summary": True},
    {"key": "elastic_pass", "label": "elastic 密码（强制 security）", "short": "elastic 密码",
     "type": "password", "required": True, "min_len": 6, "watch": True,
     "placeholder": "至少 6 位"},
    {"key": "package", "label": "本地 Elasticsearch 安装包（可选，留空则在线下载）",
     "short": "Elasticsearch 安装包", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/elasticsearch-8.15.3-linux-x86_64.tar.gz"},
    {"key": "url", "label": "安装包下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://artifacts.elastic.co/downloads/elasticsearch/elasticsearch-8.15.3-linux-x86_64.tar.gz"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/elasticsearch-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "Elasticsearch 版本", "type": "text", "default": "8.15.3"},
    {"key": "package", "label": "本地 Elasticsearch 安装包（可选，填写则不下载）", "type": "file"},
]

STAGE_WEIGHTS = {"prep": 10, "pkg": 35, "conf": 15, "service": 20, "verify": 20}

MODES = {
    "single": {
        "label": "单机部署", "desc": "官方 tarball 安装（内置 JDK），强制 security，systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
    "cluster": {
        "label": "集群部署", "desc": "3 节点集群（dk-es），certutil 自签 CA + 传输层 TLS，强制 security，自动组建并验证写读",
        "hosts": {"min": 3, "max": 3}, "role": "node",
        "hint": "填写 3 台机器组成集群 dk-es（首机生成证书并分发）",
        "stage_weights": {"hosts": 100},
    },
}


def default_urls(ver):
    # 官方源唯一可达（huawei/tuna/aliyun 镜像该路径均 404，实现时已探测）
    return [f"https://artifacts.elastic.co/downloads/elasticsearch/elasticsearch-{ver}-linux-x86_64.tar.gz"]


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/opt/elasticsearch"
    config["prefix"] = bp
    config["conf_path"] = f"{bp}/config/elasticsearch.yml"
    config["heap_path"] = f"{bp}/config/jvm.options.d/heap.options"
    config["data_dir"] = f"{bp}/data"
    config["logs_dir"] = f"{bp}/logs"
    config["certs_dir"] = f"{bp}/config/certs"
    return config


def validate_package(config):
    if config.get("package"):
        return common.validate_package_file(config, "package", "Elasticsearch 安装包")
    return True, ""


def render_es_yml(config, cluster=False, node_name=None):
    """渲染完整 elasticsearch.yml（部署与预览同一来源）；cluster=True 追加集群段（Task 4）。"""
    prefix, port = config["prefix"], config["port"]
    node_name = node_name or config.get("node_name") or "node1"
    lines = [
        "# 由 deploykit 生成 · Elasticsearch " + ("集群" if cluster else "单机"),
        f"# 日志{common.log_policy_text(config)}，elasticsearch-log-clean.timer 每日 03:10 清理",
        "cluster.name: dk-es",
        f"node.name: {node_name}",
        f"path.data: {config['data_dir']}",
        f"path.logs: {config['logs_dir']}",
        "network.host: 0.0.0.0",
        f"http.port: {port}",
        "xpack.security.enabled: true",
        "xpack.security.http.ssl.enabled: false",
    ]
    if cluster:
        lines += [
            "xpack.security.transport.ssl.enabled: true",
            "xpack.security.transport.ssl.verification_mode: certificate",
            f"xpack.security.transport.ssl.certificate: {config['certs_dir']}/node.crt",
            f"xpack.security.transport.ssl.key: {config['certs_dir']}/node.key",
            f"xpack.security.transport.ssl.certificate_authorities: [ \"{config['certs_dir']}/ca.crt\" ]",
            "discovery.seed_hosts: " + ", ".join(config.get("node_ips", [])),
            "cluster.initial_master_nodes: " + ", ".join(config.get("node_names", [])),
        ]
    else:
        lines += [
            "xpack.security.transport.ssl.enabled: false",
            "discovery.type: single-node",
        ]
    return "\n".join(lines) + "\n"


def render_heap(config):
    heap = int(config.get("heap_mb") or 2048)
    return f"-Xms{heap}m\n-Xmx{heap}m\n"


def _conf_validator(content):
    if not content.strip():
        return False, "elasticsearch.yml 不能为空"
    if not re.search(r"^http\.port:\s*\d+", content, re.M):
        return False, "elasticsearch.yml 缺少 http.port 配置"
    if "xpack.security.enabled: true" not in content:
        return False, "elasticsearch.yml 必须保持 xpack.security.enabled: true（强制 security）"
    return True, ""


CONF_RULES = {
    "es_conf": {"eof": "ESEOF", "validator": _conf_validator},
    "es_cluster_conf": {"eof": "ESEOF", "readonly": True, "modes": ["cluster"]},
}


def preview(config, mode):
    cluster = mode == "cluster"
    content = (render_es_yml(config, cluster=True) if cluster
               else config["CONF_OVERRIDES"].get("es_conf") or render_es_yml(config))
    files = [{"key": "es_cluster_conf" if cluster else "es_conf",
              "name": "elasticsearch.yml（集群·只读）" if cluster else "elasticsearch.yml",
              "content": content,
              **({"readonly": True,
                  "note": "集群配置由引擎按表单参数自动生成（含证书/discovery），如需修改请回到上方参数表单"}
                 if cluster else
                 {"note": "部署时整文件写入 config/elasticsearch.yml；编辑后按编辑内容生效（须保持强制 security）"})}]
    return files


def _unit(config):
    prefix = config["prefix"]
    return f"""[Unit]
Description=Elasticsearch (deploykit)
After=network.target

[Service]
Type=simple
User={RUN_USER}
Group={RUN_USER}
Environment=ES_PATH_CONF={prefix}/config
ExecStart={prefix}/bin/elasticsearch
Restart=on-failure
LimitNOFILE=65535
LimitNPROC=4096
LimitMEMLOCK=infinity
TimeoutStopSec=120

[Install]
WantedBy=multi-user.target
"""


def _fail(msg):
    print(f"❌ {msg}")
    return False


def _curl(config, pwd, method, path, data=None):
    """本机鉴权 curl 命令（密码 shlex.quote 防注入）。"""
    cmd = (f"curl -s -u elastic:{shlex.quote(pwd)} -X{method} "
           f"'http://127.0.0.1:{config['port']}{path}'")
    if data is not None:
        cmd += f" -H 'Content-Type: application/json' -d {shlex.quote(data)}"
    return cmd


def _fetch(ssh, config, dest):
    """获取发行包：离线包内 → 本地上传 → 多源下载。"""
    if config.get("_OFFLINE"):
        return True, config["_OFFLINE_FILES"]["elasticsearch"]
    if config.get("package") and os.path.exists(config["package"]):
        if not ssh.upload_file(config["package"], dest):
            return False, "本地 Elasticsearch 安装包上传失败"
        return True, dest
    urls = [config["url"]] if config.get("url") else default_urls(config["version"])
    if not any(common.download(ssh, u, dest)[0] for u in urls):
        return False, "Elasticsearch 安装包下载失败（所有源不可达），可填写本地包或下载地址覆盖"
    return True, dest


def _prep(ssh, config):
    """系统准备：防火墙 / vm.max_map_count（ES 硬性要求）/ 运行用户 / 依赖。"""
    port = config["port"]
    ok, msg = common.firewall_open(ssh, [port, TRANSPORT_PORT])
    if not ok:
        return False, f"防火墙开放端口失败: {msg}"
    ok, msg = common.run_cmds(ssh, [
        "sysctl -w vm.max_map_count=262144",
        f"echo 'vm.max_map_count=262144' > {SYSCTL_FILE}"])
    if not ok:
        return False, f"设置 vm.max_map_count 失败: {msg}"
    ok, msg = common.ensure_user(ssh, RUN_USER)
    if not ok:
        return False, f"创建运行用户失败: {msg}"
    if config.get("_OFFLINE"):
        ok, msg = common.run_cmds(ssh, [TOOL_CHECK])
        if not ok:
            return False, "离线工具链不完整（tar/curl 校验失败）"
    else:
        ok, msg = common.install_deps(ssh, DEPS)
        if not ok:
            return False, f"依赖安装失败: {msg}"
    return True, ""


def deploy_one(config, host=None, cluster=False, node_name=None):
    """单台部署（单机实例 / 集群成员共用）。"""
    ctx = context.get_current()
    ip = host or config["master_ip"]
    prefix, port, ver = config["prefix"], config["port"], config["version"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("prep", "系统准备（vm.max_map_count/用户/依赖）", 0)
        ok, msg = _prep(ssh, config)
        if not ok:
            return _fail(msg)

        ctx.stage("pkg", "获取 Elasticsearch 发行包", 0)
        pkg = f"/tmp/elasticsearch-{ver}-linux-x86_64.tar.gz"
        ok, got = _fetch(ssh, config, pkg)
        if not ok:
            return _fail(got)
        # 官方 tarball 顶层为 elasticsearch-{ver}/，含 bin/config/jdk/modules/lib，整体落入 base
        ok, msg = common.run_cmds(ssh, [
            f"mkdir -p {prefix}",
            f"tar -xzf {got} -C {prefix} --strip-components=1"])
        if not ok:
            return _fail(f"Elasticsearch 解包失败: {msg}")

        ctx.stage("conf", "写入配置", 0)
        content = (render_es_yml(config, cluster=True, node_name=node_name) if cluster
                   else config["CONF_OVERRIDES"].get("es_conf")
                   or render_es_yml(config, node_name=node_name))
        ok, msg = common.write_remote_file(ssh, config["conf_path"], content, eof="ESEOF")
        if not ok:
            return _fail(f"写入 elasticsearch.yml 失败: {msg}")
        ok, msg = common.write_remote_file(ssh, config["heap_path"], render_heap(config), eof="ESEOF")
        if not ok:
            return _fail(f"写入 heap.options 失败: {msg}")
        cmds = [f"mkdir -p {config['data_dir']} {config['logs_dir']}"]
        if cluster:
            # 首机生成的 CA/节点证书（PEM 内容随 config 分发），key 仅运行用户可读
            certs = config["_ES_CERTS"]
            cd = config["certs_dir"]
            cmds.append(f"mkdir -p {cd}")
            for fname, text in (("ca.crt", certs["ca.crt"]),
                                ("node.crt", certs[f"{node_name}.crt"]),
                                ("node.key", certs[f"{node_name}.key"])):
                ok, msg = common.write_remote_file(ssh, f"{cd}/{fname}", text, eof="ESEOF")
                if not ok:
                    return _fail(f"写入证书 {fname} 失败: {msg}")
            cmds.append(f"chmod 600 {cd}/node.key")
        cmds.append(f"chown -R {RUN_USER}:{RUN_USER} {prefix}")
        ok, msg = common.run_cmds(ssh, cmds)
        if not ok:
            return _fail(f"目录授权失败: {msg}")

        ctx.stage("service", "启动服务", 0)
        ok, msg = common.install_systemd_unit(ssh, "elasticsearch", _unit(config))
        if not ok:
            return _fail(f"服务启动失败: {msg}")

        ctx.stage("verify", "验证服务", 0)
        # 集群成员启动后需等待其余节点加入才完成 bootstrap，放宽端口等待
        if not common.wait_port(ssh, port, tries=90 if cluster else 60, interval=3):
            return _fail(f"端口 {port} 未监听")
        if cluster:
            # 集群成员密码由首机统一重置（内置用户全局生效），写读验证留待编排阶段
            print(f"✅ Elasticsearch 集群成员就绪: {ip}:{port}（待集群组建）")
            return True
        ok, msg = _set_password(ssh, config)
        if not ok:
            return _fail(msg)
        ok, msg = _verify_write_read(ssh, config)
        if not ok:
            return _fail(msg)
        print(f"✅ Elasticsearch 部署成功: {ip}:{port}（elastic 鉴权写读通过）")
        return True
    finally:
        ssh.close()


def _set_password(ssh, config):
    """reset-password 取临时密码 → 改为表单密码（首机/单机）。"""
    prefix = config["prefix"]
    code, out, err = ssh.exec_cmd(
        f"runuser -u {RUN_USER} -- env ES_PATH_CONF={prefix}/config "
        f"{prefix}/bin/elasticsearch-reset-password -u elastic -b",
        print_output=False, timeout=180)
    m = re.search(r"New value:\s*(\S+)", out + err)
    if not m:
        return False, f"重置 elastic 密码失败: {(err or out)[-300:]}"
    tmp = m.group(1)
    code, out, err = ssh.exec_cmd(
        _curl(config, tmp, "POST", "/_security/user/elastic/_password",
              '{"password":"' + config["elastic_pass"] + '"}'),
        print_output=False, timeout=60)
    if code != 0 or "error" in out:
        return False, f"修改 elastic 密码失败: {(out or err)[-300:]}"
    return True, ""


def _verify_write_read(ssh, config):
    """鉴权建索引 → 写文档 → 搜索断言 hits.total.value>=1。"""
    pwd = config["elastic_pass"]
    code, out, err = ssh.exec_cmd(_curl(config, pwd, "PUT", "/dktest"), print_output=False)
    if code != 0 or "error" in out:
        return False, f"建索引失败: {(out or err)[-300:]}"
    code, out, err = ssh.exec_cmd(
        _curl(config, pwd, "POST", "/dktest/_doc?refresh=true", '{"v":1}'), print_output=False)
    if code != 0 or "error" in out:
        return False, f"写入文档失败: {(out or err)[-300:]}"
    code, out, err = ssh.exec_cmd(_curl(config, pwd, "GET", "/dktest/_search"), print_output=False)
    m = re.search(r'"total"\s*:\s*\{\s*"value"\s*:\s*(\d+)', out)
    if code != 0 or not m or int(m.group(1)) < 1:
        return False, f"搜索验证失败: {(out or err)[-300:]}"
    return True, ""


def deploy_single(config):
    """单机入口：多台时逐机独立部署（同参数、互不关联），失败不影响其余机器。"""
    hosts = config.get("hosts") or []
    if len(hosts) <= 1:
        return deploy_one(config, node_name="node-" + hosts[0].split(".")[-1])
    ctx = context.get_current()
    n = len(hosts)
    ok_all = True
    results = config.setdefault("_HOST_RESULTS", {})
    for i, ip in enumerate(hosts, 1):
        context.check_cancel()
        ctx.emit("stage", key="hosts",
                 label=f"({i}/{n}) {ip} 单机部署", percent=round((i - 1) / n * 100))
        ctx.host_status(ip, "running")
        ok = deploy_one(dict(config, master_ip=ip), node_name="node-" + ip.split(".")[-1])
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip])
        ok_all = ok_all and ok
    return ok_all


MODES["single"]["deploy"] = deploy_single


def _gen_certs(config):
    """首机临时解包发行包，certutil 生成自签 CA + 逐节点证书，读回 PEM 内容后清理。

    返回 (ok, {ca.crt, <node>.crt, <node>.key} 或错误信息)；证书内容随 config 分发三机。
    """
    first = config["node_ips"][0]
    ssh = common.ssh_for(config, first)
    if ssh is None:
        return False, f"{first} SSH 连接失败（证书生成）"
    gen = "/tmp/es-certgen"
    try:
        ok, msg = common.install_deps(ssh, DEPS)
        if not ok:
            return False, f"依赖安装失败: {msg}"
        pkg = f"/tmp/elasticsearch-{config['version']}-linux-x86_64.tar.gz"
        ok, got = _fetch(ssh, config, pkg)
        if not ok:
            return False, got
        ok, msg = common.run_cmds(ssh, [
            f"rm -rf {gen}", f"mkdir -p {gen}",
            f"tar -xzf {got} -C {gen} --strip-components=1"])
        if not ok:
            return False, f"证书生成解包失败: {msg}"
        ok, msg = common.run_cmds(ssh, [
            f"cd {gen} && bin/elasticsearch-certutil ca --silent --pem -out /tmp/es-ca.zip",
            "rm -rf /tmp/es-ca && unzip -o -q /tmp/es-ca.zip -d /tmp/es-ca"])
        if not ok:
            return False, f"certutil 生成 CA 失败: {msg}"
        certs = {}
        code, ca, err = ssh.exec_cmd("cat /tmp/es-ca/ca/ca.crt", print_output=False)
        if code != 0 or "BEGIN CERTIFICATE" not in ca:
            return False, f"CA 证书读取失败: {(err or ca)[-200:]}"
        certs["ca.crt"] = ca
        for name, ip in zip(config["node_names"], config["node_ips"]):
            context.check_cancel()
            ok, msg = common.run_cmds(ssh, [
                f"cd {gen} && bin/elasticsearch-certutil cert --silent --pem "
                f"--ca-cert /tmp/es-ca/ca/ca.crt --ca-key /tmp/es-ca/ca/ca.key "
                f"--name {name} --dns {name} --ip {ip} -out /tmp/es-cert-{name}.zip",
                f"rm -rf /tmp/es-cert-{name} && unzip -o -q /tmp/es-cert-{name}.zip -d /tmp/es-cert-{name}"])
            if not ok:
                return False, f"certutil 生成节点 {name} 证书失败: {msg}"
            for ext in ("crt", "key"):
                code, text, err = ssh.exec_cmd(
                    f"cat /tmp/es-cert-{name}/{name}/{name}.{ext}", print_output=False)
                if code != 0 or not text.strip():
                    return False, f"节点 {name} 证书读取失败: {(err or text)[-200:]}"
                certs[f"{name}.{ext}"] = text
        return True, certs
    finally:
        common.run_cmds(ssh, [
            f"rm -rf {gen} /tmp/es-ca /tmp/es-ca.zip /tmp/es-cert-*"])
        ssh.close()


def _verify_cluster(ssh, config):
    """集群验证：3 主分片 1 副本建索引 → 写读 → health 非 red。"""
    pwd = config["elastic_pass"]
    code, out, err = ssh.exec_cmd(
        _curl(config, pwd, "PUT", "/dktest",
              '{"settings":{"number_of_shards":3,"number_of_replicas":1}}'),
        print_output=False)
    if code != 0 or "error" in out:
        return False, f"建索引失败: {(out or err)[-300:]}"
    code, out, err = ssh.exec_cmd(
        _curl(config, pwd, "POST", "/dktest/_doc?refresh=true", '{"v":1}'), print_output=False)
    if code != 0 or "error" in out:
        return False, f"写入文档失败: {(out or err)[-300:]}"
    code, out, err = ssh.exec_cmd(_curl(config, pwd, "GET", "/dktest/_search"), print_output=False)
    m = re.search(r'"total"\s*:\s*\{\s*"value"\s*:\s*(\d+)', out)
    if code != 0 or not m or int(m.group(1)) < 1:
        return False, f"搜索验证失败: {(out or err)[-300:]}"
    code, out, err = ssh.exec_cmd(
        _curl(config, pwd, "GET", "/_cluster/health"), print_output=False)
    ms = re.search(r'"status"\s*:\s*"(\w+)"', out)
    if code != 0 or not ms or ms.group(1) == "red":
        return False, f"集群健康异常: {(out or err)[-300:]}"
    print(f"集群健康状态: {ms.group(1)}")
    return True, ""


def deploy_cluster(config):
    """集群入口：首机生成证书 → 逐机部署成员 → 重置 elastic 密码 → 轮询 3 节点健康 → 写读验证。"""
    ctx = context.get_current()
    hosts = config["node_ips"]
    names = config["node_names"]
    n = len(hosts)
    ctx.emit("stage", key="hosts", label="首机生成 CA 与节点证书", percent=0)
    ok, certs = _gen_certs(config)
    if not ok:
        return _fail(f"证书准备失败: {certs}")
    config["_ES_CERTS"] = certs
    results = config.setdefault("_HOST_RESULTS", {})
    for i, ip in enumerate(hosts, 1):
        context.check_cancel()
        ctx.emit("stage", key="hosts",
                 label=f"({i}/{n}) {ip} 集群成员部署", percent=round(i / n * 60))
        ctx.host_status(ip, "running")
        ok = deploy_one(dict(config, master_ip=ip), cluster=True, node_name=names[i - 1])
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip])
        if not ok:
            return False

    ctx.emit("stage", key="hosts", label="重置 elastic 密码（等待集群 bootstrap）", percent=65)
    ssh = common.ssh_for(config, hosts[0])
    if ssh is None:
        return _fail(f"{hosts[0]} SSH 连接失败（重置密码）")
    try:
        # 集群未选主前 reset-password 会失败，重试直至 bootstrap 完成
        ok, msg = False, "未执行"
        for _ in range(60):
            context.check_cancel()
            ok, msg = _set_password(ssh, config)
            if ok:
                break
            time.sleep(3)
        if not ok:
            return _fail(f"重置 elastic 密码失败: {msg}")

        ctx.emit("stage", key="hosts", label="轮询集群健康（3 节点）", percent=80)
        ready = False
        health_cmd = _curl(config, config["elastic_pass"], "GET", "/_cluster/health")
        for _ in range(60):
            context.check_cancel()
            _, hout, _ = ssh.exec_cmd(health_cmd, print_output=False)
            mn = re.search(r'"number_of_nodes"\s*:\s*(\d+)', hout)
            ms = re.search(r'"status"\s*:\s*"(\w+)"', hout)
            if mn and int(mn.group(1)) == n and ms and ms.group(1) != "red":
                ready = True
                break
            time.sleep(3)
        if not ready:
            return _fail(f"集群未在限定时间内达成 {n} 节点非 red: {hout[-300:]}")

        ctx.emit("stage", key="hosts", label="验证写读（3 主分片 1 副本）", percent=90)
        ok, msg = _verify_cluster(ssh, config)
        if not ok:
            return _fail(msg)
    finally:
        ssh.close()
    print(f"✅ Elasticsearch 集群 dk-es 部署成功：{n} 节点，鉴权写读通过")
    return True


MODES["cluster"]["deploy"] = deploy_cluster


def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块)。"""
    out = {"component": "elasticsearch", "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    prefix = config.get("prefix", "/opt/elasticsearch")
    port = config.get("port", 9200)
    pwd = config.get("elastic_pass", "")
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, active, _ = ssh.exec_cmd("systemctl is-active elasticsearch", print_output=False)
            _, up, _ = ssh.exec_cmd(
                "systemctl show elasticsearch -p ActiveEnterTimestamp --value", print_output=False)
            _, info, _ = ssh.exec_cmd(
                f"curl -s -u elastic:{shlex.quote(pwd)} 'http://127.0.0.1:{port}/'",
                print_output=False)
        finally:
            ssh.close()
        ver = ""
        m = re.search(r'"number"\s*:\s*"([^"]+)"', info)
        if m:
            ver = "v" + m.group(1)
        out["nodes"].append({"ip": ip, "state": "running" if active.strip() == "active" else "stopped",
                             "detail": ver, "uptime": up.strip()})
    out["sections"].append({"title": "部署信息", "kv": [
        ["HTTP 端口", port], ["传输端口", TRANSPORT_PORT], ["安装目录", prefix],
        ["配置文件", f"{prefix}/config/elasticsearch.yml"], ["数据目录", f"{prefix}/data"],
        ["日志目录", f"{prefix}/logs"], ["堆内存", f"{config.get('heap_mb', 2048)}MB"],
        ["鉴权", "强制开启（elastic）"],
        ["日志清理", f"elasticsearch-log-clean.timer（{common.log_policy_text(config)}）"]]})
    if config.get("hosts"):
        ssh = common.ssh_for(config, config["hosts"][0])
        if ssh is not None:
            try:
                _, health, _ = ssh.exec_cmd(
                    f"curl -s -u elastic:{shlex.quote(pwd)} "
                    f"'http://127.0.0.1:{port}/_cluster/health?pretty'", print_output=False)
                if health.strip():
                    out["pre"].append({"title": "集群健康", "text": health.strip()})
            finally:
                ssh.close()
    return out


def teardown(config):
    """声明式卸载规格（手动卸载无表单参数时用默认路径）。"""
    bp = config.get("prefix") or config.get("base_path") or "/opt/elasticsearch"
    return {"units": ["elasticsearch"],
            "dirs": [bp, bundle_generic.remote_dir("elasticsearch"), "/tmp/elasticsearch-*"],
            "files": [SYSCTL_FILE],
            "users": [RUN_USER], "ports": [config.get("port") or 9200, TRANSPORT_PORT]}


BUNDLE = {
    "component": "elasticsearch",
    "downloads": [{
        "key": "elasticsearch", "label": "获取 Elasticsearch 安装包", "local_param": "package",
        "filename": lambda p: f"elasticsearch-{p.get('version') or '8.15.3'}-linux-x86_64.tar.gz",
        "urls": lambda p: default_urls(p.get("version") or "8.15.3"),
    }],
    "rpms": DEPS,
    "manifest": lambda p: {"elasticsearch_version": p.get("version") or "8.15.3"},
    "name": lambda p, el: (f"elasticsearch-offline-{p.get('version') or '8.15.3'}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": "elasticsearch", "name": "Elasticsearch", "badge": "ES",
    "desc": "搜索 / 分析引擎 · 单机 / 集群 · 强制 security",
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
    "log_dirs": lambda c: [c.get("logs_dir", "/opt/elasticsearch/logs")],
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, "elasticsearch", TOOL_CHECK),
}


def register():
    from .. import registry
    registry.register(SPEC)