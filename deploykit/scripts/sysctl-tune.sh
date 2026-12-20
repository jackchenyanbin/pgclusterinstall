#!/usr/bin/env bash
# ==============================================================================
#  文件名   : sysctl-tune.sh
#  版本     : v2.3 (场景化版)
#  用途     : Linux 系统资源限制 / 内核参数 / BBR 场景化调优
#  来源     : 基于公开文章《生产环境Linux高并发、高性能优化脚本》整理、重构、纠错
#  适用     : CentOS 7/8·9、Rocky·Alma 8·9、Debian 12/13、Kylin V10、UOS
#  依赖     : bash 4+、systemd（可选）、procps(sysctl)、modinfo(kmod，可选)
#
#  用法     : ./sysctl-tune.sh <场景> [选项]
#  场景列表 : ./sysctl-tune.sh --list
#
#  设计原则 :
#    1. drop-in 隔离  : 只写 /etc/sysctl.d/99-tuning.conf，绝不污染 /etc/sysctl.conf
#    2. 幂等          : 键存在则更新值，不重复追加；重复执行结果一致
#    3. 场景优先      : 按业务角色定值，而非一刀切"高性能"
#    4. 探测优先      : 写入前先探测内核/模块是否支持，不支持则跳过并告警
#    5. 可回滚        : 统一备份目录 + 一键 rollback
#    6. 默认保守      : 高风险动作（挂载 tmpfs、改 THP）需显式开关
# ==============================================================================

set -uo pipefail

readonly VERSION="2.3"
readonly SYSCTL_FILE="/etc/sysctl.d/99-tuning.conf"
readonly LIMITS_FILE="/etc/security/limits.d/99-tuning.conf"
readonly MODULES_FILE="/etc/modules-load.d/tuning.conf"
readonly FSTAB="/etc/fstab"

# ------------------------------------------------------------------ 运行参数 --
SCENARIO=""
DRY_RUN=0
APPLY_NOW=1
WITH_TMPFS=0
THP_OPT=""            # empty = 场景默认；可强制 never|madvise|always
ENABLE_TFO=""         # empty = 场景默认；--tfo=1 强制开 / --no-tfo=0 强制关
ENABLE_BBR=""         # empty = 场景默认；可强制 0|1
PERSIST_THP=0
NO_LIMITS_D=0
SLIM_SERVICES=0
IO_CPU_TUNE=0
OVERRIDES_FILE=""     # 平台下发的自定义覆盖文件（key=value / -key），空=纯场景默认
BACKUP_ROOT="/var/backups/sysctl-tune"

# -------------------------------------------------------------------- 工具函数 --
log()  { printf '[%s] \033[32m>>\033[0m %s\n' "$(date +%H:%M:%S)" "$*"; }
info() { printf '[%s]    %s\n' "$(date +%H:%M:%S)" "$*"; }
warn() { printf '[%s] \033[33m!! %s\033[0m\n' "$(date +%H:%M:%S)" "$*"; }
err()  { printf '[%s] \033[31mXX %s\033[0m\n' "$(date +%H:%M:%S)" "$*"; }
die()  { err "$*"; exit 1; }

trim() { local s="$*"; s="${s#"${s%%[![:space:]]*}"}"; s="${s%"${s##*[![:space:]]}"}"; printf '%s' "$s"; }
sed_escape() { printf '%s' "$1" | sed -e 's/[]\/$*.^[]/\\&/g'; }
clamp() { local v=$1 lo=$2 hi=$3; [ "$v" -lt "$lo" ] && v=$lo; [ "$v" -gt "$hi" ] && v=$hi; printf '%s' "$v"; }

# 安全写入：dry-run 模式只打印不落盘
safe_cmd() { if [ "$DRY_RUN" -eq 1 ]; then printf '   \033[36m[dry-run]\033[0m %s\n' "$*"; else eval "$@"; fi; }

# ================================================================ 环境探测 ====
MEM_KB=$(awk '/MemTotal/{printf "%d", $2}' /proc/meminfo)
MEM_MB=$(( MEM_KB / 1024 ))
NCPU=$(nproc 2>/dev/null || echo 1)
NR_OPEN=$(cat /proc/sys/fs/nr_open 2>/dev/null || echo 1048576)
KERNEL_RAW=$(uname -r)
KERNEL_VER=${KERNEL_RAW%%-*}
K_MAJOR=${KERNEL_VER%%.*}
K_REST=${KERNEL_VER#*.}
K_MINOR=${K_REST%%.*.}
IS_VIRT=$(systemd-detect-virt 2>/dev/null || echo none)

have_mod() { modinfo "$1" >/dev/null 2>&1 || [ -d "/sys/module/$1" ]; }
have_key() { [ -e "/proc/sys/${1//.//}" ]; }
kernel_ge() { # kernel_ge 4.9
  [ "$K_MAJOR" -gt "${1%%.*}" ] && return 0
  [ "$K_MAJOR" -eq "${1%%.*}" ] && [ "$K_MINOR" -ge "${1#*.}" ]
}

# ============================================================ 场景注册表 ======
scenario_desc() {
  case "$1" in
    general)      echo "通用基线：不跑业务专用服务的安全默认值" ;;
    web)          echo "Nginx / Apache 反向代理、静态资源、Web 接入层" ;;
    gateway)      echo "API 网关 / SLB 入口：高并发短连接、连接数极多" ;;
    jvm)          echo "Java / Spring Cloud 微服务节点" ;;
    mysql)        echo "MySQL / MariaDB 数据库节点" ;;
    pgsql)        echo "PostgreSQL 数据库节点" ;;
    redis)        echo "Redis 缓存 / 会话存储节点" ;;
    middleware)   echo "数据库 + 缓存 + 应用混部（中小规格机器）" ;;
    k8s)          echo "Kubernetes 节点（CNI / 容器运行时）" ;;
    docker)       echo "Docker 容器主机（桥接网络 / 端口映射）" ;;
    lowlatency)   echo "交易 / 撮合 / 游戏：极端尾延迟敏感" ;;
    *)            return 1 ;;
  esac
}

