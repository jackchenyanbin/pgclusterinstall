# sysctl-tune.sh 参数逐行说明与「优化前 → 优化后」对照

适用对象：`deploykit/scripts/sysctl-tune.sh`（v2.3）`build_params()` 参数数组
（注释落地后位于第 234–419 行；原数组区间 234–317 行）。

约定与边界：

- 脚本本体**仅新增中文注释**（+102 行），调优逻辑、参数取值、场景变量、备份/回滚机制零改动。
  证据：`bash -n` 通过；区间内非注释行与原文逐行一致（64 条 key 行、9 空行不变）；
  改动前后平台 `--dry-run` 变更清单逐字一致（130 条变更行，仅日志时间戳前缀归一化）；LF、无 BOM。
- 本文与脚本注释、前端「系统调优 → 校验结果」表的「含义」列（`deploykit/systune.py: PARAM_NOTES`）同源；
  前端列只展示短含义，四要素详解（作用/单位/取值依据/风险）以本文为准。
- 厂商源脚本升级时：脚本注释需人工合并；本文与 `PARAM_NOTES` 独立维护，不受字节级原样约定约束。

## 取值来源标注（对照表「优化前」列）

目标机 192.168.100.134（Rocky Linux 10.3，kernel 6.12.0-264.24.1.el10_3，15700MB / 8 核，root 实测可达）：

- `[实测]`：.134 当前 `sysctl -n` 实测，且确为调优前基线（验证后快照已恢复、或脚本取值与默认相同）。
- `[预设]`：.134 实测配置文件原文——管理员 `/etc/sysctl.d/99-sysctl.conf`、`/etc/sysctl.conf`
  与发行版 `/usr/lib/sysctl.d/*.conf`（开机基线）。**本机存在管理员预设，"优化前"并非内核裸默认**；
  部分键运行时被此前验证残留覆盖，故以配置原文为准并在注意事项说明。
- `[netns]`：.134 `unshare -n` 新网络命名空间 + 上述 net.* 预设重建实测（内核默认层，不写宿主全局键）。
- `[默认未实测]`：内核编译期默认；本机无干净测量源（.135/.136 不可达；inotify 为每用户 ucounts、
  userns 探测读回宿主值不可用），按内核文档常量标注，不臆造精确运行时数字。

## 一、逐行说明（与脚本注释同文）

### 文件句柄

- `fs.file-max=${S_FILEMAX}`：全系统文件句柄上限（个，非单进程）；=MEM_MB×32 并 clamp 到
  65536~2000000，11 场景同一公式、仅随内存变化（.134→502400）；过小全系统 EMFILE，
  过大浪费内核内存（每打开文件约 1KB 结构）；须与 nr_open、nofile 三者对齐。
- `fs.nr_open=${S_NR_OPEN}`：单进程 fd 天花板（个），ulimit -n 不得超过；与 file-max 同值；
  副作用：调低后已持有更高 ulimit 的进程 setrlimit 失败，业务重启才拿到新 LimitNOFILE。
- `fs.aio-max-nr=1048576`：系统 AIO 异步请求上限（个）；内核默认 65536 不够 InnoDB/PG native AIO，
  io_setup 会 EAGAIN；按需分配无预分配浪费。
- `fs.inotify.max_user_instances=8192`：每用户 inotify 实例上限（个，按用户非按进程）；默认 128，
  容器/IDE/文件同步易耗尽致 inotify_init EMFILE。
- `fs.inotify.max_user_watches=524288`：每用户 watch 上限（个）；每 watch 约 1KB，524288≈512MB 上限（按需）；
  k8s configmap 同步、前端构建 watch 依赖；内核默认仅 8192~65536。

### 端口与套接字

- `net.ipv4.ip_local_port_range=10240 65535`：出站临时端口范围；1024~10239 留给监听服务防冲突；
  约 5.5 万源端口/目的 IP；过窄 bind 会 EADDRNOTAVAIL。
