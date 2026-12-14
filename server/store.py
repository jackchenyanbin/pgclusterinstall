# -*- coding: utf-8 -*-
"""任务历史持久化：sqlite（默认）/ PostgreSQL / MySQL + Fernet 加密参数（含 SSH/PG 密码）。

后端配置与 AIDBM 元库对齐：PG_DEPLOY_DB_* 优先，缺省回落 META_DB_*
（BACKEND/HOST/PORT/USER/PASSWORD/NAME），两平台可接同一数据库实例——
部署侧默认用独立库名 pgdeploy，与 AIDBM 元库同实例不同库，表互不干扰。
密钥保存在 data/secret.key（首次启动生成）；历史列表对外只展示脱敏参数，
一键重部署在服务端解密后执行，密码不回传前端。
"""
import hashlib
import json
import os
import secrets
import sqlite3
import threading
from datetime import datetime

from cryptography.fernet import Fernet

DATA_DIR = os.environ.get("PG_DEPLOY_DATA_DIR", "data")
DB_PATH = os.path.join(DATA_DIR, "pgdeploy.db")
KEY_PATH = os.path.join(DATA_DIR, "secret.key")
_LOCK = threading.Lock()


def _cfg(key, default=""):
    return (os.environ.get("PG_DEPLOY_DB_" + key)
            or os.environ.get("META_DB_" + key) or default).strip()


BACKEND = _cfg("BACKEND", "sqlite").lower()
if BACKEND not in ("sqlite", "postgresql", "mysql"):
    raise ValueError(f"不支持的部署任务库后端: {BACKEND}（sqlite/postgresql/mysql）")


def _fernet():
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(KEY_PATH):
        with open(KEY_PATH, "wb") as f:
            f.write(Fernet.generate_key())
    with open(KEY_PATH, "rb") as f:
        return Fernet(f.read().strip())


def _server_cfg():
    return {"host": _cfg("HOST", "127.0.0.1"),
            "port": int(_cfg("PORT", "5432" if BACKEND == "postgresql" else "3306")),
            "user": _cfg("USER"), "password": _cfg("PASSWORD"),
            "name": _cfg("NAME", "pgdeploy")}


def _ensure_database(cfg):
    """目标库不存在时自动创建（对齐 AIDBM allow_missing 语义，部署侧默认允许）。"""
    if BACKEND == "postgresql":
        import psycopg2
        try:
            conn = psycopg2.connect(dbname=cfg["name"], host=cfg["host"],
                                    port=cfg["port"], user=cfg["user"],
                                    password=cfg["password"], connect_timeout=10)
            conn.close()
            return
        except psycopg2.OperationalError as e:
            if "does not exist" not in str(e) and "3D000" not in str(e):
                raise
        maint = psycopg2.connect(dbname="postgres", host=cfg["host"],
                                 port=cfg["port"], user=cfg["user"],
                                 password=cfg["password"], connect_timeout=10)
        try:
            maint.autocommit = True
            maint.cursor().execute('CREATE DATABASE "%s"' % cfg["name"].replace('"', ""))
        finally:
            maint.close()
    else:
        import pymysql
        conn = pymysql.connect(host=cfg["host"], port=cfg["port"], user=cfg["user"],
                               password=cfg["password"], connect_timeout=10)
        try:
            with conn.cursor() as cur:
                cur.execute("CREATE DATABASE IF NOT EXISTS `%s` "
                            "DEFAULT CHARACTER SET utf8mb4" % cfg["name"].replace("`", ""))
            conn.commit()
        finally:
            conn.close()