# ======================================================== 场景参数决策 =========
resolve_baseline() {
  # ---- 默认（通用基线）
  local filemax=$(( MEM_MB * 32 )) nofile=1000000 backlog=32768
  local rmax=16777216 wmax=16777216 tw=65536 ctmax=1048576
  local swappiness=10 dirty_bg=5 dirty_ratio=20 minfree=""
  local use_cc=1 use_tfo=0 ip_forward=0 rp_filter=1 overcommit=0
  local thp_default="madvise"

  case "$SCENARIO" in
    general)
      ;;
    web)
      nofile=1000000; backlog=65535
      rmax=33554432; wmax=33554432; tw=131072; ctmax=2097152
      dirty_bg=5; dirty_ratio=20
      use_tfo=1
      ;;
    gateway)
      # 入口层：连接生命周期极短 → TIME_WAIT 与端口复用是主要矛盾
      nofile=2000000; backlog=131072
      rmax=33554432; wmax=33554432
      tw=1048576; ctmax=4194304
      use_tfo=1
      ;;
    jvm)
      # JVM：metaspace + 直接内存易触发高频内存波动，必须留 swap 缓冲
      nofile=65535; backlog=32768
      rmax=16777216; wmax=16777216; tw=65536; ctmax=1048576
      swappiness=10; dirty_bg=10; dirty_ratio=25
      thp_default="never"          # 避免 GC 停顿随大页分配波动
      minfree=$(( MEM_MB * 16 ))
      ;;
    mysql)
      # InnoDB 依赖页缓存 + 无 swap；backlog 不能过小，否则高并发下直接丢连接
      nofile=65535; backlog=8192
      rmax=16777216; wmax=16777216
      tw=32768; ctmax=262144
      swappiness=1; dirty_bg=10; dirty_ratio=30
      thp_default="never"
      minfree=$(( MEM_MB * 32 ))
      ;;
    pgsql)
      # PostgreSQL：每连接一进程 + 重度依赖 OS 页缓存；WAL fsync 频繁
      # 低 dirty 阈值让内核尽早后台回写，削平 checkpoint 集中刷盘的 IO 尖峰
      nofile=65535; backlog=8192
      rmax=16777216; wmax=16777216
      tw=32768; ctmax=262144
      swappiness=1; dirty_bg=5; dirty_ratio=10
      thp_default="never"          # PG 官方建议关闭 THP，避免分配延迟抖动
      minfree=$(( MEM_MB * 32 ))
      ;;
    redis)
      # Redis 官方硬性要求：overcommit_memory=1 + THP=never + 禁 swap
      nofile=1000000; backlog=32768
      rmax=16777216; wmax=16777216; tw=65536; ctmax=1048576
      swappiness=1; dirty_bg=10; dirty_ratio=30
      overcommit=1
      thp_default="never"
      minfree=$(( MEM_MB * 32 ))
      ;;
    middleware)
      # 混部：内存被多方竞争，swap 不能设 0，缓冲区不宜过大
      nofile=200000; backlog=32768
      rmax=16777216; wmax=16777216; tw=65536; ctmax=1048576
      swappiness=10; dirty_bg=10; dirty_ratio=25
      thp_default="never"
      minfree=$(( MEM_MB * 32 ))
      ;;
    k8s)
      # 节点：需 ip_forward；CNI 依赖 bridge-nf 桥接；rp_filter 必须放开否则 Pod 互通失败
      nofile=2000000; backlog=131072
      rmax=33554432; wmax=33554432; tw=524288; ctmax=4194304
      ip_forward=1; rp_filter=0
      swappiness=10
      thp_default="never"
      ;;
    docker)
      # 容器主机：需 ip_forward；容器短连接多，conntrack 表适度放大
      # rp_filter 保持 1：普通桥接网络不需要放开（区别于 k8s CNI 场景）
      nofile=1000000; backlog=32768
      rmax=16777216; wmax=16777216; tw=131072; ctmax=2097152
      ip_forward=1
      swappiness=10; dirty_bg=10; dirty_ratio=25
      thp_default="never"
      minfree=$(( MEM_MB * 16 ))
      ;;
    lowlatency)
      nofile=1000000; backlog=65535
      rmax=33554432; wmax=33554432; tw=131072; ctmax=2097152
      swappiness=1; dirty_bg=10; dirty_ratio=25
      thp_default="never"
      minfree=$(( MEM_MB * 16 ))
      ;;
  esac

  # ---- 场景/命令行覆盖
  [ -n "$ENABLE_BBR" ] && use_cc="$ENABLE_BBR"
  [ "$ENABLE_TFO" = "1" ] && use_tfo=1
  [ "$ENABLE_TFO" = "0" ] && use_tfo=0
  [ -n "$THP_OPT" ] && thp_default="$THP_OPT"

  # ---- 随内核能力自动收敛
  if ! kernel_ge 4.9; then
    use_cc=0; warn "内核 ${KERNEL_VER} < 4.9，BBR 不可用，已自动关闭"
  fi
  if ! kernel_ge 4.1; then
    backlog=32768; tw=32768; warn "内核 ${KERNEL_VER} < 4.1，backlog/TIME_WAIT 上限收敛"
  fi
  if [ "$K_MAJOR" -eq 3 ] && [ "$K_MINOR" -le 10 ]; then
    backlog=65535; tw=65535; warn "内核 <= 3.10，backlog/TIME_WAIT 上限收敛为 65535"
  fi

  # ---- 随内存自动收敛
  # 小内存机器不能照搬大机器的连接跟踪表：桶表约 64B/桶 + 每条目约 320B
  if   [ "$MEM_MB" -lt 3072 ];  then ctmax=$(clamp "$ctmax" 65536 262144)
  elif [ "$MEM_MB" -lt 8192 ];  then ctmax=$(clamp "$ctmax" 262144 1048576)
  elif [ "$MEM_MB" -lt 16384 ]; then ctmax=$(clamp "$ctmax" 1048576 2097152)
  fi
  # 单进程 fd 上限需与 file-max / nr_open 三者对齐
  filemax=$(clamp "$filemax" 65536 2000000)
  nofile=$(clamp "$nofile" 65535 "$NR_OPEN")
  # min_free_kbytes 下限 16MB（低于此回收抖动剧烈），上限 1GB
  minfree=$(clamp "${minfree:-0}" 0 1048576)
  if [ "$minfree" -gt 0 ] && [ "$minfree" -lt 16384 ]; then minfree=0; fi

  # ---- 变量落地
  S_FILEMAX="$filemax"; S_NR_OPEN="$filemax"; S_NOFILE="$nofile"
  S_BACKLOG="$backlog"; S_RMAX="$rmax"; S_WMAX="$wmax"
  S_TW="$tw"; S_CTMAX="$ctmax"; S_CTBUCKETS=$(( ctmax / 4 ))
  S_SWAP="$swappiness"; S_DIRTY_BG="$dirty_bg"; S_DIRTY_RATIO="$dirty_ratio"
  S_MINFREE="$minfree"; S_IPFWD="$ip_forward"; S_RPF="$rp_filter"
  S_USE_CC="$use_cc"; S_TFO="$use_tfo"; S_THPO="$thp_default"; S_OVERCOMMIT="$overcommit"
  S_RMEM_DEFAULT=$(( rmax / 32 ))
}

