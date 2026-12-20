# -*- coding: utf-8 -*-
"""pgdeploy Web 服务：REST + WebSocket 事件广播 + 单任务并发控制。

启动：python server/app.py  （默认 http://127.0.0.1:8765）
桌面壳 desktop.py 在后台线程复用同一 app。
"""
import asyncio
import hashlib
import json
import os
import re
import sys
import tarfile
import threading
import uuid
from collections import deque

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from pgdeploy import engine, status, __version__
from pgdeploy import config as cfg
from pgdeploy.context import DeployContext
from server import store
from server import aidbm_bridge as bridge
from deploykit import registry, register_all
from deploykit import systune

register_all()

DATA_ROOT = os.environ.get("PG_DEPLOY_DATA_DIR", os.path.join(ROOT, "data"))
LOG_DIR = os.path.join(DATA_ROOT, "logs")
BUNDLE_DIR = os.path.join(DATA_ROOT, "bundles")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

deploy_app = FastAPI(title="pgdeploy", version=__version__)


@deploy_app.middleware("http")
async def _no_cache(request, call_next):
    # 页面与静态资源强制协商缓存（etag/last-modified 仍生效），避免改版后浏览器沿用旧 bundle
    resp = await call_next(request)
    if request.url.path in ("/", "/deploy/") or "/static" in request.url.path:
        resp.headers["Cache-Control"] = "no-cache"
    return resp


# ============================================================
# 任务管理：单任务并发 + 线程执行 + WS 广播
# ============================================================
class TaskManager:
    def __init__(self):
        self.loop = None
        self.current = None          # 正在运行的 task_id
        self.tasks = {}              # task_id -> {ctx, thread, kind, mode, title, done}
        self.subs = {}               # task_id -> set[asyncio.Queue]

    def running(self):
        if self.current and self.current in self.tasks:
            t = self.tasks[self.current]
            if t["thread"].is_alive():
                return self.current
        return None

    def start(self, kind, mode, title, params, runner, component="pg", created_by=""):
        if self.running():
            raise HTTPException(409, "已有任务在执行，请等待完成或先取消")
        task_id = uuid.uuid4().hex[:12]
        ctx = DeployContext(task_id, mode, emit=self._emit, log_dir=LOG_DIR)
        store.create_task(task_id, kind, mode, title, params, component)
        rec = {"ctx": ctx, "kind": kind, "mode": mode, "title": title,
               "component": component, "done": {}, "created_by": created_by}
        self.tasks[task_id] = rec
        self.current = task_id

        def worker():
            ok = False
            try:
                ok = bool(runner(ctx))
            except Exception as e:
                rec["done"] = {"error": str(e)}
            finally:
                st = "success" if ok else ("cancelled" if ctx.cancelled else "failed")
                store.finish_task(task_id, st, rec["done"].get("error", ""),
                                  rec["done"].get("bundle", ""))
                if ok and kind == "bundle":
                    # 制包成功登记台账；登记失败仅告警不影响任务结果
                    try:
                        _register_bundle(task_id, component, rec["done"].get("bundle", ""),
                                         rec.get("created_by") or "local")
                    except Exception as e:
                        print(f"离线包台账登记失败（不影响制包结果）: {e}")
                if self.current == task_id:
                    self.current = None

        rec["thread"] = threading.Thread(target=worker, daemon=True, name=f"task-{task_id}")
        rec["thread"].start()
        return task_id

    def _emit(self, ev):
        rec = self.tasks.get(ev.get("task_id"))
        if rec is not None and ev.get("type") == "done":
            rec["done"] = ev
        if self.loop is None:
            return
        for q in list(self.subs.get(ev.get("task_id"), ())):
            try:
                self.loop.call_soon_threadsafe(q.put_nowait, ev)
            except RuntimeError:
                pass

    def cancel(self, task_id):
        rec = self.tasks.get(task_id)
        if not rec:
            raise HTTPException(404, "任务不存在")
        rec["ctx"].cancel()


mgr = TaskManager()


def _pager(page, page_size, max_size=100):
    """统一分页参数钳位：page 从 1 起，page_size 限 1~max_size。"""
    return max(1, int(page or 1)), max(1, min(int(page_size or 20), max_size))


