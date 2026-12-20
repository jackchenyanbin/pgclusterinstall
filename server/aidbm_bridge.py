# -*- coding: utf-8 -*-
"""AIDBM 桥接层：部署侧与备份侧（aidbm/ subtree，本地零改动）的唯一桥接点。

- prepare_env: AIDBM 数据目录重定向到 data/aidbm/*（必须先于 import aidbm.config）
- init_aidbm: sys.path + 单实例锁 + create_app（锁先于调度器，复刻 run.py 顺序，
  防「HTTP 与实时守护分裂」双进程事故）
- start_background / shutdown_background: 调度器 / 摆渡收件箱 / 卷级保护
"""
import atexit
import logging
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AIDBM_DIR = os.path.join(ROOT, "aidbm")

_flask_app = None
_serializer = None
_max_age = None
_cookie_name = "session"


def prepare_env(data_root):
    """setdefault 语义：进程已有环境变量优先（保留 AIDBM 全部原生配置旋钮）。"""
    base = os.path.join(data_root, "aidbm")
    os.environ.setdefault("INSTANCE_DIR", os.path.join(base, "instance"))
    os.environ.setdefault("BACKUP_ROOT", os.path.join(base, "backups"))
    os.environ.setdefault("LOG_DIR", os.path.join(base, "logs"))
    os.environ.setdefault("WEB_PORT", "8765")