# ================================================================ 参数装配 ====
build_params() {
  PARAMS=(
    # ---------- 文件句柄 ----------
    # 全系统文件句柄上限（单位：个，非单进程）；=MEM_MB×32 并 clamp 到 65536~2000000，
    # 11 场景同一公式、仅随内存变化；过小全系统 EMFILE，过大浪费内核内存（每打开文件约 1KB 结构）；
    # 须与 nr_open、nofile 三者对齐。
    "fs.file-max=${S_FILEMAX}"
    # 单进程 fd 上限天花板（单位：个），ulimit -n 不得超过它；取与 file-max 同值保持三者对齐；
    # 副作用：调低后已持有更高 ulimit 的进程 setrlimit 会失败，业务需重启才拿到新 LimitNOFILE。
    "fs.nr_open=${S_NR_OPEN}"
    # 系统 AIO 异步请求上限（单位：个）；内核默认 65536 不够 InnoDB/PG native AIO 使用，
    # io_setup 会 EAGAIN；提到 100 万，按需分配无预分配浪费。
    "fs.aio-max-nr=1048576"
    # 每用户 inotify 实例上限（单位：个，按用户非按进程）；内核默认 128，容器/IDE/文件同步
    # 易耗尽致 inotify_init EMFILE；提到 8192。
    "fs.inotify.max_user_instances=8192"
    # 每用户 inotify watch 上限（单位：个）；每 watch 约 1KB 内核内存，524288≈512MB 上限（按需）；
    # k8s configmap 同步、前端构建 watch 依赖它；内核默认仅 8192~65536。
    "fs.inotify.max_user_watches=524288"

    # ---------- 端口与套接字 ----------
    # 出站临时端口范围（单位：端口号）；1024~10239 留给监听服务防冲突；约 5.5 万源端口/目的 IP，
    # 决定出站短连接容量；过窄 bind 会 EADDRNOTAVAIL。
    "net.ipv4.ip_local_port_range=10240 65535"
    # 半连接 SYN 队列上限（单位：个）；S_BACKLOG 按场景：mysql/pgsql 8192、general/jvm/redis/middleware/docker 32768、
    # web/lowlatency 65535、gateway/k8s 131072；内核 <4.1 收敛 32768、≤3.10 收敛 65535；
    # 队列满走 syncookies 兜底或丢包；DB 场景故意不大，避免掩盖过载。
    "net.ipv4.tcp_max_syn_backlog=${S_BACKLOG}"
    # listen() 全连接 accept 队列上限（单位：个），与 S_BACKLOG 同值；实际队列=min(本值, 应用 listen backlog)，
    # 应用侧需同步调大否则不生效；溢出丢 ACK 致客户端重传延迟。
    "net.core.somaxconn=${S_BACKLOG}"
    # 每 CPU 网卡收包 backlog 队列（单位：包）；32768 对万兆网卡足够；过大队列增缓冲延迟（bufferbloat），
    # 满时丢包计入 /proc/net/softnet_stat。
    "net.core.netdev_max_backlog=32768"

    # ---------- 缓冲区（决定 BDP 上限） ----------
    # TCP 接收缓冲 min/default/max（单位：字节）；max 决定单连接 BDP（带宽×RTT）上限，
    # 16MiB≈1.3Gbps@100ms，web/gateway/k8s/lowlatency 场景 S_RMAX=32MiB；default 为 autotuning 起点，按需增长非预分配。
    "net.ipv4.tcp_rmem=4096 131072 ${S_RMAX}"
    # TCP 发送缓冲 min/default/max（单位：字节）；含义同 tcp_rmem 的发送侧；WAL/复制流受益；
    # S_WMAX 与 S_RMAX 同场景分布。
    "net.ipv4.tcp_wmem=4096 65535 ${S_WMAX}"
    # 非 TCP 套接字默认接收缓冲（单位：字节）；=S_RMAX/32（16MiB 场景→524288、32MiB→1048576）；
    # 防每套接字默认超配（管理员预设 8MiB 之类明显偏大）。
    "net.core.rmem_default=${S_RMEM_DEFAULT}"
    # setsockopt SO_RCVBUF 上限（单位：字节）；应用显式设置更大缓冲会被截断到此；与 tcp_rmem max 对齐；
    # 16MiB 场景 16777216，web/gateway/k8s/lowlatency 33554432。
    "net.core.rmem_max=${S_RMAX}"
    # 默认发送缓冲（单位：字节）；=S_RMAX/32，理由同 rmem_default。
    "net.core.wmem_default=${S_RMEM_DEFAULT}"
    # SO_SNDBUF 上限（单位：字节）；场景分布同 rmem_max。
    "net.core.wmem_max=${S_WMAX}"
    # 推导公式：S_RMAX/4096、/2048、/1024（16MiB→4096 8192 16384；32MiB→8192 16384 32768）；
    # 超 high 档 TCP 拒绝新内存分配；管理员预设若远超物理内存则压力档形同虚设，故按 rmax 重新推导。
    # 三个值依次为 low/pressure/high，单位：页，必须严格递增
    "net.ipv4.tcp_mem=$(( S_RMAX / 4096 )) $(( S_RMAX / 2048 )) $(( S_RMAX / 1024 ))"

    # ---------- TIME_WAIT / 孤儿连接 ----------
    # 全系统 TIME_WAIT 套接字上限（单位：个）；S_TW 按场景：mysql/pgsql 32768、general/jvm/redis/middleware 65536、
    # web/docker/lowlatency 131072、k8s 524288、gateway 1048576；超限直接销毁 TW 并打印 overflow 告警；
    # 过小高并发短连接下频繁重置连接。
    "net.ipv4.tcp_max_tw_buckets=${S_TW}"
    # 孤儿套接字（无进程引用）上限（单位：个）；超限直接 RST；65536 兼顾清理与保护，
    # 预设百万级过宽失去保护，过小误杀合法收尾连接。
    "net.ipv4.tcp_max_orphans=65536"
    # 允许 outbound 新连接复用 TIME_WAIT 套接字（布尔）；仅 connect 侧生效、listen 侧无效
    # （tw_recycle 已于 4.12 移除）；依赖 timestamps=1 的 PAWS 防旧包串扰，关时间戳则失效。
    "net.ipv4.tcp_tw_reuse=1"
    # FIN_WAIT_2 孤儿态超时（单位：秒）；只影响无进程引用的 FIN_WAIT_2；30s 减少误杀慢关闭连接，
    # 过短截断合法收尾、过长积压孤儿套接字。
    "net.ipv4.tcp_fin_timeout=30"
    # 孤儿连接重置前重试次数（单位：次）；0 表示沿用系统默认（约 8 次）；3 加速死孤儿清理，
    # 过小误杀弱网连接。
    "net.ipv4.tcp_orphan_retries=3"

    # ---------- KeepAlive（长连接微服务关键） ----------
    # 空闲多久发首个 keepalive 探测（单位：秒）；300s 比内核默认 7200 更快发现 LB/防火墙静默断连；
    # 过短海量 idle 连接探测流量增大。
    "net.ipv4.tcp_keepalive_time=300"
    # keepalive 探测间隔（单位：秒）；判死时间=time+intvl×probes=300+30×5=450s。
    "net.ipv4.tcp_keepalive_intvl=30"
    # 判死前探测失败次数（单位：次）；5 次容忍瞬时抖动，过少误杀。
    "net.ipv4.tcp_keepalive_probes=5"
    # 空闲后重启慢启动（布尔）；0 避免长连接（微服务/DB 复制）idle 后突发时 cwnd 重置的吞吐量悬崖；
    # 代价：idle 后突发瞬时压网。
    "net.ipv4.tcp_slow_start_after_idle=0"

    # ---------- SYN Flood 防护（保留 PAWS / 时间戳） ----------
    # SYN 队列满时 syncookie 兜底（布尔）；cookie 连接损失部分 TCP 选项（靠 timestamps 补偿）；
    # 仅应急兜底非常态。
    "net.ipv4.tcp_syncookies=1"
    # TCP 时间戳用于 PAWS/RTT 测量（布尔）；tw_reuse 与 syncookies 选项补偿的前提，关闭两者皆失效；
    # 每包约 12 字节开销。
    "net.ipv4.tcp_timestamps=1"
    # 主动打开 SYN 重试次数（单位：次）；3≈15s 建连超时；过少瞬时抖动即失败、过多 hang 住 connect。
    "net.ipv4.tcp_syn_retries=3"
    # 被动打开 SYNACK 重试次数（单位：次）；决定半连接占用时长，理由同 syn_retries。
    "net.ipv4.tcp_synack_retries=3"
    # 已建立连接数据段重试判死次数（单位：次）；15 为内核默认量级（分钟级）；
    # 过小（如 5）十几秒判死易误杀瞬时抖动，过大故障发现慢。
    "net.ipv4.tcp_retries2=15"
    # 窗口缩放因子（布尔）；>64KB 窗口的前提，关闭则吞吐量封顶 64KB/RTT。
    "net.ipv4.tcp_window_scaling=1"
    # MTU 黑洞探测（布尔）；1 在 ICMP 被墙路径启用 PLPMTUD，避免 PMTUD 挂死；少量探测开销。
    "net.ipv4.tcp_mtu_probing=1"

    # ---------- 连接跟踪 ----------
    # 连接跟踪表条目上限（单位：个）；S_CTMAX 按场景：mysql/pgsql 262144、general/jvm/redis/middleware 1048576、
    # web/docker/lowlatency 2097152、gateway/k8s 4194304，再按内存三档 clamp（<3G/<8G/<16G）；
    # 表满丢新连接（dmesg table full）；每条目约 320B；模块不存在时脚本探测跳过并告警。
    "net.netfilter.nf_conntrack_max=${S_CTMAX}"
    # 上项旧路径别名（单位：个）；双写防旧内核/模块路径分歧。
    "net.nf_conntrack_max=${S_CTMAX}"
    # 连接跟踪哈希桶数（单位：个）；=S_CTMAX/4 保持链长≈4；每桶约 64B；过少查找链变长。
    "net.netfilter.nf_conntrack_buckets=${S_CTBUCKETS}"
    # established 连接跟踪超时（单位：秒）；内核默认 432000（5 天）致死连接长期占表；
    # 3600 折中；过短断 idle 长连接（复制/DB）。
    "net.netfilter.nf_conntrack_tcp_timeout_established=3600"
    # TIME_WAIT 跟踪超时（单位：秒）；默认 120→30 加速条目释放。
    "net.netfilter.nf_conntrack_tcp_timeout_time_wait=30"
    # FIN_WAIT 跟踪超时（单位：秒）；默认 120→30，同上。
    "net.netfilter.nf_conntrack_tcp_timeout_fin_wait=30"
    # CLOSE_WAIT 跟踪超时（单位：秒）；默认 60→30，同上。
    "net.netfilter.nf_conntrack_tcp_timeout_close_wait=30"
    # LAST_ACK 跟踪超时（单位：秒）；30 与内核默认同，显式声明便于审计。
    "net.netfilter.nf_conntrack_tcp_timeout_last_ack=30"
    # SYN_SENT 跟踪超时（单位：秒）；默认 120→20，失败建连快速出表。
    "net.netfilter.nf_conntrack_tcp_timeout_syn_sent=20"
    # SYN_RECV 跟踪超时（单位：秒）；默认 60→20，同上。
    "net.netfilter.nf_conntrack_tcp_timeout_syn_recv=20"
    # ICMP 跟踪超时（单位：秒）；默认 30→10，同上。
    "net.netfilter.nf_conntrack_icmp_timeout=10"

    # ---------- 内核安全 ----------
    # 忽略广播 ping（布尔）；smurf 放大攻击防护；内核默认已 1，显式声明便于加固审计。
    "net.ipv4.icmp_echo_ignore_broadcasts=1"
    # 忽略不合规 ICMP 错误响应（布尔）；防坏路由器日志洪泛；默认已 1。
    "net.ipv4.icmp_ignore_bogus_error_responses=1"
    # 反向路径过滤（枚举 0=关/1=严格/2=宽松）；S_RPF：k8s=0（CNI 非对称路径否则 Pod 互通失败）、
    # 其余场景=1；严格模式丢非对称路由包（多网卡/策略路由需注意），2 为宽松折中。
    "net.ipv4.conf.all.rp_filter=${S_RPF}"
    # 新建接口默认 rp_filter（枚举）；与 S_RPF 同值；仅影响新接口，存量接口需 all 或逐接口改。
    "net.ipv4.conf.default.rp_filter=${S_RPF}"
    # IPv4 转发（布尔）；S_IPFWD：k8s/docker=1（容器桥接必需）、其余=0；
    # 开启使主机成为路由器，非容器主机扩大攻击面。
    "net.ipv4.ip_forward=${S_IPFWD}"
    # 接受 ICMP 重定向（布尔）；0 防路由表投毒；部分发行版默认开，加固关闭。
    "net.ipv4.conf.all.accept_redirects=0"
    # 仅接受网关重定向（布尔）；"安全"重定向亦可伪造，与 accept_redirects 一并关。
    "net.ipv4.conf.all.secure_redirects=0"
    # 发送 ICMP 重定向（布尔）；非路由器主机不应发送，减少拓扑信息泄露。
    "net.ipv4.conf.all.send_redirects=0"
    # 接受源路由包（布尔）；源路由可绕过防火墙路径，经典加固项。
    "net.ipv4.conf.all.accept_source_route=0"
    # dmesg 需 CAP_SYSLOG（布尔）；防内核信息泄露给非特权用户；副作用：监控脚本需 root。
    "kernel.dmesg_restrict=1"
    # setuid 进程 core dump 策略（枚举 0=禁/1=可调试/2=root 可读 dump）；0 防凭据随 dump 泄露；
    # 代价：失去 setuid 程序崩溃现场（发行版 systemd-coredump 预设 2）。
    "fs.suid_dumpable=0"

    # ---------- 虚拟内存 ----------
    # swap 倾向（0~100）；S_SWAP：mysql/pgsql/redis/lowlatency=1、其余=10；DB 页缓存宝贵，swap 致延迟悬崖；
    # 取 1 而非 0：保留 OOM 前最后缓冲，0 在内存压力下可能直接 OOM kill。
    "vm.swappiness=${S_SWAP}"
    # 内存 overcommit 策略（枚举 0=启发/1=总是允许/2=严格）；S_OVERCOMMIT：redis=1（fork RDB 必需否则 ENOMEM）、
    # 其余=0；2 严格=swap+RAM×ratio%（ratio 为百分比），配错致 malloc 失败。
    "vm.overcommit_memory=${S_OVERCOMMIT}"
    # 单进程 VMA（内存映射区）上限（单位：个）；ES/JVM mmap 需≥262144；每 VMA 约 200B；
    # 注意：部分发行版预设 1048576，本值更低，极多映射进程需复核。
    "vm.max_map_count=262144"
    # 后台回写启动阈值（占可用内存百分比）；S_DIRTY_BG：pgsql/general/web/gateway/k8s=5、其余=10；
    # 低值尽早后台回写削平 IO 尖峰；过低回写频繁伤吞吐。
    "vm.dirty_background_ratio=${S_DIRTY_BG}"
    # 同步回写节流阈值（百分比）；S_DIRTY_RATIO：pgsql=10、mysql/redis=30、jvm/middleware/docker/lowlatency=25、其余=20；
    # 超阈值写进程被强制同步刷盘（延迟尖峰）；pgsql WAL fsync 频繁，调低削平 checkpoint 集中刷盘尖峰。
    "vm.dirty_ratio=${S_DIRTY_RATIO}"
    # 脏页过期时间（单位：centisecs=1/100 秒）；3000=30s 与内核默认同；过短失写合并、过长加大掉电丢失窗口。
    "vm.dirty_expire_centisecs=3000"
    # 周期回写间隔（单位：centisecs）；500=5s 与内核默认同；0=禁周期回写（危险）。
    "vm.dirty_writeback_centisecs=500"
    # dentry/inode 缓存回收倾向（百分比）；100 与内核默认同；>100 积极回收元数据缓存伤 FS 性能，<100 留缓存耗内存。
    "vm.vfs_cache_pressure=100"

    # ---------- softirq 预算（过长会恶化尾延迟） ----------
    # NAPI 单轮收包预算（单位：包）；300 与内核默认同；过大独占 CPU 恶化尾延迟，过小中断次数增多。
    "net.core.netdev_budget=300"
    # NAPI 单轮时间预算（单位：微秒）；2000=2ms 与内核默认同；与 budget 共同限制 softirq 占用。
    "net.core.netdev_budget_usecs=2000"
  )

  [ -n "$S_MINFREE" ] && [ "$S_MINFREE" -gt 0 ] && PARAMS+=("vm.min_free_kbytes=${S_MINFREE}")

  # ---------- TFO：仅入口层默认开启 ----------
  [ "$S_TFO" -eq 1 ] && PARAMS+=("net.ipv4.tcp_fastopen=3")

  # ---------- 拥塞控制 ----------
  if [ "$S_USE_CC" -eq 1 ]; then
    local cc="bbr"
    if kernel_ge 5.15 && have_mod tcp_bbr2; then cc="bbr2"; fi
    PARAMS+=("net.core.default_qdisc=fq")
    PARAMS+=("net.ipv4.tcp_congestion_control=${cc}")
    S_CC="$cc"
  else
    S_CC=""
  fi

  # ---------- K8s / Docker 容器网络 ----------
  if [ "$SCENARIO" = "k8s" ] || [ "$SCENARIO" = "docker" ]; then
    have_key net.bridge.bridge-nf-call-iptables && PARAMS+=("net.bridge.bridge-nf-call-iptables=1")
    have_key net.bridge.bridge-nf-call-ip6tables && PARAMS+=("net.bridge.bridge-nf-call-ip6tables=1")
  fi
}