def read_events(task_id, after=0, limit=500, before=0):
    """分页读取任务事件。

    - after>0：增量模式，取 seq>after 的最早 limit 条，has_more 表示还有后续；
    - after=0：取最新 limit 条（tail），has_earlier 表示前面还有更早日志；
    - before>0：取 seq<before 的最新 limit 条（向前翻页）。
    """
    path = os.path.join(LOG_DIR, f"{task_id}.jsonl")
    limit = max(1, min(int(limit or 500), 2000))
    total, matched = 0, 0
    tail = deque(maxlen=limit)   # tail/before：保留符合条件的最新 limit 条
    inc = []                     # after：最早优先
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                seq = ev.get("seq", 0)
                total += 1
                if after > 0:
                    if seq > after:
                        matched += 1
                        if len(inc) < limit:
                            inc.append(ev)
                elif before > 0:
                    if seq < before:
                        matched += 1
                        tail.append(ev)
                else:
                    matched += 1
                    tail.append(ev)
    if after > 0:
        return {"events": inc, "total": total,
                "has_more": matched > len(inc), "has_earlier": False}
    events = list(tail)
    return {"events": events, "total": total,
            "has_more": False, "has_earlier": matched > len(events)}


# ============================================================
# REST API
# ============================================================
@deploy_app.on_event("startup")
async def _startup():
    mgr.loop = asyncio.get_running_loop()
    store.init_db()


@deploy_app.get("/api/meta")
def api_meta():
    return {"version": __version__, "modes": cfg.MODES,
            "mode_defaults": cfg.MODE_DEFAULTS, "stage_weights": engine.STAGE_WEIGHTS,
            "components": registry.serialize()}


@deploy_app.post("/api/test-connection")
def api_test_connection(body: dict):
    ok, msg = status.test_connection(body.get("ip", ""), body.get("ssh_user", "root"),
                                     body.get("ssh_pass", ""), int(body.get("ssh_port") or 22))
    return {"ok": ok, "message": msg}


@deploy_app.post("/api/upload-package")
async def api_upload_package(request: Request, name: str = ""):
    """浏览器上传安装包（原始文件流，文件名走 query）→ 控制端 data/packages/。

    返回落盘路径供表单回填；与在线自动下载的缓存同目录，免 multipart 依赖。
    """
    fname = os.path.basename((name or "").replace("\\", "/")).strip()
    if not fname or fname in (".", ".."):
        raise HTTPException(400, "缺少文件名")
    pkg_dir = os.path.join(DATA_ROOT, "packages")
    os.makedirs(pkg_dir, exist_ok=True)
    dest = os.path.join(pkg_dir, fname)
    size = 0
    with open(dest, "wb") as f:
        async for chunk in request.stream():
            f.write(chunk)
            size += len(chunk)
    if not size:
        os.remove(dest)
        raise HTTPException(400, "上传文件为空")
    return {"path": os.path.abspath(dest), "name": fname,
            "size_mb": round(size / (1 << 20), 1)}


def _get_spec(component):
    spec = registry.get(component)
    if not spec:
        raise HTTPException(400, f"未知组件: {component}")
    return spec


@deploy_app.post("/api/test-db")
def api_test_db(body: dict):
    """外接数据库连接测试（组件声明 test_db 时可用，如 Nacos 的 MySQL/PG）。"""
    spec = _get_spec(body.get("component", "nacos"))
    fn = spec.get("test_db")
    if not fn:
        raise HTTPException(400, f"{spec['name']} 不支持数据库连接测试")
    ok, msg = fn(body)
    return {"ok": ok, "message": msg}


def _check_deploy_params(component, mode, params):
    """统一前置校验：组件分发 → 参数构建 → schema/override/安装包校验。"""
    spec = _get_spec(component)
    try:
        config = spec["build_config"](mode, params)
    except ValueError as e:
        raise HTTPException(400, str(e))
    ok, msg = spec["validate_params"](mode, params)
    if not ok:
        raise HTTPException(400, msg)
    ok, msg = spec["validate_overrides"](mode, params.get("conf_overrides") or {})
    if not ok:
        raise HTTPException(400, msg)
    if params.get("offline_bundle"):
        if not os.path.exists(params["offline_bundle"]):
            raise HTTPException(400, f"离线包不存在: {params['offline_bundle']}")
        # 完整性复核：重算哈希比对台账封存，被替换/修改的包不允许发起部署
        v = api_bundle_verify({"path": params["offline_bundle"]})
        if not v["ok"]:
            raise HTTPException(400, v["reason"])
    else:
        ok, msg = spec["validate_package"](config)
        if not ok:
            raise HTTPException(400, msg)
    return spec, config


