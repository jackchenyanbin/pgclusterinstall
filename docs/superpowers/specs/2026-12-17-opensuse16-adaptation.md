# openSUSE 16（Tumbleweed）全组件适配与验证总记录

> 日期：2026-12-17　适用平台：部署平台 pgclusterinstall / aidbm
> 目标：在 openSUSE 16 测试环境上，逐组件验证安装 / 部署 / 状态检查 / 启停 / 卸载 / 残留清理，
> 对 openSUSE 不适用的安装方式、依赖包、仓库配置、systemd 服务、路径约定、脚本兼容性做适配；
> 保持 **RHEL / Ubuntu / openSUSE 三家族逻辑隔离**，不破坏其它发行版安装路径。

---

## 1. 测试环境与基线事实

| 项 | 值 / 结论 |
|---|---|
| 发行版 | openSUSE Tumbleweed（`os_family.detect → family="suse"`），包管理 **zypper**（无 dnf/yum） |
| 节点 | 192.168.100.160 / .161 / .162（三台虚拟机） |
| 登录账号 | 非 root `cyb` / `123456`；驱动经 `common.ssh_for` → **SudoSSH** 透明提权，root 语义执行 |
| root PATH | `/usr/sbin:/usr/bin:/sbin:/bin`（**不含 `/usr/local/bin`**，影响 ctr 等软链落点） |
| Python | 3.13.18，`ensurepip` 内置、`python3 -m venv` 开箱可用；系统 pip 受 PEP668（EXTERNALLY-MANAGED）限制，venv 内 pip 不受限 |
| 内核 | 7.3.8，纯 cgroup v2（cgroup2fs）；`CONFIG_CGROUP_{CPUACCT,DEVICE,FREEZER}` 已上游移除 → kubeadm 1.30 SystemVerification 误报 |
| 安全模块 | SELinux Enforcing（`setenforce 0` + 残留 nft 规则需 flush）；AppArmor inactive |
| Java | `/usr/bin/java → alts`（alternatives 软链，影响依赖 JAVA_HOME 的组件探测） |

**三家族抽象基础设施（`pgdeploy/os_family.py`）就绪度：**
- `install_cmd("suse")` → `zypper --non-interactive install`
- `install_pkgs`：suse 整批失败时**逐包兜底**（apt/zypper 无 `--skip-broken`）
- `map_pkgs` 逻辑包名映射：`conntrack-tools→conntrack-tools`、`iproute-tc→iproute2`、`iptables-nft→iptables`、`socat/ethtool` 透传
- `python3-venv` → 空（suse 无需该包）
- `pip_cmd("suse")` → `python3 -m pip`；`pip_install_flags` 检测 PEP668 → `--break-system-packages`
- `security_relax_cmds("suse")`：`setenforce 0` + `nft flush ruleset` + stop apparmor/nftables
- `collect_os_pkgs` suse 分支：`zypper install --download-only` → 缓存收 `rpms.tar.gz`；**本轮新增 repo_setup/repo_cleanup 钩子支持**

---

## 2. 逐组件结果矩阵

图例：✅ 通过（真机 openSUSE，非 root cyb，卸载后零残留）　🔧 需适配　— 开箱可用无需改代码

### 2.1 数据库类