# ================================================================ 自定义覆盖 ====
# 平台下发的覆盖文件（--overrides）：key=value 替换/追加同名键，-key 将键移出本次下发；
# 仅接受字符白名单（字母/数字/空格/._-），拒绝 shell 元字符防注入；不改场景默认与收敛逻辑。
apply_overrides() {
  [ -n "$OVERRIDES_FILE" ] || return 0
  [ -f "$OVERRIDES_FILE" ] || die "覆盖文件不存在: $OVERRIDES_FILE"
  local line k v i found kept n_set=0 n_del=0 n_new=0
  while IFS= read -r line || [ -n "$line" ]; do
    line=$(trim "$line")
    [ -z "$line" ] && continue
    case "$line" in \#*) continue ;; esac
    if [ "${line#-}" != "$line" ]; then
      k=$(trim "${line#-}")
      printf '%s' "$k" | grep -qE '^[a-z0-9][a-z0-9_-]*(\.[a-z0-9][a-z0-9_-]*)+$' || die "非法覆盖键: $k"
      kept=()
      if [ "${#PARAMS[@]}" -gt 0 ]; then
        for i in "${PARAMS[@]}"; do
          [ "$(trim "${i%%=*}")" = "$k" ] && continue
          kept+=("$i")
        done
      fi
      if [ "${#kept[@]}" -gt 0 ]; then PARAMS=("${kept[@]}"); else PARAMS=(); fi
      n_del=$((n_del+1)); log "自定义移除  ${k}"
      continue
    fi
    case "$line" in *=*) ;; *) die "覆盖行缺少 '='：$line" ;; esac
    k=$(trim "${line%%=*}"); v=$(trim "${line#*=}")
    printf '%s' "$k" | grep -qE '^[a-z0-9][a-z0-9_-]*(\.[a-z0-9][a-z0-9_-]*)+$' || die "非法覆盖键: $k"
    printf '%s' "$v" | grep -qE '^[A-Za-z0-9 _.-]+$' || die "非法覆盖值（字符白名单）: ${k} = ${v}"
    found=0
    if [ "${#PARAMS[@]}" -gt 0 ]; then
      for i in "${!PARAMS[@]}"; do
        if [ "$(trim "${PARAMS[$i]%%=*}")" = "$k" ]; then PARAMS[$i]="${k}=${v}"; found=1; break; fi
      done
    fi
    if [ "$found" -eq 1 ]; then
      n_set=$((n_set+1)); log "自定义覆盖  ${k} = ${v}"
    else
      PARAMS+=("${k}=${v}"); n_new=$((n_new+1)); log "自定义新增  ${k} = ${v}"
    fi
  done < "$OVERRIDES_FILE"
  log "自定义覆盖合计：覆盖 ${n_set} / 新增 ${n_new} / 移除 ${n_del}（场景默认值不变）"
}