- `net.ipv4.tcp_max_syn_backlog=${S_BACKLOG}`：半连接 SYN 队列（个）；场景取值见第三节；
  内核 <4.1 收敛 32768、≤3.10 收敛 65535；队列满走 syncookies 兜底或丢包；DB 场景故意不大避免掩盖过载。
- `net.core.somaxconn=${S_BACKLOG}`：listen 全连接 accept 队列（个）；实际=min(本值, 应用 listen backlog)，
  应用侧需同步调大；溢出丢 ACK 致客户端重传延迟。
- `net.core.netdev_max_backlog=32768`：每 CPU 收包 backlog（包）；万兆足够；过大增缓冲延迟（bufferbloat）；
  满丢包计 /proc/net/softnet_stat。

### 缓冲区（决定 BDP 上限）

- `net.ipv4.tcp_rmem=4096 131072 ${S_RMAX}`：TCP 收缓冲 min/default/max（字节）；max=单连接 BDP（带宽×RTT）
  上限，16MiB≈1.3Gbps@100ms；web/gateway/k8s/lowlatency S_RMAX=32MiB；autotuning 按需增长非预分配。
- `net.ipv4.tcp_wmem=4096 65535 ${S_WMAX}`：发送侧同义；WAL/复制流受益；S_WMAX 与 S_RMAX 同分布。
- `net.core.rmem_default=${S_RMEM_DEFAULT}`：非 TCP 套接字默认收缓冲（字节）；=S_RMAX/32
  （16MiB→524288、32MiB→1048576）；防每套接字默认超配（管理员预设 8MiB 偏大）。
- `net.core.rmem_max=${S_RMAX}`：SO_RCVBUF 上限（字节）；应用显式更大设置被截断；与 tcp_rmem max 对齐。
- `net.core.wmem_default=${S_RMEM_DEFAULT}`：默认发缓冲（字节）；理由同 rmem_default。
- `net.core.wmem_max=${S_WMAX}`：SO_SNDBUF 上限（字节）；场景分布同 rmem_max。
- `net.ipv4.tcp_mem=S_RMAX/4096 S_RMAX/2048 S_RMAX/1024`：TCP 全局内存压力三档 low/pressure/high
  （**单位：页（x86_64 为 4KB），必须严格递增**否则写入 EINVAL）；16MiB→4096 8192 16384、32MiB→8192 16384 32768；
  超 high 档 TCP 拒绝新内存分配；管理员预设若远超物理内存则压力档形同虚设，故按 rmax 重新推导。

### TIME_WAIT / 孤儿连接

- `net.ipv4.tcp_max_tw_buckets=${S_TW}`：全系统 TIME_WAIT 上限（个）；场景见第三节；超限直接销毁 TW
  并打印 overflow 告警；过小高并发短连接下频繁重置连接。
- `net.ipv4.tcp_max_orphans=65536`：孤儿套接字（无进程引用）上限（个）；超限直接 RST；
  百万级预设过宽失去保护，过小误杀合法收尾连接。
- `net.ipv4.tcp_tw_reuse=1`：允许 outbound 新连接复用 TW（布尔）；仅 connect 侧生效、listen 侧无效
  （tw_recycle 已于 4.12 移除）；依赖 timestamps=1 的 PAWS 防旧包串扰，关时间戳则失效（NAT 环境经典坑）。
- `net.ipv4.tcp_fin_timeout=30`：FIN_WAIT_2 孤儿态超时（秒）；只影响无进程引用的 FIN_WAIT_2；
  30s 减少误杀慢关闭；过短截断合法收尾、过长积压孤儿。
- `net.ipv4.tcp_orphan_retries=3`：孤儿连接重置前重试次数（次）；0=沿用系统默认（约 8 次）；
  3 加速死孤儿清理；过小误杀弱网。

### KeepAlive（长连接微服务关键）

- `net.ipv4.tcp_keepalive_time=300`：空闲首探时间（秒）；比内核默认 7200 更快发现 LB/防火墙静默断连；
  过短海量 idle 连接探测流量增大。