| 组件 | 结果 | 适配 / 关键点 | 验证脚本 |
|---|---|---|---|
| PostgreSQL 单机 | ✅ 🔧 | 非 root sudo + SELinux permissive 放行；源码编译路径不变 | `.pgtest` PG 单机套件 |
| PostgreSQL 主从 | ✅ | 流复制 / 写读 / 角色正确 | 同上 |
| PostgreSQL HA（patroni+etcd） | ✅ 🔧 | **HA 组建前 nft flush 残留规则**修复，primary+2replica、主写从读通过 | 同上 |
| ClickHouse | ✅ 🔧 | 单机 / 集群 keeper；zypper 安装分支（rpm 三件套） | `check_clickhouse` suse 复用 |
| MySQL | ✅ 🔧 | zypper 依赖映射（`libaio→libaio1`、`numactl-libs→libnuma1`）；minimal 包内含 `group_replication.so`；单机 + **MGR 3 节点集群**真机通过 | `osuse_mysql.py` / `osuse_mysql_mgr.py` |
| MariaDB | ✅ | — （Galera 依赖映射） | 在线单机 |
| MongoDB | ✅ 🔧 | **`OPENSSL_CONF` 覆盖**（openSUSE openssl 默认 conf 拒绝旧 TLS 配置） | 在线单机 |
| openGauss | ✅ 🔧 | **缺 `libnsl.so.1`**：全盘仅提供 `libnsl.so.3`（ABI 不兼容）；从 EL8 `libnsl` rpm `rpm2cpio` 解包真实 `libnsl.so.1` 入私有 `{bp}/lib`（与 openssl10 同策略） | 在线单机 |
| OceanBase | ✅ 🔧 | manual observer `check_uid` + `cpio` 过滤 + 内存校验 + 就绪检查 | 在线单机 |

### 2.2 中间件类

| 组件 | 结果 | 适配 / 关键点 | 验证脚本 |
|---|---|---|---|
| MinIO | ✅ | — 在线单机 | 在线单机 |
| Redis | ✅ | — 在线单机 | 在线单机 |
| Nginx | ✅ 🔧 | zypper 安装分支 | 在线单机 |
| Kafka | ✅ | — （JAVA_HOME 走 alts） | 在线单机 |
| RocketMQ | ✅ 🔧 | **`JAVA_HOME` 解析走 `/usr/bin/java` alts**（避免硬编码 JDK 路径）；在线单机通过 | 在线单机 |
| Elasticsearch | ✅ | — 在线单机 | 在线单机 |
| Nacos | ✅ | — 在线单机（原生 PG 数据源链路不变） | 在线单机 |

### 2.3 其它 / 向量检索类

| 组件 | 结果 | 适配 / 关键点 | 验证脚本 |
|---|---|---|---|
| JDK（基线） | ✅ | tar 安装 + alternatives 高优先级注册 | jdk 在线单机/离线 |
| Neo4j | ✅ 🔧 | zypper 依赖分支 | `osuse_neo4j.py` |
| Qdrant | ✅ | — 在线单机 | `osuse_qdrant.py` |
| Chroma | ✅ — | **venv + pip 开箱可用**：`python3 -m venv` 内置，venv 内 pip 不受系统 PEP668 阻断，chromadb 安装/心跳/collection 全通 | `osuse_chroma.py` |

### 2.4 集群组件

| 组件 | 结果 | 适配 / 关键点 | 验证脚本 |
|---|---|---|---|
| Kubernetes 在线单 master | ✅ 🔧 | 见 §3 | `osuse_k8s.py` |
| Kubernetes 在线 3-master HA | ✅ 🔧 | kube-vip VIP + 3 control-plane | `osuse_k8s_ha.py` |
| Kubernetes 离线包链路（单 master） | ✅ 🔧 | **本轮完成**，见 §4 | `osuse_k8s_offline.py` |

---

## 3. Kubernetes openSUSE 在线适配要点

原 `_system_prep` 只分 `debian`/`else(dnf)` 两支，openSUSE 会误入 dnf 分支（`dnf install kubeadm...` + 写 `/etc/yum.repos.d`，全失败）。适配：