# =================================================== 通用幂等写入（配置行） ====
upsert_line() { # upsert_line <file> <key> <value>
  local f=$1 key=$2 val=$3 kesc vesc
  kesc=$(sed_escape "$key"); vesc=$(sed_escape "$val")
  if [ -f "$f" ] && grep -qE "^[[:space:]]*${kesc}[[:space:]]*=" "$f" 2>/dev/null; then
    if grep -qxE "[[:space:]]*${key}[[:space:]]*=[[:space:]]*${vesc}[[:space:]]*(#.*)?$" "$f" 2>/dev/null; then
      return 0                                   # 已一致，幂等跳过
    fi
    safe_cmd "sed -i -E 's|^[[:space:]]*${kesc}[[:space:]]*=.*|${key} = ${val}|' '$f'"
    log "更新  ${key} = ${val}"
  else
    safe_cmd "mkdir -p \$(dirname '$f'); printf '%s\n' '${key} = ${val}' >> '$f'"
    log "新增  ${key} = ${val}"
  fi
}

backup_file() {
  local f=$1
  [ "$DRY_RUN" -eq 1 ] && return 0          # dry-run 承诺不落盘，备份也不例外
  local bname; bname=$(echo "$f" | tr '/' '_')
  if [ -e "$f" ]; then
    cp -a "$f" "$BACKUP_DIR/$bname" 2>/dev/null \
      && info "备份 $f -> $BACKUP_DIR" \
      && printf 'P|%s|%s\n' "$bname" "$f" >> "$BACKUP_DIR/MANIFEST"
  else
    # 首次运行时该文件不存在，属本次新建：记录 A 标记，回滚时删除
    printf 'A||%s\n' "$f" >> "$BACKUP_DIR/MANIFEST"
  fi
}

# ================================================================ 阶段 1 limits =
optimize_limits() {
  log "阶段 1/6  文件句柄上限 (systemd drop-in + PAM)"
  # system.conf.d drop-in 自身即本脚本专属文件，整写覆盖；不污染发行版主配置
  local f=/etc/systemd/system.conf.d/99-tuning.conf
  backup_file "$f"
  safe_cmd "mkdir -p /etc/systemd/system.conf.d"
  safe_cmd "printf '%s\n' '# tuned by sysctl-tune.sh v${VERSION} scenario=${SCENARIO}' '[Manager]' 'DefaultLimitNOFILE=${S_NOFILE}' 'DefaultLimitNPROC=infinity' 'DefaultLimitCORE=infinity' 'DefaultTasksMax=infinity' > '$f'"
  log "写入 systemd drop-in: $f"
  # user 实例：CentOS 7 (systemd 219) 不支持 user.conf.d，沿用主配置 upsert
  backup_file /etc/systemd/user.conf
  upsert_line /etc/systemd/user.conf "DefaultLimitNOFILE" "$S_NOFILE"
  upsert_line /etc/systemd/user.conf "DefaultLimitNPROC" "infinity"
  upsert_line /etc/systemd/user.conf "DefaultLimitCORE" "infinity"
  upsert_line /etc/systemd/user.conf "DefaultTasksMax" "infinity"
  if grep -qE '^[[:space:]]*DefaultLimitNOFILE[[:space:]]*=' /etc/systemd/system.conf 2>/dev/null; then
    info "system.conf 存在历史 DefaultLimitNOFILE，drop-in 优先级更高，可手动清理"
  fi
  [ "$APPLY_NOW" -eq 1 ] && [ "$DRY_RUN" -eq 0 ] && safe_cmd "systemctl daemon-reexec"

  if [ "$NO_LIMITS_D" -eq 0 ]; then
    backup_file "$LIMITS_FILE"
    # PAM 侧仅对登录/终端会话生效，服务由 systemd 段负责，二者不重复覆盖
    safe_cmd "mkdir -p /etc/security/limits.d"
    if [ -f "$LIMITS_FILE" ] && grep -q "^# tuned by sysctl-tune.sh" "$LIMITS_FILE" 2>/dev/null; then
      safe_cmd "sed -i -E '/^# tuned by sysctl-tune.sh/,/^# end sysctl-tune.sh/d' '$LIMITS_FILE'"
    fi
    safe_cmd "printf '# tuned by sysctl-tune.sh v${VERSION} (%s)\n* soft nofile %s\n* hard nofile %s\nroot soft nofile %s\nroot hard nofile %s\n# end sysctl-tune.sh\n' \
      '$SCENARIO' '$S_NOFILE' '$S_NOFILE' '$S_NOFILE' '$S_NOFILE' >> '$LIMITS_FILE'"
    log "写入 PAM 限制 $LIMITS_FILE"
  fi
  info "NOFILE=${S_NOFILE}（仅对新进程生效）"
}

# ============================================================== 阶段 2 sysctl =
optimize_sysctl() {
  log "阶段 2/6  内核参数 -> $SYSCTL_FILE"
  backup_file "$SYSCTL_FILE"
  if [ -f "$SYSCTL_FILE" ] && ! grep -q "tuned by sysctl-tune.sh" "$SYSCTL_FILE" 2>/dev/null; then
    warn "检测到 $SYSCTL_FILE 存在但无本脚本标记，已并入下方同名键覆盖（同名键以本脚本为准）"
  fi

  local p key written=0 skipped=() failed=()
  for p in "${PARAMS[@]}"; do
    key=$(trim "${p%%=*}")
    if ! have_key "$key"; then
      skipped+=("$key"); continue
    fi
    upsert_line "$SYSCTL_FILE" "$key" "$(trim "${p#*=}")"
    written=$((written+1))
  done

  # 场景标记（便于后续识别与回滚）
  safe_cmd "touch '$SYSCTL_FILE'"
  safe_cmd "grep -q 'tuned by sysctl-tune.sh' '$SYSCTL_FILE' || sed -i '1i # tuned by sysctl-tune.sh v${VERSION} scenario=${SCENARIO} time=$(date +%F)' '$SYSCTL_FILE'"

  if [ "$APPLY_NOW" -eq 1 ] && [ "$DRY_RUN" -eq 0 ]; then
    local ok=0 ifc ifn
    for p in "${PARAMS[@]}"; do
      key=$(trim "${p%%=*}")
      have_key "$key" || continue
      if sysctl -w "$p" >/dev/null 2>&1; then ok=$((ok+1)); else failed+=("$key"); fi
    done
    # k8s：内核取 max(all, iface) 计算有效 rp_filter，已存在网卡不随 default 生效，需逐个清零
    if [ "$SCENARIO" = "k8s" ] && [ "$S_RPF" = "0" ]; then
      for ifc in /proc/sys/net/ipv4/conf/*; do
        ifn=${ifc##*/}
        case "$ifn" in all|default) continue ;; esac
        echo 0 > "$ifc/rp_filter" 2>/dev/null && info "rp_filter=0 -> $ifn"
      done
    fi
    if [ "${#failed[@]}" -eq 0 ]; then
      log "内核参数已即时生效（应用 ${ok} 项，写入 ${written} 项）"
    else
      warn "以下参数运行时加载失败（已写入文件，多为内核不支持）：${failed[*]}"
    fi
  else
    if [ "$DRY_RUN" -eq 1 ]; then
      log "共装配 ${written} 项参数（dry-run：仅预览，未写入未生效）"
    else
      log "共装配 ${written} 项参数（--no-apply：已写入文件，未即时生效）"
    fi
  fi
  [ "${#skipped[@]}" -gt 0 ] && warn "当前内核不支持已跳过：${skipped[*]}"
}