def _acquire_lock():
    """复刻 aidbm/run.py._acquire_app_lock：flock 单实例锁，非 POSIX 跳过。"""
    try:
        import fcntl
    except ImportError:
        return True
    import config as aidbm_config
    inst = getattr(aidbm_config, "INSTANCE_DIR", None)
    try:
        os.makedirs(str(inst), exist_ok=True)
        fd = os.open(os.path.join(str(inst), "app.lock"), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return None
        os.ftruncate(fd, 0)
        os.write(fd, ("%s\n" % os.getpid()).encode("utf-8"))
        return fd
    except OSError:
        return True


def init_aidbm():
    """引导 AIDBM Flask app（幂等）。失败如实抛错，不静默降级。"""
    global _flask_app
    if _flask_app is not None:
        return _flask_app
    if AIDBM_DIR not in sys.path:
        sys.path.insert(0, AIDBM_DIR)
    if _acquire_lock() is None:
        raise RuntimeError("已有 AIDBM 实例在运行（instance/app.lock 被占用），本进程退出")
    from app import create_app  # aidbm/app.py（sys.path 已指向 aidbm/）
    _flask_app = create_app()
    # 上游懒建表补齐：ai_backup_records 仅在 AI 保护首次使用时创建，而
    # records_union._from_ai() 无条件查它——新库未用过 AI 保护时备份记录页 500。
    # 启动时幂等预建（CREATE TABLE IF NOT EXISTS），不改 aidbm/ 源码。
    try:
        from core import ai_protection
        ai_protection.init_schema()
    except Exception as e:
        logging.getLogger("aidbm.bridge").warning("AI 保护表预建失败: %s", e)
    # 上游缺陷：delete_task 级联删备份/恢复记录，却不清站内通知——残留的
    # 「备份成功」通知点进去是空记录页（2026-12-13 用户实测）。桥接层包装
    # 补级联清理，不改 aidbm/ 源码；清理失败只告警，不影响删任务主流程。
    try:
        from core import models as _models, db as _adb
        _orig_delete_task = _models.delete_task

        def _delete_task_clean_notifications(task_id):
            _log = logging.getLogger("aidbm.bridge")
            rec_ids, rst_ids = [], []
            try:
                rec_ids = [r["id"] for r in _adb.query(
                    "SELECT id FROM backup_records WHERE task_id=?", (task_id,))]
            except Exception:
                pass
            try:
                rst_ids = [r["id"] for r in _adb.query(
                    "SELECT id FROM restore_records WHERE task_id=?", (task_id,))]
            except Exception:
                pass
            ok = _orig_delete_task(task_id)
            if ok and (rec_ids or rst_ids):
                try:
                    from core import notifications as _notif
                    _notif._ensure_table()
                    for _rid in rec_ids:
                        _adb.execute("DELETE FROM notifications "
                                     "WHERE ref_type='backup_record' AND ref_id=?",
                                     (_rid,))
                    for _rid in rst_ids:
                        _adb.execute("DELETE FROM notifications "
                                     "WHERE ref_type='restore_record' AND ref_id=?",
                                     (_rid,))
                except Exception as _ne:
                    _log.warning("级联清理通知失败（不影响删任务）: %s", _ne)
            return ok

        _models.delete_task = _delete_task_clean_notifications
    except Exception as e:
        logging.getLogger("aidbm.bridge").warning("delete_task 通知清理注入失败: %s", e)
    global _serializer, _max_age, _cookie_name
    from flask.sessions import SecureCookieSessionInterface
    _serializer = SecureCookieSessionInterface().get_signing_serializer(_flask_app)
    _max_age = int(_flask_app.permanent_session_lifetime.total_seconds())
    _cookie_name = _flask_app.config.get("SESSION_COOKIE_NAME", "session")
    return _flask_app


def start_background():
    """与 run.py 同语义：调度器必起，其余逐项容错（失败告警不阻断）。"""
    log = logging.getLogger("aidbm.bridge")
    from core import scheduler
    scheduler.start_scheduler()
    try:
        from core import ferry_inbox
        ferry_inbox.start_bg_worker()
    except Exception as e:
        log.warning("摆渡收件箱启动失败: %s", e)
    try:
        from core import volume_cdp
        r = volume_cdp.resume_all()
        if r.get("resumed") or r.get("failed"):
            log.info("卷级持续保护恢复: %s", r)
        atexit.register(volume_cdp.stop_all)
    except Exception as e:
        log.warning("卷级持续保护恢复失败: %s", e)


def shutdown_background():
    try:
        from core import scheduler
        scheduler.stop_scheduler()
    except Exception:
        pass
    try:
        from core import volume_cdp
        volume_cdp.stop_all()
    except Exception:
        pass


def session_user(cookie_value):
    """验票：复用 Flask 官方 session 签名器（零自研密码学），返回 {username, role} 或 None。"""
    if not cookie_value or _serializer is None:
        return None
    try:
        data = _serializer.loads(cookie_value, max_age=_max_age) or {}
    except Exception:
        return None
    u = data.get("user")
    if isinstance(u, dict) and u.get("username"):
        return {"username": u["username"], "role": u.get("role") or "admin"}
    if isinstance(u, str) and u:      # 旧版字符串 session（AIDBM 自身兼容语义）
        return {"username": u, "role": "admin"}
    return None


def ws_user(ws):
    return session_user(ws.cookies.get(_cookie_name))


def make_auth_middleware():
    """/deploy 统一登录：HTML 302 登录页（next 回跳）/ API 401 / viewer 只读 / 写操作同源校验。"""
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse, RedirectResponse

    class AuthMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            path = request.url.path
            if (not path.startswith("/deploy") or path.startswith("/deploy/static/")
                    or path == "/deploy/favicon.ico"):
                return await call_next(request)
            user = session_user(request.cookies.get(_cookie_name))
            if user is None:
                if "text/html" in (request.headers.get("accept") or ""):
                    return RedirectResponse("/login?next=/deploy/", status_code=302)
                return JSONResponse({"detail": "未登录"}, status_code=401)
            if user["role"] == "viewer" and request.method not in ("GET", "HEAD", "OPTIONS"):
                return JSONResponse({"detail": "只读角色禁止写操作"}, status_code=403)
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                origin = request.headers.get("origin") or request.headers.get("referer") or ""
                base = str(request.base_url).rstrip("/")  # base_url 带尾斜杠而 Origin 头不带
                if origin and not (origin == base or origin.startswith(base + "/")):
                    return JSONResponse({"detail": "跨源请求被拒绝"}, status_code=403)
            request.state.user = user
            return await call_next(request)

    return AuthMiddleware


NAV_SCRIPT = (
    '<script id="pgdeploy-nav">(function(){'
    'if(document.getElementById("pgdeploy-nav-fab"))return;'
    'var a=document.createElement("a");a.id="pgdeploy-nav-fab";a.href="/deploy/";'
    'a.textContent="\u29c9 组件部署";'
    'a.style.cssText="position:fixed;right:18px;bottom:18px;z-index:9999;'
    'padding:8px 16px;border-radius:20px;background:#0D9488;color:#fff;'
    'font:13px/1.4 system-ui,sans-serif;text-decoration:none;opacity:.75;'
    'box-shadow:0 2px 8px rgba(0,0,0,.25);transition:opacity .2s";'
    'a.onmouseenter=function(){a.style.opacity="1"};'
    'a.onmouseleave=function(){a.style.opacity=".75"};'
    'document.body.appendChild(a);})();</script>'
)

# 上游缺陷：通知链接 /records?record_id=N，但记录页 loadRecords 不识别该参数，
# 点通知只开全量列表不定位目标记录；记录已删时更是毫无提示。桥接层向记录页
# 注入深链脚本：存活→按任务筛选定位并高亮滚动；404→明示「记录已删除」。
RECORD_DEEPLINK_SCRIPT = (
    '<script id="pgdeploy-record-deeplink">(function(){'
    'var rid=new URLSearchParams(location.search).get("record_id");'
    'if(!rid||!document.getElementById("recordTable"))return;'
    'function bar(msg,warn){var d=document.createElement("div");d.textContent=msg;'
    'd.style.cssText="margin:8px 0;padding:8px 12px;border-radius:6px;'
    'font:13px/1.5 system-ui,sans-serif;"+(warn?"background:#fff3cd;color:#664d03;'
    'border:1px solid #ffecb5":"background:#d1e7dd;color:#0f5132;border:1px solid #badbcc");'
    'var t=document.getElementById("recordTable").closest("table");'
    'if(t&&t.parentNode)t.parentNode.insertBefore(d,t);else document.body.appendChild(d);}'
    'fetch("/api/records/"+rid,{credentials:"same-origin"}).then(function(r){'
    'if(r.status===404){bar("该通知指向的备份记录（ID "+rid+"）已被删除，可能随备份任务一并级联删除。",true);return null;}'
    'return r.ok?r.json():null;}).then(function(rec){'
    'if(!rec)return;var tries=0;'
    'var timer=setInterval(function(){tries++;'
    'var sel=document.getElementById("filterTask");'
    'if(sel&&sel.querySelector("option[value="+rec.task_id+"]")){'
    'clearInterval(timer);'
    'if(sel.value!==String(rec.task_id)){sel.value=String(rec.task_id);'
    'sel.dispatchEvent(new Event("change",{bubbles:true}));}'
    'var h=0;var ht=setInterval(function(){h++;'
    'var cb=document.querySelector("#recordTable .rec-sel[data-id="+rid+"]");'
    'if(cb){clearInterval(ht);var tr=cb.closest("tr");'
    'tr.style.outline="2px solid #0d6efd";'
    'tr.scrollIntoView({block:"center",behavior:"smooth"});}'
    'else if(h>25)clearInterval(ht);},300);}'
    'else if(tries>40)clearInterval(timer);},250);'
    '}).catch(function(){});})();</script>'
)


def make_nav_middleware():
    """向 AIDBM HTML 页注入「组件部署」悬浮入口（模板零侵入，升级零冲突）。"""
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import Response

    class NavMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            resp = await call_next(request)
            path = request.url.path
            if (os.environ.get("NAV_INJECT", "on").lower() == "off"
                    or path.startswith("/deploy") or path in ("/login", "/logout")
                    or request.method != "GET" or resp.status_code != 200
                    or "text/html" not in resp.headers.get("content-type", "")
                    or resp.headers.get("content-encoding")):
                return resp
            body = b""
            ct = resp.headers.get("content-type")
            try:
                async for chunk in resp.body_iterator:
                    body += chunk
                text = body.decode("utf-8", "replace")
                if 'id="pgdeploy-nav"' not in text:
                    snippet = NAV_SCRIPT + INPUT_CLEAR_SCRIPT + (RECORD_DEEPLINK_SCRIPT
                                            if path == "/records" else "")
                    if "</body>" in text:
                        text = text.replace("</body>", snippet + "</body>", 1)
                    else:
                        text += snippet
                    body = text.encode("utf-8")
                headers = {k: v for k, v in resp.headers.items()
                           if k.lower() not in ("content-length", "content-type")}
                return Response(content=body, status_code=resp.status_code,
                                headers=headers, media_type=ct)
            except Exception:
                # 导航是锦上添花：异常时原样返回已缓冲内容，绝不弄坏页面
                return Response(content=body, status_code=resp.status_code,
                                headers={k: v for k, v in resp.headers.items()
                                         if k.lower() != "content-length"},
                                media_type=ct)

    return NavMiddleware


# 上游 login.html 表单 action="/login" 硬编码，从 /login?next=... 提交时丢失回跳目标
# （服务端读 request.args.next）。铁律不改 aidbm/，在桥接层向登录页注入修正脚本。
LOGIN_NEXT_SCRIPT = (
    '<script id="pgdeploy-login-next">(function(){'
    'var f=document.getElementById("loginForm");'
    'if(f&&location.search)f.setAttribute("action","/login"+location.search);'
    '})();</script>'
)

# 不加载部署 SPA app.js 的页面（登录页、aidbm 上游各页）统一在此注入通用清除按钮脚本
# （与 app.js initInputClear 同交互：浮动「×」、聚焦非空显示、清空后派发 input 事件）。
INPUT_CLEAR_SCRIPT = (
    '<script id="pgdeploy-input-clear">(function(){'
    'var S="input:not([type=checkbox]):not([type=radio]):not([type=file])"'
    '+":not([type=range]):not([type=color]):not([type=submit]):not([type=button])"'
    '+":not([readonly]):not([disabled]),textarea:not([readonly]):not([disabled])";'
    'var b=document.createElement("button");b.type="button";b.tabIndex=-1;b.title="\u6e05\u7a7a";'
    'b.className="input-clear";b.textContent="\u00d7";'
    'b.style.cssText="position:fixed;z-index:3000;display:none;width:18px;height:18px;padding:0;'
    'border:none;border-radius:50%;background:#94a3b8;color:#fff;font-size:14px;line-height:18px;'
    'text-align:center;cursor:pointer;";'
    'document.body.appendChild(b);'
    'function match(el){return el&&el.matches&&el.matches(S);}'
    'function hide(){b.style.display="none";}'
    'function target(){var el=document.activeElement;return match(el)?el:null;}'
    'function place(){var el=target();if(!el||!el.isConnected||!el.value){hide();return;}'
    'var r=el.getBoundingClientRect();if(!r.width||!r.height){hide();return;}'
    'b.style.display="block";b.style.top=(r.top+Math.max(2,(r.height-18)/2))+"px";'
    'b.style.left=(r.right-24)+"px";}'
    'document.addEventListener("focusin",function(e){if(match(e.target))place();else hide();});'
    'document.addEventListener("focusout",function(){setTimeout(function(){if(!target())hide();},0);});'
    'document.addEventListener("input",function(e){if(match(e.target))place();},true);'
    'document.addEventListener("scroll",function(){place();},true);'
    'window.addEventListener("resize",function(){place();});'
    'b.addEventListener("mousedown",function(e){e.preventDefault();});'
    'b.addEventListener("click",function(){var el=target();if(!el)return;el.value="";'
    'el.dispatchEvent(new Event("input",{bubbles:true}));'
    'el.dispatchEvent(new Event("change",{bubbles:true}));el.focus();hide();});'
    '})();</script>'
)


def make_login_next_middleware():
    """登录页表单 action 补上当前 query（保留 next 回跳）+ 注入输入框通用清除；仅 /login GET HTML 生效。"""
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import Response

    inject = LOGIN_NEXT_SCRIPT + INPUT_CLEAR_SCRIPT

    class LoginNextMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            resp = await call_next(request)
            if (request.url.path != "/login" or request.method != "GET"
                    or resp.status_code != 200
                    or "text/html" not in resp.headers.get("content-type", "")
                    or resp.headers.get("content-encoding")):
                return resp
            body = b""
            ct = resp.headers.get("content-type")
            try:
                async for chunk in resp.body_iterator:
                    body += chunk
                text = body.decode("utf-8", "replace")
                if 'id="pgdeploy-login-next"' not in text:
                    if "</body>" in text:
                        text = text.replace("</body>", inject + "</body>", 1)
                    else:
                        text += inject
                    body = text.encode("utf-8")
                headers = {k: v for k, v in resp.headers.items()
                           if k.lower() not in ("content-length", "content-type")}
                return Response(content=body, status_code=resp.status_code,
                                headers=headers, media_type=ct)
            except Exception:
                return Response(content=body, status_code=resp.status_code,
                                headers={k: v for k, v in resp.headers.items()
                                         if k.lower() != "content-length"},
                                media_type=ct)

    return LoginNextMiddleware