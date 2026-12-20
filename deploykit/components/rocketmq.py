# -*- coding: utf-8 -*-
"""RocketMQ 组件：单机（1~8 台独立实例）/ 集群（3 节点 DLedger Raft 自动主从），官方二进制安装。

- 官方 rocketmq-all-x.y.z-bin-release.zip（免编译，依赖 Java 21），systemd 托管 namesrv+broker
- 集群 DLedger commitlog 3 副本：1 个 broker 组 3 节点自动选主，免 ZooKeeper/Controller
- 必要优化：JVM 右尺寸（namesrv 512m / broker 表单堆默认 2g / tools 512m）、DirectMemory 随堆、
  内核 overcommit/max_map_count/swappiness、LimitNOFILE=655350、commitlog 段 128MB、
  ASYNC_FLUSH、-Duser.home 日志归位安装目录
- 配置为整文件渲染（conf/dk-broker.conf）：单机可编辑（身份/端口/存储键按主机强制重写），
  集群逐台派生（只读）
仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
"""
import os
import re
import shlex
import time
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

KEY = "rocketmq"
RUN_USER = "rocketmq"
DEFAULT_VERSION = "5.3.4"
DEPS = "java-21-openjdk-headless unzip tar"
TOOL_CHECK = ("java -version >/dev/null 2>&1 && unzip -v >/dev/null 2>&1 "
              "&& tar --version >/dev/null 2>&1")
DLEDGER_PORT = 40911
SYSCTL_FILE = "/etc/sysctl.d/99-dk-rocketmq.conf"
SYSCTL_CONF = "vm.overcommit_memory = 1\nvm.max_map_count = 655360\nvm.swappiness = 1\n"
CLUSTER_NAME = "RaftCluster"
BROKER_GROUP = "RaftNode00"