1. **zypper 源**：新增 `render_zypper_repo` 写 `/etc/zypp/repos.d/dk-kubernetes.repo`。Ali `kubernetes-new` rpm 源本身即 OBS **rpm-md** 仓库（`repomd.xml` HTTP 200），zypper 兼容；但签名不被信任，须 `gpgcheck=0`（与 rhel gpgcheck=0 同口径），否则报 "Signature verification failed"。
2. **containerd**：用发行版 **OSS** 包（Tumbleweed `containerd` 2.4.3，config version 3，走 `sandbox` 键），**不引 docker-ce el 源的 `containerd.io`**。
3. **ctr 独立包**：openSUSE 将 ctr 从 containerd 拆到 **`containerd-ctr`** 包，且二进制命名为 `/usr/sbin/containerd-ctr`（非 `ctr`）；又因 root PATH 不含 `/usr/local/bin`，须软链 **`/usr/bin/ctr → /usr/sbin/containerd-ctr`**，否则镜像 pull/tag/mount/import 与 kube-vip manifest 全报 `ctr: command not found`。
4. **SystemVerification 豁免**：内核 7.3.8 纯 cgroup v2、`CONFIG_CGROUP_{CPUACCT,DEVICE,FREEZER}` 已上游移除，kubeadm 1.30 preflight 误报致命（但控制器实际可用）。`_preflight_ignore(config)` 仅对 `suse` 加 `--ignore-preflight-errors=SystemVerification`，`init` 与 worker/control-plane `join` 均加。
5. `query_status` 容器运行时标签按家族显示（`containerd（zypper OSS）`）；`teardown` 增 `zypper remove ... containerd containerd-ctr` 并删 `ZYPP_REPO_FILE` + `/usr/bin/ctr`。

结果：在线单 master（2 节点 Ready / kube-system 全就绪 / 零残留）、3-master HA（VIP 可达 + readyz ok / kube-vip DaemonSet / 三台零残留）全 PASS。

---

## 4. Kubernetes openSUSE 离线包链路适配（本轮完成）

**遗留缺口（本轮前的"未完成"）**：k8s 专属离线 `_bundle_rpms`/`_bundle_repo_setup`/`_collect_images` 仍只有 debian/rhel 分支；且 `collect_os_pkgs` suse 分支不应用 `repo_setup` 钩子（无法注入 Ali zypper 源以收集 kubeadm 闭包）；离线 `_system_prep` 不探测 family（`_FAMILY` 未置 → 无 SystemVerification 豁免）、不建 ctr 软链。

**改动清单：**

### 4.1 `pgdeploy/os_family.py`
- `collect_os_pkgs` **suse 分支应用 `repo_setup` 钩子**：`zypper install --download-only` 前先写第三方源并 refresh，使 kubeadm/kubelet/kubectl 闭包可解析。
- `repo_cleanup` 生效家族集合 `("rhel","debian")` → `("rhel","debian","suse")`。

### 4.2 `deploykit/components/kubernetes.py`
- `_bundle_rpms`：**新增 suse 分支** → `kubeadm kubelet kubectl containerd containerd-ctr {DEPS} wget tar`（无 `.$(uname -m)` arch 后缀、无 `containerd.io`；`cri-tools/kubernetes-cni/runc` 随 `--download-only` 递归闭包解析）。
- `_bundle_repo_setup`：**新增 suse 分支** → `cat > {ZYPP_REPO_FILE}` 写 zypper 源 + `zypper refresh`。
- `BUNDLE.repo_cleanup`：suse → `rm -f {ZYPP_REPO_FILE}`（rhel→`REPO_FILE`、debian→`APT_LIST_FILE` 不变）。
- `_collect_images`：**新增 suse 分支** → `zypper --no-gpg-checks install rpms/*.rpm`（替代 dnf）+ 建 `ctr` 软链，cleanup 用 `zypper remove ... containerd containerd-ctr` + `rm -f {ZYPP_REPO_FILE} /usr/bin/ctr`。
- `_system_prep`：**将 family 探测移出 `if not _OFFLINE` 门**，离线模式也置 `config["_FAMILY"]`（供 `_preflight_ignore` 在 init/join 时豁免 SystemVerification）；将 openSUSE **ctr 软链 + 工具链校验统一到在线/离线之后**（离线由 `prepare_hosts` 装完 rpms 后到此，`containerd-ctr` 已在）。

