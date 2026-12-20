# -*- coding: utf-8 -*-
"""系统调优（sysctl-tune.sh v2.3 场景化内核调优）的平台接入层。

平台只负责「组装命令行参数 + 下发执行 + 采集输出」：调优逻辑、参数取值、
备份与回滚机制全部由 scripts/sysctl-tune.sh 原文实现，本模块不重写。

任务执行复用 TaskManager/DeployContext 事件流（与 deploykit.runner 同构）；
预演（--dry-run）为同步接口，逐机执行并返回变更清单。
"""
import os
import re
import shlex
import tempfile
import traceback
import uuid

from pgdeploy import context
from . import common

SCRIPT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "scripts", "sysctl-tune.sh")
BACKUP_ROOT = "/var/backups/sysctl-tune"

# 与脚本 scenario_desc 逐字一致
SCENARIOS = [
    {"key": "general", "desc": "通用基线：不跑业务专用服务的安全默认值"},
    {"key": "web", "desc": "Nginx / Apache 反向代理、静态资源、Web 接入层"},
    {"key": "gateway", "desc": "API 网关 / SLB 入口：高并发短连接、连接数极多"},
    {"key": "jvm", "desc": "Java / Spring Cloud 微服务节点"},
    {"key": "mysql", "desc": "MySQL / MariaDB 数据库节点"},
    {"key": "pgsql", "desc": "PostgreSQL 数据库节点"},
    {"key": "redis", "desc": "Redis 缓存 / 会话存储节点"},
    {"key": "middleware", "desc": "数据库 + 缓存 + 应用混部（中小规格机器）"},
    {"key": "k8s", "desc": "Kubernetes 节点（CNI / 容器运行时）"},
    {"key": "docker", "desc": "Docker 容器主机（桥接网络 / 端口映射）"},
    {"key": "lowlatency", "desc": "交易 / 撮合 / 游戏：极端尾延迟敏感"},
]
SCENARIO_KEYS = [s["key"] for s in SCENARIOS]

# 组件部署流程的调优场景推荐（仅推荐，不自动执行；用户显式确认后才发起）
RECOMMEND = {
    "pg": "pgsql", "opengauss": "pgsql",
    "mysql": "mysql", "mariadb": "mysql", "oceanbase": "mysql",
    "redis": "redis", "kubernetes": "k8s", "jdk": "jvm", "nacos": "jvm",
    "nginx": "web", "kafka": "middleware", "rocketmq": "middleware",
    "elasticsearch": "middleware", "mongodb": "middleware",
    "clickhouse": "middleware", "neo4j": "jvm",
}

# 高风险开关：默认关闭，前端二次确认 + 后端 confirmed 复核
HIGH_RISK = ("with_tmpfs", "slim_services", "io_cpu")

# 参数中文含义（纯展示层：前端校验表「含义」列与 docs/systune-params.md 同源）；
# 不参与任何调优决策，逐行详解与优化前后对照见 docs/systune-params.md。
PARAM_NOTES = {
    "fs.file-max": "全系统文件句柄上限（个）",
    "fs.nr_open": "单进程 fd 天花板（个）",
    "fs.aio-max-nr": "系统 AIO 请求上限（个）",
    "fs.inotify.max_user_instances": "每用户 inotify 实例（个）",
    "fs.inotify.max_user_watches": "每用户 inotify watch（个）",
    "net.ipv4.ip_local_port_range": "出站临时端口范围",
    "net.ipv4.tcp_max_syn_backlog": "半连接 SYN 队列（个）",
    "net.core.somaxconn": "listen 全连接队列（个）",
    "net.core.netdev_max_backlog": "每 CPU 收包 backlog（包）",
    "net.ipv4.tcp_rmem": "TCP 收缓冲 min/def/max（字节）",
    "net.ipv4.tcp_wmem": "TCP 发缓冲 min/def/max（字节）",
    "net.core.rmem_default": "默认收缓冲（字节）",
    "net.core.rmem_max": "SO_RCVBUF 上限（字节）",
    "net.core.wmem_default": "默认发缓冲（字节）",
    "net.core.wmem_max": "SO_SNDBUF 上限（字节）",
    "net.ipv4.tcp_mem": "TCP 全局内存三档（页）",
    "net.ipv4.tcp_max_tw_buckets": "TIME_WAIT 上限（个）",
    "net.ipv4.tcp_max_orphans": "孤儿套接字上限（个）",
    "net.ipv4.tcp_tw_reuse": "outbound 复用 TW（布尔）",
    "net.ipv4.tcp_fin_timeout": "FIN_WAIT_2 超时（秒）",
    "net.ipv4.tcp_orphan_retries": "孤儿重试次数（次）",
    "net.ipv4.tcp_keepalive_time": "空闲首探时间（秒）",
    "net.ipv4.tcp_keepalive_intvl": "keepalive 探测间隔（秒）",
    "net.ipv4.tcp_keepalive_probes": "判死探测次数（次）",
    "net.ipv4.tcp_slow_start_after_idle": "空闲后慢启动（布尔）",
    "net.ipv4.tcp_syncookies": "SYN 队列满兜底（布尔）",
    "net.ipv4.tcp_timestamps": "时间戳 PAWS（布尔）",
    "net.ipv4.tcp_syn_retries": "主动 SYN 重试（次）",
    "net.ipv4.tcp_synack_retries": "被动 SYNACK 重试（次）",
    "net.ipv4.tcp_retries2": "已建立判死重试（次）",
    "net.ipv4.tcp_window_scaling": "窗口缩放（布尔）",
    "net.ipv4.tcp_mtu_probing": "MTU 黑洞探测（布尔）",
    "net.netfilter.nf_conntrack_max": "连接跟踪条目上限（个）",
    "net.nf_conntrack_max": "连接跟踪上限旧别名（个）",
    "net.netfilter.nf_conntrack_buckets": "连接跟踪哈希桶（个）",
    "net.netfilter.nf_conntrack_tcp_timeout_established": "established 跟踪超时（秒）",
    "net.netfilter.nf_conntrack_tcp_timeout_time_wait": "TIME_WAIT 跟踪超时（秒）",
    "net.netfilter.nf_conntrack_tcp_timeout_fin_wait": "FIN_WAIT 跟踪超时（秒）",
    "net.netfilter.nf_conntrack_tcp_timeout_close_wait": "CLOSE_WAIT 跟踪超时（秒）",
    "net.netfilter.nf_conntrack_tcp_timeout_last_ack": "LAST_ACK 跟踪超时（秒）",
    "net.netfilter.nf_conntrack_tcp_timeout_syn_sent": "SYN_SENT 跟踪超时（秒）",
    "net.netfilter.nf_conntrack_tcp_timeout_syn_recv": "SYN_RECV 跟踪超时（秒）",
    "net.netfilter.nf_conntrack_icmp_timeout": "ICMP 跟踪超时（秒）",
    "net.ipv4.icmp_echo_ignore_broadcasts": "忽略广播 ping（布尔）",
    "net.ipv4.icmp_ignore_bogus_error_responses": "忽略非法 ICMP 错误（布尔）",
    "net.ipv4.conf.all.rp_filter": "反向路径过滤（0/1/2）",
    "net.ipv4.conf.default.rp_filter": "新接口默认 rp_filter",
    "net.ipv4.ip_forward": "IPv4 转发（布尔）",
    "net.ipv4.conf.all.accept_redirects": "接受 ICMP 重定向（布尔）",
    "net.ipv4.conf.all.secure_redirects": "仅网关重定向（布尔）",
    "net.ipv4.conf.all.send_redirects": "发送 ICMP 重定向（布尔）",
    "net.ipv4.conf.all.accept_source_route": "接受源路由包（布尔）",
    "kernel.dmesg_restrict": "dmesg 权限限制（布尔）",
    "fs.suid_dumpable": "setuid coredump 策略（0/1/2）",
    "vm.swappiness": "swap 倾向（0~100）",
    "vm.overcommit_memory": "overcommit 策略（0/1/2）",
    "vm.max_map_count": "单进程 VMA 上限（个）",
    "vm.dirty_background_ratio": "后台回写阈值（%）",
    "vm.dirty_ratio": "同步回写阈值（%）",
    "vm.dirty_expire_centisecs": "脏页过期（1/100 秒）",
    "vm.dirty_writeback_centisecs": "周期回写间隔（1/100 秒）",
    "vm.vfs_cache_pressure": "元数据缓存回收倾向（%）",
    "net.core.netdev_budget": "NAPI 单轮包预算（包）",
    "net.core.netdev_budget_usecs": "NAPI 单轮时间预算（微秒）",
    "vm.min_free_kbytes": "内核保留空闲内存（KB）",
    "net.core.default_qdisc": "默认排队规则",
    "net.ipv4.tcp_congestion_control": "拥塞控制算法",
    "THP": "透明大页策略（信息行）",
}


