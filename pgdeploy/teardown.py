# -*- coding: utf-8 -*-
"""卸载清理：移除 PG / etcd / Patroni 安装（逻辑来自已验证的测试 teardown）。

不恢复系统级配置（SELinux/防火墙/sysctl 等）——生产环境卸载不应动这些；
测试场景的系统恢复由 .pgtest/cleanup.py 的快照机制负责。
"""
from . import pg_impl

TEARDOWN_CMD = r"""
set -u
for unit in patroni postgres etcd pgbouncer pgcat; do
  systemctl stop $unit.service >/dev/null 2>&1 || true
  systemctl disable $unit.service >/dev/null 2>&1 || true
done
systemctl stop pg-log-clean.timer >/dev/null 2>&1 || true
systemctl disable pg-log-clean.timer >/dev/null 2>&1 || true
systemctl reset-failed >/dev/null 2>&1 || true
pkill -9 -u postgres >/dev/null 2>&1 || true
pkill -9 -x etcd >/dev/null 2>&1 || true
pkill -9 -x postgres >/dev/null 2>&1 || true
pkill -9 -x pgbouncer >/dev/null 2>&1 || true
pkill -9 -x pgcat >/dev/null 2>&1 || true
rm -f /usr/lib/systemd/system/postgres.service /usr/lib/systemd/system/patroni.service /usr/lib/systemd/system/etcd.service
rm -f /etc/systemd/system/postgres.service /etc/systemd/system/patroni.service /etc/systemd/system/etcd.service
rm -f /usr/lib/systemd/system/pgbouncer.service /usr/lib/systemd/system/pgcat.service
rm -f /etc/systemd/system/pgbouncer.service /etc/systemd/system/pgcat.service
rm -f /usr/lib/systemd/system/pg-log-clean.service /usr/lib/systemd/system/pg-log-clean.timer
rm -f /etc/systemd/system/pg-log-clean.service /etc/systemd/system/pg-log-clean.timer
systemctl daemon-reload >/dev/null 2>&1 || true
rm -rf /pgdb /soft /etc/patroni /var/lib/etcd /usr/local/bin/etcd /usr/local/bin/etcdctl /usr/local/bin/etcdutl
rm -rf /etc/pgbouncer /etc/pgcat /usr/local/bin/pgcat /usr/local/bin/pgbouncer
rm -rf /tmp/pg_src_* /tmp/postgresql-*.tar.gz /tmp/etcd-v*.tar.gz /tmp/etcd-v*-linux-amd64 /tmp/pg_basebackup_*.sh /tmp/create_replicator.sql /tmp/pg_build_*.log
rm -f /var/spool/cron/postgres
rm -f /root/.ssh/id_rsa /root/.ssh/id_rsa.pub /root/.ssh/authorized_keys
userdel -r postgres >/dev/null 2>&1 || true
userdel -r etcd >/dev/null 2>&1 || true
userdel -r pgbouncer >/dev/null 2>&1 || true
groupdel postgres >/dev/null 2>&1 || true
groupdel etcd >/dev/null 2>&1 || true
groupdel pgbouncer >/dev/null 2>&1 || true
rm -f /usr/local/bin/patroni /usr/local/bin/patronictl
# 卸载部署时 pip 安装的 HA 组件（不动系统 RPM 自带模块与通用依赖）
for pkg in patroni python-etcd psycopg2-binary; do
  pip3 uninstall -y --no-input $pkg >/dev/null 2>&1 || true
done
echo TEARDOWN_DONE
"""

STATE_CMD = r"""
for unit in patroni postgres etcd pgbouncer pgcat; do
  a=$(systemctl is-active $unit.service 2>/dev/null)
  printf "unit %-9s active=%s\n" $unit "${a:-none}"
done
a=$(systemctl is-active pg-log-clean.timer 2>/dev/null)
printf "unit %-9s active=%s\n" pg-log-clean.timer "${a:-none}"
id postgres >/dev/null 2>&1 && echo "postgres user: 存在" || echo "postgres user: 无"
id etcd >/dev/null 2>&1 && echo "etcd user: 存在" || echo "etcd user: 无"
id pgbouncer >/dev/null 2>&1 && echo "pgbouncer user: 存在" || echo "pgbouncer user: 无"
ls -d /pgdb /etc/patroni /var/lib/etcd /etc/pgbouncer /etc/pgcat 2>/dev/null || echo "目录: 无残留"
ss -lntp 2>/dev/null | grep -E ':(5785|2379|2380|8008|6432) ' || echo "端口 5785/2379/2380/8008/6432: 未监听"
"""


def teardown_hosts(config, ctx):
    hosts = config.get("_TEARDOWN_HOSTS") or _hosts_of(config)
    creds = config.get("_HOST_CREDS", {})
    ok_all = True
    ctx.stage("clean", "停止服务并清理", 0)
    for h in hosts:
        cred = creds.get(h, {})
        ctx.host_status(h, "running", "清理中")
        ssh = pg_impl.SSHClient(h, cred.get("user", config.get("SSH_USER", "root")),
                                cred.get("pass", config.get("SSH_PASS", "")),
                                port=cred.get("port", config.get("SSH_PORT", 22)))
        if not ssh.connect():
            ctx.host_status(h, "failed", "SSH 连接失败")
            ok_all = False
            continue
        code, out, err = ssh.exec_cmd(TEARDOWN_CMD, print_output=False, timeout=300)
        ssh.close()
        done = "TEARDOWN_DONE" in out
        ctx.host_status(h, "ok" if done else "failed", out[-200:] if not done else "清理完成")
        ok_all = ok_all and done
    ctx.stage("check", "残留检查", 0)
    for h in hosts:
        cred = creds.get(h, {})
        ssh = pg_impl.SSHClient(h, cred.get("user", config.get("SSH_USER", "root")),
                                cred.get("pass", config.get("SSH_PASS", "")),
                                port=cred.get("port", config.get("SSH_PORT", 22)))
        if ssh.connect():
            _, out, _ = ssh.exec_cmd(STATE_CMD, print_output=False)
            ssh.close()
            print(f"--- 残留检查 {h} ---\n{out}")
    ctx.stage("done", "卸载完成", 100)
    return ok_all


def _hosts_of(config):
    mode = config.get("_MODE")
    if mode == "ha":
        return config.get("NODE_IPS", [])
    if mode == "master_slave":
        return [config.get("MASTER_IP", "")] + config.get("SLAVE_IPS", [])
    return [config.get("MASTER_IP", "")]