def _title(component, mode, params):
    ips = [h.get("ip", "") for h in params.get("hosts", [])]
    off = "（离线）" if params.get("offline_bundle") else ""
    if component == "pg":   # PG 标题保持原样（历史任务/测试脚本兼容）
        names = {"single": "单机部署", "master_slave": "主从部署", "ha": "HA 部署"}
        return f"{names.get(mode, mode)}{off} {', '.join(ips)}"
    spec = _get_spec(component)
    label = spec["modes"].get(mode, {}).get("label", mode)
    return f"{spec['name']} {label}{off} {', '.join(ips)}"


@deploy_app.post("/api/deploy")
def api_deploy(body: dict):
    component = body.get("component", "pg")
    mode = body.get("mode", "single")
    params = body.get("params") or {}
    spec, config = _check_deploy_params(component, mode, params)
    task_id = mgr.start("deploy", mode, _title(component, mode, params), params,
                        lambda ctx: spec["run_deploy"](mode, config, ctx),
                        component=component)
    return {"task_id": task_id}


@deploy_app.post("/api/bundle")
def api_bundle(body: dict, request: Request):
    component = body.get("component", "pg")
    params = body.get("params") or {}
    spec = _get_spec(component)
    helper = params.get("helper") or {}
    # 未显式指定输出目录时落默认离线包路径（可在页面配置，持久化在 settings 表）
    params["output_dir"] = params.get("output_dir") or _bundle_dir()
    u = getattr(request.state, "user", None) or bridge.session_user(request.cookies.get("session"))
    created_by = (u or {}).get("username") or "local"
    if component == "pg":
        title = f"离线包制作 PG{params.get('pg_version', '16.16')} (辅助机 {helper.get('ip', '?')})"
        runner = lambda ctx: engine.run_bundle(params, ctx)
    else:
        run = spec.get("run_bundle")
        if not run:
            raise HTTPException(400, f"{spec['name']} 暂不支持离线包制作")
        title = f"离线包制作 {spec['name']} (辅助机 {helper.get('ip', '?')})"
        runner = lambda ctx: run(params, ctx)
    task_id = mgr.start("bundle", "bundle", title, params, runner, component=component,
                        created_by=created_by)
    return {"task_id": task_id}


def _teardown_config(hosts, component):
    if not hosts:
        raise HTTPException(400, "未填写目标机器")
    config = {"SSH_USER": hosts[0].get("ssh_user", "root"),
              "SSH_PASS": hosts[0].get("ssh_pass", ""),
              "SSH_PORT": int(hosts[0].get("ssh_port") or 22),
              "_HOST_CREDS": {h["ip"]: {"user": h.get("ssh_user", "root"),
                                        "pass": h.get("ssh_pass", ""),
                                        "port": int(h.get("ssh_port") or 22)} for h in hosts},
              "_TEARDOWN_HOSTS": [h["ip"] for h in hosts],
              "_MODE": "teardown", "_COMPONENT": component}
    if component != "pg":   # 通用卸载读小写键
        config["hosts"] = [h["ip"] for h in hosts]
        config["ssh_user"] = config["SSH_USER"]
        config["ssh_pass"] = config["SSH_PASS"]
        config["ssh_port"] = config["SSH_PORT"]
    return config


@deploy_app.post("/api/teardown")
def api_teardown(body: dict):
    rec = params = None
    if body.get("task_id"):
        rec = store.get_task(body["task_id"])
        params = store.get_params(body["task_id"])
        if not params or not rec:
            raise HTTPException(404, "任务不存在")
        hosts = params.get("hosts") or []
        component = rec.get("component") or "pg"
    else:
        hosts = body.get("hosts") or []
        component = body.get("component", "pg")
    spec = _get_spec(component)
    config = _teardown_config(hosts, component)
    if component != "pg" and rec and params:
        # 按原部署参数派生安装目录/版本等键，确保卸载定位到实际部署位置
        # （否则组件只能回退默认值，非默认版本/目录的部署会卸不干净）
        try:
            derived = spec["build_config"](rec["mode"], params)
        except Exception:
            derived = {}
        for k, v in derived.items():
            config.setdefault(k, v)
    title = f"卸载清理 {', '.join(h['ip'] for h in hosts)}"
    if component != "pg":
        title = f"{spec['name']} {title}"
    task_id = mgr.start("teardown", "teardown", title, {"hosts": hosts},
                        lambda ctx: spec["run_teardown"](config, ctx), component=component)
    return {"task_id": task_id}