class _StoreConn:
    """后端无关连接包装：? 占位符统一、dict 行、with 退出 commit+close。"""

    def __init__(self, raw):
        self._raw = raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *a):
        try:
            if exc_type:
                self._raw.rollback()
            else:
                self._raw.commit()
        finally:
            self._raw.close()

    def execute(self, sql, args=()):
        if BACKEND != "sqlite":
            sql = sql.replace("?", "%s")
        cur = self._raw.cursor()
        cur.execute(sql, args)
        return cur

    def rows(self, sql, args=()):
        return [dict(r) for r in self.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.rows(sql, args)
        return rows[0] if rows else None

    def scalar(self, sql, args=()):
        r = self.execute(sql, args).fetchone()
        if r is None:
            return None
        return list(r.values())[0] if isinstance(r, dict) else r[0]


def _conn():
    if BACKEND == "sqlite":
        os.makedirs(DATA_DIR, exist_ok=True)
        c = sqlite3.connect(DB_PATH)
        c.row_factory = sqlite3.Row
        return _StoreConn(c)
    cfg = _server_cfg()
    if BACKEND == "postgresql":
        import psycopg2
        from psycopg2.extras import RealDictCursor
        return _StoreConn(psycopg2.connect(
            dbname=cfg["name"], host=cfg["host"], port=cfg["port"],
            user=cfg["user"], password=cfg["password"],
            cursor_factory=RealDictCursor, connect_timeout=10))
    import pymysql
    return _StoreConn(pymysql.connect(
        database=cfg["name"], host=cfg["host"], port=cfg["port"],
        user=cfg["user"], password=cfg["password"],
        cursorclass=pymysql.cursors.DictCursor, connect_timeout=10,
        autocommit=False))


def _has_col(c, table, col):
    if BACKEND == "sqlite":
        return col in [r[1] for r in c.execute(f"PRAGMA table_info({table})")]
    if BACKEND == "postgresql":
        return bool(c.scalar("SELECT 1 FROM information_schema.columns "
                             "WHERE table_name=? AND column_name=?", (table, col)))
    return bool(c.scalar("SELECT 1 FROM information_schema.columns "
                         "WHERE table_schema=DATABASE() AND table_name=? "
                         "AND column_name=?", (table, col)))


def init_db():
    if BACKEND != "sqlite":
        _ensure_database(_server_cfg())
    with _LOCK, _conn() as c:
        if BACKEND == "sqlite":
            c.execute("""CREATE TABLE IF NOT EXISTS tasks(
                id TEXT PRIMARY KEY, kind TEXT, mode TEXT, title TEXT,
                status TEXT, params_enc TEXT, error TEXT, bundle_path TEXT,
                created_at TEXT, finished_at TEXT)""")
        elif BACKEND == "postgresql":
            # seq bigserial：替代 sqlite rowid 作同秒任务的稳定次序
            c.execute("""CREATE TABLE IF NOT EXISTS tasks(
                id TEXT PRIMARY KEY, kind TEXT, mode TEXT, title TEXT,
                status TEXT, params_enc TEXT, error TEXT, bundle_path TEXT,
                created_at TEXT, finished_at TEXT, seq BIGSERIAL)""")
        else:
            c.execute("""CREATE TABLE IF NOT EXISTS tasks(
                id VARCHAR(64) PRIMARY KEY, kind TEXT, mode TEXT, title TEXT,
                status TEXT, params_enc TEXT, error TEXT, bundle_path TEXT,
                created_at TEXT, finished_at TEXT,
                seq BIGINT AUTO_INCREMENT UNIQUE) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        # 多组件扩展：旧库平滑补 component 列（历史任务默认 pg）；
        # MySQL 的 TEXT 列不允许字面量 DEFAULT，改用 VARCHAR
        if not _has_col(c, "tasks", "component"):
            col = "VARCHAR(32)" if BACKEND == "mysql" else "TEXT"
            c.execute(f"ALTER TABLE tasks ADD COLUMN component {col} DEFAULT 'pg'")
        # 服务重启时把中断的 running 任务标记为失败
        c.execute("UPDATE tasks SET status='failed', error='服务重启，任务中断', "
                  "finished_at=? WHERE status='running'",
                  (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),))
        # 离线包台账 + 平台设置（默认离线包目录等），三后端同构；
        # seq 沿用 tasks 范式作同秒稳定排序，MySQL 短列用 VARCHAR
        if BACKEND == "sqlite":
            c.execute("""CREATE TABLE IF NOT EXISTS bundles(
                id TEXT PRIMARY KEY, task_id TEXT, component TEXT, version TEXT,
                name TEXT, path TEXT, size_bytes INTEGER, created_by TEXT,
                created_at TEXT)""")
            c.execute("CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT)")
        elif BACKEND == "postgresql":
            c.execute("""CREATE TABLE IF NOT EXISTS bundles(
                id TEXT PRIMARY KEY, task_id TEXT, component TEXT, version TEXT,
                name TEXT, path TEXT, size_bytes BIGINT, created_by TEXT,
                created_at TEXT, seq BIGSERIAL)""")
            c.execute("CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT)")
        else:
            c.execute("""CREATE TABLE IF NOT EXISTS bundles(
                id VARCHAR(64) PRIMARY KEY, task_id VARCHAR(32), component VARCHAR(32),
                version VARCHAR(64), name TEXT, path TEXT, size_bytes BIGINT,
                created_by VARCHAR(64), created_at VARCHAR(32),
                seq BIGINT AUTO_INCREMENT UNIQUE) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            c.execute("CREATE TABLE IF NOT EXISTS settings(k VARCHAR(64) PRIMARY KEY, v TEXT)")
        # 完整性封存：sha256_enc = Fernet(盐|摘要)，盐每行随机；旧库平滑补列
        # （MySQL 的 TEXT 不允许字面量 DEFAULT，短列用 VARCHAR）
        for col, typ in (("salt", "VARCHAR(32)" if BACKEND == "mysql" else "TEXT"),
                         ("sha256_enc", "VARCHAR(255)" if BACKEND == "mysql" else "TEXT")):
            if not _has_col(c, "bundles", col):
                c.execute(f"ALTER TABLE bundles ADD COLUMN {col} {typ} DEFAULT ''")


def _mask(params):
    p = json.loads(json.dumps(params))
    for h in p.get("hosts", []):
        if h.get("ssh_pass"):
            h["ssh_pass"] = "******"
    helper = p.get("helper") or {}
    if helper.get("ssh_pass"):
        helper["ssh_pass"] = "******"
    # 各组件密码字段统一脱敏（*_pass / *_password）
    for k in list(p.keys()):
        if (k.endswith("_pass") or k.endswith("_password")) and p[k]:
            p[k] = "******"
    return p


def create_task(task_id, kind, mode, title, params, component="pg"):
    enc = _fernet().encrypt(json.dumps(params, ensure_ascii=False).encode("utf-8"))
    with _LOCK, _conn() as c:
        c.execute("INSERT INTO tasks(id,kind,mode,title,status,params_enc,error,"
                  "bundle_path,created_at,finished_at,component) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (task_id, kind, mode, title, "running", enc.decode(),
                   "", "", datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "", component))


def finish_task(task_id, status, error="", bundle_path=""):
    with _LOCK, _conn() as c:
        c.execute("UPDATE tasks SET status=?, error=?, bundle_path=?, finished_at=? WHERE id=?",
                  (status, error[:2000], bundle_path,
                   datetime.now().strftime("%Y-%m-%d %H:%M:%S"), task_id))


def list_tasks(page=1, page_size=20, kind=None):
    """分页查询历史任务：返回 (当页列表, 总数)。"""
    where, args = "", []
    if kind:
        where, args = "WHERE kind=?", [kind]
    tie = "rowid" if BACKEND == "sqlite" else "seq"
    with _conn() as c:
        total = c.scalar(f"SELECT COUNT(*) FROM tasks {where}", args)
        rows = c.rows(
            f"SELECT * FROM tasks {where} ORDER BY created_at DESC, {tie} DESC LIMIT ? OFFSET ?",
            args + [page_size, (page - 1) * page_size])
    out = []
    for d in rows:
        d.pop("seq", None)
        try:
            d["params"] = _mask(json.loads(_fernet().decrypt(d.pop("params_enc").encode())))
        except Exception:
            d["params"] = {}
        out.append(d)
    return out, total


def get_task(task_id):
    with _conn() as c:
        d = c.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if not d:
        return None
    d.pop("seq", None)
    try:
        d["params"] = _mask(json.loads(_fernet().decrypt(d.pop("params_enc").encode())))
    except Exception:
        d["params"] = {}
    return d


def get_params(task_id):
    """服务端内部使用：解密完整参数（重部署/状态查询）。"""
    with _conn() as c:
        r = c.one("SELECT params_enc FROM tasks WHERE id=?", (task_id,))
    if not r:
        return None
    return json.loads(_fernet().decrypt(r["params_enc"].encode()))


# ============================================================
# 离线包台账 + 平台设置
# ============================================================
def add_bundle(bid, task_id, component, version, name, path, size_bytes,
               created_by, created_at=""):
    """登记离线包台账（按 id 幂等；同路径旧记录被新制包覆盖，一文件一行）。

    登记即流式计算 SHA-256 并以随机盐 + Fernet 加密封存（密钥同 secret.key），
    供选择/部署时复核文件是否被替换；封存记录本身被篡改则解密失败。
    """
    salt, enc = "", ""
    if os.path.exists(path):
        salt, enc = _seal_hash(file_sha256(path))
    with _LOCK, _conn() as c:
        if c.one("SELECT id FROM bundles WHERE id=?", (bid,)):
            return
        c.execute("DELETE FROM bundles WHERE path=?", (path,))
        c.execute("INSERT INTO bundles(id,task_id,component,version,name,path,"
                  "size_bytes,created_by,created_at,salt,sha256_enc) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (bid, task_id, component, version, name, path, int(size_bytes),
                   created_by, created_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                   salt, enc))


