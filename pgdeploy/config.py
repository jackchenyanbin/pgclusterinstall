# -*- coding: utf-8 -*-
"""部署配置构建：按模式合并默认值与用户输入，做前置校验。"""
import os
import re

from . import pg_impl, ha_impl

MODES = ("single", "master_slave", "ha")

# 各模式默认参数（与已验证的测试配置一致）
MODE_DEFAULTS = {
    "single": {"FIREWALL_PORTS": [22, 5785]},
    "master_slave": {"FIREWALL_PORTS": [22, 5785]},
    "ha": {"FIREWALL_PORTS": [22, 5785, 2379, 2380, 8008],
           "ETCD_VERSION": "3.5.12", "ETCD_CLIENT_PORT": 2379,
           "ETCD_PEER_PORT": 2380, "PATRONI_API_PORT": 8008},
}

# 连接池默认值：pool_enabled 默认关（=原安装行为零变化）。
# 同时支持 PgCat（默认）与 PgBouncer，两套参数取交集统一暴露，
# 各 pooler 专有项在渲染时按需映射，未识别项忽略。
POOL_DEFAULTS = {
    "POOL_ENABLED": False,
    "POOL_TYPE": "pgcat",          # pgcat | pgbouncer
    "POOL_PORT": 6432,             # pooler 监听端口
    "POOL_MODE": "transaction",    # transaction | session（连接复用策略）
    "POOL_SIZE": 20,               # 后端连接池大小（pgcat pools.*.pool_size / pgbouncer default_pool_size）
    "POOL_MIN_SIZE": 0,            # 最小空闲后端连接（仅 pgbouncer min_pool_size）
    "POOL_MAX_CLIENT": 1000,       # 最大客户端连接（仅 pgbouncer max_client_conn）
    "POOL_CONNECT_TIMEOUT": 5000,  # 建立后端连接超时（ms）
    "POOL_IDLE_TIMEOUT": 30000,    # 空闲客户端连接回收超时（ms）
    "POOL_QUERY_TIMEOUT": 0,       # 查询超时（ms，0=不限制）
    "POOL_BAN_TIME": 60,           # 后端故障节点禁用时长（秒，pgcat ban_time）
    "POOL_DEFAULT_ROLE": "primary",  # primary | replica（仅 pgcat default_role）
    "POOL_AUTO_SIZE": False,     # True=部署时按目标机 CPU 核数自动计算 POOL_SIZE（逐机探测）
    "POOL_PACKAGE": "",            # pgcat 静态二进制本地路径（控制端缓存/上传，可选）
}
POOL_TYPES = ("pgcat", "pgbouncer")
POOL_MODES = ("transaction", "session")
POOL_ROLES = ("primary", "replica")


def _pos_int(name, v):
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        raise ValueError(f"连接池参数 {name} 必须是整数: {v!r}")


def _truthy(v):
    """布尔兼容：接受 bool True，或 select 选项文本（以“是”开头）/1/true/yes/on。"""
    if isinstance(v, bool):
        return v
    s = str(v or "").strip().lower()
    return s in ("1", "true", "yes", "on", "是") or str(v or "").startswith("是")


def _pool_enabled(params):
    """启用判断：兼容布尔 True 与 select 选项文本（以“是”开头）。"""
    return _truthy(params.get("pool_enabled"))