# ============================================================ 阶段 3 BBR/THP =
write_thp_unit() {
  local unit=/etc/systemd/system/sysctl-tune-thp.service
  local defline=""
  [ "$S_THPO" = "never" ] && [ -f /sys/kernel/mm/transparent_hugepage/defrag ] \
    && defline="ExecStart=/bin/sh -c 'echo never > /sys/kernel/mm/transparent_hugepage/defrag'"
  backup_file "$unit"
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '   \033[36m[dry-run]\033[0m 写入 %s（THP=%s）并 systemctl enable --now\n' "$unit" "$S_THPO"
    return 0
  fi
  cat > "$unit" <<UNIT
[Unit]
Description=Transparent HugePage = ${S_THPO} (sysctl-tune.sh)
After=local-fs.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'echo ${S_THPO} > /sys/kernel/mm/transparent_hugepage/enabled'
${defline}

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now sysctl-tune-thp.service >/dev/null 2>&1 \
    && log "THP 已通过 systemd unit 持久化: $unit" \
    || warn "THP unit 已写入但 enable 失败，请检查 systemctl status sysctl-tune-thp"
}

optimize_cc_thp() {
  log "阶段 3/6  拥塞控制 & 透明大页"
  backup_file "$MODULES_FILE"
  if [ -n "$S_CC" ]; then
    log "拥塞算法: $S_CC（需 ${SYSCTL_FILE} 生效，模块开机自载）"
    local mod="tcp_${S_CC}"
    if ! grep -qx "$mod" "$MODULES_FILE" 2>/dev/null; then
      safe_cmd "mkdir -p /etc/modules-load.d; printf '%s\n' '$mod' >> '$MODULES_FILE'"
      safe_cmd "modprobe '$mod' 2>/dev/null || true"
      log "已持久化模块 $mod"
    fi
  else
    info "当前场景/内核未启用 BBR，保留内核默认拥塞算法"
  fi

  # 容器场景：bridge-nf 已可用时持久化 br_netfilter 开机自载
  if { [ "$SCENARIO" = "k8s" ] || [ "$SCENARIO" = "docker" ]; } && have_key net.bridge.bridge-nf-call-iptables; then
    if ! grep -qx br_netfilter "$MODULES_FILE" 2>/dev/null; then
      safe_cmd "mkdir -p /etc/modules-load.d; printf '%s\n' br_netfilter >> '$MODULES_FILE'"
      log "已持久化模块 br_netfilter"
    fi
  fi

  # THP：数据库/缓存/JVM 场景的关键项；enabled 必改，defrag 仅在目标 never 时一并处理
  local thp=/sys/kernel/mm/transparent_hugepage/enabled
  local dthp=/sys/kernel/mm/transparent_hugepage/defrag
  if [ -f "$thp" ]; then
    info "THP enabled 当前: $(cat "$thp")  目标: $S_THPO"
    if [ "$DRY_RUN" -eq 1 ]; then
      printf '   \033[36m[dry-run]\033[0m echo %s > %s\n' "$S_THPO" "$thp"
      [ "$S_THPO" = "never" ] && [ -f "$dthp" ] \
        && printf '   \033[36m[dry-run]\033[0m echo never > %s\n' "$dthp"
    else
      if grep -q "\[$S_THPO\]" "$thp" 2>/dev/null; then
        info "THP enabled 已为 $S_THPO（无需修改）"
      elif echo "$S_THPO" > "$thp" 2>/dev/null; then
        log "THP enabled 已设置为 $S_THPO（运行时）"
      else
        warn "THP enabled 设置失败，请手动处理"
      fi
      if [ "$S_THPO" = "never" ] && [ -f "$dthp" ] && ! grep -q "\[never\]" "$dthp" 2>/dev/null; then
        echo never > "$dthp" 2>/dev/null \
          && log "THP defrag 已设置为 never" \
          || warn "THP defrag 设置失败"
      fi
    fi
    if [ "$PERSIST_THP" -eq 1 ]; then
      write_thp_unit
    else
      info "THP 为运行时设置，重启失效；需重启保持请加 --persist-thp"
    fi
  else
    info "未启用 THP（内核未提供该接口），跳过"
  fi
}

# ====================================================== 阶段 4 I/O & CPU ====
optimize_io_cpu() {
  if [ "$IO_CPU_TUNE" -eq 0 ]; then
    info "阶段 4/6  跳过 I/O 调度器 / CPU 调频（如需请加 --io-cpu）"
    return
  fi
  log "阶段 4/6  I/O 调度器 & CPU 调频（仅运行时，重启失效）"
  local q name target avail
  for q in /sys/block/sd*/queue/scheduler /sys/block/nvme*/queue/scheduler /sys/block/vd*/queue/scheduler; do
    [ -f "$q" ] || continue
    name=${q#/sys/block/}; name=${name%%/*}
    # NVMe 多队列设备 none 延迟最优；旋转盘/SATA SSD 用 mq-deadline 保顺序性
    case "$name" in nvme*) target="none" ;; *) target="mq-deadline" ;; esac
    avail=$(cat "$q")
    if ! printf '%s' "$avail" | grep -qw "$target"; then
      info "$name 不支持 $target（可用: $avail），跳过"; continue
    fi
    if printf '%s' "$avail" | grep -q "\[$target\]"; then
      info "$name I/O 调度器已为 $target"; continue
    fi
    if [ "$DRY_RUN" -eq 1 ]; then
      printf '   \033[36m[dry-run]\033[0m echo %s > %s\n' "$target" "$q"
    elif echo "$target" > "$q" 2>/dev/null; then
      log "$name I/O 调度器 -> $target"
    else
      warn "$name I/O 调度器设置失败"
    fi
  done
  # CPU 调频：虚拟机通常无 cpufreq 接口，探测不到即跳过
  local g gov_avail n=0
  for g in /sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_governor; do
    [ -f "$g" ] || continue
    gov_avail=$(cat "${g%scaling_governor}scaling_available_governors" 2>/dev/null)
    printf '%s' "$gov_avail" | grep -qw performance || continue
    grep -qx performance "$g" 2>/dev/null && { n=$((n+1)); continue; }
    if [ "$DRY_RUN" -eq 1 ]; then
      printf '   \033[36m[dry-run]\033[0m echo performance > %s\n' "$g"
    elif echo performance > "$g" 2>/dev/null; then
      n=$((n+1))
    fi
  done
  if [ "$n" -gt 0 ]; then
    log "CPU 调频 -> performance（${n} 核）"
  else
    info "无 cpufreq 接口或不支持 performance（虚拟机常见），跳过"
  fi
  warn "I/O 调度器与 CPU 调频为运行时设置，重启失效；持久化需 udev 规则/tuned，本脚本不代管"
}

# ======================================================== 阶段 5 服务瘦身 ====
slim_list() {
  # 桌面/外设/邮件类服务；绝不含 sshd、网络、日志、定时、容器运行时
  printf '%s\n' avahi-daemon cups bluetooth ModemManager postfix rpcbind
  case "$SCENARIO" in
    k8s|docker) ;;                  # 容器场景保留 tuned：可能承载节点调优 profile
    *) printf '%s\n' tuned ;;
  esac
}