- `net.ipv4.tcp_keepalive_intvl=30`：探测间隔（秒）；判死=time+intvl×probes=450s。
- `net.ipv4.tcp_keepalive_probes=5`：判死探测次数（次）；容忍瞬时抖动，过少误杀。
- `net.ipv4.tcp_slow_start_after_idle=0`：空闲后重启慢启动（布尔）；0 避免长连接 idle 后突发 cwnd
  重置的吞吐量悬崖；代价是突发瞬时压网。

### SYN Flood 防护（保留 PAWS / 时间戳）

- `net.ipv4.tcp_syncookies=1`：SYN 队列满 syncookie 兜底（布尔）；cookie 连接损失部分 TCP 选项
  （靠 timestamps 补偿）；仅应急非常态。
- `net.ipv4.tcp_timestamps=1`：时间戳 PAWS/RTT（布尔）；tw_reuse 与 syncookies 选项补偿的前提；每包约 12B。
- `net.ipv4.tcp_syn_retries=3`：主动 SYN 重试（次）；≈15s 建连超时；过少瞬时抖动即失败、过多 hang connect。
- `net.ipv4.tcp_synack_retries=3`：被动 SYNACK 重试（次）；决定半连接占用时长。
- `net.ipv4.tcp_retries2=15`：已建立数据重试判死（次）；内核默认量级（分钟级）；过小（如 5）十几秒判死
  易误杀瞬时抖动，过大故障发现慢。
- `net.ipv4.tcp_window_scaling=1`：窗口缩放（布尔）；>64KB 窗口前提，关闭吞吐封顶 64KB/RTT。
- `net.ipv4.tcp_mtu_probing=1`：MTU 黑洞探测（布尔）；ICMP 被墙路径启用 PLPMTUD 防 PMTUD 挂死。

### 连接跟踪

- `net.netfilter.nf_conntrack_max=${S_CTMAX}`：跟踪表条目上限（个）；场景原始值见第三节，再按内存三档
  clamp（<3G/[65536,262144]、<8G/[262144,1048576]、<16G/[1048576,2097152]）；表满丢新连接（dmesg table full）；
  每条目约 320B；**模块不存在时脚本探测跳过并告警**（.134 即此情况，校验表记 N/A）。
- `net.nf_conntrack_max=${S_CTMAX}`：上项旧路径别名；双写防旧内核/模块路径分歧。
- `net.netfilter.nf_conntrack_buckets=${S_CTBUCKETS}`：哈希桶数（个）；=S_CTMAX/4 保持链长≈4；每桶约 64B。
- `..._tcp_timeout_established=3600`：established 跟踪超时（秒）；内核默认 432000（5 天）致死连接长期占表；
  3600 折中；过短断 idle 长连接（复制/DB）。
- `..._tcp_timeout_time_wait=30` / `..._fin_wait=30` / `..._close_wait=30`：默认 120/120/60 → 30，加速条目释放。
- `..._tcp_timeout_last_ack=30`：与内核默认同，显式声明便于审计。
- `..._tcp_timeout_syn_sent=20` / `..._syn_recv=20`：默认 120/60 → 20，失败建连快速出表。
- `net.netfilter.nf_conntrack_icmp_timeout=10`：默认 30 → 10。

### 内核安全

- `net.ipv4.icmp_echo_ignore_broadcasts=1`：忽略广播 ping；smurf 放大防护；默认已 1，显式声明便于审计。
- `net.ipv4.icmp_ignore_bogus_error_responses=1`：忽略不合规 ICMP 错误；防坏路由器日志洪泛；默认已 1。
- `net.ipv4.conf.all.rp_filter=${S_RPF}`：反向路径过滤（0 关/1 严格/2 宽松）；k8s=0（CNI 非对称路径否则
  Pod 互通失败）、其余=1；严格模式丢非对称路由包（多网卡/策略路由需注意）。
