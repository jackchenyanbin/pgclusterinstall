# -*- coding: utf-8 -*-
"""集群状态查询：供界面"集群状态"页使用。

- PG 查询走 SSH + TCP psql（Patroni 实例 unix socket 不在默认路径）
- Patroni REST 直接从控制端 HTTP 访问（restapi listen 0.0.0.0）
- etcd 健康走 SSH + etcdctl
"""
import json
import urllib.error
import urllib.request

from . import pg_impl


def _ssh(config, host):
    cred = config.get("_HOST_CREDS", {}).get(host, {})
    ssh = pg_impl.SSHClient(host, cred.get("user", config.get("SSH_USER", "root")),
                            cred.get("pass", config.get("SSH_PASS", "")),
                            port=cred.get("port", config.get("SSH_PORT", 22)))
    if not ssh.connect():
        return None
    return ssh


def _psql(config, ssh, sql, db="postgres"):
    pg_home = config.get("PG_HOME", "/pgdb/pgsql")
    pg_port = config.get("PG_PORT", 5785)
    pg_user = config.get("PG_USER", "postgres")
    pw = config.get("PG_PASS", "")
    safe = sql.replace('"', '\\"')
    code, out, _ = ssh.exec_cmd(
        f"su - {pg_user} -c \"PGPASSWORD={pw} {pg_home}/bin/psql -h 127.0.0.1 -p {pg_port} -d {db} -tAc \\\"{safe}\\\"\"",
        print_output=False, timeout=30)
    return out.strip() if code == 0 else ""


def _http_json(url, timeout=5):
    try:
        # 禁用系统代理：控制端（Windows）可能配了代理，内网 IP 必须直连
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            r = opener.open(url, timeout=timeout)
        except urllib.error.HTTPError as e:
            # Patroni 副本节点 GET / 返回 503，但 body 仍是有效状态 JSON
            r = e
        with r:
            return json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:
        return None


def _pool_status(config, hosts):
    """连接池状态（仅启用时）：逐机查 systemd active + 监听端口，失败不抛异常。"""
    unit = "pgbouncer" if config.get("POOL_TYPE") == "pgbouncer" else "pgcat"
    port = config.get("POOL_PORT", 6432)
    nodes = []
    for h in hosts:
        rec = {"ip": h, "active": "unknown", "listening": False}
        ssh = _ssh(config, h)
        if ssh is None:
            nodes.append(rec)
            continue
        _, out, _ = ssh.exec_cmd(f"systemctl is-active {unit}.service 2>/dev/null",
                                 print_output=False, timeout=15)
        rec["active"] = (out or "").strip() or "inactive"
        _, out, _ = ssh.exec_cmd(
            f"ss -lnt 2>/dev/null | grep -E ':{port} ' >/dev/null && echo yes", print_output=False, timeout=15)
        rec["listening"] = (out or "").strip() == "yes"
        ssh.close()
        nodes.append(rec)
    return {"enabled": True, "type": config.get("POOL_TYPE", "pgcat"),
            "port": port, "pool_mode": config.get("POOL_MODE"), "nodes": nodes}


def query_status(config):
    """返回结构化集群状态 dict（查询失败不抛异常，逐项标注）。"""
    mode = config.get("_MODE", "single")
    result = {"mode": mode, "nodes": [], "replication": [], "etcd": None,
              "patroni": None, "pool": None}
    if mode == "single":
        hosts = [config.get("MASTER_IP")]
    elif mode == "master_slave":
        hosts = [config.get("MASTER_IP")] + config.get("SLAVE_IPS", [])
    else:
        hosts = config.get("NODE_IPS", [])

    for h in hosts:
        if not h:
            continue
        node = {"ip": h, "pg": "unknown", "role": "", "detail": ""}
        ssh = _ssh(config, h)
        if ssh is None:
            node["pg"] = "unreachable"
            result["nodes"].append(node)
            continue
        ver = _psql(config, ssh, "select version()")
        if ver:
            node["pg"] = "running"
            node["detail"] = ver.split(",")[0]
            rec = _psql(config, ssh, "select pg_is_in_recovery()")
            node["role"] = "standby" if rec == "t" else "primary"
            up = _psql(config, ssh, "select date_trunc('second', now() - pg_postmaster_start_time())::text")
            node["uptime"] = up
        else:
            node["pg"] = "stopped"
        ssh.close()
        result["nodes"].append(node)

    if mode == "master_slave" and hosts:
        ssh = _ssh(config, hosts[0])
        if ssh:
            rows = _psql(config, ssh,
                         "select client_addr || '|' || state || '|' || sync_state from pg_stat_replication")
            for line in rows.splitlines():
                parts = line.split("|")
                if len(parts) == 3:
                    result["replication"].append(
                        {"client": parts[0], "state": parts[1], "sync_state": parts[2]})
            ssh.close()
        for slave in hosts[1:]:
            ssh = _ssh(config, slave)
            if ssh:
                st = _psql(config, ssh, "select status from pg_stat_wal_receiver limit 1")
                result["replication"].append({"client": slave, "state": st or "no-wal-receiver",
                                              "sync_state": ""})
                ssh.close()

    if mode == "ha":
        api_port = config.get("PATRONI_API_PORT", 8008)
        patroni = []
        for h in hosts:
            info = _http_json(f"http://{h}:{api_port}/")
            cluster = _http_json(f"http://{h}:{api_port}/cluster")
            patroni.append({"ip": h, "state": (info or {}).get("state", "无响应"),
                            "role": (info or {}).get("role", ""),
                            "cluster": cluster})
        result["patroni"] = patroni
        # etcd 健康（任一节点执行 etcdctl）
        if hosts:
            ssh = _ssh(config, hosts[0])
            if ssh:
                code, out, _ = ssh.exec_cmd(
                    "ETCDCTL_API=3 etcdctl endpoint health --cluster 2>&1 | head -10",
                    print_output=False, timeout=30)
                result["etcd"] = out.strip()
                ssh.close()
    if config.get("POOL_ENABLED"):
        result["pool"] = _pool_status(config, hosts)
    return result


def test_connection(ip, user, password, port=22):
    """向导页"测试连接"：返回 (ok, message)。"""
    ssh = pg_impl.SSHClient(ip, user, password, port=port, timeout=15)
    if not ssh.connect():
        return False, "SSH 连接失败（检查 IP/端口/账号/密码）"
    code, out, _ = ssh.exec_cmd("cat /etc/os-release | grep ^PRETTY_NAME", print_output=False, timeout=15)
    ssh.close()
    return True, out.strip() or "连接成功"