def file_sha256(path):
    """流式 SHA-256（1MB  chunks），避免大包一次性读入内存。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _seal_hash(digest):
    salt = secrets.token_hex(16)
    enc = _fernet().encrypt((salt + "|" + digest).encode()).decode()
    return salt, enc


def open_bundle_hash(row):
    """解密台账封存并核盐：返回 sha256；封存被篡改/盐不符抛异常。"""
    raw = _fernet().decrypt((row.get("sha256_enc") or "").encode()).decode()
    salt, digest = raw.split("|", 1)
    if salt != (row.get("salt") or ""):
        raise ValueError("台账封存盐值不符")
    return digest


def seal_bundle(bid, digest):
    """历史未封存行惰性补封（首次校验时调用）。"""
    salt, enc = _seal_hash(digest)
    with _LOCK, _conn() as c:
        c.execute("UPDATE bundles SET salt=?, sha256_enc=? WHERE id=?", (salt, enc, bid))


def bundle_by_path(path):
    with _conn() as c:
        return c.one("SELECT * FROM bundles WHERE path=?", (path,))


def list_bundles(page=1, page_size=20, component=None):
    """分页查询离线包台账：返回 (当页列表, 总数)。"""
    where, args = "", []
    if component:
        where, args = "WHERE component=?", [component]
    tie = "rowid" if BACKEND == "sqlite" else "seq"
    with _conn() as c:
        total = c.scalar(f"SELECT COUNT(*) FROM bundles {where}", args)
        rows = c.rows(
            f"SELECT * FROM bundles {where} ORDER BY created_at DESC, {tie} DESC LIMIT ? OFFSET ?",
            args + [page_size, (page - 1) * page_size])
    for d in rows:
        d.pop("seq", None)
    return rows, total


def bundle_paths():
    """已登记的离线包绝对路径集合（历史回填去重用）。"""
    with _conn() as c:
        return {r["path"] for r in c.rows("SELECT path FROM bundles")}


def get_setting(key, default=""):
    with _conn() as c:
        r = c.one("SELECT v FROM settings WHERE k=?", (key,))
    return r["v"] if r and r["v"] else default


def set_setting(key, value):
    with _LOCK, _conn() as c:
        c.execute("DELETE FROM settings WHERE k=?", (key,))
        c.execute("INSERT INTO settings(k,v) VALUES(?,?)", (key, value))