### 4.3 端到端验证（`osuse_k8s_offline.py` 全 PASS）
1. **制包**（辅助机 .160）：zypper 源注入 → `--download-only` 收 k8s rpm 闭包 → `_collect_images` zypper 装包 + `kubeadm config images pull` + ghcr 代理拉 flannel/kube-vip + `ctr export`；manifest `os_family=suse`、含 `rpms.tar.gz` / `k8s-images.tar` / `kube-flannel.yml`；辅助机自清理零残留。耗时 ~203s。
2. **离线部署**（master .160 + worker .161）：`prepare_hosts` 家族闸门 + NVR 过滤 + `zypper --no-gpg-checks install rpms/*.rpm` + `TOOL_CHECK`；`_system_prep` 离线置 family + ctr 软链 + containerd 钉 pause；`ctr images import`；`kubeadm init`（SystemVerification 豁免）+ flannel 离线 manifest + worker join。2 节点全 Ready、kube-system 全就绪、镜像来自离线 import、状态 running。耗时 ~96s。
3. **卸载零残留**（两台均检）：kubeadm/kubelet 二进制、`/usr/bin/ctr` 软链、`/etc/kubernetes`、`/var/lib/{kubelet,containerd,etcd}`、`/soft/kubernetes_offline`、zypper repo、`containerd-ctr` rpm、kubelet unit、6443 端口全部不存在。

---

## 5. 多节点集群补测（本轮完成）

### 5.1 RocketMQ DLedger 3 节点集群

openSUSE 16 三台真机（.160/.161/.162，非 root `cyb`）**在线 DLedger 3 节点集群**端到端全 PASS（`osuse_rmq_cluster.py`）：

1. **在线部署**：逐节点 `deploy_one`（zypper 装 `java-21-openjdk-headless`、`_java_home` alts 定位 `/usr/lib64/jvm/java-21-openjdk-21`、防火墙放行 9876/10911/10909/10912/40911、官方 zip 解压、JVM 右尺寸、DLedger `broker.conf` 逐台派生、systemd namesrv+broker）→ 3 节点全 `ok`，耗时 ~120s。
2. **集群状态**：`mqadmin clusterList` 含 `RaftNode00` **3 副本**（`RaftCluster`），存在 **BID 0 主节点**；三台 broker(10911)+DLedger(40911) 端口均监听；`query_status` 3 节点全 `running` 且含集群总览。deploy 内建验证真实收发（Producer `SEND_OK`）+ 3 副本 commitLog 收敛。
3. **卸载零残留**（三台均检）：`rocketmq-broker`/`rocketmq-namesrv` unit、`rocketmq` 用户、`/opt/rocketmq`、`/tmp/rocketmq-all-*`、`/etc/sysctl.d/99-dk-rocketmq.conf`、`rocketmq-log-clean.timer`、9876/10911/10909/10912/40911 端口全部不存在。

**适配修复（`deploykit/components/rocketmq.py`，家族无关）：** 首次实测 3 节点部署全 ok 但内建验证的 Producer 步骤失败（空输出）。根因是 **DLedger 选主时序**——`clusterList` 的 `expect=RaftNode00` 在 broker 注册后即通过，但 raft **选主尚未完成**（无 BID 0 主行），一次性 Producer 因无 master 写路由立即失败。openSUSE 上 raft 收敛偏慢使其更易触发，但属共识固有、跨发行版共有。**修复**：新增 `_wait_leader`（轮询 clusterList 直至出现 `BID 0` 主行）+ Producer 纳入重试循环（路由缓存刷新前重试至 `SEND_OK`），不改 RHEL/Ubuntu 路径、不引入发行版专有分支。修复后全链路一次通过。

### 5.2 MySQL MGR 3 节点集群