def build_config(mode, params):
    """把界面/CLI 传入的扁平参数合并为引擎配置字典。

    params 关键字段：
      hosts: [{ip, ssh_port, ssh_user, ssh_pass, node_name?}]
      pg_version/pg_port/pg_pass/replicator_user/replicator_pass
      pg_package: PG 源码包路径（在线模式可选：留空由引擎在线下载；离线模式由引擎从离线包注入）
      offline_bundle: 离线包路径（离线模式必填）
    """
    if mode not in MODES:
        raise ValueError(f"未知部署模式: {mode}")
    hosts = params.get("hosts") or []
    if not hosts:
        raise ValueError("未填写目标机器")
    for h in hosts:
        if not h.get("ip"):
            raise ValueError("存在未填写 IP 的机器")
        if not h.get("ssh_user") or not h.get("ssh_pass"):
            raise ValueError(f"{h['ip']} 未填写 SSH 用户名或密码")

    # 各节点 SSH 账号独立：引擎函数按主机取账号，这里先统一校验，
    # 部署时以第一台账号为基准（与现有脚本一致），逐机账号在 ssh 层覆盖
    base = pg_impl.DEFAULT_CONFIG.copy()
    base.update(MODE_DEFAULTS[mode])
    base.update({
        "SSH_USER": hosts[0].get("ssh_user", "root"),
        "SSH_PASS": hosts[0].get("ssh_pass", ""),
        "SSH_PORT": int(hosts[0].get("ssh_port") or 22),
        "PG_PORT": int(params.get("pg_port") or 5785),
        "PG_PASS": params.get("pg_pass") or "",
        "REPLICATOR_USER": params.get("replicator_user") or "replicator",
        "REPLICATOR_PASS": params.get("replicator_pass") or "",
        "PG_VERSION": params.get("pg_version") or "16.16",
        "PG_INSTALL_PACKAGE": params.get("pg_package") or "",
        # 日志保留策略（表单可自定义，缺省 7 天/1024MB）
        "LOG_KEEP_DAYS": int(params.get("log_keep_days") or pg_impl.LOG_KEEP_DAYS),
        "LOG_MAX_MB": int(params.get("log_max_mb") or pg_impl.LOG_MAX_MB),
    })
    # 防火墙保持启用：自定义 PG 端口与逐机 SSH 端口必须一并放行，
    # 否则 firewalld 运行中时跨节点复制/自定义端口访问被拦
    ports = list(base["FIREWALL_PORTS"])
    for p in [base["PG_PORT"]] + [int(h.get("ssh_port") or 22) for h in hosts]:
        if p not in ports:
            ports.append(p)
    base["FIREWALL_PORTS"] = ports
    if params.get("pg_base_path"):
        bp = params["pg_base_path"].rstrip("/")
        base.update({"PG_BASE_PATH": bp, "PG_DATA_PATH": f"{bp}/data",
                     "PG_HOME": f"{bp}/pgsql", "PG_ARCHIVE_PATH": f"{bp}/pg_archive",
                     "PG_SCRIPT_PATH": f"{bp}/scripts", "PG_TMP_PATH": f"{bp}/tmp",
                     "PG_BACKUP_PATH": f"{bp}/pg_backup", "PG_LOG_PATH": f"{bp}/data/log"})

    if mode == "single":
        if len(hosts) != 1:
            raise ValueError("单机模式只能填写 1 台机器")
        base["MASTER_IP"] = hosts[0]["ip"]
    elif mode == "master_slave":
        if len(hosts) < 2:
            raise ValueError("主从模式至少 1 主 1 从")
        base["MASTER_IP"] = hosts[0]["ip"]
        base["SLAVE_IPS"] = [h["ip"] for h in hosts[1:]]
        if not base["REPLICATOR_PASS"]:
            raise ValueError("主从模式必须填写复制用户密码")
    else:  # ha
        if len(hosts) != 3:
            raise ValueError("HA 模式需要 3 台机器")
        base["NODE_IPS"] = [h["ip"] for h in hosts]
        base["NODE_NAMES"] = [h.get("node_name") or f"node{i}"
                              for i, h in enumerate(hosts, 1)]
        base["CLUSTER_NODES"] = [{"name": n, "ip": ip}
                                 for n, ip in zip(base["NODE_NAMES"], base["NODE_IPS"])]
        base["CLUSTER_SCOPE"] = params.get("cluster_scope") or "pg-ha-cluster"
        base["ETCD_VERSION"] = params.get("etcd_version") or "3.5.12"
        if not base["REPLICATOR_PASS"]:
            raise ValueError("HA 模式必须填写复制用户密码")

    # 逐机 SSH 账号表（ssh 层按 host 覆盖）
    base["_HOST_CREDS"] = {h["ip"]: {"user": h.get("ssh_user", "root"),
                                     "pass": h.get("ssh_pass", ""),
                                     "port": int(h.get("ssh_port") or 22)}
                           for h in hosts}
    base["_MODE"] = mode
    base["_OFFLINE"] = bool(params.get("offline_bundle"))
    base["_OFFLINE_BUNDLE"] = params.get("offline_bundle") or ""
    base["CONF_OVERRIDES"] = params.get("conf_overrides") or {}

    # 连接池：未启用时保持原行为（POOL_ENABLED=False，不开端口、不安装）
    base.update(POOL_DEFAULTS)
    if _pool_enabled(params):
        base["POOL_ENABLED"] = True
        base["POOL_TYPE"] = (params.get("pool_type") or POOL_DEFAULTS["POOL_TYPE"]).strip().lower()
        base["POOL_PORT"] = _pos_int("pool_port", params.get("pool_port") or POOL_DEFAULTS["POOL_PORT"])
        base["POOL_MODE"] = (params.get("pool_mode") or POOL_DEFAULTS["POOL_MODE"]).strip().lower()
        base["POOL_SIZE"] = _pos_int("pool_size", params.get("pool_size") or POOL_DEFAULTS["POOL_SIZE"])
        base["POOL_MIN_SIZE"] = _pos_int("pool_min_size", params.get("pool_min_size") or 0)
        base["POOL_MAX_CLIENT"] = _pos_int("pool_max_client", params.get("pool_max_client") or POOL_DEFAULTS["POOL_MAX_CLIENT"])
        base["POOL_CONNECT_TIMEOUT"] = _pos_int("pool_connect_timeout", params.get("pool_connect_timeout") or POOL_DEFAULTS["POOL_CONNECT_TIMEOUT"])
        base["POOL_IDLE_TIMEOUT"] = _pos_int("pool_idle_timeout", params.get("pool_idle_timeout") or POOL_DEFAULTS["POOL_IDLE_TIMEOUT"])
        base["POOL_QUERY_TIMEOUT"] = _pos_int("pool_query_timeout", params.get("pool_query_timeout") or 0)
        base["POOL_BAN_TIME"] = _pos_int("pool_ban_time", params.get("pool_ban_time") or POOL_DEFAULTS["POOL_BAN_TIME"])
        base["POOL_DEFAULT_ROLE"] = (params.get("pool_default_role") or POOL_DEFAULTS["POOL_DEFAULT_ROLE"]).strip().lower()
        base["POOL_AUTO_SIZE"] = _truthy(params.get("pool_auto_size"))
        base["POOL_PACKAGE"] = params.get("pool_package") or ""
        ok, msg = validate_pool(base)
        if not ok:
            raise ValueError(msg)
        if base["POOL_PORT"] not in base["FIREWALL_PORTS"]:
            base["FIREWALL_PORTS"] = base["FIREWALL_PORTS"] + [base["POOL_PORT"]]
    return base