# 逐键校验规则（前端经 /scenarios 的 param_rules 镜像同源；后端提交时复核）：
# int 闭区间；bool 0/1；enum 枚举；multi 为 count 个值且严格递增（tcp_mem 单位页）。
def _int(lo, hi):
    return {"type": "int", "min": lo, "max": hi}


def _multi(count, lo, hi):
    return {"type": "multi", "count": count, "min": lo, "max": hi}


_BOOL = {"type": "bool"}
_ENUM3 = {"type": "enum", "values": [0, 1, 2]}
PARAM_RULES = {
    "fs.file-max": _int(65536, 2000000),
    "fs.nr_open": _int(65536, 2000000),
    "fs.aio-max-nr": _int(65536, 16777216),
    "fs.inotify.max_user_instances": _int(128, 1048576),
    "fs.inotify.max_user_watches": _int(8192, 16777216),
    "net.ipv4.ip_local_port_range": _multi(2, 1, 65535),
    "net.ipv4.tcp_max_syn_backlog": _int(128, 4194304),
    "net.core.somaxconn": _int(128, 4194304),
    "net.core.netdev_max_backlog": _int(128, 4194304),
    "net.ipv4.tcp_rmem": _multi(3, 4096, 268435456),
    "net.ipv4.tcp_wmem": _multi(3, 4096, 268435456),
    "net.core.rmem_default": _int(4096, 268435456),
    "net.core.rmem_max": _int(4096, 268435456),
    "net.core.wmem_default": _int(4096, 268435456),
    "net.core.wmem_max": _int(4096, 268435456),
    "net.ipv4.tcp_mem": _multi(3, 1, 16777216),
    "net.ipv4.tcp_max_tw_buckets": _int(1024, 16777216),
    "net.ipv4.tcp_max_orphans": _int(1024, 4194304),
    "net.ipv4.tcp_tw_reuse": _BOOL,
    "net.ipv4.tcp_fin_timeout": _int(1, 3600),
    "net.ipv4.tcp_orphan_retries": _int(0, 10),
    "net.ipv4.tcp_keepalive_time": _int(1, 86400),
    "net.ipv4.tcp_keepalive_intvl": _int(1, 3600),
    "net.ipv4.tcp_keepalive_probes": _int(1, 100),
    "net.ipv4.tcp_slow_start_after_idle": _BOOL,
    "net.ipv4.tcp_syncookies": _BOOL,
    "net.ipv4.tcp_timestamps": _BOOL,
    "net.ipv4.tcp_syn_retries": _int(1, 10),
    "net.ipv4.tcp_synack_retries": _int(1, 10),
    "net.ipv4.tcp_retries2": _int(1, 15),
    "net.ipv4.tcp_window_scaling": _BOOL,
    "net.ipv4.tcp_mtu_probing": _int(0, 2),
    "net.netfilter.nf_conntrack_max": _int(1024, 67108864),
    "net.nf_conntrack_max": _int(1024, 67108864),
    "net.netfilter.nf_conntrack_buckets": _int(256, 16777216),
    "net.netfilter.nf_conntrack_tcp_timeout_established": _int(1, 86400),
    "net.netfilter.nf_conntrack_tcp_timeout_time_wait": _int(1, 86400),
    "net.netfilter.nf_conntrack_tcp_timeout_fin_wait": _int(1, 86400),
    "net.netfilter.nf_conntrack_tcp_timeout_close_wait": _int(1, 86400),
    "net.netfilter.nf_conntrack_tcp_timeout_last_ack": _int(1, 86400),
    "net.netfilter.nf_conntrack_tcp_timeout_syn_sent": _int(1, 86400),
    "net.netfilter.nf_conntrack_tcp_timeout_syn_recv": _int(1, 86400),
    "net.netfilter.nf_conntrack_icmp_timeout": _int(1, 86400),
    "net.ipv4.icmp_echo_ignore_broadcasts": _BOOL,
    "net.ipv4.icmp_ignore_bogus_error_responses": _BOOL,
    "net.ipv4.conf.all.rp_filter": _ENUM3,
    "net.ipv4.conf.default.rp_filter": _ENUM3,
    "net.ipv4.ip_forward": _BOOL,
    "net.ipv4.conf.all.accept_redirects": _BOOL,
    "net.ipv4.conf.all.secure_redirects": _BOOL,
    "net.ipv4.conf.all.send_redirects": _BOOL,
    "net.ipv4.conf.all.accept_source_route": _BOOL,
    "kernel.dmesg_restrict": _BOOL,
    "fs.suid_dumpable": _ENUM3,
    "vm.swappiness": _int(0, 100),
    "vm.overcommit_memory": _ENUM3,
    "vm.max_map_count": _int(1024, 16777216),
    "vm.dirty_background_ratio": _int(0, 100),
    "vm.dirty_ratio": _int(0, 100),
    "vm.dirty_expire_centisecs": _int(1, 8640000),
    "vm.dirty_writeback_centisecs": _int(0, 8640000),
    "vm.vfs_cache_pressure": _int(0, 10000),
    "net.core.netdev_budget": _int(1, 10000),
    "net.core.netdev_budget_usecs": _int(1, 100000),
    "vm.min_free_kbytes": _int(0, 1048576),
    "net.core.default_qdisc": {"type": "enum", "values": ["fq", "fq_codel", "codel", "pfifo_fast", "sfq"]},
    "net.ipv4.tcp_congestion_control": {"type": "enum", "values": ["bbr", "bbr2", "cubic", "reno"]},
    "net.ipv4.tcp_fastopen": _int(0, 1023),
    "net.bridge.bridge-nf-call-iptables": _BOOL,
    "net.bridge.bridge-nf-call-ip6tables": _BOOL,
}