- `net.ipv4.conf.default.rp_filter=${S_RPF}`：新建接口默认值；仅影响新接口，存量需 all 或逐接口改。
- `net.ipv4.ip_forward=${S_IPFWD}`：IPv4 转发；k8s/docker=1（容器桥接必需）、其余=0；非容器主机开启扩大攻击面。
- `net.ipv4.conf.all.accept_redirects=0` / `secure_redirects=0`：防路由表投毒；"安全"重定向亦可伪造。
- `net.ipv4.conf.all.send_redirects=0`：非路由器不应发送，减少拓扑信息泄露。
- `net.ipv4.conf.all.accept_source_route=0`：源路由可绕过防火墙路径，经典加固项。
- `kernel.dmesg_restrict=1`：dmesg 需 CAP_SYSLOG；防内核信息泄露；副作用监控脚本需 root。
- `fs.suid_dumpable=0`：setuid 进程 coredump 策略（0 禁/1 可调试/2 root 可读 dump）；防凭据随 dump 泄露；
  代价失去 setuid 崩溃现场（发行版 systemd-coredump 预设 2）。

### 虚拟内存

- `vm.swappiness=${S_SWAP}`：swap 倾向（0~100）；mysql/pgsql/redis/lowlatency=1、其余=10；DB 页缓存宝贵，
  swap 致延迟悬崖；**取 1 而非 0**：保留 OOM 前最后缓冲，0 在内存压力下可能直接 OOM kill。
- `vm.overcommit_memory=${S_OVERCOMMIT}`：overcommit 策略（0 启发/1 总是允许/2 严格）；redis=1
  （fork RDB 必需否则 ENOMEM）、其余=0；2 严格=swap+RAM×ratio%（ratio 为百分比），配错致 malloc 失败。
- `vm.max_map_count=262144`：单进程 VMA 上限（个）；ES/JVM mmap 需≥262144；每 VMA 约 200B；
  注意部分发行版预设 1048576，本值更低，极多映射进程需复核。
- `vm.dirty_background_ratio=${S_DIRTY_BG}`：后台回写启动阈值（占可用内存%）；pgsql/general/web/gateway/k8s=5、
  其余=10；尽早后台回写削 IO 尖峰；过低回写频繁伤吞吐。
- `vm.dirty_ratio=${S_DIRTY_RATIO}`：同步回写节流阈值（%）；pgsql=10、mysql/redis=30、
  jvm/middleware/docker/lowlatency=25、其余=20；超阈值写进程被强制同步刷盘（延迟尖峰）；
  pgsql WAL fsync 频繁，调低削平 checkpoint 集中刷盘尖峰。
- `vm.dirty_expire_centisecs=3000`：脏页过期（centisecs=1/100 秒）；30s 与内核默认同；过短失写合并、
  过长加大掉电丢失窗口。
- `vm.dirty_writeback_centisecs=500`：周期回写间隔（centisecs）；5s 与默认同；0=禁周期回写（危险）。
- `vm.vfs_cache_pressure=100`：dentry/inode 回收倾向（%）；与默认同；>100 伤 FS 性能、<100 留缓存耗内存。

### softirq 预算

- `net.core.netdev_budget=300`：NAPI 单轮收包预算（包）；与默认同；过大独占 CPU 恶化尾延迟、过小中断增多。
- `net.core.netdev_budget_usecs=2000`：NAPI 单轮时间预算（微秒）；2ms 与默认同；与 budget 共同限 softirq 占用。

## 二、「优化前 → 优化后」对照表（pgsql @ .134）