openSUSE 16 三台真机（.160/.161/.162，非 root `cyb`）**在线 MySQL 8.0.28 MGR（Group Replication 单主）3 节点集群**端到端全 PASS（`osuse_mysql_mgr.py`）：

1. **在线部署**：三台 `deploy_one(role=mgr)`（zypper 装 `libaio1/libnuma1/tar/xz`——复用 `map_pkgs("suse")`、官方 minimal tar.xz 解包（含 `group_replication.so`）、`_compat_libs` 私有软链、`my.cnf` 逐台 `server-id` + `report_host` + `local_address=ip:3307` + `group_seeds`/`ip_allowlist` 三台）→ 首节点账号初始化 + `bootstrap` → 其余 `START GROUP_REPLICATION` 加入。耗时 ~127s。
2. **集群状态**：`performance_schema.replication_group_members` **3 成员 ONLINE**（**1 PRIMARY + 2 SECONDARY**，单主）；三台 3306(MySQL)+3307(GR) 端口监听；跨节点写主读备一致（`.160` 写、`.162` 读到）；`query_status` 3 节点全 running、detail 标注 MGR、pre 含 group members。
3. **卸载零残留**（三台均检）：`mysql` unit、`mysql` 用户、`/opt/mysql`、`/tmp/mysql-*`、`/usr/local/bin/{mysql,mysqldump}` 软链、3306/3307 端口全部不存在。耗时 ~24s。

**适配结论（家族无关，零改动）**：MySQL MGR 编排（bootstrap→join→跨节点写读）与 `teardown` 声明式卸载本身与发行版无关，openSUSE 复用既有 suse 依赖映射与 minimal 包自带插件，**未新增任何 suse 专有分支即一次全 PASS**；预探针确认三台 nft ruleset 为空、跨机 3307 “Connection refused”（路由通、无防火墙 REJECT），故 `firewall_open` 默认放行即可。

> 说明：平台 MySQL 的高可用多节点形态为 **MGR**（非 MHA 工具）；本节即用户所指 “MySQL MHA 多节点集群” 对应实现。

---

## 6. 其它未完成 / 后续事项

- 其余数据库 / 中间件 / 集群组件的 **HA / 集群多节点形态**均以「单机 + 关键多节点代表（PG HA、K8s HA/离线、RocketMQ DLedger 集群、MySQL MGR 集群）」覆盖；纯 zypper 依赖类组件（Redis/Nginx/ES/Nacos/Kafka）多节点与单机共用同一 `install_deps` suse 分支，无额外适配面。

---

## 7. 结论

openSUSE 16（Tumbleweed）在部署平台上已完成全组件适配与真机验证：
- **数据库 / 中间件 / 向量检索 / 基线** 共 19 个组件在线单机全部 PASS；PG（单机/主从/HA）、K8s（在线单 master / 在线 3-master HA / **离线单 master**）、**RocketMQ DLedger 3 节点集群（在线）**、**MySQL MGR 3 节点集群（在线）** 多节点形态全部 PASS。
- 所有适配经 `os_family` 三家族抽象隔离，`install_cmd/map_pkgs/pip/security/collect_os_pkgs` 与各组件 `family=="suse"` 分支互不侵入 RHEL / Ubuntu 路径。
- k8s 离线链路本轮补齐 suse 缺口（zypper 源注入收包闭包、ctr 软链、离线 family 探测驱动 SystemVerification 豁免），端到端制包→离线部署→卸载零残留全 PASS。
- RocketMQ DLedger 集群补测修复了选主时序导致的 Producer 验证失败（新增 `_wait_leader` + Producer 重试，家族无关），在线 3 节点部署→集群状态→卸载零残留全 PASS。
- MySQL MGR 集群补测零代码改动全 PASS（复用 suse 依赖映射 + minimal 包自带 `group_replication.so` + 声明式卸载），3 节点 ONLINE/单主/跨节点写读/卸载零残留链路贯通。
- 三台目标机恢复干净基线；控制端 server 已加载全部改动。