optimize_services() {
  if [ "$SLIM_SERVICES" -eq 0 ]; then
    info "阶段 5/6  跳过服务瘦身（如需请加 --slim-services）"
    return
  fi
  log "阶段 5/6  服务瘦身（stop + disable，原状态记入备份可回滚）"
  command -v systemctl >/dev/null 2>&1 || { warn "无 systemctl，跳过服务瘦身"; return; }
  info "postfix 关闭后 cron/系统邮件通知将不可用；tuned 关闭后动态调优 profile 失效"
  local svc was_active was_enabled changed=0 sa se units_svc units_sock
  # 先取全量再匹配：pipefail 下 systemctl | grep -q 会因 SIGPIPE 误判不存在
  units_svc=$(systemctl list-unit-files --type=service 2>/dev/null)
  units_sock=$(systemctl list-unit-files --type=socket 2>/dev/null)
  for svc in $(slim_list); do
    printf '%s\n' "$units_svc" | grep -q "^${svc}.service" || continue
    was_active=0; was_enabled=0
    systemctl is-active --quiet "$svc" && was_active=1
    systemctl is-enabled --quiet "$svc" 2>/dev/null && was_enabled=1
    if [ "$was_active" -eq 0 ] && [ "$was_enabled" -eq 0 ]; then
      info "$svc 已停止且未自启，跳过"; continue
    fi
    if [ "$DRY_RUN" -eq 1 ]; then
      printf '   \033[36m[dry-run]\033[0m systemctl disable --now %s（原状态 active=%s enabled=%s）\n' "$svc" "$was_active" "$was_enabled"
      changed=$((changed+1)); continue
    fi
    printf '%s|%s|%s\n' "$svc" "$was_active" "$was_enabled" >> "$BACKUP_DIR/SERVICES"
    if systemctl disable --now "$svc" >/dev/null 2>&1; then
      log "已停止并禁用 $svc"; changed=$((changed+1))
    else
      warn "$svc 关闭失败（可能被 mask 或依赖占用）"
    fi
    # socket 激活的服务须一并禁用 socket，否则会被重新拉起
    if printf '%s\n' "$units_sock" | grep -q "^${svc}.socket"; then
      sa=0; se=0
      systemctl is-active --quiet "$svc.socket" && sa=1
      systemctl is-enabled --quiet "$svc.socket" 2>/dev/null && se=1
      if [ "$sa" -eq 1 ] || [ "$se" -eq 1 ]; then
        printf '%s.socket|%s|%s\n' "$svc" "$sa" "$se" >> "$BACKUP_DIR/SERVICES"
        systemctl disable --now "$svc.socket" >/dev/null 2>&1 && info "已禁用 ${svc}.socket"
      fi
    fi
  done
  log "服务瘦身完成：处理 ${changed} 个（原状态见 $BACKUP_DIR/SERVICES）"
}

# ============================================================ 阶段 6 tmpfs ====
optimize_fstab() {
  if [ "$WITH_TMPFS" -eq 0 ]; then
    info "阶段 6/6  跳过 fstab 改动（如确有需要请加 --with-tmpfs）"
    return
  fi
  log "阶段 6/6  /tmp 与 /var/tmp 内存挂载"
  backup_file "$FSTAB"
  local changed=0 mp
  for mp in /tmp /var/tmp; do
    if grep -qE "^[^#]*[[:space:]]${mp}[[:space:]]" "$FSTAB" 2>/dev/null; then
      info "fstab 已存在 $mp，跳过（幂等）"; continue
    fi
    safe_cmd "printf 'tmpfs %s tmpfs rw,noatime,nosuid,nodev,size=1g 0 0\n' $mp >> '$FSTAB'"
    log "追加 tmpfs 挂载 $mp (noatime,nosuid,nodev,size=1g)"; changed=1
  done
  [ "$changed" -eq 1 ] && safe_cmd "mount -a"
  warn "tmpfs 内容重启即失：确认无落盘依赖（core dump / 本地缓存 / 临时文件）"
}

# ==================================================================== 验证 ====
verify() {
  if [ "$DRY_RUN" -eq 1 ]; then
    info "dry-run 模式：跳过运行时校验（参数未应用）"
    return 0
  fi
  log "校验结果"
  local p k expect actual
  # 遍历生效 PARAMS（含自定义覆盖/新增）；多值 sysctl -n 返回 tab，归一为空格再比较
  if [ "${#PARAMS[@]}" -gt 0 ]; then
    for p in "${PARAMS[@]}"; do
      k=$(trim "${p%%=*}"); expect=$(trim "${p#*=}")
      if ! have_key "$k"; then
        # 内核不支持的键与 optimize_sysctl 跳过语义一致：记信息行而非失败
        printf '   \033[36m·\033[0m %-45s = %s  (期望 %s)\n' "$k" "N/A" "$expect"
        continue
      fi
      actual=$(sysctl -n "$k" 2>/dev/null | tr '\t' ' ')
      [ -n "$actual" ] || actual="N/A"
      if [ "$actual" = "$expect" ]; then
        printf '   \033[32m✓\033[0m %-45s = %s\n' "$k" "$actual"
      else
        printf '   \033[33m!\033[0m %-45s = %s  (期望 %s)\n' "$k" "$actual" "$expect"
      fi
    done
  fi
  [ -n "$S_CC" ] && { actual=$(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null)
    printf '   %s %-45s = %s\n' "$([ "$actual" = "$S_CC" ] && printf '\033[32m✓\033[0m' || printf '\033[33m!\033[0m')" net.ipv4.tcp_congestion_control "$actual"; }
  [ -f /sys/kernel/mm/transparent_hugepage/enabled ] && \
    printf '   \033[36m·\033[0m %-45s = %s\n' THP "$(cat /sys/kernel/mm/transparent_hugepage/enabled)"

  info "ulimit -n（当前 shell 仍是旧值，需重新登录）: $(ulimit -n)"
}

# ==================================================================== 报告 ====
report() {
  cat <<EOF

==================== 场景化调优完成 ====================
  场景      : $SCENARIO —— $(scenario_desc "$SCENARIO")
  内核/资源 : $KERNEL_RAW · ${NCPU} 核 · ${MEM_MB} MB · virt=${IS_VIRT}
  生效文件  : $SYSCTL_FILE
  备份目录  : $BACKUP_DIR$( [ "$DRY_RUN" -eq 1 ] && printf '（dry-run 未创建）' )
  服务瘦身  : $([ "$SLIM_SERVICES" -eq 1 ] && echo '已执行（原状态见备份目录 SERVICES，回滚自动恢复）' || echo '未启用（--slim-services）')
  I/O/CPU   : $([ "$IO_CPU_TUNE" -eq 1 ] && echo '已执行（仅运行时，重启失效）' || echo '未启用（--io-cpu）')
  回滚命令  : ./sysctl-tune.sh --rollback $BACKUP_DIR

下一步必做
  1. 业务进程需重启才会拿到新的 LimitNOFILE
  2. THP：$([ "$PERSIST_THP" -eq 1 ] && echo '已通过 systemd unit 持久化' || echo '运行时设置重启失效，持久化请加 --persist-thp')
  3. 压测对比改前/改后：QPS、P99 延迟、CPU softirq 占比
  4. 观察  cat /proc/net/sockstat | grep TCPInTw   TIME_WAIT 是否堆积
  5. 观察  dmesg -T | grep -i 'out of memory'   是否触发 OOM Killer
  6. NTP 校时（net.ipv4.tcp_syncookies=1 场景下时间跳变会影响 conntrack）
==========================================================
EOF
  if [ "$SCENARIO" = "pgsql" ]; then
    cat <<EOF

PostgreSQL 配套建议（内核之外，需改 postgresql.conf）
  1. shared_buffers ≈ 内存 25%，effective_cache_size ≈ 内存 50%~75%
  2. 每连接一进程：max_connections 不宜过高，前置 PgBouncer 连接池
  3. checkpoint_completion_target=0.9，max_wal_size 按写入量调大，减少刷盘尖峰
  4. 大内存实例可评估 huge_pages=on（需另行预留 vm.nr_hugepages，本脚本不自动设置）
  5. 防 OOM 杀 postmaster：可评估 vm.overcommit_memory=2 + vm.overcommit_ratio
     （需结合 swap 容量核算，默认保守未开启）
==========================================================
EOF
  fi
}