| 参数 key | 中文含义 | 优化前取值 | 优化后（pgsql） | 影响/注意事项 |
|---|---|---|---|---|
| fs.file-max | 全系统文件句柄上限（个） | 1024000 [预设/实测] | 502400 | MEM_MB×32 clamp[65536,2000000]，全场景同公式；须与 nr_open/nofile 对齐 |
| fs.nr_open | 单进程 fd 天花板（个） | 1073741816 [实测，历史残留；内核默认 1048576] | 502400 | 调低后旧进程 setrlimit 失败；业务重启生效 |
| fs.aio-max-nr | 系统 AIO 请求上限（个） | 65536 [默认未实测] | 1048576 | native AIO 不足致 io_setup EAGAIN |
| fs.inotify.max_user_instances | 每用户 inotify 实例（个） | 128 [默认未实测] | 8192 | 耗尽致 inotify_init EMFILE；按用户计 |
| fs.inotify.max_user_watches | 每用户 watch（个） | 8192（部分 64 位内核 65536）[默认未实测] | 524288 | 每 watch≈1KB，上限≈512MB 按需 |
| net.ipv4.ip_local_port_range | 出站临时端口范围 | 1024 65000 [预设] | 10240 65535 | 低位留给监听服务；过窄 bind EADDRNOTAVAIL |
| net.ipv4.tcp_max_syn_backlog | 半连接 SYN 队列（个） | 16384 [预设/实测] | 8192 | 低于本机预设：DB 建连速率有限，队列过大掩盖过载 |
| net.core.somaxconn | listen 全连接队列（个） | 1024 [预设/实测] | 8192 | 实际=min(本值, 应用 backlog)，应用需同步调大 |
| net.core.netdev_max_backlog | 每 CPU 收包 backlog（包） | 262144 [预设] | 32768 | 低于预设：过大队列增缓冲延迟 |
| net.ipv4.tcp_rmem | TCP 收缓冲（字节） | 4096 87380 4194304 [预设] | 4096 131072 16777216 | max=BDP 上限；32MiB 场景见第三节 |
| net.ipv4.tcp_wmem | TCP 发缓冲（字节） | 4096 16384 4194304 [预设] | 4096 65535 16777216 | 同上 |
| net.core.rmem_default | 默认收缓冲（字节） | 8388608 [预设；开机写入顺序或受 rmem_max 钳制，netns 重建实测 524288] | 524288 | =S_RMAX/32；防每套接字超配 |
| net.core.rmem_max | SO_RCVBUF 上限（字节） | 16777216 [预设/实测] | 16777216 | 应用显式更大设置被截断 |
| net.core.wmem_default | 默认发缓冲（字节） | 8388608 [预设，同上钳制说明] | 524288 | 同 rmem_default |
| net.core.wmem_max | SO_SNDBUF 上限（字节） | 16777216 [预设/实测] | 16777216 | 同 rmem_max |
| net.ipv4.tcp_mem | TCP 全局内存三档（页） | 94500000 915000000 927000000 [预设≈360GiB/3.4TiB/3.45TiB，失配] | 4096 8192 16384 | =S_RMAX/4096、/2048、/1024；严格递增；超 high 拒绝新分配 |
| net.ipv4.tcp_max_tw_buckets | TIME_WAIT 上限（个） | 6000 [预设/实测] | 32768 | 超限销毁 TW 并告警 overflow |
| net.ipv4.tcp_max_orphans | 孤儿套接字上限（个） | 3276800 [预设] | 65536 | 超限直接 RST；预设过宽失去保护 |
| net.ipv4.tcp_tw_reuse | outbound 复用 TW（布尔） | 1 [预设/实测] | 1（不变） | 仅 connect 侧；依赖 timestamps PAWS |
| net.ipv4.tcp_fin_timeout | FIN_WAIT_2 超时（秒） | 10 [预设] | 30 | 放宽预设 10s 减少误杀慢关闭 |
| net.ipv4.tcp_orphan_retries | 孤儿重试次数（次） | 0 [netns，0=沿用默认] | 3 | 加速死孤儿清理 |
| net.ipv4.tcp_keepalive_time | 空闲首探（秒） | 600 [预设/实测] | 300 | 更快发现静默断连 |
| net.ipv4.tcp_keepalive_intvl | 探测间隔（秒） | 15 [预设] | 30 | 判死=450s |
| net.ipv4.tcp_keepalive_probes | 判死次数（次） | 3 [预设] | 5 | 容忍瞬时抖动 |
| net.ipv4.tcp_slow_start_after_idle | 空闲后慢启动（布尔） | 1 [netns] | 0 | 长连接 idle 后突发不重置 cwnd |
| net.ipv4.tcp_syncookies | SYN 满兜底（布尔） | 1 [预设/实测] | 1（不变） | 仅应急非常态 |
| net.ipv4.tcp_timestamps | 时间戳 PAWS（布尔） | 1 [netns/实测] | 1（不变） | tw_reuse/syncookies 前提 |
| net.ipv4.tcp_syn_retries | 主动 SYN 重试（次） | 2 [预设] | 3 | ≈15s 建连超时 |
| net.ipv4.tcp_synack_retries | 被动 SYNACK 重试（次） | 2 [预设] | 3 | 半连接占用时长 |
| net.ipv4.tcp_retries2 | 已建立判死重试（次） | 5 [预设] | 15 | 预设 5 次十几秒判死过激易误杀 |
| net.ipv4.tcp_window_scaling | 窗口缩放（布尔） | 1 [预设/实测] | 1（不变） | >64KB 窗口前提 |
| net.ipv4.tcp_mtu_probing | MTU 黑洞探测（布尔） | 0 [netns] | 1 | 防 PMTUD 挂死 |
| net.netfilter.nf_conntrack_max | 跟踪条目上限（个） | N/A（模块未加载，实测） | 1048576 | pgsql 原始 262144 经 8–16G 内存档 clamp 提升；表满丢新连接；无模块跳过告警 |
| net.nf_conntrack_max | 旧路径别名（个） | N/A | 同 max | 双写防路径分歧 |
| net.netfilter.nf_conntrack_buckets | 哈希桶（个） | N/A | 262144 | =S_CTMAX/4；每桶≈64B |
| net.netfilter.nf_conntrack_tcp_timeout_established | established 超时（秒） | N/A（默认 432000=5 天）[默认未实测] | 3600 | 过短断 idle 长连接 |
| net.netfilter.nf_conntrack_tcp_timeout_time_wait | TW 超时（秒） | N/A（默认 120）[默认未实测] | 30 | 加速释放 |
| net.netfilter.nf_conntrack_tcp_timeout_fin_wait | FIN_WAIT 超时（秒） | N/A（默认 120）[默认未实测] | 30 | 同上 |
| net.netfilter.nf_conntrack_tcp_timeout_close_wait | CLOSE_WAIT 超时（秒） | N/A（默认 60）[默认未实测] | 30 | 同上 |
| net.netfilter.nf_conntrack_tcp_timeout_last_ack | LAST_ACK 超时（秒） | N/A（默认 30）[默认未实测] | 30（不变） | 与默认同 |
| net.netfilter.nf_conntrack_tcp_timeout_syn_sent | SYN_SENT 超时（秒） | N/A（默认 120）[默认未实测] | 20 | 失败建连快速出表 |
| net.netfilter.nf_conntrack_tcp_timeout_syn_recv | SYN_RECV 超时（秒） | N/A（默认 60）[默认未实测] | 20 | 同上 |
| net.netfilter.nf_conntrack_icmp_timeout | ICMP 超时（秒） | N/A（默认 30）[默认未实测] | 10 | 同上 |
| net.ipv4.icmp_echo_ignore_broadcasts | 忽略广播 ping（布尔） | 1 [netns/实测] | 1（不变） | smurf 防护 |
| net.ipv4.icmp_ignore_bogus_error_responses | 忽略非法 ICMP 错误（布尔） | 1 [netns/实测] | 1（不变） | 防日志洪泛 |
| net.ipv4.conf.all.rp_filter | 反向路径过滤（0/1/2） | 0 [实测；发行版通配预设未作用于 all] | 1（k8s=0） | 严格模式丢非对称路由包；k8s CNI 必须 0 |
| net.ipv4.conf.default.rp_filter | 新接口默认 rp_filter | 1 [预设 50-redhat/实测] | 1（k8s=0） | 仅影响新接口 |
| net.ipv4.ip_forward | IPv4 转发（布尔） | 0 [实测/netns] | 0（k8s/docker=1） | 容器桥接必需；非容器主机扩大攻击面 |
| net.ipv4.conf.all.accept_redirects | 接受 ICMP 重定向（布尔） | 0 [预设/实测] | 0（不变） | 防路由表投毒 |
| net.ipv4.conf.all.secure_redirects | 仅网关重定向（布尔） | 0 [预设/实测] | 0（不变） | 亦可伪造 |
| net.ipv4.conf.all.send_redirects | 发送重定向（布尔） | 0 [预设/实测] | 0（不变） | 非路由器不应发送 |
| net.ipv4.conf.all.accept_source_route | 接受源路由包（布尔） | 0 [预设/实测] | 0（不变） | 可绕防火墙 |
| kernel.dmesg_restrict | dmesg 需 CAP_SYSLOG（布尔） | 1 [实测，历史加固残留；内核默认 0] | 1 | 监控脚本需 root |
| fs.suid_dumpable | setuid coredump（0/1/2） | 2 [预设 50-coredump/实测] | 0 | 防凭据泄露；失去 setuid 崩溃现场 |
| vm.swappiness | swap 倾向（0~100） | 60 [实测] | 1 | 1 而非 0 保留 OOM 前缓冲 |
| vm.overcommit_memory | overcommit（0/1/2） | 0 [实测] | 0（redis=1） | Redis fork RDB 需 1 |
| vm.max_map_count | 单进程 VMA 上限（个） | 1048576 [预设 10-map-count/实测] | 262144 | 低于发行版预设，极多映射进程需复核 |
| vm.dirty_background_ratio | 后台回写阈值（%） | 10 [实测=默认] | 5 | 尽早回写削 IO 尖峰 |
| vm.dirty_ratio | 同步回写阈值（%） | 20 [实测] | 10 | 超阈值写进程强制同步刷盘；削 checkpoint 尖峰 |
| vm.dirty_expire_centisecs | 脏页过期（1/100 秒） | 3000 [实测=默认] | 3000（不变） | 30s |
| vm.dirty_writeback_centisecs | 周期回写间隔（1/100 秒） | 500 [实测=默认] | 500（不变） | 5s；0 危险 |
| vm.vfs_cache_pressure | 元数据缓存回收（%） | 100 [实测=默认] | 100（不变） | >100 伤 FS 性能 |
| net.core.netdev_budget | NAPI 包预算（包） | 300 [实测=默认] | 300（不变） | 过大恶化尾延迟 |
| net.core.netdev_budget_usecs | NAPI 时间预算（微秒） | 2000 [实测=默认] | 2000（不变） | 2ms |

