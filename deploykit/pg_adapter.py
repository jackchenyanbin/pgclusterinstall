# -*- coding: utf-8 -*-
"""PG 适配器：把已验证的 pgdeploy 实现包装为 ComponentSpec。

pgdeploy 内部代码零改动；本模块只做委托与元数据声明。
preview 逻辑自 server/app.py 原样迁入（输出保持逐字节一致）。
"""
from pgdeploy import engine, status as pg_status
from pgdeploy import config as cfg
from pgdeploy import pg_impl, ha_impl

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
    {"key": "pg_package", "label": "PG 源码包（可选，留空则在线自动下载）",
     "short": "PG 源码包", "type": "file", "online_only": True,
     "wide": True, "placeholder": "留空自动下载，或上传/选择本地包",
     "hint": "留空：部署时从 TUNA/华为云/官方多源自动下载（同版本缓存复用）；也可上传或选择已下载好的安装包，将自动上传到目标机"},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/pg-offline-....tar.gz", "bundle_pick": True},
]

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
        return [
            {"key": "patroni_params", "name": "PG 参数 → postgresql.conf",
             "content": ha_impl.render_patroni_params(
                 config["CLUSTER_NODES"], config.get("PG_ARCHIVE_PATH", "/pgdb/pg_archive")),
             "note": "合入 patroni.yml 的 bootstrap.dcs.postgresql.parameters，由 Patroni 统一下发写入各节点 postgresql.conf（直接改文件会被覆盖）"},
            {"key": "patroni_hba", "name": "访问规则 → pg_hba.conf",
             "content": ha_impl.render_patroni_hba(config.get("REPLICATOR_USER", "replicator")),
             "note": "合入 patroni.yml 的 postgresql.pg_hba，由 Patroni 写入各节点 pg_hba.conf；请勿删除复制规则"},
        ]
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
    return files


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