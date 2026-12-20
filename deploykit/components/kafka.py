# -*- coding: utf-8 -*-
"""Kafka 组件：单机（1~8 台独立实例）/ 集群（3 节点 KRaft 混合模式），官方二进制安装。

- 官方 kafka_2.13-x.y.z.tgz（免编译，依赖 Java 17），systemd 托管
- KRaft 免 ZooKeeper：每节点 broker+controller，集群共享 cluster.id 与 quorum voters
- 配置为整文件渲染（server.properties）：可编辑，node.id/advertised.listeners/
  controller.quorum.voters 由引擎按主机强制重写
仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
"""
import os
import re
import shlex
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

KEY = "kafka"
RUN_USER = "kafka"
DEFAULT_VERSION = "3.9.1"
SCALA = "2.13"
DEPS = "java-21-openjdk-headless tar"
TOOL_CHECK = "java -version >/dev/null 2>&1 && tar --version >/dev/null 2>&1"
CTRL_PORT = 9093

FORM = [
    {"key": "version", "label": "Kafka 版本", "type": "text", "default": DEFAULT_VERSION,
     "placeholder": "3.9.1", "watch": True, "summary": True,
     "hint": "3.x 系列（KRaft，需 Java 17+）；华为云镜像提供近期版本，其他版本可用本地包/下载地址覆盖"},
    {"key": "port", "label": "监听端口", "type": "number", "default": 9092,
     "watch": True, "summary": True, "port": True},
    {"key": "base_path", "label": "安装目录", "type": "text", "default": "/opt/kafka",
     "placeholder": "/opt/kafka", "watch": True, "summary": True},
    {"key": "heap_mb", "label": "JVM 堆内存（MB）", "type": "number", "default": 1024,
     "watch": True, "summary": True},
    {"key": "package", "label": "本地 Kafka 二进制包（可选，留空则在线下载）",
     "short": "Kafka 二进制包", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/kafka_2.13-3.9.1.tgz"},
    {"key": "url", "label": "二进制包下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://mirrors.huaweicloud.com/apache/kafka/3.9.1/kafka_2.13-3.9.1.tgz"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/kafka-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "Kafka 版本", "type": "text", "default": DEFAULT_VERSION},
    {"key": "package", "label": "本地 Kafka 二进制包（可选，填写则不下载）", "type": "file"},
]

STAGE_WEIGHTS = {"deps": 10, "pkg": 30, "conf": 15, "service": 25, "verify": 20}

MODES = {
    "single": {
        "label": "单机部署", "desc": "KRaft 单节点（broker+controller），systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
    "cluster": {
        "label": "集群部署", "desc": "3 节点 KRaft 混合模式（每节点 broker+controller），副本因子 3",
        "hosts": {"min": 3, "max": 3}, "role": "node",
        "hint": "固定 3 台组成 KRaft 集群（免 ZooKeeper）", "add_label": "+ 添加节点",
        "stage_weights": {"hosts": 80, "verify": 20},
    },
}


def pkg_name(ver):
    return f"kafka_{SCALA}-{ver}.tgz"


def default_urls(ver):
    name = pkg_name(ver)
    # 华为云镜像为主源（实测 ~2MB/s）；Apache 归档作备用（较慢）
    return [
        f"https://mirrors.huaweicloud.com/apache/kafka/{ver}/{name}",
        f"https://archive.apache.org/dist/kafka/{ver}/{name}",
    ]


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/opt/kafka"
    ver = config["version"]
    config.update({
        "prefix": bp,
        "bin_dir": f"{bp}/bin",
        "data_dir": f"{bp}/data",
        "logs_dir": f"{bp}/logs",
        "conf_path": f"{bp}/config/server.properties",
        "src_dir": f"/tmp/kafka_{SCALA}-{ver}",
        "pkg_path": f"/tmp/{pkg_name(ver)}",
    })
    return config


def _validate_params(mode, params):
    ok, msg = common.validate_params(SPEC, mode, params)
    if not ok:
        return ok, msg
    ver = str(params.get("version") or DEFAULT_VERSION)
    if not re.match(r"^3\.\d+\.\d+$", ver):
        return False, "版本格式应为 3.x.y（如 3.7.1）"
    heap = params.get("heap_mb")
    if heap not in (None, "") and int(heap) < 256:
        return False, "JVM 堆内存不能小于 256MB"
    return True, ""


def validate_package(config):
    if config.get("package"):
        ok, msg = common.validate_package_file(config, "package", "Kafka 二进制包")
        if not ok:
            return ok, msg
        if not os.path.basename(config["package"]).startswith("kafka_"):
            return False, "不是 Kafka 二进制包（文件名应以 kafka_ 开头）"
    return True, ""


# ---------------- 配置渲染 ----------------

def _voters(config):
    """controller.quorum.voters：单机仅本机，集群为全部节点。"""
    if config.get("_MODE") == "cluster":
        return ",".join(f"{i}@{ip}:{CTRL_PORT}"
                        for i, ip in enumerate(config.get("hosts") or [], 1))
    return f"1@{config['master_ip']}:{CTRL_PORT}"


def render_properties(config, node_id=1, ip=None):
    """渲染完整 server.properties（部署与预览同一来源）。"""
    bp, port = config["prefix"], config["port"]
    ip = ip or config.get("master_ip") or (config.get("hosts") or ["127.0.0.1"])[0]
    cluster = config.get("_MODE") == "cluster"
    rf = 3 if cluster else 1
    lines = [
        "# 由 deploykit 生成 · Kafka " + ("集群（KRaft）" if cluster else "单机（KRaft）"),
        f"# 日志{common.log_policy_text(config)}，kafka-log-clean.timer 每日 03:10 清理",
        f"node.id={node_id}",
        "process.roles=broker,controller",
        f"controller.quorum.voters={_voters(config)}",
        f"listeners=PLAINTEXT://:{port},CONTROLLER://:{CTRL_PORT}",
        f"advertised.listeners=PLAINTEXT://{ip}:{port}",
        "controller.listener.names=CONTROLLER",
        "listener.security.protocol.map=CONTROLLER:PLAINTEXT,PLAINTEXT:PLAINTEXT",
        "inter.broker.listener.name=PLAINTEXT",
        f"log.dirs={config['data_dir']}",
        "num.partitions=3",
        "num.network.threads=3",
        "num.io.threads=8",
        "socket.send.buffer.bytes=102400",
        "socket.receive.buffer.bytes=102400",
        "socket.request.max.bytes=104857600",
        f"offsets.topic.replication.factor={rf}",
        f"transaction.state.log.replication.factor={rf}",
        f"transaction.state.log.min.isr={2 if cluster else 1}",
        "log.retention.hours=168",
        "log.segment.bytes=1073741824",
        "log.retention.check.interval.ms=300000",
        "group.initial.rebalance.delay.ms=0",
        "auto.create.topics.enable=true",
    ]
    return "\n".join(lines) + "\n"


def _force_host_keys(content, config, node_id, ip):
    """按主机强制重写身份/广播/选举键（编辑内容亦不破坏集群拓扑）。"""
    repl = {
        "node.id": str(node_id),
        "advertised.listeners": f"PLAINTEXT://{ip}:{config['port']}",
        "controller.quorum.voters": _voters(config),
    }
    for key, val in repl.items():
        pat = re.compile(rf"^\s*{re.escape(key)}\s*=.*$", re.M)
        if pat.search(content):
            content = pat.sub(f"{key}={val}", content)
        else:
            content += f"\n{key}={val}\n"
    return content


def _conf_validator(content):
    if not content.strip():
        return False, "server.properties 不能为空"
    if not re.search(r"^\s*listeners\s*=", content, re.M):
        return False, "server.properties 缺少 listeners 配置"
    if not re.search(r"^\s*log\.dirs\s*=", content, re.M):
        return False, "server.properties 缺少 log.dirs 配置"
    return True, ""


CONF_RULES = {
    "kafka_conf": {"eof": "KAFKAEOF", "validator": _conf_validator},
}


def preview(config, mode):
    content = config["CONF_OVERRIDES"].get("kafka_conf") or render_properties(config)
    return [{"key": "kafka_conf", "name": "server.properties",
             "content": content,
             "note": "部署时整文件写入；node.id / advertised.listeners / controller.quorum.voters "
                     "由引擎按各主机自动重写，其余配置按编辑内容生效"}]


def _unit(config):
    bp = config["prefix"]
    heap = int(config.get("heap_mb") or 1024)
    return f"""[Unit]
Description=Apache Kafka (deploykit)
After=network.target

[Service]
Type=simple
User={RUN_USER}
Group={RUN_USER}
Environment=KAFKA_HEAP_OPTS=-Xmx{heap}M -Xms{heap}M
Environment=LOG_DIR={bp}/logs
ExecStart={bp}/bin/kafka-server-start.sh {bp}/config/server.properties
ExecStop={bp}/bin/kafka-server-stop.sh
Restart=on-failure
RestartSec=5
LimitNOFILE=65535
TimeoutStopSec=120

[Install]
WantedBy=multi-user.target
"""


def _fail(msg):
    print(f"❌ {msg}")
    return False


def _install_pkg(ssh, config):
    """获取并展开二进制包到安装目录：离线包 > 本地上传 > 在线多源下载。"""
    ver = config["version"]
    pkg = config["pkg_path"]
    if config.get("_OFFLINE"):
        pkg = config["_OFFLINE_FILES"]["kafka"]
        print(f"使用离线包内二进制包: {pkg}")
    elif config.get("package") and os.path.exists(config["package"]):
        context.check_cancel()
        if not ssh.upload_file(config["package"], pkg):
            return False, "Kafka 二进制包上传失败"
        print(f"已上传本地二进制包: {config['package']}")
    else:
        urls = [config["url"]] if config.get("url") else default_urls(ver)
        if not any(common.download(ssh, u, pkg)[0] for u in urls):
            return False, "二进制包下载失败（所有源不可达），可填写本地包或下载地址覆盖"
    ok, msg = common.run_cmds(ssh, [
        f"rm -rf {config['src_dir']}",
        f"tar -xzf {pkg} -C /tmp",
        f"test -x {config['src_dir']}/bin/kafka-server-start.sh",
        f"rm -rf {config['prefix']}",
        f"mv {config['src_dir']} {config['prefix']}",
    ], timeout=1800)
    return ok, msg or "二进制包解压/安装失败"


def _topics(ssh, config, ip, args, timeout=120):
    return ssh.exec_cmd(
        f"{config['bin_dir']}/kafka-topics.sh --bootstrap-server {ip}:{config['port']} {args}",
        print_output=False, timeout=timeout)


def deploy_one(config, host=None, node_id=1, start=True, verify=True):
    """单台安装（单机实例 / 集群节点共用）；start=False 仅安装不启动；
    verify=False 启动后不做单机校验（KRaft 集群需多数 controller 在线才开 broker 端口，
    由 deploy_cluster 全部启动后统一验证）。"""
    ctx = context.get_current()
    ip = host or config["master_ip"]
    bp, port = config["prefix"], config["port"]
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "安装运行依赖", 0)
        ok, msg = common.firewall_open(ssh, [port, CTRL_PORT])
        if not ok:
            return _fail(f"防火墙开放端口失败: {msg}")
        ok, msg = common.ensure_user(ssh, RUN_USER)
        if not ok:
            return _fail(f"创建运行用户失败: {msg}")
        if config.get("_OFFLINE"):
            ok, msg = common.run_cmds(ssh, [TOOL_CHECK])
            if not ok:
                return _fail("离线依赖不完整（Java/tar 校验失败）")
        else:
            ok, msg = common.install_deps(ssh, DEPS)
            if not ok:
                return _fail(f"依赖安装失败: {msg}")

        ctx.stage("pkg", "安装 Kafka 二进制", 0)
        ok, msg = _install_pkg(ssh, config)
        if not ok:
            return _fail(msg)

        ctx.stage("conf", "写入配置并格式化存储", 0)
        content = config["CONF_OVERRIDES"].get("kafka_conf") or render_properties(config, node_id, ip)
        content = _force_host_keys(content, config, node_id, ip)
        ok, msg = common.write_remote_file(ssh, config["conf_path"], content, eof="KAFKAEOF")
        if not ok:
            return _fail(f"写入 server.properties 失败: {msg}")
        ok, msg = common.run_cmds(ssh, [
            f"mkdir -p {config['data_dir']} {config['logs_dir']}",
            f"chown -R {RUN_USER}:{RUN_USER} {bp}",
        ])
        if not ok:
            return _fail(f"目录授权失败: {msg}")
        cid = config.get("_CLUSTER_ID")
        if not cid:
            code, out, err = ssh.exec_cmd(f"{bp}/bin/kafka-storage.sh random-uuid", print_output=False)
            if code != 0 or not out.strip():
                return _fail(f"生成 cluster.id 失败: {(err or out)[-200:]}")
            cid = out.strip()
        code, out, err = ssh.exec_cmd(
            f"{bp}/bin/kafka-storage.sh format -t {shlex.quote(cid)} -c {config['conf_path']}",
            print_output=True, timeout=300)
        if code != 0:
            return _fail(f"存储格式化失败: {(err or out)[-300:]}")

        ctx.stage("service", "启动服务", 0)
        ok, msg = common.install_systemd_unit(ssh, "kafka", _unit(config), enable=start)
        if not ok:
            return _fail(f"服务安装失败: {msg}")
        if not start:
            return True
        if not verify:
            print(f"Kafka 节点已启动: {ip}:{port}（等待集群 quorum 形成）")
            return True

        ctx.stage("verify", "验证服务", 0)
        if not common.wait_port(ssh, port, tries=60):
            return _fail(f"端口 {port} 未监听")
        code, out, err = _topics(ssh, config, "127.0.0.1", "--list")
        if code != 0:
            return _fail(f"broker API 校验失败: {(err or out)[-300:]}")
        print(f"✅ Kafka 部署成功: {ip}:{port}（版本 {config['version']}，KRaft 单机）")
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


def deploy_cluster(config):
    """集群入口：共享 cluster.id 逐节点安装启动，随后统一验证 quorum 与副本。"""
    ctx = context.get_current()
    hosts = config.get("hosts") or []
    n = len(hosts)
    results = config.setdefault("_HOST_RESULTS", {})
    # 先装首节点（自动生成 cluster.id），再从 meta.properties 读取供其余节点共用
    ctx.emit("stage", key="hosts", label=f"(1/{n}) {hosts[0]} 节点部署", percent=0)
    ctx.host_status(hosts[0], "running")
    ok = deploy_one(dict(config, master_ip=hosts[0]), node_id=1, verify=False)
    results[hosts[0]] = "ok" if ok else "failed"
    ctx.host_status(hosts[0], results[hosts[0]])
    if not ok:
        for s in hosts[1:]:
            results[s] = "failed"
            ctx.host_status(s, "failed", "首节点部署失败，跳过")
        return False
    # 从首节点数据目录 meta.properties 读取 cluster.id，供其余节点共用
    ssh = common.ssh_for(config, hosts[0])
    try:
        _, cid, _ = ssh.exec_cmd(
            f"grep '^cluster.id=' {config['data_dir']}/meta.properties | cut -d= -f2",
            print_output=False)
    finally:
        ssh.close()
    cid = cid.strip()
    if not cid:
        return _fail("无法读取首节点 cluster.id")
    config["_CLUSTER_ID"] = cid
    ok_all = True
    for i, ip in enumerate(hosts[1:], 2):
        context.check_cancel()
        ctx.emit("stage", key="hosts", label=f"({i}/{n}) {ip} 节点部署",
                 percent=round((i - 1) / n * 100))
        ctx.host_status(ip, "running")
        ok = deploy_one(config, host=ip, node_id=i, verify=False)
        results[ip] = "ok" if ok else "failed"
        ctx.host_status(ip, results[ip])
        ok_all = ok_all and ok
    if not ok_all:
        return False

    ctx.stage("verify", "验证集群 quorum 与副本", 80)
    # 全部节点已启动：逐机等待 broker 端口（quorum 形成后才监听）
    for ip in hosts:
        context.check_cancel()
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            return _fail(f"{ip} SSH 连接失败")
        try:
            if not common.wait_port(ssh, config["port"], tries=60, interval=3):
                return _fail(f"{ip} 端口 {config['port']} 未监听（集群 quorum 未形成）")
        finally:
            ssh.close()
    ssh = common.ssh_for(config, hosts[0])
    try:
        code, out, err = _topics(ssh, config, hosts[0],
                                 "--create --topic dk-check --partitions 3 --replication-factor 3",
                                 timeout=180)
        if code != 0:
            return _fail(f"集群建题失败（quorum 未就绪）: {(err or out)[-300:]}")
        code, out, err = _topics(ssh, config, hosts[0], "--describe --topic dk-check")
        rep_lines = [ln for ln in out.splitlines() if "Replicas:" in ln]
        replicas = set()
        for ln in rep_lines:
            replicas.update(ln.split("Replicas:")[1].split("\t")[0].strip().split(","))
        ok = code == 0 and len(rep_lines) == 3 and replicas == {"1", "2", "3"}
        _topics(ssh, config, hosts[0], "--delete --topic dk-check")
        if not ok:
            return _fail(f"副本分布异常: {out[:300]}")
    finally:
        ssh.close()
    print(f"✅ Kafka 集群部署成功: {n} 节点 KRaft（副本因子 3 验证通过）")
    return True


MODES["single"]["deploy"] = deploy_single
MODES["cluster"]["deploy"] = deploy_cluster


def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块列表)。"""
    out = {"component": KEY, "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    bp = config.get("prefix", "/opt/kafka")
    port = config.get("port", 9092)
    ver = config.get("version", DEFAULT_VERSION)
    cluster = config.get("_MODE") == "cluster"
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, active, _ = ssh.exec_cmd("systemctl is-active kafka", print_output=False)
            _, up, _ = ssh.exec_cmd(
                "systemctl show kafka -p ActiveEnterTimestamp --value", print_output=False)
            _, topics, _ = _topics(ssh, config, "127.0.0.1", "--list", timeout=60)
        finally:
            ssh.close()
        node = {"ip": ip, "state": "running" if active.strip() == "active" else "stopped",
                "detail": f"{ver} · {'集群节点' if cluster else '单机实例'}（broker+controller）",
                "uptime": up.strip()}
        out["nodes"].append(node)
        tl = [t for t in topics.splitlines() if t.strip() and not t.startswith("__")]
        out["pre"].append({"title": f"{ip} · topics（{len(tl)}）",
                           "text": "\n".join(tl) if tl else "（无用户 topic）"})
    out["sections"].append({"title": "部署信息", "kv": [
        ["监听端口", port], ["控制器端口", CTRL_PORT], ["安装目录", bp],
        ["配置文件", f"{bp}/config/server.properties"], ["数据目录", f"{bp}/data"],
        ["日志目录", f"{bp}/logs"],
        ["日志清理", f"kafka-log-clean.timer（{common.log_policy_text(config)}）"]]})
    return out


def teardown(config):
    """声明式卸载规格（手动卸载无表单参数时用默认路径）。"""
    bp = config.get("prefix") or config.get("base_path") or "/opt/kafka"
    return {"units": ["kafka"],
            "dirs": [bp, bundle_generic.remote_dir(KEY), f"/tmp/kafka_{SCALA}-*"],
            "users": [RUN_USER], "ports": [config.get("port") or 9092, CTRL_PORT]}


BUNDLE = {
    "component": KEY,
    "downloads": [{
        "key": "kafka", "label": "获取 Kafka 二进制包", "local_param": "package",
        "filename": lambda p: pkg_name(p.get("version") or DEFAULT_VERSION),
        "urls": lambda p: default_urls(p.get("version") or DEFAULT_VERSION),
    }],
    "rpms": DEPS,
    "manifest": lambda p: {"kafka_version": p.get("version") or DEFAULT_VERSION},
    "name": lambda p, el: (f"kafka-offline-{p.get('version') or DEFAULT_VERSION}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": KEY, "name": "Kafka", "badge": "KF",
    "desc": "消息队列 · 单机 / 3 节点 KRaft 集群",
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
    "log_dirs": lambda c: [c.get("logs_dir", "/opt/kafka/logs")],
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, KEY, TOOL_CHECK),
}


def register():
    from .. import registry
    registry.register(SPEC)