# 高风险键：编辑时前端风险提示 + 提交需二次确认（后端复核 confirmed_risk）；文案与 docs 同源。
PARAM_RISK = {
    "net.ipv4.tcp_tw_reuse": "复用 TIME_WAIT 依赖 timestamps PAWS；NAT 环境可能旧包串扰",
    "net.ipv4.conf.all.rp_filter": "严格模式丢非对称路由包；k8s CNI 需 0 否则 Pod 互通失败",
    "net.ipv4.conf.default.rp_filter": "同 all.rp_filter，仅影响新建接口",
    "vm.overcommit_memory": "1 无限 overcommit 有 OOM 风险；2 严格档配错致 malloc 失败",
    "vm.dirty_ratio": "过高写进程同步刷盘延迟尖峰；过低频繁刷盘伤吞吐",
    "vm.dirty_background_ratio": "过低频繁后台回写伤吞吐；不得超过 dirty_ratio",
    "vm.swappiness": "0 内存压力下可能直接 OOM kill；过高 DB 页缓存被 swap 致延迟悬崖",
    "net.netfilter.nf_conntrack_tcp_timeout_established": "过短断 idle 长连接（复制/DB）；过长死连接占表",
    "net.netfilter.nf_conntrack_tcp_timeout_time_wait": "过短误杀瞬时态连接；过长条目释放慢",
    "net.netfilter.nf_conntrack_tcp_timeout_fin_wait": "过短误杀瞬时态连接；过长条目释放慢",
    "net.netfilter.nf_conntrack_tcp_timeout_close_wait": "过短误杀瞬时态连接；过长条目释放慢",
    "net.netfilter.nf_conntrack_tcp_timeout_last_ack": "过短误杀瞬时态连接；过长条目释放慢",
    "net.netfilter.nf_conntrack_tcp_timeout_syn_sent": "过短误杀瞬时态连接；过长条目释放慢",
    "net.netfilter.nf_conntrack_tcp_timeout_syn_recv": "过短误杀瞬时态连接；过长条目释放慢",
    "net.netfilter.nf_conntrack_icmp_timeout": "过短误杀瞬时态连接；过长条目释放慢",
    "net.ipv4.ip_forward": "开启使主机成为路由器，非容器主机扩大攻击面",
    "net.ipv4.tcp_syncookies": "关闭后 SYN 队列满无兜底；cookie 连接损失部分 TCP 选项",
    "fs.suid_dumpable": "开启后 setuid 进程 core dump 可能泄露凭据",
    "kernel.dmesg_restrict": "关闭后内核信息泄露给非特权用户",
}

# 参数分组元数据：导入时从脚本 build_params 的分组注释（# ---------- 组名 ----------）
# 解析，顺序与脚本一致；脚本日后新增分组/键此处自动跟随，前端按下发结果渲染，
# 不另维护一份与脚本脱节的分组表。
_GROUP_MARK_RE = re.compile(r"^\s*#\s*-{2,}\s*(.+?)\s*-{2,}\s*$")
_PARAM_LINE_RE = re.compile(r'"([a-z0-9][a-z0-9_.-]*)=')


