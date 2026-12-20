# -*- coding: utf-8 -*-
"""组件注册表：ComponentSpec 的注册/查询/序列化。

ComponentSpec 为 dict，约定字段：
  key/name/badge/desc       组件标识与展示信息
  modes                     {mode: {label, desc, hosts:{min,max}, role, hint,
                            node_name?, add_label?, stage_weights, deploy(config)}}
                            role: single/master_slave/node（决定机器角色与 IP 语义）
  form                      表单 schema 列表，字段见 common.base_config 注释
  build_config(mode, params) -> config
  validate_params(mode, params) -> (ok, msg)
  validate_overrides(mode, overrides) -> (ok, msg)
  validate_package(config) -> (ok, msg)     在线模式安装包校验
  preview(config, mode) -> files            配置预览（与部署同一渲染源）
  status(config) -> dict                    状态查询
  run_deploy(mode, config, ctx) -> bool     任务线程内执行
  run_teardown(config, ctx) -> bool
  run_bundle(params, ctx) -> bool           可选，离线包制作
  conf_rules                {key: {eof, modes?, readonly?, validator?}} override 校验规则
  teardown                  {units, dirs, users, ports, files?, extra_cmd?}
  log_dirs(config) -> [dir]                 日志清理目录（可选）
  script_dir(config) -> dir                 清理脚本存放目录（可选）
  offline_prepare(config, ctx) -> bool      可选，离线环境准备
"""

_SPECS = {}

# 模式元数据中可序列化给前端的字段（其余为服务端 callable）
_MODE_UI_FIELDS = ("label", "desc", "hosts", "role", "hint", "node_name", "add_label")

# 各组件模式基准预计耗时（分钟，在线、最小机器数）：编译类含下载/编译，
# 二进制类仅下载/解压；集群模式按逐机串行编排估。机器数放大/离线打折见 estimate_minutes
ETA_MINUTES = {
    "pg": {"single": 8, "master_slave": 15, "ha": 20},
    "nginx": {"single": 5},
    "redis": {"single": 5, "master_slave": 10},
    "minio": {"single": 3, "distributed": 8},
    "mysql": {"single": 8, "master_slave": 15, "mgr": 20},
    "kafka": {"single": 5, "cluster": 10},
    "nacos": {"single": 4, "cluster": 8},
    "jdk": {"single": 2},
    "mongodb": {"single": 5, "replica": 10},
    "elasticsearch": {"single": 5, "cluster": 10},
    "mariadb": {"single": 6, "galeram": 12},
    "opengauss": {"single": 10},
    "oceanbase": {"single": 15},
    "neo4j": {"single": 5},
    "chroma": {"single": 4},
    "qdrant": {"single": 3},
    "kubernetes": {"kubeadm": 15, "kubeadm_ha": 25},
    "clickhouse": {"single": 5, "cluster": 10},
    "rocketmq": {"single": 5, "cluster": 10},
    "systune": {"tune": 2, "rollback": 1},
}
# 制包/卸载任务与未声明模式的兼底估算
ETA_FALLBACK = {"bundle": 15, "teardown": 5}


def estimate_minutes(component, mode, hosts=1, offline=False):
    """预计耗时（分钟）：基准按机器数线性放大（首台全量 + 其余增量），离线免下载打 6 折。

    与前端向导确认步同一公式；hosts 传目标机台数（不足最小台数按最小台数计）。
    """
    spec = _SPECS.get(component) or {}
    mv = (spec.get("modes") or {}).get(mode) or {}
    base = mv.get("eta_minutes") or ETA_MINUTES.get(component, {}).get(mode) \
        or ETA_FALLBACK.get(mode, 10)
    min_h = max(1, int((mv.get("hosts") or {}).get("min", 1)))
    n = max(min_h, int(hosts or min_h))
    est = base * (0.4 + 0.6 * n / min_h)
    if offline:
        est *= 0.6
    return max(1, round(est))


def register(spec):
    key = spec["key"]
    if key in _SPECS:
        if _SPECS[key] is spec:   # 同一 spec 重复注册（模块重导入）幂等跳过
            return
        raise ValueError(f"组件重复注册: {key}")
    # 声明了日志目录的组件统一注入日志保留策略字段（默认 7 天/1024MB，可自定义）
    if spec.get("log_dirs"):
        from .common import with_log_policy
        spec["form"] = with_log_policy(spec.get("form", []))
    _SPECS[key] = spec


def get(key):
    return _SPECS.get(key)


def all_specs():
    return list(_SPECS.values())


def serialize():
    """/api/meta 用：剥离 callable，仅保留前端需要的元数据。"""
    out = []
    for spec in _SPECS.values():
        modes = {}
        for mk, mv in spec["modes"].items():
            modes[mk] = {k: mv[k] for k in _MODE_UI_FIELDS if k in mv}
            modes[mk]["eta_minutes"] = mv.get("eta_minutes") \
                or ETA_MINUTES.get(spec["key"], {}).get(mk, 10)
        out.append({"key": spec["key"], "name": spec["name"],
                    "badge": spec.get("badge", spec["key"][:2].upper()),
                    "desc": spec.get("desc", ""),
                    "modes": modes, "form": spec.get("form", []),
                    "bundle_form": spec.get("bundle_form", []),
                    "has_bundle": bool(spec.get("run_bundle"))})
    return out