def validate_pool(config):
    """启用连接池时的参数校验，返回 (ok, msg)；不通过在 build_config 内抛 ValueError。"""
    if config["POOL_TYPE"] not in POOL_TYPES:
        return False, f"连接池类型仅支持 {'/'.join(POOL_TYPES)}: {config['POOL_TYPE']!r}"
    if not (1 <= config["POOL_PORT"] <= 65535):
        return False, f"连接池端口需在 1~65535: {config['POOL_PORT']}"
    if config["POOL_MODE"] not in POOL_MODES:
        return False, f"连接池模式仅支持 {'/'.join(POOL_MODES)}: {config['POOL_MODE']!r}"
    if config["POOL_DEFAULT_ROLE"] not in POOL_ROLES:
        return False, f"默认路由角色仅支持 {'/'.join(POOL_ROLES)}: {config['POOL_DEFAULT_ROLE']!r}"
    if config["POOL_SIZE"] < 1:
        return False, "后端连接池大小（pool_size）需 ≥ 1"
    if config["POOL_TYPE"] == "pgbouncer" and config["POOL_MAX_CLIENT"] < config["POOL_SIZE"]:
        return False, (f"最大客户端连接数（{config['POOL_MAX_CLIENT']}）不应小于"
                       f"后端连接池大小（{config['POOL_SIZE']}）")
    # 与已有服务端口避让：PG 主端口、HA 集群端口、SSH
    clash = {config.get("PG_PORT"), config.get("ETCD_CLIENT_PORT"), config.get("ETCD_PEER_PORT"),
             config.get("PATRONI_API_PORT"), config.get("SSH_PORT")}
    if config["POOL_PORT"] in clash:
        return False, f"连接池端口 {config['POOL_PORT']} 与已有服务端口冲突（PG/etcd/Patroni/SSH）"
    return True, ""