## 三、场景变量速查（resolve_baseline，脚本 104–228 行）

| 变量 | general | web | gateway | jvm | mysql | pgsql | redis | middleware | k8s | docker | lowlatency |
|---|---|---|---|---|---|---|---|---|---|---|---|
| S_BACKLOG | 32768 | 65535 | 131072 | 32768 | 8192 | 8192 | 32768 | 32768 | 131072 | 32768 | 65535 |
| S_RMAX/S_WMAX | 16M | 32M | 32M | 16M | 16M | 16M | 16M | 16M | 32M | 16M | 32M |
| S_TW | 65536 | 131072 | 1048576 | 65536 | 32768 | 32768 | 65536 | 65536 | 524288 | 131072 | 131072 |
| S_CTMAX（clamp 前） | 1048576 | 2097152 | 4194304 | 1048576 | 262144 | 262144 | 1048576 | 1048576 | 4194304 | 2097152 | 2097152 |
| S_SWAP | 10 | 10 | 10 | 10 | 1 | 1 | 1 | 10 | 10 | 10 | 1 |
| S_DIRTY_BG | 5 | 5 | 5 | 10 | 10 | 5 | 10 | 10 | 5 | 10 | 10 |
| S_DIRTY_RATIO | 20 | 20 | 20 | 25 | 30 | 10 | 30 | 25 | 20 | 25 | 25 |
| S_RPF | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 1 | 0 | 1 | 1 |
| S_IPFWD | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 | 1 | 0 |
| S_OVERCOMMIT | 0 | 0 | 0 | 0 | 0 | 0 | 1 | 0 | 0 | 0 | 0 |