rollback() {
  local dir=$1
  [ -d "$dir" ] || die "备份目录不存在: $dir"
  local typ bname path restored=0 removed=0 src sname sa se

  if [ -f "$dir/MANIFEST" ]; then
    # 先停用 THP unit（须在删除 unit 文件之前），再按清单恢复/删除
    if [ -e /etc/systemd/system/sysctl-tune-thp.service ] && command -v systemctl >/dev/null 2>&1; then
      systemctl disable --now sysctl-tune-thp.service >/dev/null 2>&1
    fi
    # v2.1+ 备份：按清单恢复所有被改文件，删除本次运行新建的文件
    while IFS='|' read -r typ bname path; do
      [ -n "${path:-}" ] || continue
      if [ "$typ" = "P" ]; then
        cp -a "$dir/$bname" "$path" && info "恢复 $path" && restored=$((restored+1))
      elif [ "$typ" = "A" ]; then
        rm -f "$path" && info "删除本次运行新建的 $path" && removed=$((removed+1))
      fi
    done < "$dir/MANIFEST"
    # 服务瘦身回滚：按记录的原状态恢复 enable/start
    if [ -f "$dir/SERVICES" ] && command -v systemctl >/dev/null 2>&1; then
      while IFS='|' read -r sname sa se; do
        [ -n "$sname" ] || continue
        [ "$se" = "1" ] && systemctl enable "$sname" >/dev/null 2>&1
        [ "$sa" = "1" ] && systemctl start "$sname" >/dev/null 2>&1
        info "恢复服务 $sname（enabled=$se active=$sa）"
      done < "$dir/SERVICES"
    fi
    if command -v systemctl >/dev/null 2>&1; then
      systemctl daemon-reload >/dev/null 2>&1
      systemctl daemon-reexec >/dev/null 2>&1
    fi
    if [ -f "$SYSCTL_FILE" ]; then
      [ "$APPLY_NOW" -eq 1 ] && sysctl -p "$SYSCTL_FILE" >/dev/null 2>&1
    fi
    log "回滚完成：恢复 ${restored} 个文件，删除 ${removed} 个新建文件"
    warn "回滚仅恢复配置文件：未被旧配置覆盖的运行时参数（含 THP）仍为调优值，重启后才回到默认"
    warn "tmpfs 挂载需重启或手动 umount；已加载的 BBR 模块重启后不再自动加载"
  else
    # 兼容 v2.0 旧备份（备份名由路径整体 tr 而来，sysctl.d 带点号）
    src=$(ls "$dir"/*sysctl.d_99-tuning.conf 2>/dev/null | head -n1)
    [ -n "$src" ] || die "备份目录中未找到 MANIFEST 或 sysctl 备份文件"
    info "旧版备份：仅恢复 $src"
    cp -a "$src" "$SYSCTL_FILE"
    [ "$APPLY_NOW" -eq 1 ] && sysctl -p "$SYSCTL_FILE" >/dev/null 2>&1
    log "已回滚并重载（旧版备份不含 limits/fstab，需自行核对）"
  fi
}

list_scenarios() {
  printf '\n%-14s %s\n' "场景" "说明"
  printf -- '----------------------------------------------------------------\n'
  local s
  for s in general web gateway jvm mysql pgsql redis middleware k8s docker lowlatency; do
    printf '%-14s %s\n' "$s" "$(scenario_desc "$s")"
  done
  printf '\n用法示例\n'
  printf '  %-58s %s\n' "./sysctl-tune.sh gateway --dry-run"      "预演网关场景"
  printf '  %-58s %s\n' "./sysctl-tune.sh jvm"                   "JVM 微服务节点"
  printf '  %-58s %s\n' "./sysctl-tune.sh redis --thp never"     "Redis 节点（显式关 THP）"
  printf '  %-58s %s\n' "./sysctl-tune.sh k8s"                    "K8s 节点（放开 rp_filter）"
  printf '  %-58s %s\n' "./sysctl-tune.sh mysql --no-tfo"        "MySQL（禁 TFO）"
  printf '  %-58s %s\n' "./sysctl-tune.sh pgsql --persist-thp"   "PostgreSQL（THP=never 持久化）"
  printf '  %-58s %s\n' "./sysctl-tune.sh web --with-tmpfs"      "Web 节点 + tmpfs 挂载"
  printf '  %-58s %s\n' "./sysctl-tune.sh redis --persist-thp"   "Redis 节点（THP 写入 systemd unit）"
  printf '  %-58s %s\n' "./sysctl-tune.sh docker --slim-services" "Docker 主机 + 服务瘦身"
  printf '  %-58s %s\n' "./sysctl-tune.sh pgsql --io-cpu"        "PostgreSQL + I/O 调度器/CPU 调频"
  printf '\n全局选项\n'
  printf '  --dry-run        只打印将执行的操作，不改任何文件\n'
  printf '  --no-apply       只写配置文件，不立即 sysctl -w\n'
  printf '  --no-limits-d    不写 /etc/security/limits.d（只调 systemd 段）\n'
  printf '  --with-tmpfs     挂载 tmpfs 到 /tmp 与 /var/tmp（默认不动）\n'
  printf '  --slim-services  关闭无用服务（stop+disable，原状态可回滚）\n'
  printf '  --io-cpu         I/O 调度器 + CPU 调频 performance（仅运行时）\n'
  printf '  --tfo / --no-tfo 强制开/关 TCP Fast Open（默认按场景）\n'
  printf '  --persist-thp    THP 设置写入 systemd unit，重启保持（默认仅运行时）\n'
  printf '  --thp OPT        强制 THP=never|madvise|always\n'
  printf '  --no-bbr         强制关闭 BBR（内核拥塞算法）\n'
  printf '  --rollback DIR   从指定备份目录回滚\n'
  printf '  --overrides FILE 自定义覆盖文件（key=value 覆盖/新增、-key 移除；平台下发）\n'
  printf '  --list           显示场景与用法\n'
  echo
}

usage() { sed -n '2,25p' "$0" | sed 's/^#//'; }

# ==================================================================== main ====
require_root() {
  [ "$(id -u)" -ne 0 ] && [ "${SYSCTL_TUNE_ALLOW_NONROOT:-0}" != "1" ] \
    && die "必须以 root 运行（仅做逻辑演练可加 SYSCTL_TUNE_ALLOW_NONROOT=1）"
}

main() {
  local do_rollback=""
  while [ $# -gt 0 ]; do
    case "$1" in
      general|web|gateway|jvm|mysql|pgsql|redis|middleware|k8s|docker|lowlatency) SCENARIO="$1" ;;
      --dry-run)     DRY_RUN=1 ;;
      --no-apply)    APPLY_NOW=0 ;;
      --no-limits-d) NO_LIMITS_D=1 ;;
      --with-tmpfs)  WITH_TMPFS=1 ;;
      --slim-services) SLIM_SERVICES=1 ;;
      --io-cpu)      IO_CPU_TUNE=1 ;;
      --tfo)         ENABLE_TFO=1 ;;
      --no-tfo)      ENABLE_TFO=0 ;;
      --no-bbr)      ENABLE_BBR=0 ;;
      --persist-thp) PERSIST_THP=1 ;;
      --thp)         shift; [ $# -gt 0 ] || die "--thp 需要 never|madvise|always"
                     case "$1" in
                       never|madvise|always) THP_OPT="$1" ;;
                       *) die "--thp 仅支持 never|madvise|always" ;;
                     esac ;;
      --rollback)    shift; [ $# -gt 0 ] || die "--rollback 需要备份目录路径"; do_rollback="$1" ;;
      --overrides)   shift; [ $# -gt 0 ] || die "--overrides 需要覆盖文件路径"; OVERRIDES_FILE="$1" ;;
      --list|-l)     list_scenarios; exit 0 ;;
      -h|--help)     usage; exit 0 ;;
      *)             die "未知参数: $1（用 --list 查看帮助）" ;;
    esac
    shift
  done

  if [ -n "$do_rollback" ]; then require_root; rollback "$do_rollback"; exit 0; fi
  [ -n "$SCENARIO" ] || { list_scenarios; exit 1; }
  require_root
  [ -e /proc/sys/net/ipv4 ] || die "非 Linux 或缺少 procfs"

  BACKUP_DIR="$BACKUP_ROOT/$(date +%Y%m%d%H%M%S)_${SCENARIO}"
  [ "$DRY_RUN" -eq 0 ] && mkdir -p "$BACKUP_DIR"

  log "场景 = $SCENARIO —— $(scenario_desc "$SCENARIO")"
  info "内核 $KERNEL_RAW · ${NCPU} 核 · ${MEM_MB} MB · virt=${IS_VIRT}"
  [ "$DRY_RUN" -eq 1 ] && warn "DRY-RUN 模式：不会修改任何文件（含备份）"

  resolve_baseline
  # 容器场景：bridge-nf 依赖 br_netfilter，未加载则先尝试加载再装配参数
  if { [ "$SCENARIO" = "k8s" ] || [ "$SCENARIO" = "docker" ]; } && ! have_key net.bridge.bridge-nf-call-iptables; then
    if [ "$DRY_RUN" -eq 1 ]; then
      info "dry-run：br_netfilter 未加载，正式执行时将尝试 modprobe"
    elif have_mod br_netfilter && modprobe br_netfilter 2>/dev/null; then
      log "已加载 br_netfilter（bridge-nf 参数可用）"
    else
      warn "br_netfilter 不可用，bridge-nf 参数将跳过"
    fi
  fi
  build_params
  apply_overrides
  optimize_limits
  optimize_sysctl
  optimize_cc_thp
  optimize_io_cpu
  optimize_services
  optimize_fstab
  verify
  report
}

main "$@"