@deploy_app.post("/api/tasks/{task_id}/cancel")
def api_cancel(task_id: str):
    mgr.cancel(task_id)
    return {"ok": True}


@deploy_app.post("/api/tasks/{task_id}/redeploy")
def api_redeploy(task_id: str):
    rec = store.get_task(task_id)
    if not rec or rec["kind"] != "deploy":
        raise HTTPException(400, "仅部署任务支持重部署")
    params = store.get_params(task_id)
    mode = rec["mode"]
    component = rec.get("component") or "pg"
    spec, config = _check_deploy_params(component, mode, params)
    new_id = mgr.start("deploy", mode, _title(component, mode, params) + "（重部署）", params,
                       lambda ctx: spec["run_deploy"](mode, config, ctx), component=component)
    return {"task_id": new_id}


@deploy_app.get("/api/tasks")
def api_tasks(page: int = 1, page_size: int = 20, kind: str = ""):
    page, page_size = _pager(page, page_size)
    tasks, total = store.list_tasks(page, page_size, kind or None)
    return {"tasks": tasks, "total": total, "page": page, "page_size": page_size,
            "running": mgr.running()}


@deploy_app.get("/api/tasks/{task_id}")
def api_task(task_id: str):
    rec = store.get_task(task_id)
    if not rec:
        raise HTTPException(404, "任务不存在")
    # 预计耗时（分钟）：进度页签展示预计完成时刻/剩余时间
    params = rec.get("params") or {}
    rec["eta_minutes"] = registry.estimate_minutes(
        rec.get("component") or "pg", rec.get("mode") or "single",
        len(params.get("hosts") or []), offline=bool(params.get("offline_bundle")))
    return rec


@deploy_app.get("/api/tasks/{task_id}/events")
def api_events(task_id: str, after: int = 0, limit: int = 500, before: int = 0):
    return read_events(task_id, after, limit, before)


@deploy_app.post("/api/status")
def api_status(body: dict):
    if body.get("task_id"):
        params = store.get_params(body["task_id"])
        rec = store.get_task(body["task_id"])
        if not params or not rec:
            raise HTTPException(404, "任务不存在")
        mode = rec["mode"]
        component = rec.get("component") or "pg"
    else:
        mode = body.get("mode", "single")
        params = body.get("params") or {}
        component = body.get("component", "pg")
    spec = _get_spec(component)
    config = spec["build_config"](mode, params)
    return spec["status"](config)


@deploy_app.post("/api/config-preview")
def api_config_preview(body: dict):
    """预览部署时实际生效的配置文件（与引擎同一渲染源）。"""
    component = body.get("component", "pg")
    mode = body.get("mode", "single")
    params = dict(body.get("params") or {})
    # 预览不依赖 SSH 凭据：未填字段用占位值补齐
    hosts = [dict(h) for h in (params.get("hosts") or [{"ip": "127.0.0.1"}])]
    for h in hosts:
        h.setdefault("ip", "127.0.0.1")
        h.setdefault("ssh_user", "root")
        if not h.get("ssh_pass"):
            h["ssh_pass"] = "-"
    params["hosts"] = hosts
    spec = _get_spec(component)
    if component == "pg":
        if mode != "single" and not params.get("replicator_pass"):
            params["replicator_pass"] = "-"
    else:
        for f in spec.get("form", []):
            # 仅必填密码补占位；可选密码（如 chroma_token）留空即真实语义（无鉴权）
            if f.get("type") == "password" and f.get("required") and not params.get(f["key"]):
                params[f["key"]] = "-"
    try:
        config = spec["build_config"](mode, params)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"files": spec["preview"](config, mode)}