def _parse_param_groups():
    """解析脚本参数装配段，产出分组元数据（key/name/order/keys）。

    无分组注释的条件装配键（如 vm.min_free_kbytes）归「其他参数」兜底组；
    「自定义新增」为前端自定义行预留组。解析失败返回空，前端退回平铺展示。
    """
    try:
        with open(SCRIPT_PATH, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return []
    m = re.search(r"^build_params\(\) \{\n(.*?)^\}", text, re.S | re.M)
    if not m:
        return []
    misc = {"key": "misc", "name": "其他参数（脚本未分组注释）", "order": 0, "keys": []}
    groups, cur = [], None
    for ln in m.group(1).splitlines():
        gm = _GROUP_MARK_RE.match(ln)
        if gm:
            cur = {"key": f"g{len(groups) + 1:02d}", "name": gm.group(1),
                   "order": len(groups) + 1, "keys": []}
            groups.append(cur)
            continue
        if ln.strip() == ")":   # PARAMS 数组结束：其后条件装配键无分组注释
            cur = None
            continue
        if ln.lstrip().startswith("#"):
            continue
        for k in _PARAM_LINE_RE.findall(ln):
            target = cur if cur is not None else misc
            if k not in target["keys"]:
                target["keys"].append(k)
    if misc["keys"]:
        misc["order"] = len(groups) + 1
        groups.append(misc)
    groups.append({"key": "custom", "name": "自定义新增",
                   "order": len(groups) + 1, "keys": []})
    return groups


PARAM_GROUPS = _parse_param_groups()

_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*(\.[a-z0-9][a-z0-9_-]*)+$")
_VAL_RE = re.compile(r"^[A-Za-z0-9 _.-]+$")
_REC_LOG_RE = re.compile(r">>\s*(?:新增|更新)\s+([a-z0-9_.-]+)\s*=\s*(.+?)\s*$")
_REC_SED_RE = re.compile(r"\|([a-z0-9_-]+(?:\.[a-z0-9_-]+)+) = ([^|]+)\|")
_REC_PRINTF_RE = re.compile(r"'([a-z0-9_-]+(?:\.[a-z0-9_-]+)+) = ([^']+)'")


def parse_recommend(out):
    """从 dry-run 输出解析本次装配推荐值（upsert 日志行 + dry-run sed/printf 行）与 limits NOFILE。

    幂等跳过键（与目标机配置已一致）无日志故不在推荐集；如需修改经自定义新增同名覆盖。
    """
    text = _ANSI_RE.sub("", out or "")
    rec = {}
    for ln in text.splitlines():
        m = _REC_LOG_RE.search(ln)
        if m and _KEY_RE.match(m.group(1)):
            rec[m.group(1)] = m.group(2)
            continue
        if "[dry-run]" not in ln:
            continue
        for rx in (_REC_SED_RE, _REC_PRINTF_RE):
            m = rx.search(ln)
            if m and _KEY_RE.match(m.group(1)):
                rec.setdefault(m.group(1), m.group(2).strip())
    nf = re.search(r"NOFILE=(\d+)", text)
    return rec, (int(nf.group(1)) if nf else 0)


def _check_value(key, val):
    """单键取值校验：返回 error 文案（空=通过）。"""
    rule = PARAM_RULES.get(key)
    toks = val.split()
    if rule is None:
        # 自定义新键：纯数字多值按无符号 32 位校验；否则单标识符
        if all(t.isdigit() for t in toks):
            if any(int(t) > 4294967295 for t in toks):
                return f"{key}: 数值超出无符号 32 位上限"
            return ""
        if len(toks) != 1 or not re.fullmatch(r"[A-Za-z0-9_.-]+", val):
            return f"{key}: 自定义键取值仅支持数字或单标识符"
        return ""
    t = rule["type"]
    if t == "bool":
        return "" if val in ("0", "1") else f"{key}: 布尔仅支持 0/1"
    if t == "enum":
        vs = [str(x) for x in rule["values"]]
        return "" if val in vs else f"{key}: 仅支持 {'/'.join(vs)}"
    if t == "int":
        if not val.isdigit():
            return f"{key}: 必须为整数"
        n = int(val)
        if not rule["min"] <= n <= rule["max"]:
            return f"{key}: 超出范围 [{rule['min']}, {rule['max']}]"
        return ""
    if len(toks) != rule["count"]:
        return f"{key}: 需 {rule['count']} 个值（空格分隔）"
    nums = []
    for x in toks:
        if not x.isdigit():
            return f"{key}: 每个值必须为整数"
        n = int(x)
        if not rule["min"] <= n <= rule["max"]:
            return f"{key}: 值 {n} 超出范围 [{rule['min']}, {rule['max']}]"
        nums.append(n)
    if any(a >= b for a, b in zip(nums, nums[1:])):
        return f"{key}: {rule['count']} 个值必须严格递增"
    return ""


def validate_overrides(recommend, nofile, overrides, deletes, scenario=""):
    """纯校验（无 SSH）：字符/类型/范围/多值/依赖 + 高风险改动清单。

    recommend 为 dry-run 推荐值（前端镜像同规则实时反馈）；run 时后端以任务内
    dry-run 重新解析的权威推荐值复核，防前端伪造绕过依赖校验。
    """
    errors, warnings, risk = [], [], []
    # 类型守卫：非法结构给具体错误而非 .items()/dict() 抛异常变 500；
    # None 为未提供（run_tune/app 层常省略），按空处理
    if recommend is None:
        recommend = {}
    elif not isinstance(recommend, dict):
        errors.append("recommend 必须是键值对象")
        recommend = {}
    if overrides is None:
        overrides = {}
    elif not isinstance(overrides, dict):
        errors.append("overrides 必须是键值对象")
        overrides = {}
    if deletes is None:
        deletes = []
    elif not isinstance(deletes, (list, tuple)):
        errors.append("deletes 必须是键名数组")
        deletes = []
    eff = dict(recommend)
    for k in deletes:
        # fullmatch：$ 会放过尾随换行键，落盘成两行后脚本 die 报错不可读
        if not _KEY_RE.fullmatch(k or "") or len(k) > 128:
            errors.append(f"非法删除键: {k}")
            continue
        if k in overrides:
            errors.append(f"{k}: 不能同时覆盖与删除")
        if k in PARAM_RISK and k in eff:
            risk.append({"key": k, "reason": PARAM_RISK[k],
                         "from": eff[k], "to": "（本次移除）"})
        eff.pop(k, None)
    for k, v in overrides.items():
        # 内部连续空格归一：split() 校验容忍但原样落盘会致 verify 误报与幂等失效
        v = " ".join(str(v).split())
        if not _KEY_RE.fullmatch(k or "") or len(k) > 128:
            errors.append(f"非法参数键: {k}（小写字母/数字/下划线/连字符，点分段）")
            continue
        if not v:
            errors.append(f"{k}: 取值不能为空")
            continue
        if len(v) > 256:
            errors.append(f"{k}: 取值过长（上限 256 字符）")
            continue
        if not _VAL_RE.match(v):
            errors.append(f"{k}: 值含非法字符（仅允许字母/数字/空格/._-，禁 shell 元字符）")
            continue
        err = _check_value(k, v)
        if err:
            errors.append(err)
            continue
        if k not in eff:
            warnings.append(f"{k}: 自定义新增键，目标内核不存在时脚本将跳过并告警")
        eff[k] = v
        if k in PARAM_RISK and str(recommend.get(k, "")) != v:
            risk.append({"key": k, "reason": PARAM_RISK[k],
                         "from": recommend.get(k, "（新增）"), "to": v})

    def num(k):
        v = eff.get(k, "")
        return int(v) if v.isdigit() else None

    fm, nr = num("fs.file-max"), num("fs.nr_open")
    if fm is not None and nr is not None and fm > nr:
        errors.append(f"fs.file-max({fm}) 不得大于 fs.nr_open({nr})（三者对齐约定）")
    if nr is not None and nofile and nr < int(nofile):
        errors.append(f"fs.nr_open({nr}) 低于 limits NOFILE({nofile})，新进程拿不到句柄配额")
    if eff.get("net.ipv4.tcp_tw_reuse") == "1" and eff.get("net.ipv4.tcp_timestamps", "1") == "0":
        errors.append("tcp_tw_reuse=1 依赖 timestamps=1（PAWS 防旧包串扰）")
    bg, dr = num("vm.dirty_background_ratio"), num("vm.dirty_ratio")
    if bg is not None and dr is not None and bg > dr:
        errors.append(f"dirty_background_ratio({bg}) 不得大于 dirty_ratio({dr})")
    ct, bk = num("net.netfilter.nf_conntrack_max"), num("net.netfilter.nf_conntrack_buckets")
    if ct and bk and not (ct / 8 <= bk <= ct / 2):
        warnings.append(f"nf_conntrack_buckets({bk}) 与 max({ct}) 比例偏离推荐 1/4（可接受 1/8~1/2）")
    if eff.get("vm.swappiness") == "0":
        warnings.append("swappiness=0 内存压力下可能直接 OOM kill，建议保留 ≥1")
    if eff.get("vm.overcommit_memory") == "2":
        warnings.append("overcommit=2 严格档需结合 swap+RAM×ratio% 核算，配错致 malloc 失败")
    if scenario == "k8s" and eff.get("net.ipv4.conf.all.rp_filter") == "1":
        warnings.append("k8s 场景 rp_filter=1 可能致 Pod 互通失败（CNI 非对称路径），建议 0")
    est = num("net.netfilter.nf_conntrack_tcp_timeout_established")
    if est is not None and est < 600:
        warnings.append("conntrack established 超时 <600s 可能断 idle 长连接（复制/DB）")
    if eff.get("vm.dirty_writeback_centisecs") == "0":
        warnings.append("dirty_writeback_centisecs=0 禁周期回写，掉电丢失窗口加大")
    pr = eff.get("net.ipv4.ip_local_port_range", "").split()
    if len(pr) == 2 and pr[0].isdigit() and int(pr[0]) < 1024:
        warnings.append("ip_local_port_range 下限 <1024 可能与监听服务冲突")
    return {"ok": not errors, "errors": errors, "warnings": warnings, "risk": risk}


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# verify 段行：✓/! 开头 key = actual [(期望 expect)]；· 为信息行（THP）
_VERIFY_RE = re.compile(r"^\s*([✓!·])\s+(\S+)\s*=\s*(.*?)\s*(?:\(期望\s*(.*?)\)\s*)?$")
_BACKUP_RE = re.compile(r"备份目录\s*:\s*(\S+)")
_BACKUP_NAME_RE = re.compile(r"^\d{14}_[a-z0-9]+$")

# 配置文件路径解析：只取脚本输出中真实出现的路径（写入日志/备份行/dry-run 命令行），
# 不预猜路径。action=upsert 为既有配置原位改键（dry-run sed 行），write 为生成/覆盖/追加；
# existed=True 表示输出证实该文件执行前已存在（备份行 / dry-run sed 分支）。
_FILE_WRITE_RES = (
    re.compile(r"写入 systemd drop-in:\s*(\S+)"),
    re.compile(r"写入 PAM 限制\s*(\S+)"),
    re.compile(r"内核参数\s*->\s*(\S+)"),
    re.compile(r"THP 已通过 systemd unit 持久化:\s*(\S+)"),
    re.compile(r"\[dry-run\]\s*写入\s*(\S+?)（THP="),
    re.compile(r"生效文件\s*:\s*(\S+)"),
)
_FILE_BACKUP_RE = re.compile(r"备份\s*(\S+)\s*->")
_FILE_SED_RE = re.compile(r"sed -i.*'(/etc/[^']+)'")
_FILE_APPEND_RE = re.compile(r">>\s*'(/etc/[^']+)'")


def _parse_files(text):
    """从脚本输出提取本次涉及的配置文件清单（按首次出现顺序，去重）。"""
    files = {}

    def note(path, action, existed=False):
        f = files.setdefault(path, {"path": path, "action": action, "existed": None})
        if action == "upsert":
            f["action"] = "upsert"
        if existed:
            f["existed"] = True

    for ln in text.splitlines():
        for rx in _FILE_WRITE_RES:
            m = rx.search(ln)
            if m:
                note(m.group(1), "write")
        m = _FILE_BACKUP_RE.search(ln)
        if m:
            note(m.group(1), "write", existed=True)
        if "[dry-run]" in ln:
            m = _FILE_SED_RE.search(ln)
            if m:
                note(m.group(1), "upsert", existed=True)
            m = _FILE_APPEND_RE.search(ln)
            if m:
                note(m.group(1), "write")
    return list(files.values())


def scenario_desc(key):
    return next((s["desc"] for s in SCENARIOS if s["key"] == key), "")


def build_args(scenario, opts):
    """按所选场景与开关拼装脚本命令行参数（不做任何调优决策）。"""
    if scenario not in SCENARIO_KEYS:
        raise ValueError(f"未知调优场景: {scenario}")
    args = [scenario]
    if opts.get("dry_run"):
        args.append("--dry-run")
    if opts.get("no_apply"):
        args.append("--no-apply")
    if opts.get("no_limits_d"):
        args.append("--no-limits-d")
    thp = opts.get("thp") or ""
    if thp:
        if thp not in ("never", "madvise", "always"):
            raise ValueError("THP 仅支持 never / madvise / always")
        args += ["--thp", thp]
    if opts.get("persist_thp"):
        args.append("--persist-thp")
    tfo = opts.get("tfo") or ""
    if tfo == "on":
        args.append("--tfo")
    elif tfo == "off":
        args.append("--no-tfo")
    elif tfo:
        raise ValueError("TFO 仅支持 按场景 / 强制开启 / 强制关闭")
    if opts.get("no_bbr"):
        args.append("--no-bbr")
    if opts.get("with_tmpfs"):
        args.append("--with-tmpfs")
    if opts.get("slim_services"):
        args.append("--slim-services")
    if opts.get("io_cpu"):
        args.append("--io-cpu")
    return args


def build_config(params):
    """从请求参数构建逐机凭据 config（与 common.base_config 同键约定）。"""
    hosts = params.get("hosts") or []
    if not hosts:
        raise ValueError("未填写目标机器")
    for h in hosts:
        if not h.get("ip"):
            raise ValueError("存在未填写 IP 的机器")
        if not h.get("ssh_user") or not h.get("ssh_pass"):
            raise ValueError(f"{h['ip']} 未填写 SSH 用户名或密码")
    return {
        "hosts": [h["ip"] for h in hosts],
        "ssh_user": hosts[0].get("ssh_user", "root"),
        "ssh_pass": hosts[0].get("ssh_pass", ""),
        "ssh_port": int(hosts[0].get("ssh_port") or 22),
        "_HOST_CREDS": {h["ip"]: {"user": h.get("ssh_user", "root"),
                                  "pass": h.get("ssh_pass", ""),
                                  "port": int(h.get("ssh_port") or 22)}
                        for h in hosts},
    }


def _local_script():
    """控制端 LF 规范化副本（Windows 检出/编辑意外引入 CRLF 时兜底），用后即删。"""
    with open(SCRIPT_PATH, "rb") as f:
        data = f.read().replace(b"\r\n", b"\n")
    fd, path = tempfile.mkstemp(prefix="sysctl-tune-", suffix=".sh")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


def _push_script(ssh, tag):
    """分发脚本到目标机临时目录并赋可执行权限；返回 (远程路径, 临时目录)。"""
    remote_dir = f"/tmp/.sysctl-tune-{tag}"
    remote = f"{remote_dir}/sysctl-tune.sh"
    local = _local_script()
    try:
        if not ssh.upload_file(local, remote):
            return None, remote_dir
    finally:
        os.remove(local)
    code, _, err = ssh.exec_cmd(f"chmod +x {shlex.quote(remote)}", print_output=False)
    if code != 0:
        return None, remote_dir
    return remote, remote_dir


def _cleanup_remote(ssh, remote_dir):
    ssh.exec_cmd(f"rm -rf {shlex.quote(remote_dir)}", print_output=False)


def _precheck(ssh):
    """执行前校验：Linux + procfs + root 权限（非 root 账号经透明 sudo 提权）。

    生产执行不允许 SYSCTL_TUNE_ALLOW_NONROOT 绕过：这里显式校验有效 uid=0。
    """
    code, out, _ = ssh.exec_cmd("uname -s", print_output=False)
    if code != 0 or out.strip() != "Linux":
        return False, "目标主机不是 Linux 系统，无法执行内核调优"
    code, _, _ = ssh.exec_cmd("test -d /proc/sys/net/ipv4", print_output=False)
    if code != 0:
        return False, "目标主机缺少 procfs（/proc/sys/net/ipv4 不存在）"
    code, out, _ = ssh.exec_cmd("id -u", print_output=False)
    if code != 0 or out.strip() != "0":
        return False, "必须以 root 运行：当前 SSH 账号非 root 且无 sudo 提权能力"
    code, _, _ = ssh.exec_cmd("command -v bash", print_output=False)
    if code != 0:
        return False, "目标主机缺少 bash（脚本依赖 bash 4+）"
    return True, ""


def _fail_reason(code, out, err):
    """退出码非 0 时给出可读中文原因（脚本 die 文案已是中文，优先透传）。"""
    text = _ANSI_RE.sub("", (err or "") + "\n" + (out or ""))
    for pat, reason in (
        (r"必须以 root 运行", "必须以 root 运行（当前账号无 root 权限）"),
        (r"非 Linux 或缺少 procfs", "目标主机非 Linux 或缺少 procfs"),
        (r"备份目录不存在", "备份目录不存在（可能已被清理或路径填写错误）"),
        (r"未找到 MANIFEST 或 sysctl 备份文件", "备份目录缺少 MANIFEST 与 sysctl 备份文件，无法回滚"),
        (r"未知参数", "脚本参数拼装错误（平台缺陷，请反馈）"),
        (r"command not found|未找到命令", "目标主机缺少脚本依赖命令（bash/sysctl 等）"),
    ):
        m = re.search(pat, text)
        if m:
            line = next((ln for ln in text.splitlines() if re.search(pat, ln)), "")
            return re.sub(r"^\[[\d:]+\]\s*(XX\s*)?", "", line.strip()) or reason
    tail = (err or out or "").strip()[-300:]
    return f"脚本退出码 {code}" + (f"：{tail}" if tail else "")


def parse_output(out):
    """解析脚本输出：verify 校验明细 / 备份目录 / 下一步必做 / 报告原文。"""
    text = _ANSI_RE.sub("", out or "")
    verify, next_steps = [], []
    backup_dir = ""
    m = _BACKUP_RE.search(text)
    if m:
        backup_dir = m.group(1).replace("（dry-run", "").rstrip("（")
    in_next = False
    for ln in text.splitlines():
        vm = _VERIFY_RE.match(ln)
        if vm:
            mark, key, actual, expect = vm.groups()
            verify.append({"key": key, "actual": actual,
                           "expect": expect or (actual if mark == "✓" else ""),
                           "ok": mark != "!", "info": mark == "·"})
        if "下一步必做" in ln:
            in_next = True
            continue
        if in_next:
            s = ln.strip()
            if s.startswith("===="):
                in_next = False
            elif re.match(r"^\d+\.", s):
                next_steps.append(s)
    # 报告原文（调优完成块起，含 PostgreSQL 配套建议）
    report = ""
    idx = text.find("场景化调优完成")
    if idx >= 0:
        report = text[text.rfind("\n", 0, idx) + 1:].strip()
    return {"verify": verify, "backup_dir": backup_dir,
            "backup_pending": "（dry-run 未创建）" in text,
            "files": _parse_files(text),
            "next_steps": next_steps, "report": report}


def _push_overrides(ssh, remote_dir, overrides, deletes):
    """生成 LF 覆盖文件并上传到目标机临时目录（与脚本同目录，随清理一并删除）。"""
    lines = [f"-{k}" for k in deletes] + [f"{k}={' '.join(str(v).split())}"
                                          for k, v in overrides.items()]
    fd, path = tempfile.mkstemp(prefix="sysctl-override-", suffix=".conf")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    remote = f"{remote_dir}/overrides.conf"
    try:
        ok = ssh.upload_file(path, remote)
    finally:
        os.remove(path)
    return remote if ok else None


def _run_remote(ssh, scenario, opts, tag, timeout=300):
    """单机执行：预检 → 分发 → 执行 → 采集 → 清理。返回结果 dict（不抛异常）。"""
    ok, msg = _precheck(ssh)
    if not ok:
        return {"ok": False, "exit_code": -1, "error": msg, "output": ""}
    remote, remote_dir = _push_script(ssh, tag)
    if remote is None:
        _cleanup_remote(ssh, remote_dir)   # 失败路径不泄漏远端临时目录
        return {"ok": False, "exit_code": -1, "error": "脚本分发到目标机失败（上传或赋权失败）",
                "output": ""}
    ov_remote = None
    if opts.get("overrides") or opts.get("deletes"):
        ov_remote = _push_overrides(ssh, remote_dir, opts.get("overrides") or {},
                                    opts.get("deletes") or [])
        if ov_remote is None:
            _cleanup_remote(ssh, remote_dir)
            return {"ok": False, "exit_code": -1, "error": "覆盖文件分发到目标机失败", "output": ""}
    try:
        args = build_args(scenario, opts)
        if ov_remote:
            args += ["--overrides", ov_remote]
        cmd = f"bash {shlex.quote(remote)} " + " ".join(shlex.quote(a) for a in args)
        code, out, err = ssh.exec_cmd(cmd, print_output=False, timeout=timeout)
        result = {"ok": code == 0, "exit_code": code, "output": out,
                  "error": "" if code == 0 else _fail_reason(code, out, err)}
        result.update(parse_output(out))
        if err and err.strip():
            result["stderr"] = _ANSI_RE.sub("", err).strip()[-1000:]
        return result
    finally:
        _cleanup_remote(ssh, remote_dir)


def dry_run(params):
    """预演：逐机 --dry-run（不落盘、不生效），返回变更清单。同步接口。"""
    config = build_config(params)
    scenario = params.get("scenario", "")
    opts = dict(params.get("options") or {})
    opts["dry_run"] = True
    build_args(scenario, opts)   # 提前校验参数合法性
    tag = uuid.uuid4().hex[:8]
    results = []
    for h in config["hosts"]:
        ssh = common.ssh_for(config, h)
        if ssh is None:
            results.append({"host": h, "ok": False, "exit_code": -1,
                            "error": "SSH 连接失败（地址/端口/账号密码错误或主机不可达）",
                            "output": ""})
            continue
        try:
            r = _run_remote(ssh, scenario, opts, tag)
        finally:
            ssh.close()
        r["host"] = h
        # 变更清单：dry-run 打印行 + 新增/更新/upsert 日志行
        text = _ANSI_RE.sub("", r.get("output") or "")
        r["changes"] = [ln.rstrip() for ln in text.splitlines()
                        if "[dry-run]" in ln or re.search(r"(新增|更新)\s+\S+\s*=", ln)]
        r["recommend"], r["nofile"] = parse_recommend(r.get("output"))
        results.append(r)
    return {"results": results, "ok": all(r["ok"] for r in results)}


def list_backups(params):
    """列出目标机 /var/backups/sysctl-tune 下的历史备份目录（时间戳_场景）。"""
    config = build_config(params)
    host = config["hosts"][0]
    ssh = common.ssh_for(config, host)
    if ssh is None:
        raise ValueError(f"{host} SSH 连接失败（地址/端口/账号密码错误或主机不可达）")
    try:
        code, out, err = ssh.exec_cmd(f"ls -1 {BACKUP_ROOT} 2>/dev/null", print_output=False)
    finally:
        ssh.close()
    backups = []
    for name in (out or "").splitlines():
        name = name.strip()
        if not _BACKUP_NAME_RE.match(name):
            continue
        ts, scen = name.split("_", 1)
        backups.append({"name": name, "path": f"{BACKUP_ROOT}/{name}",
                        "scenario": scen, "scenario_desc": scenario_desc(scen),
                        "time": f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}:{ts[12:14]}"})
    backups.sort(key=lambda b: b["name"], reverse=True)
    return {"host": host, "backups": backups, "backup_root": BACKUP_ROOT}


# ============================================================
# 任务线程内执行（TaskManager 调度，事件流与 deploykit.runner 同构）
# ============================================================
def _emit_host_result(ctx, host, scenario, r, rollback=False):
    ctx.emit("tune_result", host=host, scenario=scenario, rollback=rollback,
             ok=r["ok"], exit_code=r["exit_code"], error=r.get("error", ""),
             backup_dir=r.get("backup_dir", ""), verify=r.get("verify", []),
             files=r.get("files", []),
             next_steps=r.get("next_steps", []), report=r.get("report", ""),
             stderr=r.get("stderr", ""))


def _stream_output(host, out):
    """脚本输出逐行 print（capture_stdout 转 log 事件，前端实时可见）。"""
    text = _ANSI_RE.sub("", out or "")
    for ln in text.splitlines():
        if ln.strip():
            print(f"[{host}] {ln.rstrip()}")


def run_tune(config, ctx):
    """执行一次场景调优任务（逐机串行：预检/分发/执行/校验采集/清理）。"""
    context.set_current(ctx)
    scenario = config["scenario"]
    opts = config.get("options") or {}
    hosts = config["hosts"]
    tag = ctx.task_id
    for h in hosts:
        ctx.host_status(h, "pending")
    ok_all = True
    results = {}
    try:
        with context.capture_stdout(ctx):
            print(f"场景 = {scenario} —— {scenario_desc(scenario)}")
            print(f"命令行参数：{' '.join(build_args(scenario, opts))}")
            print("提示：脚本按键 upsert 幂等，重复执行结果一致；每次执行都会生成新的备份目录")
            for i, h in enumerate(hosts):
                ctx.check_cancel()
                ctx.stage("exec", f"{h} 调优执行", round(i / len(hosts) * 90))
                ctx.host_status(h, "running", "执行中")
                ssh = common.ssh_for(config, h)
                if ssh is None:
                    ctx.host_status(h, "failed", "SSH 连接失败")
                    _emit_host_result(ctx, h, scenario,
                                      {"ok": False, "exit_code": -1,
                                       "error": "SSH 连接失败（地址/端口/账号密码错误或主机不可达）"})
                    ok_all = False
                    continue
                try:
                    if opts.get("overrides") or opts.get("deletes"):
                        # 带覆盖的任务：先逐机 dry-run 取权威推荐值复校验（防前端伪造），再应用。
                        # 复校验必须用纯场景基线：带覆盖的 dry-run 会把覆盖后的值打进
                        # 「更新 k = v」日志，污染风险对比基线致 confirmed_risk 门禁失效
                        pre_opts = {k: v for k, v in opts.items()
                                    if k not in ("overrides", "deletes")}
                        pre = _run_remote(ssh, scenario, {**pre_opts, "dry_run": True}, tag)
                        if not pre.get("ok"):
                            # dry-run 失败时推荐集为空，依赖约束会全部跳过，
                            # 绝不能以空基线放行真实应用
                            msg = "任务内 dry-run 复校验失败：" + (pre.get("error") or "无输出")
                            ctx.host_status(h, "failed", msg[:120])
                            ctx.log(f"❌ {h} {msg}", level="error")
                            _emit_host_result(ctx, h, scenario,
                                              {"ok": False,
                                               "exit_code": pre.get("exit_code", -1),
                                               "error": msg})
                            ok_all = False
                            continue
                        rec, nf = parse_recommend(pre.get("output"))
                        vr = validate_overrides(rec, nf, opts.get("overrides"),
                                                opts.get("deletes"), scenario)
                        if not vr["ok"]:
                            msg = "自定义覆盖校验失败：" + "；".join(vr["errors"])
                            ctx.host_status(h, "failed", msg[:120])
                            ctx.log(f"❌ {h} {msg}", level="error")
                            _emit_host_result(ctx, h, scenario,
                                              {"ok": False, "exit_code": -1, "error": msg})
                            ok_all = False
                            continue
                        if vr["risk"] and not opts.get("confirmed_risk"):
                            msg = "修改了高风险参数但未二次确认：" + ", ".join(x["key"] for x in vr["risk"])
                            ctx.host_status(h, "failed", msg[:120])
                            ctx.log(f"❌ {h} {msg}", level="error")
                            _emit_host_result(ctx, h, scenario,
                                              {"ok": False, "exit_code": -1, "error": msg})
                            ok_all = False
                            continue
                        for w in vr["warnings"]:
                            ctx.log(f"⚠️ {h} {w}", level="warn")
                        print(f"[{h}] 自定义覆盖：{len(opts.get('overrides') or {})} 项覆盖 / "
                              f"{len(opts.get('deletes') or [])} 项移除（任务内 dry-run 复校验通过）")
                    r = _run_remote(ssh, scenario, opts, tag)
                finally:
                    ssh.close()
                _stream_output(h, r.get("output"))
                if r.get("stderr"):
                    ctx.log(f"[{h}] stderr: {r['stderr']}", level="warn")
                _emit_host_result(ctx, h, scenario, r)
                results[h] = r
                if r["ok"]:
                    detail = f"备份 {r.get('backup_dir') or '-'}"
                    ctx.host_status(h, "ok", detail)
                    print(f"✅ {h} 调优完成（退出码 0，备份目录 {r.get('backup_dir') or '-'}）")
                else:
                    ctx.host_status(h, "failed", r.get("error", "")[:120])
                    ctx.log(f"❌ {h} 调优失败：{r.get('error')}", level="error")
                    ok_all = False
        if ctx.cancelled:
            ctx.emit("done", success=False, cancelled=True)
            return False
        ctx.stage("done", "调优完成", 100)
        ctx.emit("done", success=ok_all,
                 error="" if ok_all else "部分主机调优失败，详见校验结果与日志")
        return ok_all
    except context.DeployCancelled:
        ctx.emit("done", success=False, cancelled=True)
        return False
    except Exception as e:
        ctx.log(traceback.format_exc(), level="error")
        ctx.emit("done", success=False, error=str(e))
        return False
    finally:
        context.set_current(None)


def run_rollback(config, ctx):
    """对指定备份目录执行 --rollback（逐机；仅恢复配置文件，运行时参数需重启还原）。"""
    context.set_current(ctx)
    rollback_dir = config["rollback_dir"]
    hosts = config["hosts"]
    tag = ctx.task_id
    for h in hosts:
        ctx.host_status(h, "pending")
    ok_all = True
    try:
        with context.capture_stdout(ctx):
            print(f"回滚备份目录：{rollback_dir}")
            for i, h in enumerate(hosts):
                ctx.check_cancel()
                ctx.stage("exec", f"{h} 回滚执行", round(i / len(hosts) * 90))
                ctx.host_status(h, "running", "回滚中")
                ssh = common.ssh_for(config, h)
                if ssh is None:
                    ctx.host_status(h, "failed", "SSH 连接失败")
                    _emit_host_result(ctx, h, "", {"ok": False, "exit_code": -1,
                                                   "error": "SSH 连接失败"}, rollback=True)
                    ok_all = False
                    continue
                try:
                    ok, msg = _precheck(ssh)
                    if not ok:
                        r = {"ok": False, "exit_code": -1, "error": msg}
                    else:
                        remote, remote_dir = _push_script(ssh, tag)
                        if remote is None:
                            r = {"ok": False, "exit_code": -1, "error": "脚本分发到目标机失败"}
                        else:
                            try:
                                cmd = (f"bash {shlex.quote(remote)} --rollback "
                                       f"{shlex.quote(rollback_dir)}")
                                code, out, err = ssh.exec_cmd(cmd, print_output=False, timeout=300)
                                r = {"ok": code == 0, "exit_code": code, "output": out,
                                     "error": "" if code == 0 else _fail_reason(code, out, err)}
                                if err and err.strip():
                                    r["stderr"] = _ANSI_RE.sub("", err).strip()[-1000:]
                            finally:
                                _cleanup_remote(ssh, remote_dir)
                finally:
                    ssh.close()
                _stream_output(h, r.get("output"))
                _emit_host_result(ctx, h, "", r, rollback=True)
                if r["ok"]:
                    ctx.host_status(h, "ok", "回滚完成")
                    print(f"✅ {h} 回滚完成")
                    print(f"⚠️ {h} 回滚仅恢复配置文件：未被旧配置覆盖的运行时参数（含 THP）"
                          "仍为调优值，重启后才回到默认；tmpfs 挂载需重启或手动 umount")
                else:
                    ctx.host_status(h, "failed", r.get("error", "")[:120])
                    ctx.log(f"❌ {h} 回滚失败：{r.get('error')}", level="error")
                    ok_all = False
        if ctx.cancelled:
            ctx.emit("done", success=False, cancelled=True)
            return False
        ctx.stage("done", "回滚完成", 100)
        ctx.emit("done", success=ok_all,
                 error="" if ok_all else "部分主机回滚失败，详见日志")
        return ok_all
    except context.DeployCancelled:
        ctx.emit("done", success=False, cancelled=True)
        return False
    except Exception as e:
        ctx.log(traceback.format_exc(), level="error")
        ctx.emit("done", success=False, error=str(e))
        return False
    finally:
        context.set_current(None)