公式与收敛（全场景通用）：

- `S_FILEMAX=S_NR_OPEN`=clamp(MEM_MB×32, 65536, 2000000)；`S_NOFILE` 按场景 clamp[65535, 系统当前 nr_open]
  （上限为脚本启动时读入的 `NR_OPEN`，非 `S_NR_OPEN`；gateway 等 nofile>filemax 场景两者不同）。
- `S_CTBUCKETS`=S_CTMAX/4；`S_RMEM_DEFAULT`=S_RMAX/32；`tcp_mem`=S_RMAX/4096、/2048、/1024（页）。
- 内存收敛 S_CTMAX：<3G→clamp[65536,262144]；<8G→[262144,1048576]；<16G→[1048576,2097152]；≥16G 不收敛。
  （.134 15700MB：pgsql 262144→1048576。）
- 内核收敛：<4.9 关 BBR；<4.1 backlog/TW=32768；3.x 且 ≤3.10 backlog/TW=65535。
- 命令行覆盖：--no-bbr/--tfo/--no-tfo/--thp 优先于场景默认。

## 四、校验记录（注释落地时）

- `bash -n`（Git Bash）：exit 0。
- 结构校验：区间 234–419 内 64 条 key 行与原文逐行一致、9 空行不变、新增 102 行全为 `    #` 注释。
- 行为校验：平台 `POST /deploy/api/systune/dry-run`（pgsql @ .134）改动前后各 130 条变更行，
  归一化日志时间戳前缀后逐字一致（DIFF PASS）。