# ============================================================
# 系统调优（sysctl-tune.sh 场景化内核调优：预演/执行/备份/回滚）
# ============================================================
def _systune_check(body, need_confirm=True, need_scenario=True):
    """统一前置校验：主机/场景/选项合法性；高风险开关需显式二次确认。"""
    params = body.get("params") or body
    try:
        config = systune.build_config(params)
        scenario = params.get("scenario", "")
        opts = dict(params.get("options") or {})
        if need_scenario:
            systune.build_args(scenario, opts)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if need_confirm and any(opts.get(k) for k in systune.HIGH_RISK) and not body.get("confirmed"):
        raise HTTPException(400, "已开启高风险选项（tmpfs 挂载/服务瘦身/I/O 与 CPU 调频），需二次确认后执行")
    # 自定义覆盖：字符/类型/依赖校验（非法输入预览也拦）；高风险键改动需二次确认
    ov = opts.get("overrides") or {}
    dl = opts.get("deletes") or []
    if ov or dl:
        vr = systune.validate_overrides(body.get("recommend") or {}, body.get("nofile") or 0,
                                        ov, dl, scenario)
        if not vr["ok"]:
            raise HTTPException(400, "；".join(vr["errors"]))
        if need_confirm and vr["risk"] and not body.get("confirmed_risk"):
            raise HTTPException(400, "修改了高风险参数（" + ", ".join(x["key"] for x in vr["risk"])
                                + "），需二次确认后执行")
        opts["confirmed_risk"] = bool(body.get("confirmed_risk"))
    config["scenario"] = scenario
    config["options"] = opts
    return params, config


@deploy_app.get("/api/systune/scenarios")
def api_systune_scenarios():
    return {"scenarios": systune.SCENARIOS, "recommend": systune.RECOMMEND,
            "high_risk": list(systune.HIGH_RISK), "backup_root": systune.BACKUP_ROOT,
            "param_notes": systune.PARAM_NOTES, "param_rules": systune.PARAM_RULES,
            "param_risk": systune.PARAM_RISK, "param_groups": systune.PARAM_GROUPS}


@deploy_app.post("/api/systune/validate-overrides")
def api_systune_validate_overrides(body: dict):
    """自定义覆盖纯校验（无 SSH）：编辑时实时反馈；run 任务内以权威推荐值复核。"""
    return systune.validate_overrides(body.get("recommend") or {}, body.get("nofile") or 0,
                                      body.get("overrides") or {}, body.get("deletes") or [],
                                      body.get("scenario") or "")


@deploy_app.post("/api/systune/dry-run")
def api_systune_dry_run(body: dict):
    """预演：逐机 --dry-run，返回将发生的变更清单（不落盘、不生效）。"""
    params, _ = _systune_check(body, need_confirm=False)
    return systune.dry_run(params)


@deploy_app.post("/api/systune/run")
def api_systune_run(body: dict):
    params, config = _systune_check(body)
    ips = ", ".join(config["hosts"])
    title = f"系统调优 {config['scenario']} {ips}"
    task_id = mgr.start("tune", "tune", title, params,
                        lambda ctx: systune.run_tune(config, ctx), component="systune")
    return {"task_id": task_id}


@deploy_app.post("/api/systune/backups")
def api_systune_backups(body: dict):
    """列出目标机历史备份目录（时间戳_场景）；仅用首台主机凭据。"""
    try:
        return systune.list_backups(body.get("params") or body)
    except ValueError as e:
        raise HTTPException(400, str(e))


@deploy_app.post("/api/systune/rollback")
def api_systune_rollback(body: dict):
    params, config = _systune_check(body, need_confirm=False, need_scenario=False)
    rollback_dir = (body.get("dir") or "").strip()
    # 只允许回滚脚本备份根下的目录，拒绝任意路径注入
    if not re.fullmatch(re.escape(systune.BACKUP_ROOT) + r"/\d{14}_[a-z0-9]+", rollback_dir):
        raise HTTPException(400, f"备份目录非法：应为 {systune.BACKUP_ROOT}/时间戳_场景")
    config["rollback_dir"] = rollback_dir
    ips = ", ".join(config["hosts"])
    title = f"调优回滚 {os.path.basename(rollback_dir)} {ips}"
    task_id = mgr.start("tune", "rollback", title,
                        {"hosts": params.get("hosts"), "dir": rollback_dir},
                        lambda ctx: systune.run_rollback(config, ctx), component="systune")
    return {"task_id": task_id}


# ============================================================
# 离线包台账：默认保存路径配置 / 制包登记 / 历史回填 / 列表查询
# ============================================================
def _bundle_dir():
    """当前默认离线包目录：settings.bundle_dir 优先，缺省出厂 data/bundles。"""
    return store.get_setting("bundle_dir") or BUNDLE_DIR