FORM = [
    {"key": "version", "label": "RocketMQ 版本", "type": "text", "default": DEFAULT_VERSION,
     "placeholder": DEFAULT_VERSION, "watch": True, "summary": True,
     "hint": "5.x 系列（需 Java 8+，平台装 Java 21）；Ali/华为/清华镜像提供 5.0.0 起全部版本"},
    {"key": "port", "label": "Broker 监听端口", "type": "number", "default": 10911,
     "watch": True, "summary": True, "port": True,
     "hint": "另自动占用 port-2（VIP 通道）与 port+1（HA 复制）"},
    {"key": "ns_port", "label": "NameServer 端口", "type": "number", "default": 9876,
     "watch": True, "summary": True, "port": True},
    {"key": "heap_mb", "label": "Broker JVM 堆内存（MB）", "type": "number", "default": 2048,
     "watch": True, "summary": True,
     "hint": "官方默认 8g 已按测试/中小规格调优；NameServer 固定 512m，最小 1024"},
    {"key": "base_path", "label": "安装目录", "type": "text", "default": "/opt/rocketmq",
     "placeholder": "/opt/rocketmq", "watch": True, "summary": True},
    {"key": "package", "label": "本地 RocketMQ 二进制包（可选，留空则在线下载）",
     "short": "RocketMQ 二进制包", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/rocketmq-all-5.3.4-bin-release.zip"},
    {"key": "url", "label": "二进制包下载地址覆盖（可选，填写则优先使用）",
     "short": "下载地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": "https://mirrors.aliyun.com/apache/rocketmq/5.3.4/rocketmq-all-5.3.4-bin-release.zip"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/rocketmq-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "RocketMQ 版本", "type": "text", "default": DEFAULT_VERSION},
    {"key": "package", "label": "本地 RocketMQ 二进制包（可选，填写则不下载）", "type": "file"},
]

STAGE_WEIGHTS = {"deps": 10, "pkg": 40, "conf": 15, "service": 20, "verify": 15}

MODES = {
    "single": {
        "label": "单机部署", "desc": "NameServer + Broker 同机，systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": STAGE_WEIGHTS,
    },
    "cluster": {
        "label": "集群部署", "desc": "3 节点 DLedger（Raft）commitlog 3 副本，自动选主/故障转移",
        "hosts": {"min": 3, "max": 3}, "role": "node",
        "hint": "固定 3 台组成 DLedger 集群（免 ZooKeeper，1 个 broker 组）", "add_label": "+ 添加节点",
        "stage_weights": {"hosts": 85, "verify": 15},
    },
}


def pkg_name(ver):
    return f"rocketmq-all-{ver}-bin-release.zip"


def default_urls(ver):
    name = pkg_name(ver)
    # Ali 主源（实测 ~13MB/s），华为云/清华备源，Apache 归档兜底
    return [
        f"https://mirrors.aliyun.com/apache/rocketmq/{ver}/{name}",
        f"https://mirrors.huaweicloud.com/apache/rocketmq/{ver}/{name}",
        f"https://archive.apache.org/dist/rocketmq/{ver}/{name}",
    ]


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    bp = str(config["base_path"]).rstrip("/") or "/opt/rocketmq"
    ver = config["version"]
    config.update({
        "prefix": bp,
        "bin_dir": f"{bp}/bin",
        "data_dir": f"{bp}/data",
        "logs_dir": f"{bp}/logs",
        "store_dir": f"{bp}/data/store",
        "conf_path": f"{bp}/conf/dk-broker.conf",
        "src_dir": f"/tmp/rocketmq-all-{ver}-bin-release",
        "pkg_path": f"/tmp/{pkg_name(ver)}",
        "rd": bundle_generic.remote_dir(KEY),
    })
    return config


def _validate_params(mode, params):
    ok, msg = common.validate_params(SPEC, mode, params)
    if not ok:
        return ok, msg
    ver = str(params.get("version") or DEFAULT_VERSION)
    if not re.match(r"^5\.\d+\.\d+$", ver):
        return False, "版本格式应为 5.x.y（如 5.3.4）"
    heap = params.get("heap_mb")
    if heap not in (None, "") and int(heap) < 1024:
        return False, "Broker JVM 堆内存不能小于 1024MB"
    return True, ""


def validate_package(config):
    if config.get("package"):
        ok, msg = common.validate_package_file(config, "package", "RocketMQ 二进制包")
        if not ok:
            return ok, msg
        if not os.path.basename(config["package"]).startswith("rocketmq-all"):
            return False, "不是 RocketMQ 二进制包（文件名应以 rocketmq-all 开头）"
    return True, ""


# ---------------- 配置渲染 ----------------

def _ns_addr(config, ip):
    """namesrvAddr：单机仅本机，集群为全部节点。"""
    if config.get("_MODE") == "cluster":
        return ";".join(f"{h}:{config['ns_port']}" for h in config.get("hosts") or [])
    return f"{ip}:{config['ns_port']}"


def render_broker_conf(config, node_id=1, ip=None):
    """渲染完整 conf/dk-broker.conf（部署与预览同一来源）；集群逐台派生。"""
    bp, port = config["prefix"], config["port"]
    ip = ip or config.get("master_ip") or (config.get("hosts") or ["127.0.0.1"])[0]
    cluster = config.get("_MODE") == "cluster"
    lines = [
        "# 由 deploykit 生成 · RocketMQ " + ("集群（DLedger 3 副本）" if cluster else "单机"),
        f"# 日志{common.log_policy_text(config)}，rocketmq-log-clean.timer 每日清理",
        f"brokerClusterName={CLUSTER_NAME if cluster else 'DefaultCluster'}",
        f"brokerName={BROKER_GROUP if cluster else 'broker-a'}",
        f"brokerIP1={ip}",
        f"listenPort={port}",
        f"namesrvAddr={_ns_addr(config, ip)}",
        f"storePathRootDir={config['store_dir']}",
        f"storePathCommitLog={config['store_dir']}/commitlog",
        "deleteWhen=04",
        "fileReservedTime=72",
        "flushDiskType=ASYNC_FLUSH",
        "autoCreateTopicEnable=true",
        "autoCreateSubscriptionGroup=true",
        "# 优化：commitlog 段 128MB（默认 1G 预分配对小盘不友好）",
        "mappedFileSizeCommitLog=134217728",
    ]
    if cluster:
        peers = ";".join(f"n{i}-{h}:{DLEDGER_PORT}"
                         for i, h in enumerate(config.get("hosts") or []))
        lines += [
            "enableDLegerCommitLog=true",
            f"dLegerGroup={BROKER_GROUP}",
            f"dLegerPeers={peers}",
            f"dLegerSelfId=n{node_id - 1}",
            "sendMessageThreadPoolNums=16",
            "useReentrantLockWhenPutMessage=true",
        ]
    else:
        lines += ["brokerId=0", "brokerRole=ASYNC_MASTER"]
    return "\n".join(lines) + "\n"


def _force_host_keys(content, config, ip):
    """按主机强制重写身份/端口/存储键（编辑内容亦不破坏表单联动）。"""
    repl = {
        "brokerIP1": ip,
        "listenPort": str(config["port"]),
        "namesrvAddr": _ns_addr(config, ip),
        "storePathRootDir": config["store_dir"],
        "storePathCommitLog": f"{config['store_dir']}/commitlog",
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
        return False, "dk-broker.conf 不能为空"
    for key in ("listenPort", "namesrvAddr", "storePathRootDir"):
        if not re.search(rf"^\s*{key}\s*=", content, re.M):
            return False, f"dk-broker.conf 缺少 {key} 配置"
    return True, ""


CONF_RULES = {
    "rmq_conf": {"eof": "RMQEOF", "validator": _conf_validator, "modes": ["single"]},
    "rmq_cluster_conf": {"eof": "RMQEOF", "readonly": True, "modes": ["cluster"]},
}


def preview(config, mode):
    if mode == "cluster":
        return [{"key": "rmq_cluster_conf",
                 "name": "conf/dk-broker.conf（node1 视角·只读）",
                 "content": render_broker_conf(config, 1, (config.get("hosts") or ["127.0.0.1"])[0]),
                 "readonly": True,
                 "note": "逐台派生 dLegerSelfId / brokerIP1；DLedger peers 与 namesrvAddr "
                         "按节点列表自动生成"}]
    content = config["CONF_OVERRIDES"].get("rmq_conf") or render_broker_conf(config)
    return [{"key": "rmq_conf", "name": "conf/dk-broker.conf",
             "content": content,
             "note": "部署时整文件写入；brokerIP1 / listenPort / namesrvAddr / storePath* "
                     "由引擎按各主机自动重写，其余配置按编辑内容生效"}]


def _unit(config, role):
    bp = config["prefix"]
    jh = config.get("_JAVA_HOME") or "/usr/lib/jvm/jre-21-openjdk"
    if role == "namesrv":
        desc, start, stop = "NameServer", f"{bp}/bin/mqnamesrv", f"{bp}/bin/mqshutdown namesrv"
        after, wants = "network.target", ""
    else:
        desc = "Broker"
        start = f"{bp}/bin/mqbroker -c {config['conf_path']}"
        stop = f"{bp}/bin/mqshutdown broker"
        after, wants = "network.target rocketmq-namesrv.service", "Wants=rocketmq-namesrv.service\n"
    return f"""[Unit]
Description=Apache RocketMQ {desc} (deploykit)
After={after}
{wants}
[Service]
Type=simple
User={RUN_USER}
Group={RUN_USER}
Environment=JAVA_HOME={jh}
Environment=JAVA_OPT_EXT=-Duser.home={bp}
ExecStart={start}
ExecStop={stop}
Restart=on-failure
RestartSec=5
LimitNOFILE=655350
TimeoutStopSec=120

[Install]
WantedBy=multi-user.target
"""


def _fail(msg):
    print(f"❌ {msg}")
    return False


def _java_home(ssh):
    """显式派生 JAVA_HOME（headless JDK 无 javac，runserver.sh 探测会失败）。

    跨家族稳健：readlink java 在 RHEL/Ubuntu（alternatives 链）可得 .../jvm/<ver>/bin/java；
    但 openSUSE 的 /usr/bin/java 是 alts 启动器（readlink 止于 /usr/bin/alts，无 bin/java 子路径），
    真实 JVM 在 /usr/lib64/jvm/java-21-openjdk-21（lib64 非 lib，且默认 java 可能为更高版本）。
    故逐候选校验 $cand/bin/java 可执行，优先命中 java-21（组件 DEPS 意图版本），
    末位以运行中 JVM 自报的 java.home 兜底（不依赖包名/目录布局）。
    """
    script = ('for c in "$(readlink -f $(command -v java) 2>/dev/null | sed \'s|/bin/java$||\')" '
              '/usr/lib/jvm/jre-21-openjdk /usr/lib/jvm/java-21-openjdk '
              '/usr/lib/jvm/java-21-openjdk-headless '
              '/usr/lib64/jvm/java-21-openjdk-21 /usr/lib64/jvm/java-21-openjdk '
              '"$(java -XshowSettings:properties -version 2>&1 | sed -n \'s|.*java.home = ||p\' | head -1)"; '
              'do [ -x "$c/bin/java" ] && { echo "$c"; break; }; done')
    code, out, _ = ssh.exec_cmd(script, print_output=False)
    return out.strip() if code == 0 else ""


def _admin_cmd(config, args, ns):
    bp = config["prefix"]
    jh = config.get("_JAVA_HOME") or "/usr/lib/jvm/jre-21-openjdk"
    # ns 集群时为分号分隔多地址，必须 shell 引号包裹（否则 ; 被当命令分隔符，实测）
    return (f"export JAVA_HOME={jh}; export JAVA_OPT_EXT=-Duser.home={bp}; "
            f"sh {bp}/bin/mqadmin {args} -n {shlex.quote(ns)}")


def _wait_admin(ssh, config, args, ns, expect=None, tries=30, interval=2, timeout=120):
    """重试执行 mqadmin 直至成功（expect 非空时还须输出包含）。"""
    out = ""
    for _ in range(tries):
        context.check_cancel()
        code, out, err = ssh.exec_cmd(_admin_cmd(config, args, ns),
                                      print_output=False, timeout=timeout)
        if code == 0 and (expect is None or expect in out):
            return True, out
        ssh.exec_cmd(f"sleep {interval}", print_output=False)
    return False, ((out or "") + (err or "")).strip()


def _wait_leader(ssh, config, ns, tries=60, interval=3, timeout=120):
    """等待 DLedger 选出主（clusterList 出现 BID 0 行）。

    broker 注册到 NameServer 早于 raft 选主完成：仅 expect=BROKER_GROUP 通过时
    主节点可能尚未产生，此时 Producer 因无 master 写路由立即失败（空输出）。
    该时序为 raft 共识固有，跨发行版共有（与 openSUSE/RHEL/Ubuntu 无关）。
    clusterList 第 3 列 BID==0 即主已就绪。
    """
    out = ""
    for _ in range(tries):
        context.check_cancel()
        code, out, err = ssh.exec_cmd(_admin_cmd(config, "clusterList", ns),
                                      print_output=False, timeout=timeout)
        rows = [l for l in out.splitlines() if BROKER_GROUP in l]
        if code == 0 and any(len(r.split()) > 2 and r.split()[2] == "0" for r in rows):
            return True, out
        ssh.exec_cmd(f"sleep {interval}", print_output=False)
    return False, ((out or "") + (err or "")).strip()


def _install_pkg(ssh, config):
    """获取并展开二进制包到安装目录：离线包 > 本地上传 > 在线多源下载。"""
    ver = config["version"]
    pkg = config["pkg_path"]
    if config.get("_OFFLINE"):
        pkg = config["_OFFLINE_FILES"]["rocketmq"]
        print(f"使用离线包内二进制包: {pkg}")
    elif config.get("package") and os.path.exists(config["package"]):
        context.check_cancel()
        if not ssh.upload_file(config["package"], pkg):
            return False, "RocketMQ 二进制包上传失败"
        print(f"已上传本地二进制包: {config['package']}")
    else:
        urls = [config["url"]] if config.get("url") else default_urls(ver)
        if not any(common.download(ssh, u, pkg)[0] for u in urls):
            return False, "二进制包下载失败（所有源不可达），可填写本地包或下载地址覆盖"
    ok, msg = common.run_cmds(ssh, [
        f"rm -rf {config['src_dir']}",
        f"unzip -q {pkg} -d /tmp",
        f"test -x {config['src_dir']}/bin/mqbroker",
        f"rm -rf {config['prefix']}",
        f"mv {config['src_dir']} {config['prefix']}",
    ], timeout=1800)
    return ok, msg or "二进制包解压/安装失败"


def _jvm_tune_cmds(config):
    """JVM 右尺寸：官方默认 namesrv 4g / broker 8g+15g DirectMemory / tools 1g。"""
    bp = config["prefix"]
    heap = int(config.get("heap_mb") or 2048)
    return [
        f"sed -i 's/-Xms4g -Xmx4g -Xmn2g/-Xms512m -Xmx512m -Xmn256m/g; "
        f"s/-Xms4g -Xmx4g/-Xms512m -Xmx512m/g' {bp}/bin/runserver.sh",
        f"sed -i 's/-Xms8g -Xmx8g/-Xms{heap}m -Xmx{heap}m/g; "
        f"s/-XX:MaxDirectMemorySize=15g/-XX:MaxDirectMemorySize={heap}m/g' {bp}/bin/runbroker.sh",
        f"sed -i 's/-Xms1g -Xmx1g -Xmn256m/-Xms512m -Xmx512m -Xmn128m/g' {bp}/bin/tools.sh",
    ]


# ---------------- 部署 ----------------

def deploy_one(config, host=None, node_id=1, verify=True):
    """单台安装（单机实例 / 集群节点共用）；verify=False 留给集群统一验证
    （DLedger 选主完成前 broker 端口可能未监听）。"""
    ctx = context.get_current()
    ip = host or config["master_ip"]
    bp, port, ns_port = config["prefix"], config["port"], config["ns_port"]
    cluster = config.get("_MODE") == "cluster"
    ssh = common.ssh_for(config, ip)
    if ssh is None:
        return _fail(f"{ip} SSH 连接失败")
    try:
        ctx.stage("deps", "安装依赖与系统调优", 0)
        ports = [ns_port, port, port - 2, port + 1]
        if cluster:
            ports.append(DLEDGER_PORT)
        ok, msg = common.firewall_open(ssh, ports)
        if not ok:
            return _fail(f"防火墙开放端口失败: {msg}")
        ok, msg = common.ensure_user(ssh, RUN_USER)
        if not ok:
            return _fail(f"创建运行用户失败: {msg}")
        if config.get("_OFFLINE"):
            ok, msg = common.run_cmds(ssh, [TOOL_CHECK])
            if not ok:
                return _fail("离线依赖不完整（Java/unzip/tar 校验失败）")
        else:
            ok, msg = common.install_deps(ssh, DEPS)
            if not ok:
                return _fail(f"依赖安装失败: {msg}")
        jh = _java_home(ssh)
        if not jh:
            return _fail("无法派生 JAVA_HOME（java 不在 PATH）")
        config["_JAVA_HOME"] = jh
        ok, msg = common.write_remote_file(ssh, SYSCTL_FILE, SYSCTL_CONF)
        if not ok:
            return _fail(f"写入内核调优参数失败: {msg}")
        ok, msg = common.run_cmds(ssh, [f"sysctl -p {SYSCTL_FILE}"])
        if not ok:
            return _fail(f"内核调优参数生效失败: {msg}")

        ctx.stage("pkg", "安装 RocketMQ 二进制并调优 JVM", 0)
        ok, msg = _install_pkg(ssh, config)
        if not ok:
            return _fail(msg)
        ok, msg = common.run_cmds(ssh, _jvm_tune_cmds(config))
        if not ok:
            return _fail(f"JVM 调优失败: {msg}")

        ctx.stage("conf", "写入配置", 0)
        if cluster:
            content = render_broker_conf(config, node_id, ip)
        else:
            content = config["CONF_OVERRIDES"].get("rmq_conf") or render_broker_conf(config, node_id, ip)
            content = _force_host_keys(content, config, ip)
        ok, msg = common.write_remote_file(ssh, config["conf_path"], content, eof="RMQEOF")
        if not ok:
            return _fail(f"写入 dk-broker.conf 失败: {msg}")
        ok, msg = common.run_cmds(ssh, [
            f"mkdir -p {config['store_dir']} {config['logs_dir']}",
            f"chown -R {RUN_USER}:{RUN_USER} {bp}",
        ])
        if not ok:
            return _fail(f"目录授权失败: {msg}")

        ctx.stage("service", "启动服务", 0)
        ok, msg = common.install_systemd_unit(ssh, "rocketmq-namesrv", _unit(config, "namesrv"))
        if not ok:
            return _fail(f"NameServer 服务安装失败: {msg}")
        ok, msg = common.install_systemd_unit(ssh, "rocketmq-broker", _unit(config, "broker"))
        if not ok:
            return _fail(f"Broker 服务安装失败: {msg}")
        ok, msg = common.run_cmds(ssh, ["systemctl restart rocketmq-namesrv"], timeout=300)
        if not ok:
            return _fail(f"NameServer 启动失败: {msg}")
        if not common.wait_port(ssh, ns_port, tries=60):
            return _fail(f"NameServer 端口 {ns_port} 未监听")
        ok, msg = common.run_cmds(ssh, ["systemctl restart rocketmq-broker"], timeout=300)
        if not ok:
            return _fail(f"Broker 启动失败: {msg}")
        if not verify:
            print(f"RocketMQ 节点已启动: {ip}（等待 DLedger 选主后统一验证）")
            return True

        ctx.stage("verify", "验证服务", 0)
        if not common.wait_port(ssh, port, tries=60):
            return _fail(f"Broker 端口 {port} 未监听")
        ns = _ns_addr(config, ip)
        ok, out = _wait_admin(ssh, config, "clusterList", ns, expect="broker-a", tries=45)
        if not ok:
            return _fail(f"broker 未注册到 NameServer: {out[-300:]}")
        code, out, err = ssh.exec_cmd(
            _admin_cmd(config, f"updateTopic -b {ip}:{port} -t dk-check -w 8 -r 8", ns),
            print_output=False, timeout=180)
        if code != 0:
            return _fail(f"建题验证失败: {(err or out)[-300:]}")
        ssh.exec_cmd(_admin_cmd(config, f"deleteTopic -b {ip}:{port} -t dk-check", ns),
                     print_output=False, timeout=180)
        print(f"✅ RocketMQ 部署成功: {ip}:{port}（版本 {config['version']}，单机）")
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
    """集群入口：逐节点安装启动（DLedger 自动选主），统一验证真实收发与 3 副本同步。"""
    ctx = context.get_current()
    hosts = config.get("hosts") or []
    n = len(hosts)
    results = config.setdefault("_HOST_RESULTS", {})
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

    ctx.stage("verify", "验证 DLedger 选主与 3 副本同步", 85)
    for ip in hosts:
        context.check_cancel()
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            return _fail(f"{ip} SSH 连接失败")
        try:
            if not common.wait_port(ssh, config["port"], tries=90, interval=3):
                return _fail(f"{ip} Broker 端口 {config['port']} 未监听（DLedger 选主未完成）")
        finally:
            ssh.close()
    ns = _ns_addr(config, hosts[0])
    ssh = common.ssh_for(config, hosts[0])
    try:
        ok, out = _wait_admin(ssh, config, "clusterList", ns, expect=BROKER_GROUP, tries=45)
        if not ok:
            return _fail(f"DLedger broker 组未注册: {out[-300:]}")
        # 注册 ≠ 选主：等 clusterList 出现 BID 0 主行后再发送（选主前 Producer 无
        # master 写路由会空输出失败）。跨家族通用等待，不引入发行版专有分支。
        ok, out = _wait_leader(ssh, config, ns)
        if not ok:
            return _fail(f"DLedger 未选出主节点(BID 0): {out[-300:]}")
        # 真实发送 1000 条（example.Producer 不读 stdin，SEND_OK 即选主成功可写）；
        # 选主瞬间路由缓存可能未刷新，重试若干次直至 SEND_OK。
        bp = config["prefix"]
        jh = config.get("_JAVA_HOME") or "/usr/lib/jvm/jre-21-openjdk"
        prod = (f"export JAVA_HOME={jh}; export JAVA_OPT_EXT=-Duser.home={bp}; "
                f"export NAMESRV_ADDR={shlex.quote(ns)}; "
                f"sh {bp}/bin/tools.sh org.apache.rocketmq.example.quickstart.Producer")
        sent = False
        for _ in range(5):
            context.check_cancel()
            code, out, err = ssh.exec_cmd(prod, print_output=False, timeout=600)
            if code == 0 and "SEND_OK" in out:
                sent = True
                break
            ssh.exec_cmd("sleep 8", print_output=False)
        if not sent:
            return _fail(f"集群真实发送验证失败: {(err or out)[-300:]}")
    finally:
        ssh.close()
    # 三台 commitLogMaxOffset 收敛一致且 >0：DLedger 3 副本同步铁证
    vals = {}
    for _ in range(30):
        context.check_cancel()
        vals = {}
        for ip in hosts:
            ssh = common.ssh_for(config, ip)
            if ssh is None:
                return _fail(f"{ip} SSH 连接失败")
            try:
                code, out, _ = ssh.exec_cmd(
                    _admin_cmd(config, f"brokerStatus -b {ip}:{config['port']}", ns),
                    print_output=False, timeout=120)
            finally:
                ssh.close()
            # brokerStatus 输出为 "key : value" 冒号格式（实测，非 = 号）
            m = re.search(r"commitLogMaxOffset\s*[:=]\s*(\d+)", out)
            vals[ip] = int(m.group(1)) if code == 0 and m else -1
        if len(set(vals.values())) == 1 and min(vals.values()) > 0:
            break
        time.sleep(3)
    else:
        return _fail(f"3 副本 commitlog 未收敛: {vals}")
    ssh = common.ssh_for(config, hosts[0])
    try:
        ssh.exec_cmd(_admin_cmd(config, f"deleteTopic -t TopicTest -c {CLUSTER_NAME}", ns),
                     print_output=False, timeout=180)
    finally:
        ssh.close()
    print(f"✅ RocketMQ 集群部署成功: {n} 节点 DLedger（真实发送 + 3 副本同步验证通过，"
          f"commitLogMaxOffset={min(vals.values())}）")
    return True


MODES["single"]["deploy"] = deploy_single
MODES["cluster"]["deploy"] = deploy_cluster


# ---------------- 状态 / 卸载 / 离线包 ----------------

def query_status(config):
    """通用状态格式：nodes + sections(kv) + pre(文本块)。"""
    out = {"component": KEY, "mode": config.get("_MODE", "single"),
           "nodes": [], "sections": [], "pre": []}
    cluster = config.get("_MODE") == "cluster"
    ver = config.get("version", DEFAULT_VERSION)
    listed = False
    for ip in config.get("hosts", []):
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            _, ab, _ = ssh.exec_cmd("systemctl is-active rocketmq-broker", print_output=False)
            _, an, _ = ssh.exec_cmd("systemctl is-active rocketmq-namesrv", print_output=False)
            _, up, _ = ssh.exec_cmd(
                "systemctl show rocketmq-broker -p ActiveEnterTimestamp --value", print_output=False)
            if not listed:
                cfg = dict(config, _JAVA_HOME=_java_home(ssh))
                ns = _ns_addr(config, ip)
                code, cl, _ = ssh.exec_cmd(_admin_cmd(cfg, "clusterList", ns),
                                           print_output=False, timeout=90)
                if code == 0 and cl.strip():
                    out["pre"].append({"title": "集群总览（mqadmin clusterList，BID 0=主）",
                                       "text": cl.strip()})
                    listed = True
        finally:
            ssh.close()
        running = ab.strip() == "active" and an.strip() == "active"
        out["nodes"].append({
            "ip": ip, "state": "running" if running else "stopped",
            "detail": f"{ver} · {'DLedger 节点' if cluster else '单机实例'}（namesrv+broker）",
            "uptime": up.strip()})
    bp = config.get("prefix", "/opt/rocketmq")
    port = config.get("port", 10911)
    kv = [["NameServer 端口", config.get("ns_port") or 9876],
          ["Broker 端口", port], ["VIP 通道端口", port - 2], ["HA 复制端口", port + 1],
          ["安装目录", bp], ["配置文件", f"{bp}/conf/dk-broker.conf"],
          ["数据目录", f"{bp}/data/store"], ["日志目录", f"{bp}/logs"],
          ["Broker JVM 堆", f"{config.get('heap_mb') or 2048}MB（NameServer 512MB）"],
          ["日志清理", f"rocketmq-log-clean.timer（{common.log_policy_text(config)}）"]]
    if cluster:
        kv.insert(4, ["DLedger", f"{DLEDGER_PORT}（{BROKER_GROUP} 3 副本 Raft）"])
    out["sections"].append({"title": "部署信息", "kv": kv})
    return out


def teardown(config):
    """声明式卸载：双服务 + 目录/用户/端口 + sysctl 还原 + /dev/shm GC 日志。"""
    bp = config.get("prefix") or config.get("base_path") or "/opt/rocketmq"
    port = config.get("port") or 10911
    ns = config.get("ns_port") or 9876
    return {"units": ["rocketmq-namesrv", "rocketmq-broker"],
            "dirs": [bp, bundle_generic.remote_dir(KEY), "/tmp/rocketmq-all-*"],
            "users": [RUN_USER],
            "ports": [ns, port, port - 2, port + 1, DLEDGER_PORT],
            "files": [SYSCTL_FILE],
            "extra_cmd": ("sysctl --system >/dev/null 2>&1 || true; "
                          "rm -f /dev/shm/rmq_srv_gc_*.log")}


BUNDLE = {
    "component": KEY,
    "downloads": [{
        "key": "rocketmq", "label": "获取 RocketMQ 二进制包", "local_param": "package",
        "filename": lambda p: pkg_name(p.get("version") or DEFAULT_VERSION),
        "urls": lambda p: default_urls(p.get("version") or DEFAULT_VERSION),
    }],
    "rpms": DEPS,
    "manifest": lambda p: {"rocketmq_version": p.get("version") or DEFAULT_VERSION},
    "name": lambda p, el: (f"rocketmq-offline-{p.get('version') or DEFAULT_VERSION}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": KEY, "name": "RocketMQ", "badge": "RM",
    "desc": "消息队列 · 单机 / 3 节点 DLedger 集群",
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
    "log_dirs": lambda c: [c.get("logs_dir", "/opt/rocketmq/logs")],
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, KEY, TOOL_CHECK),
}


def register():
    from .. import registry
    registry.register(SPEC)