def validate_overrides(mode, overrides):
    """校验用户编辑的配置段，返回 (ok, msg)。"""
    if not overrides:
        return True, ""
    if overrides.get("slave_auto_conf"):
        return False, "从库复制配置由引擎按表单参数自动生成，不支持编辑"
    conf = overrides.get("postgresql_conf")
    if conf:
        if "PGCONF_EOF" in conf:
            return False, "postgresql.conf 内容含非法标记 PGCONF_EOF"
        for i, ln in enumerate(conf.splitlines(), 1):
            s = ln.strip()
            if not s or s.startswith("#"):
                continue
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*=\s*\S", s):
                return False, f"postgresql.conf 第 {i} 行格式非法（应为 参数 = 值）: {s[:60]}"
    hba = overrides.get("pg_hba_conf")
    if hba:
        if "PGHBA_EOF" in hba:
            return False, "pg_hba.conf 内容含非法标记 PGHBA_EOF"
        for i, ln in enumerate(hba.splitlines(), 1):
            s = ln.strip()
            if not s or s.startswith("#"):
                continue
            if s.split()[0] not in ("local", "host", "hostssl", "hostnossl", "hostgssenc", "hostnogssenc"):
                return False, f"pg_hba.conf 第 {i} 行非法（应以 local/host 等开头）: {s[:60]}"
    pp = overrides.get("patroni_params")
    if pp:
        if mode != "ha":
            return False, "patroni 参数段仅适用于 HA 模式"
        if "PATRONIEOF" in pp:
            return False, "patroni 参数段含非法标记 PATRONIEOF"
        import yaml
        try:
            data = yaml.safe_load(pp)
        except yaml.YAMLError as e:
            return False, f"patroni 参数段 YAML 语法错误: {e}"
        if not isinstance(data, dict) or not data:
            return False, "patroni 参数段应为非空的 参数: 值 映射"
    ph = overrides.get("patroni_hba")
    if ph:
        if mode != "ha":
            return False, "patroni pg_hba 规则段仅适用于 HA 模式"
        if "PATRONIEOF" in ph:
            return False, "patroni pg_hba 规则段含非法标记 PATRONIEOF"
        import yaml
        try:
            data = yaml.safe_load(ph)
        except yaml.YAMLError as e:
            return False, f"patroni pg_hba 规则段 YAML 语法错误: {e}"
        if not isinstance(data, list) or not data:
            return False, "patroni pg_hba 规则段应为非空的 - 规则 列表"
        for i, item in enumerate(data, 1):
            if not isinstance(item, str) or not item.split() or item.split()[0] not in (
                    "local", "host", "hostssl", "hostnossl", "hostgssenc", "hostnogssenc"):
                return False, f"patroni pg_hba 第 {i} 条规则非法（应以 local/host 等开头）: {str(item)[:60]}"
    return True, ""


def validate_package(config):
    """部署前校验安装包（离线模式由引擎注入后再校验）。

    在线模式留空放行：引擎执行时自动多源下载（缓存复用）；填写则必须存在。
    """
    pkg = config.get("PG_INSTALL_PACKAGE", "")
    if not pkg:
        if config.get("_OFFLINE"):
            return False, "PG 源码包不存在: (未填写)"
        return True, ""
    if not os.path.exists(pkg):
        return False, f"PG 源码包不存在: {pkg}"
    return True, ""


def extract_version(package_path, default="16.16"):
    m = re.search(r"postgresql-(\d+\.\d+)", os.path.basename(package_path or ""))
    return m.group(1) if m else default