- 编码：LF（CRLF=0）、无 BOM；字节数 39902 → 50501（仅注释增量）。
- 复核修订（三处说明与 case 分支逐条比对后）：tcp_mem 预设量级换算改为 ≈360GiB/3.4TiB/3.45TiB
  （页×4KiB；原文 354GB/3.4TB/3.5TB 混用进制且首档错）；overcommit 严格档补 ratio 百分比；
  页大小注明 x86_64 前提；S_NOFILE clamp 上限明确为系统当前 nr_open。仅注释/文档措辞修订、
  行数不变；复验 `bash -n` exit 0、STRUCT PASS（64 key 行/9 空行/113 注释行不变），字节 50501 → 50526。

## 五、平台可编辑清单：分组与路径展示（仅展示层，不改调优逻辑）

- 分组来源：`deploykit/systune.py` 导入时解析脚本 `build_params` 的分组注释
  （`# ---------- 组名 ----------`），经 `/api/systune/scenarios` 的 `param_groups` 下发
  （分组 key/中文名/排序/键清单）；脚本日后新增分组前端自动跟随。无分组注释的
  条件装配键（vm.min_free_kbytes）归「其他参数」兜底组；用户自定义新增行若命中
  脚本分组的键（本场景未装配时）自动路由归入该组，与脚本同源不自造归属，同键只
  渲染一次（修复重复渲染导致的重置/移除失效），其余归「自定义新增」组；被删除
  （标记移除）行仍留在原分组内维持划线+恢复样式。
- 折叠/过滤：默认全部展开（清单是编辑主工作区，已修改/高风险/删除行需保持可见）；
  点分组标题折叠/展开；按参数名/含义过滤时自动展开命中分组、隐藏无命中分组，
  无命中给出空态提示。折叠/过滤不影响编辑状态（overrides/deletes/customs/基线）。
- 路径展示：预览区/确认弹窗/执行结果区按主机给出备份目录与配置文件绝对路径，
  全部取自脚本真实输出（报告「备份目录/生效文件」行、「写入 systemd drop-in/写入 PAM
  限制/内核参数 ->」日志、「备份 f ->」行、dry-run 打印的 sed/printf 命令行），前后端均不
  硬编码猜测路径。dry-run 阶段备份目录尚未创建，以「预计路径/执行时生成」措辞区分；
  区分「生成/修改」与「upsert 修改既有配置」（dry-run sed 行证实既有文件）。
- 备份与回滚关系（确认弹窗同步提示）：回滚按备份目录 MANIFEST 清单整文件恢复（P 标记），
  本次新建文件会被删除（A 标记）；服务瘦身原状态记入 SERVICES 一并恢复。回滚入口与
  快照恢复能力不变。