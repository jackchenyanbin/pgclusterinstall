# -*- coding: utf-8 -*-
"""PG 适配器：把已验证的 pgdeploy 实现包装为 ComponentSpec。

pgdeploy 内部代码零改动；本模块只做委托与元数据声明。
preview 逻辑自 server/app.py 原样迁入（输出保持逐字节一致）。
"""
from pgdeploy import engine, status as pg_status
from pgdeploy import config as cfg
from pgdeploy import pg_impl, ha_impl

from . import common

FORM = [
    {"key": "pg_version", "label": "PG 版本", "type": "text", "default": "16.16",
     "placeholder": "16.16", "summary": True},
    {"key": "pg_port", "label": "PG 端口", "type": "number", "default": 5785,
     "watch": True, "summary": True, "port": True},
    {"key": "pg_pass", "label": "postgres 密码", "type": "password", "required": True,
     "placeholder": "系统用户与数据库密码"},
    {"key": "pg_base_path", "label": "安装基础目录", "type": "text", "default": "/pgdb",
     "placeholder": "/pgdb", "watch": True, "summary": True},
    {"key": "replicator_user", "label": "复制用户名", "type": "text", "default": "replicator",
     "show_if": ["master_slave", "ha"], "watch": True},
    {"key": "replicator_pass", "label": "复制用户密码", "type": "password", "required": True,
     "show_if": ["master_slave", "ha"]},
    {"key": "cluster_scope", "label": "集群名称", "type": "text", "default": "pg-ha-cluster",
     "show_if": ["ha"]},
    {"key": "etcd_version", "label": "etcd 版本", "type": "text", "default": "3.5.12",
     "show_if": ["ha"]},
    # ---- 连接池（可选，默认关闭 = 原安装行为零变化）----
    {"key": "pool_enabled", "label": "启用连接池", "type": "select",
     "options": ["否", "是"], "default": "否", "watch": True, "summary": True,
     "hint": "默认关闭，保持原安装行为；开启后每台部署并启用独立连接池（PgCat/PgBouncer）"},
    # 显隐联动：pool_enabled="否"（默认）时以下全部隐藏；="是" 时按 pool_type 过滤。
    # 分类以 render_pgcat_toml / render_pgbouncer_ini / _resolve_pool_binary 真实读取的键为准。
    {"key": "pool_type", "label": "连接池类型", "type": "select",
     "options": ["pgcat", "pgbouncer"], "default": "pgcat", "watch": True,
     "show_if_param": {"pool_enabled": ["是"]}},
    # ---- 两种 pooler 通用 ----
    {"key": "pool_port", "label": "连接池监听端口", "type": "number", "default": 6432,
     "watch": True, "port": True, "show_if_param": {"pool_enabled": ["是"]}},
    {"key": "pool_mode", "label": "复用策略", "type": "select",
     "options": ["transaction", "session"], "default": "transaction",
     "show_if_param": {"pool_enabled": ["是"]},
     "hint": "transaction：事务结束即归还后端连接（高并发推荐）；session：客户端独占至断开"},
    {"key": "pool_auto_size", "label": "按CPU自动计算池大小", "type": "select",
     "options": ["否", "是"], "default": "否", "watch": True,
     "show_if_param": {"pool_enabled": ["是"]},
     "hint": "开启后部署时按目标机 nproc×2 且 < max_connections 逐机自动设置后端池大小（需目标机已启动 PG）；关闭则用下方手填值，探测失败亦自动回退手填值"},
    {"key": "pool_size", "label": "后端连接池大小", "type": "number", "default": 20,
     "show_if_param": {"pool_enabled": ["是"]},
     "hint": "PgCat pools.*.pool_size / PgBouncer default_pool_size；若上方“按CPU自动计算”为“是”，此值仅作探测失败时的回退"},
    {"key": "pool_connect_timeout", "label": "建连超时 (ms)", "type": "number", "default": 5000,
     "show_if_param": {"pool_enabled": ["是"]}},
    {"key": "pool_idle_timeout", "label": "空闲回收超时 (ms)", "type": "number", "default": 30000,
     "show_if_param": {"pool_enabled": ["是"]}},
    # ---- 仅 PgBouncer（render_pgbouncer_ini 专有映射）----
    {"key": "pool_min_size", "label": "最小空闲后端连接", "type": "number", "default": 0,
     "show_if_param": {"pool_enabled": ["是"], "pool_type": ["pgbouncer"]}},
    {"key": "pool_max_client", "label": "最大客户端连接", "type": "number", "default": 1000,
     "show_if_param": {"pool_enabled": ["是"], "pool_type": ["pgbouncer"]}},
    {"key": "pool_query_timeout", "label": "查询超时 (ms，0=不限)", "type": "number", "default": 0,
     "show_if_param": {"pool_enabled": ["是"], "pool_type": ["pgbouncer"]}},
    # ---- 仅 PgCat（render_pgcat_toml 专有映射 / _resolve_pool_binary 二进制来源）----
    {"key": "pool_default_role", "label": "默认路由角色", "type": "select",
     "options": ["primary", "replica"], "default": "primary",
     "show_if_param": {"pool_enabled": ["是"], "pool_type": ["pgcat"]}},
    {"key": "pool_ban_time", "label": "故障节点禁用时长 (s)", "type": "number", "default": 60,
     "show_if_param": {"pool_enabled": ["是"], "pool_type": ["pgcat"]}},
    {"key": "pool_package", "label": "PgCat 二进制（可选，留空自动探测 data/packages）",
     "short": "PgCat 二进制", "type": "file", "wide": True, "summary": True,
     "placeholder": "data/packages/pgcat-*-linux-musl",
     "show_if_param": {"pool_enabled": ["是"], "pool_type": ["pgcat"]},
     "hint": "PgCat 发布项无预构二进制，需预先上传/选择静态二进制（控制端路径，部署时上传目标机）；在线与离线模式均可指定，未找到时仅告警不阻断部署"},
    {"key": "pg_package", "label": "PG 源码包（可选，留空则在线自动下载）",
     "short": "PG 源码包", "type": "file", "online_only": True,
     "wide": True, "placeholder": "留空自动下载，或上传/选择本地包",
     "hint": "留空：部署时从 TUNA/华为云/官方多源自动下载（同版本缓存复用）；也可上传或选择已下载好的安装包，将自动上传到目标机"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/pg-offline-....tar.gz", "bundle_pick": True},
]
# 日志保留策略字段与新组件统一（默认 7 天/1024MB，可自定义；PG 无 log_dirs，不经 registry 注入）。
# PG 特殊：显式置于“启用连接池”之前（common.with_log_policy 默认插到首个 file 字段前，
# 会落在连接池区块中间），因此不走 with_log_policy，直接插入到 pool_enabled 前。
_lp_idx = next(i for i, f in enumerate(FORM) if f["key"] == "pool_enabled")
FORM = FORM[:_lp_idx] + [dict(f) for f in common.LOG_POLICY_FIELDS] + FORM[_lp_idx:]

# 离线包制作表单（与原 PG 离线包页字段一致）
BUNDLE_FORM = [
    {"key": "pg_version", "label": "PG 版本", "type": "text", "default": "16.16"},
    {"key": "etcd_version", "label": "etcd 版本", "type": "text", "default": "3.5.12"},
    {"key": "pg_package", "label": "本地 PG 源码包（可选，填写则不下载）", "type": "file"},
    {"key": "etcd_package", "label": "本地 etcd 包（可选）", "type": "file"},
]

MODES = {
    "single": {
        "label": "单机部署", "desc": "单节点 PG 源码编译安装，systemd 托管；多台则逐机独立部署",
        "hosts": {"min": 1, "max": 8}, "role": "single",
        "hint": "填写 1~8 台，每台部署独立单机实例", "add_label": "+ 添加机器",
        "stage_weights": engine.STAGE_WEIGHTS["single"],
    },
    "master_slave": {
        "label": "主从部署", "desc": "一主多从流复制，pg_basebackup 搭建从库",
        "hosts": {"min": 2, "max": 8}, "role": "master_slave",
        "hint": "第 1 台为主库，其余为从库", "add_label": "+ 添加从库",
        "stage_weights": engine.STAGE_WEIGHTS["master_slave"],
    },
    "ha": {
        "label": "HA 高可用", "desc": "Patroni + etcd + 同步复制，自动故障转移",
        "hosts": {"min": 3, "max": 3}, "role": "node",
        "hint": "填写 3 台，节点名可自定义", "node_name": True,
        "stage_weights": engine.STAGE_WEIGHTS["ha"],
    },
}


def preview(config, mode):
    """预览部署时实际生效的配置文件（与引擎同一渲染源，自 app.py 迁入）。"""
    if mode == "ha":
        files = [
            {"key": "patroni_params", "name": "PG 参数 → postgresql.conf",
             "content": ha_impl.render_patroni_params(
                 config["CLUSTER_NODES"], config.get("PG_ARCHIVE_PATH", "/pgdb/pg_archive"),
                 keep_days=config.get("LOG_KEEP_DAYS"), max_mb=config.get("LOG_MAX_MB")),
             "note": "合入 patroni.yml 的 bootstrap.dcs.postgresql.parameters，由 Patroni 统一下发写入各节点 postgresql.conf（直接改文件会被覆盖）"},
            {"key": "patroni_hba", "name": "访问规则 → pg_hba.conf",
             "content": ha_impl.render_patroni_hba(config.get("REPLICATOR_USER", "replicator")),
             "note": "合入 patroni.yml 的 postgresql.pg_hba，由 Patroni 写入各节点 pg_hba.conf；请勿删除复制规则"},
        ]
        files += _pool_preview(config)
        return files
    files = [
        {"key": "postgresql_conf", "name": "postgresql.conf · 调优段",
         "content": pg_impl.render_pg_conf(config, mode),
         "note": "部署时追加到 postgresql.conf 末尾，未列出参数保持 initdb 默认值"},
        {"key": "pg_hba_conf", "name": "pg_hba.conf · 追加规则",
         "content": pg_impl.render_pg_hba(config, mode),
         "note": "initdb 默认 local 规则保留；主从模式请勿删除复制规则"},
    ]
    if mode == "master_slave":
        files.append(
            {"key": "slave_auto_conf", "name": "从库 · 复制配置（自动生成）",
             "content": pg_impl.render_slave_conf(config),
             "note": "从库数据由 pg_basebackup 从主库复制；standby.signal 与 postgresql.auto.conf 标识从库身份，由引擎按表单参数自动生成，只读",
             "readonly": True})
    files += _pool_preview(config)
    return files


def _pool_preview(config):
    """启用连接池时追加 pooler 配置文件预览（只读，随部署生成）。"""
    if not config.get("POOL_ENABLED"):
        return []
    auto_note = ""
    if config.get("POOL_AUTO_SIZE"):
        extra = "且不超过 max_client_conn " if config.get("POOL_TYPE") == "pgbouncer" else ""
        auto_note = ("（已启用按CPU自动计算：pool_size 将在部署时按目标机 核数×2 且 "
                     f"< max_connections {extra}逐机独立计算，多机部署各节点按自身 CPU/上限"
                     "可能与本预览不同；此处展示为手填回退值）")
    if config.get("POOL_TYPE") == "pgbouncer":
        return [{"key": "pgbouncer_ini", "name": "pgbouncer.ini（只读）",
                 "content": pg_impl.render_pgbouncer_ini(config),
                 "note": "部署时逐机写入 {base}/pool/pgbouncer.ini 并启用 pgbouncer.service；后端地址由引擎按模式自动生成" + auto_note,
                 "readonly": True}]
    return [{"key": "pgcat_toml", "name": "pgcat.toml（只读）",
             "content": pg_impl.render_pgcat_toml(config),
             "note": "部署时逐机写入 {base}/pool/pgcat.toml 并启用 pgcat.service（需预置 PgCat 二进制）；后端地址由引擎按模式自动生成" + auto_note,
             "readonly": True}]


def build_config(mode, params):
    """单机多台：逐机构建单机 config（原 cfg.build_config 单机限 1 台，保持不变）。"""
    hosts = params.get("hosts") or []
    if mode == "single" and len(hosts) > 1:
        if len(hosts) > MODES["single"]["hosts"]["max"]:
            raise ValueError("单机模式最多 8 台机器")
        configs = [cfg.build_config(mode, {**params, "hosts": [h]}) for h in hosts]
        base = dict(configs[0])
        base["_MULTI_SINGLE"] = configs
        creds = {}
        for c in configs:
            creds.update(c.get("_HOST_CREDS", {}))
        base["_HOST_CREDS"] = creds
        return base
    return cfg.build_config(mode, params)


def _run_deploy(mode, config, ctx):
    if config.get("_MULTI_SINGLE"):
        return engine.run_deploy_multi_single(config, ctx)
    return engine.run_deploy(mode, config, ctx)


def _query_status(config):
    """单机多台：逐机查询后合并 nodes（各实例独立，无复制链路）。"""
    multi = config.get("_MULTI_SINGLE")
    if not multi:
        return pg_status.query_status(config)
    out = None
    for c in multi:
        st = pg_status.query_status(c)
        if out is None:
            out = st
        else:
            out["nodes"].extend(st["nodes"])
    return out


SPEC = {
    "key": "pg", "name": "PostgreSQL", "badge": "PG",
    "desc": "关系型数据库 · 单机 / 主从 / Patroni HA",
    "modes": MODES,
    "form": FORM,
    "bundle_form": BUNDLE_FORM,
    "build_config": build_config,
    # PG 的必填校验沿用原行为（build_config + 前端当步校验），服务端不新增拦截
    "validate_params": lambda mode, params: (True, ""),
    "validate_overrides": cfg.validate_overrides,
    "validate_package": cfg.validate_package,
    "preview": preview,
    "status": _query_status,
    "run_deploy": _run_deploy,
    "run_teardown": engine.run_teardown,
    "run_bundle": engine.run_bundle,
}


def register():
    from . import registry
    registry.register(SPEC)