def _read_manifest(path):
    """读包内 manifest.json（损坏/缺失返回空 dict，不阻断调用方）。"""
    try:
        with tarfile.open(path, "r:gz") as tf:
            return json.load(tf.extractfile("manifest.json"))
    except Exception:
        return {}


def _register_bundle(task_id, component, path, created_by):
    """制包成功后登记台账：所属应用/版本取自包内 manifest，大小取磁盘实际值。"""
    if not path or not os.path.exists(path):
        return
    mf = _read_manifest(path)
    comp = mf.get("component") or component
    ver = mf.get(f"{comp}_version") or mf.get("pg_version") or ""
    store.add_bundle(task_id, task_id, comp, ver, os.path.basename(path),
                     os.path.abspath(path), os.path.getsize(path), created_by)


@deploy_app.get("/api/bundle-dir")
def api_bundle_dir_get():
    cur = _bundle_dir()
    return {"path": cur, "default": BUNDLE_DIR, "is_default": cur == BUNDLE_DIR}


@deploy_app.post("/api/bundle-dir")
def api_bundle_dir_set(body: dict):
    path = (body.get("path") or "").strip()
    if path:
        if not os.path.isabs(path):
            raise HTTPException(400, "默认离线包路径必须是绝对路径")
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as e:
            raise HTTPException(400, f"目录不可用: {e}")
    # 空串 = 恢复出厂默认；切换只影响新包落点，台账存绝对路径旧记录仍可查
    store.set_setting("bundle_dir", path)
    return api_bundle_dir_get()


def _backfill_bundles():
    """惰性回填：出厂默认目录 + 当前默认目录中未登记的历史包补入台账。"""
    known = store.bundle_paths()
    for d in {BUNDLE_DIR, _bundle_dir()}:
        if not os.path.isdir(d):
            continue
        for f in sorted(os.listdir(d)):
            p = os.path.join(d, f)
            if not f.endswith(".tar.gz") or not os.path.isfile(p) \
                    or os.path.abspath(p) in known:
                continue
            mf = _read_manifest(p)
            comp = mf.get("component") or ("pg" if f.startswith("pg-offline") else "")
            ver = mf.get(f"{comp}_version") or mf.get("pg_version") or ""
            bid = "hist-" + hashlib.sha1(os.path.abspath(p).encode("utf-8")).hexdigest()[:12]
            store.add_bundle(bid, "", comp, ver, f, os.path.abspath(p),
                             os.path.getsize(p), "(历史导入)", mf.get("created_at", ""))


@deploy_app.get("/api/bundles")
def api_bundles(page: int = 1, page_size: int = 20, component: str = ""):
    page, page_size = _pager(page, page_size)
    _backfill_bundles()
    rows, total = store.list_bundles(page, page_size, component or None)
    for r in rows:
        r["size_mb"] = round((r.get("size_bytes") or 0) / 1048576, 1)
        r["exists"] = os.path.exists(r["path"])
        # 解封台账哈希供展示/过滤；解密失败 = 封存记录被篡改，下拉剔除
        try:
            r["sha256"] = store.open_bundle_hash(r) if r.get("sha256_enc") else ""
            r["record_ok"] = True
        except Exception:
            r["sha256"], r["record_ok"] = "", False
    return {"bundles": rows, "total": total, "page": page, "page_size": page_size,
            "bundle_dir": _bundle_dir()}


@deploy_app.post("/api/bundles/verify")
def api_bundle_verify(body: dict):
    """选择/提交时完整性校验：重算文件 SHA-256 比对台账加密封存。

    历史未封存行首次校验时惰性补封；非台账路径不拦（提交时仍存在性校验兜底）。
    """
    path = os.path.abspath((body.get("path") or "").strip())
    row = store.bundle_by_path(path)
    if not row:
        return {"ok": True, "sha256": "", "sealed": False}
    if not os.path.exists(path):
        return {"ok": False, "reason": f"离线包不存在: {path}"}
    if not row.get("sha256_enc"):
        store.seal_bundle(row["id"], store.file_sha256(path))
        row = store.bundle_by_path(path)
    try:
        expect = store.open_bundle_hash(row)
    except Exception:
        return {"ok": False, "reason": "台账记录封存校验失败（加密记录可能被篡改）"}
    digest = store.file_sha256(path)
    if digest != expect:
        return {"ok": False, "reason": "离线包哈希不符（文件可能被替换或修改）", "sha256": digest}
    return {"ok": True, "sha256": digest, "sealed": True}


@deploy_app.get("/api/fs")
def api_fs(path: str = "", page: int = 1, page_size: int = 50):
    """控制端本地目录浏览（选择安装包用）；path 为空时返回盘符/根列表。分页返回。"""
    page, page_size = _pager(page, page_size, max_size=200)
    if not path:
        if os.name == "nt":
            import string
            entries = [{"name": f"{c}:", "path": f"{c}:\\", "dir": True, "size_mb": 0}
                       for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")]
        else:
            entries = [{"name": "/", "path": "/", "dir": True, "size_mb": 0}]
        return {"path": "", "parent": None, "entries": entries, "total": len(entries),
                "page": 1, "page_size": page_size}
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        raise HTTPException(400, f"目录不存在: {path}")
    parent = os.path.dirname(path)
    if parent == path:      # 盘符根 → 回到盘符列表
        parent = ""
    try:
        names = sorted(os.listdir(path), key=str.lower)
    except PermissionError:
        raise HTTPException(403, "无权限访问该目录")
    entries = []
    for name in names:
        full = os.path.join(path, name)
        try:
            is_dir = os.path.isdir(full)
            size = 0 if is_dir else os.path.getsize(full)
        except OSError:
            continue
        entries.append({"name": name, "path": full, "dir": is_dir,
                        "size_mb": round(size / 1048576, 1)})
    entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
    total = len(entries)
    start = (page - 1) * page_size
    return {"path": path, "parent": parent, "entries": entries[start:start + page_size],
            "total": total, "page": page, "page_size": page_size}


# ============================================================
# WebSocket：断线重连按 seq 补发
# ============================================================
@deploy_app.websocket("/ws/tasks/{task_id}")
async def ws_task(ws: WebSocket, task_id: str, after: int = 0):
    await ws.accept()
    # 统一登录：WS 不经 HTTP 中间件，端点内自验（accept 后 close 才能送达 4401 码）
    if bridge.ws_user(ws) is None:
        await ws.close(code=4401)
        return
    q: asyncio.Queue = asyncio.Queue()
    mgr.subs.setdefault(task_id, set()).add(q)
    last = after
    try:
        # 历史事件分批补发（after=0 取最新一批，after>0 增量逐批），避免一次性读全量
        while True:
            batch = read_events(task_id, last, limit=500)
            for ev in batch["events"]:
                await ws.send_json(ev)
                last = max(last, ev.get("seq", 0))
            if not batch["has_more"]:
                break
        while True:
            ev = await q.get()
            if ev.get("seq", 0) > last:
                last = ev["seq"]
                await ws.send_json(ev)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        mgr.subs.get(task_id, set()).discard(q)


# ============================================================
# 静态页面
# ============================================================
deploy_app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@deploy_app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@deploy_app.get("/favicon.ico")
def favicon():
    return FileResponse(os.path.join(STATIC_DIR, "favicon.ico"))


def build_app():
    """合并入口：/deploy 部署子应用 + 根路径 AIDBM（WSGI 桥接）。

    注意：Starlette 挂载子应用的 lifespan 不传播——deploy_app 的 startup
    （mgr.loop/store.init_db）必须在主应用再注册一次，否则 WS 广播失效。
    """
    bridge.prepare_env(DATA_ROOT)
    flask_app = bridge.init_aidbm()
    bridge.start_background()
    from a2wsgi import WSGIMiddleware
    main = FastAPI(title="pgdeploy+aidbm", version=__version__)
    main.add_middleware(bridge.make_login_next_middleware())
    main.add_middleware(bridge.make_nav_middleware())
    main.add_middleware(bridge.make_auth_middleware())
    main.mount("/deploy", deploy_app)
    main.mount("/", WSGIMiddleware(flask_app))

    @main.on_event("startup")
    async def _startup_main():
        mgr.loop = asyncio.get_running_loop()
        store.init_db()

    @main.on_event("shutdown")
    async def _shutdown_main():
        bridge.shutdown_background()

    return main


if __name__ == "__main__":
    application = build_app()
    host = os.environ.get("PG_DEPLOY_HOST", "127.0.0.1")
    port = int(os.environ.get("WEB_PORT") or os.environ.get("PG_DEPLOY_PORT", "8765"))
    print(f"备份灾备平台: http://{host}:{port}/   组件部署平台: http://{host}:{port}/deploy/")
    uvicorn.run(application, host=host, port=port, log_level="warning")