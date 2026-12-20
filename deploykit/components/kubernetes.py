# -*- coding: utf-8 -*-
"""Kubernetes 组件：kubeadm 单 master（1+N）/ 3 master HA（kube-vip），containerd + flannel。

仅依赖框架层（common/runner/bundle_generic）与 pgdeploy.context 事件流。
Rocky 10 探测结论（详见设计文档 §2）：
- EL10 无 ebtables/legacy iptables：装 iptables-nft；kubeadm preflight 仍拦则豁免并如实记录
- docker.io 不可达；ghcr blob CDN 实测仅 ~27KB/s：flannel/kube-vip 镜像优先走
  ghcr.m.daocloud.io 代理拉取后 tag 回 ghcr.io 原名（实测 28MB/146s），失败回退直连
- 核心镜像走 registry.aliyuncs.com/google_containers；kubeadm/containerd rpm 走 Ali 镜像源
- Ubuntu 系：kubeadm/kubelet/kubectl 走 Ali kubernetes-new deb 源（与 rpm 同源同版本），
  containerd/runc 用发行版 apt 包（2.x CRI v1 兼容 kubelet 1.30）；依赖包名经 os_family 映射
- swap 需关闭（fstab 备份，卸载恢复）；kubeadm reset 必须先于目录删除（teardown pre_cmd）
"""
import os
import re
import shutil
from datetime import datetime

from pgdeploy import context

from .. import common, runner, bundle_generic

K8S_VERSION = "1.30.14"
CONTAINERD_VERSION = "1.7.27"
FLANNEL_VERSION = "v0.26.7"
FLANNEL_CNI_VERSION = "v1.6.2-flannel1"
KUBEVIP_VERSION = "v0.8.9"
IMAGE_REPO = "registry.aliyuncs.com/google_containers"
DEPS = "conntrack-tools socat iproute-tc ethtool iptables-nft"
CRI_SOCK = "unix:///run/containerd/containerd.sock"
FLANNEL_MANIFEST_URL = (f"https://raw.githubusercontent.com/flannel-io/flannel/"
                        f"{FLANNEL_VERSION}/Documentation/kube-flannel.yml")
REPO_FILE = "/etc/yum.repos.d/dk-kubernetes.repo"
APT_LIST_FILE = "/etc/apt/sources.list.d/dk-kubernetes.list"
ZYPP_REPO_FILE = "/etc/zypp/repos.d/dk-kubernetes.repo"
TOOL_CHECK = ("kubeadm version && kubelet --version && "
              "kubectl version --client && containerd --version")

FORM = [
    {"key": "version", "label": "Kubernetes 版本", "type": "text", "default": K8S_VERSION,
     "placeholder": K8S_VERSION, "watch": True, "summary": True},
    {"key": "api_port", "label": "API Server 端口", "type": "number", "default": 6443,
     "watch": True, "summary": True, "port": True},
    {"key": "pod_subnet", "label": "Pod 网段（flannel）", "type": "text",
     "default": "10.244.0.0/16", "watch": True, "summary": True},
    {"key": "vip", "label": "API VIP（同网段空闲 IP，kube-vip）", "short": "API VIP",
     "type": "text", "required": True, "show_if": ["kubeadm_ha"],
     "placeholder": "192.168.100.140", "watch": True, "summary": True},
    {"key": "images_tar", "label": "本地容器镜像 tar（可选，留空则在线拉取）",
     "short": "镜像 tar", "type": "file", "online_only": True, "wide": True,
     "placeholder": "D:/packages/k8s-images.tar"},
    {"key": "url", "label": "flannel manifest 下载地址覆盖（可选）",
     "short": "manifest 地址覆盖", "type": "text", "online_only": True, "wide": True,
     "placeholder": FLANNEL_MANIFEST_URL},
    {"key": "offline_bundle", "label": "离线包路径（控制端）", "short": "离线包路径",
     "type": "text", "required": True, "offline_only": True, "wide": True,
     "placeholder": "data/bundles/kubernetes-offline-....tar.gz", "bundle_pick": True},
]

BUNDLE_FORM = [
    {"key": "version", "label": "Kubernetes 版本", "type": "text", "default": K8S_VERSION},
    {"key": "images_tar", "label": "本地容器镜像 tar（可选，填写则不拉取）", "type": "file"},
]

MODES = {
    "kubeadm": {
        "label": "Kubeadm 单 Master", "desc": "1 master + N worker，containerd + flannel",
        "hosts": {"min": 2, "max": 8}, "role": "node",
        "hint": "第 1 台为 master，其余为 worker（2~8 台）", "add_label": "+ 添加节点",
        "stage_weights": {"hosts": 100},
    },
    "kubeadm_ha": {
        "label": "Kubeadm 高可用（3 Master）",
        "desc": "3 master（kube-vip API VIP）+ N worker；恰 3 台时 master 兼任 worker",
        "hosts": {"min": 3, "max": 8}, "role": "node",
        "hint": "前 3 台为 master，其余为 worker（3~8 台）", "add_label": "+ 添加节点",
        "stage_weights": {"hosts": 100},
    },
}


def render_repo(config):
    """Ali yum 源（kubernetes minor 版本随表单 + docker-ce el10 原生 containerd.io）。"""
    minor = "v" + ".".join(str(config.get("version") or K8S_VERSION).split(".")[:2])
    return f"""[dk-kubernetes]
name=Kubernetes (aliyun mirror)
baseurl=https://mirrors.aliyun.com/kubernetes-new/core/stable/{minor}/rpm/
enabled=1
gpgcheck=0

[dk-docker-ce]
name=Docker CE (aliyun mirror)
baseurl=https://mirrors.aliyun.com/docker-ce/linux/centos/$releasever/$basearch/stable/
enabled=1
gpgcheck=0
"""


def render_apt_source(config):
    """Ali deb 源（kubernetes-new 与 rpm 同源同版本，平铺仓库 trusted 免签名）。"""
    minor = "v" + ".".join(str(config.get("version") or K8S_VERSION).split(".")[:2])
    return f"deb [trusted=yes] https://mirrors.aliyun.com/kubernetes-new/core/stable/{minor}/deb/ /\n"


def render_zypper_repo(config):
    """openSUSE zypper 源文件（Ali kubernetes-new rpm 源本身即 OBS rpm-md 仓库，
    zypper 兼容；repomd.xml 未带 zypper 信任的签名，故 gpgcheck=0，与 rhel gpgcheck=0 同口径）。
    containerd 走发行版 OSS 包（Tumbleweed 2.4.3，config version 3），不引 docker-ce el 源。"""
    minor = "v" + ".".join(str(config.get("version") or K8S_VERSION).split(".")[:2])
    return ("[dk-kubernetes]\n"
            "name=Kubernetes (aliyun mirror)\n"
            f"baseurl=https://mirrors.aliyun.com/kubernetes-new/core/stable/{minor}/rpm/\n"
            "enabled=1\nautorefresh=1\ntype=rpm-md\ngpgcheck=0\n")


def build_config(mode, params):
    config = common.base_config(SPEC, mode, params)
    hosts = config["node_ips"]
    n_master = 3 if mode == "kubeadm_ha" else 1
    config["master_ips"] = hosts[:n_master]
    config["worker_ips"] = hosts[n_master:]
    config["k8s_ver"] = "v" + str(config["version"])
    config["flannel_url"] = config.get("url") or FLANNEL_MANIFEST_URL
    config["rd"] = bundle_generic.remote_dir("kubernetes")
    return config


def validate_params(mode, params):
    ok, msg = common.validate_params(SPEC, mode, params)
    if not ok:
        return ok, msg
    ver = str(params.get("version") or K8S_VERSION)
    if not re.match(r"^\d+\.\d+\.\d+$", ver):
        return False, "Kubernetes 版本应为 x.y.z 格式"
    if mode == "kubeadm_ha":
        vip = str(params.get("vip") or "").strip()
        if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", vip) or any(int(x) > 255 for x in vip.split(".")):
            return False, "API VIP 应为合法 IPv4 地址"
        if vip in [h.get("ip") for h in params.get("hosts") or []]:
            return False, "API VIP 不能与目标机器 IP 相同"
    return True, ""


def validate_package(config):
    if config.get("images_tar"):
        return common.validate_package_file(config, "images_tar", "容器镜像 tar")
    return True, ""


def render_kubeadm_config(config, node_ip, node_idx=1):
    """kubeadm.yaml（部署与预览同一来源）；逐台 advertiseAddress/name 派生。"""
    ha = config.get("_MODE") == "kubeadm_ha"
    lines = [
        "apiVersion: kubeadm.k8s.io/v1beta3",
        "kind: InitConfiguration",
        "localAPIEndpoint:",
        f"  advertiseAddress: {node_ip}",
        f"  bindPort: {config['api_port']}",
        "nodeRegistration:",
        f"  name: node{node_idx}",
        f"  criSocket: {CRI_SOCK}",
        "---",
        "apiVersion: kubeadm.k8s.io/v1beta3",
        "kind: ClusterConfiguration",
        f"kubernetesVersion: {config['k8s_ver']}",
        f"imageRepository: {IMAGE_REPO}",
        "networking:",
        f"  podSubnet: {config['pod_subnet']}",
        "  serviceSubnet: 10.96.0.0/12",
    ]
    if ha:
        lines += [
            f"controlPlaneEndpoint: {config['vip']}:{config['api_port']}",
            "apiServer:",
            "  certSANs:",
            f"  - {config['vip']}",
            "  - 127.0.0.1",
        ]
    return "\n".join(lines) + "\n"


def _containerd_validator(content):
    if "SystemdCgroup = true" not in content:
        return False, "containerd 配置须含 SystemdCgroup = true"
    if "sandbox_image" not in content and "sandbox =" not in content:
        return False, "containerd 配置须钉 sandbox 镜像（1.x sandbox_image / 2.x pinned_images.sandbox）"
    return True, ""


CONF_RULES = {
    "kubeadm_conf": {"eof": "DKCONFEOF", "readonly": True},
    "containerd_conf": {"eof": "DKCONFEOF", "validator": _containerd_validator},
}

CONTAINERD_PREVIEW = (
    "# containerd config.toml 由目标机 `containerd config default` 生成后修改：\n"
    "SystemdCgroup = true\n"
    "# containerd 1.x（RHEL containerd.io）：\n"
    f'sandbox_image = "{IMAGE_REPO}/pause:3.9"\n'
    "# containerd 2.x（Ubuntu apt，version 3 配置）在 pinned_images 段：\n"
    f"sandbox = '{IMAGE_REPO}/pause:3.9'\n")


def preview(config, mode):
    files = [{"key": "kubeadm_conf", "name": "kubeadm.yaml（node1 视角·只读）",
              "content": render_kubeadm_config(config, config["node_ips"][0], 1),
              "readonly": True,
              "note": "逐台派生 advertiseAddress/name；HA 模式含 controlPlaneEndpoint 与 certSANs"}]
    content = config["CONF_OVERRIDES"].get("containerd_conf") or CONTAINERD_PREVIEW
    files.append({"key": "containerd_conf", "name": "containerd config.toml（关键段）",
                  "content": content,
                  "note": "留空按默认生成；编辑则整文件生效（须含 SystemdCgroup = true 与 sandbox_image）"})
    return files


def _containerd_setup(ssh, config):
    """containerd 配置：override 整文件生效，否则 default + sed 钉 cgroup/sandbox。

    sandbox 镜像键随版本异：containerd 1.x 为 sandbox_image = "..."；
    2.x（Ubuntu apt，version 3 配置）移到 pinned_images 段下 sandbox = '...'。
    两种都 sed，末尾 grep 闸门确保真钉住——否则 kubelet 拉内置
    registry.k8s.io/pause 被墙，静态 Pod 全卡 ContainerCreating（真机确证）。
    """
    override = config["CONF_OVERRIDES"].get("containerd_conf")
    if override:
        return common.write_remote_file(ssh, "/etc/containerd/config.toml", override)
    pause = f"{IMAGE_REPO}/pause:3.9"
    return common.run_cmds(ssh, [
        "mkdir -p /etc/containerd",
        "containerd config default > /etc/containerd/config.toml",
        "sed -i 's/SystemdCgroup = false/SystemdCgroup = true/' /etc/containerd/config.toml",
        f"sed -i 's#sandbox_image = .*#sandbox_image = \"{pause}\"#' /etc/containerd/config.toml",
        f"sed -i \"s#sandbox = 'registry.k8s.io/pause:.*'#sandbox = '{pause}'#\" /etc/containerd/config.toml",
        "grep -q 'SystemdCgroup = true' /etc/containerd/config.toml",
        f"grep -q '{pause}' /etc/containerd/config.toml",
    ])


def _system_prep(ssh, config):
    """逐台系统准备：swap/内核模块/sysctl/SELinux/包/containerd（幂等，标记防重）。"""
    ok, msg = common.run_cmds(ssh, [
        "swapoff -a",
        "[ -f /etc/fstab.dk-bak ] || cp /etc/fstab /etc/fstab.dk-bak",
        "sed -i -E 's/^([^#].*[[:space:]]swap[[:space:]].*)$/#dk-k8s# \\1/' /etc/fstab",
    ])
    if not ok:
        return False, msg
    ok, msg = common.write_remote_file(ssh, "/etc/modules-load.d/dk-k8s.conf",
                                     "overlay\nbr_netfilter\n")
    if not ok:
        return False, msg
    ok, msg = common.write_remote_file(
        ssh, "/etc/sysctl.d/dk-k8s.conf",
        "net.bridge.bridge-nf-call-iptables = 1\n"
        "net.bridge.bridge-nf-call-ip6tables = 1\n"
        "net.ipv4.ip_forward = 1\n")
    if not ok:
        return False, msg
    ok, msg = common.run_cmds(ssh, [
        "modprobe overlay", "modprobe br_netfilter", "sysctl --system >/dev/null",
        "getenforce | grep -q Enforcing && { setenforce 0; "
        "sed -i 's/^SELINUX=enforcing/SELINUX=permissive/' /etc/selinux/config; } || true",
    ])
    if not ok:
        return False, msg
    family = common.os_family.detect(ssh)["family"]
    config["_FAMILY"] = family
    if not config.get("_OFFLINE"):
        if family == "debian":
            ok, msg = common.write_remote_file(ssh, APT_LIST_FILE, render_apt_source(config))
            if not ok:
                return False, msg
            ok, msg = common.install_deps(ssh, DEPS + " ebtables")
            if not ok:
                return False, msg
            ver = config["version"]
            # kubeadm deb 依赖 cri-tools/kubernetes-cni 由 apt 自动解析；containerd 用发行版包
            ok, msg = common.run_cmds(
                ssh, [f"DEBIAN_FRONTEND=noninteractive apt-get install -y --allow-downgrades "
                      f"kubeadm={ver}-* kubelet={ver}-* kubectl={ver}-* containerd runc"], timeout=900)
            if not ok:
                return False, msg
        elif family == "suse":
            # openSUSE：zypper 读 /etc/zypp/repos.d/*.repo（gpgcheck=0 免签名，Ali 源即 OBS rpm-md）；
            # kubeadm/kubelet/kubectl 版本由 v1.30 源 URL 限定（zypper 裸名取该 minor）；
            # containerd 用 OSS 发行版包（无 containerd.io/dnf），ctr CLI 属独立 containerd-ctr 包
            # （openSUSE 将 ctr 从 containerd 包拆分，缺它则镜像 pull/tag/mount 与 kube-vip manifest 不可用），
            # cri-tools/kubernetes-cni/runc 随 kubeadm/containerd 依赖解析
            ok, msg = common.write_remote_file(ssh, ZYPP_REPO_FILE, render_zypper_repo(config))
            if not ok:
                return False, msg
            ok, msg = common.run_cmds(ssh, ["zypper --non-interactive refresh"], timeout=300)
            ok, msg = common.install_deps(ssh, DEPS)
            if not ok:
                return False, msg
            ok, msg = common.run_cmds(
                ssh, ["zypper --non-interactive install -y kubeadm kubelet kubectl containerd containerd-ctr"],
                timeout=900)
            if not ok:
                return False, msg
        else:
            ok, msg = common.write_remote_file(ssh, REPO_FILE, render_repo(config))
            if not ok:
                return False, msg
            ok, msg = common.install_deps(ssh, DEPS)
            if not ok:
                return False, msg
            ver = config["version"]
            ok, msg = common.run_cmds(
                ssh, [f"dnf install -y kubeadm-{ver} kubelet-{ver} kubectl-{ver} "
                      f"containerd.io-{CONTAINERD_VERSION}"], timeout=900)
            if not ok:
                return False, msg
    # openSUSE：ctr CLI 属独立 containerd-ctr 包且命名为 /usr/sbin/containerd-ctr（非 ctr），
    # root PATH 不含 /usr/local/bin，软链到 PATH 内 /usr/bin/ctr。在线/离线均建链（离
    # 线由 prepare_hosts 装 rpms 后到此，containerd-ctr 已在），否则 ctr images import/pull 不可用
    if family == "suse":
        if not common.run_cmds(
            ssh, ["ln -sf /usr/sbin/containerd-ctr /usr/bin/ctr",
                  "command -v ctr && command -v containerd && command -v kubeadm && command -v kubelet"])[0]:
            return False, "openSUSE containerd/kubeadm/ctr 工具链校验失败"
    ok, msg = _containerd_setup(ssh, config)
    if not ok:
        return False, msg
    # 配置变更后必须 restart：apt 装包即拉起 containerd，enable --now 不会重载配置
    return common.run_cmds(ssh, ["systemctl enable containerd", "systemctl restart containerd",
                                 "systemctl enable kubelet"])


def _pull_image(ssh, ref, timeout=600):
    """ghcr 镜像优先 DaoCloud 代理拉取并 tag 回原名；失败回退 ghcr 直连（blob CDN 慢）。"""
    mirror = ref.replace("ghcr.io/", "ghcr.m.daocloud.io/", 1)
    code, _, _ = ssh.exec_cmd(f"timeout {timeout} ctr -n k8s.io images pull {mirror}",
                              print_output=False, timeout=timeout + 30)
    if code == 0:
        return common.run_cmds(ssh, [f"ctr -n k8s.io images tag --force {mirror} {ref}"])
    context.get_current().log(f"DaoCloud 镜像拉取失败，回退 ghcr 直连: {ref}", level="warn")
    return common.run_cmds(ssh, [f"ctr -n k8s.io images pull {ref}"], timeout=1800)


def _ensure_images(ssh, config):
    """核心镜像 + flannel（+HA kube-vip）；离线/本地 tar 走 ctr import。"""
    if config.get("_OFFLINE"):
        return common.run_cmds(
            ssh, [f"ctr -n k8s.io images import {config['_OFFLINE_FILES']['images']}"], timeout=900)
    if config.get("images_tar"):
        remote = f"{config['rd']}/k8s-images.tar"
        ok, msg = common.run_cmds(ssh, [f"mkdir -p {config['rd']}"])
        if not ok:
            return False, msg
        if not ssh.upload_file(config["images_tar"], remote):
            return False, "镜像 tar 上传失败"
        return common.run_cmds(ssh, [f"ctr -n k8s.io images import {remote}"], timeout=900)
    ok, msg = common.run_cmds(ssh, [
        f"kubeadm config images pull --image-repository {IMAGE_REPO} "
        f"--kubernetes-version {config['k8s_ver']}"], timeout=1800)
    if not ok:
        return False, msg
    refs = [f"ghcr.io/flannel-io/flannel:{FLANNEL_VERSION}",
            f"ghcr.io/flannel-io/flannel-cni-plugin:{FLANNEL_CNI_VERSION}"]
    if config.get("_MODE") == "kubeadm_ha":
        refs.append(f"ghcr.io/kube-vip/kube-vip:{KUBEVIP_VERSION}")
    for ref in refs:
        ok, msg = _pull_image(ssh, ref)
        if not ok:
            return False, msg
    return True, ""


def _wait_api_ready(ssh, tries=36, interval=5):
    """init 后等 API /readyz 就绪（静态 Pod 拉起需时，直接 apply 会 connection refused）。"""
    for _ in range(tries):
        context.check_cancel()
        code, out, _ = ssh.exec_cmd("kubectl get --raw /readyz 2>/dev/null", print_output=False)
        if code == 0 and "ok" in (out or ""):
            return True, ""
        ssh.exec_cmd(f"sleep {interval}", print_output=False)
    _, diag, _ = ssh.exec_cmd(
        "crictl pods 2>/dev/null | head -8; "
        "journalctl -u kubelet --no-pager -n 15 2>/dev/null | tail -15", print_output=False)
    return False, f"API 180s 未就绪: {(diag or '')[-400:]}"


def _apply_flannel(ssh, config):
    """取 flannel manifest（离线读包内文件，在线控制端 probe 失败回退目标机 curl），
    改写镜像源与 Network 后 apply。

    docker.io/flannel/ 前缀整体改 ghcr.io/flannel-io/（含 flannel-cni-plugin 初始化容器，
    探测已实证 ghcr 直连可用而 docker.io 不可达）。离线包已收入 manifest，
    部署时不再依赖 raw.githubusercontent 在线可达（真机确证离线拉取失败）。
    """
    ok, msg = _wait_api_ready(ssh)
    if not ok:
        return False, msg
    offline_yml = (config.get("_OFFLINE_FILES") or {}).get("flannel")
    if config.get("_OFFLINE") and offline_yml:
        code, body, _ = ssh.exec_cmd(f"cat {offline_yml}", print_output=False)
        if code != 0 or not (body or "").strip():
            return False, "离线包 flannel manifest 读取失败"
    else:
        st, body = common.probe_http(config["flannel_url"], timeout=30)
        if st != 200 or not body.strip():
            code, body, _ = ssh.exec_cmd(f"curl -fsSL --max-time 60 {config['flannel_url']}",
                                         print_output=False)
            if code != 0 or not (body or "").strip():
                return False, f"flannel manifest 下载失败: {config['flannel_url']}"
    body = body.replace("docker.io/flannel/", "ghcr.io/flannel-io/")
    body = body.replace('"Network": "10.244.0.0/16"', f'"Network": "{config["pod_subnet"]}"')
    ok, msg = common.write_remote_file(ssh, "/tmp/dk-k8s-flannel.yml", body, eof="DKFLANNEL")
    if not ok:
        return False, msg
    return common.run_cmds(ssh, ["kubectl apply -f /tmp/dk-k8s-flannel.yml"])


def _parse_join(text):
    """从 kubeadm init 输出解析 worker join 命令与 certificate-key（折行展平）。"""
    flat = re.sub(r"\\\s*\n\s*", " ", text or "")
    m = re.search(r"kubeadm join\s+\S+\s+--token\s+\S+\s+--discovery-token-ca-cert-hash\s+\S+", flat)
    c = re.search(r"--certificate-key\s+([0-9a-f]+)", flat)
    return (m.group(0) if m else ""), (c.group(1) if c else "")


def _preflight_ignore(config, family=None):
    """构造 kubeadm init/join --ignore-preflight-errors 参数。

    openSUSE Tumbleweed 等新内核（cgroup v2、CONFIG_CGROUP_{CPUACCT,DEVICE,FREEZER} 已
    上游更名/移除）会让 kubeadm 1.30 SystemVerification 误报致命，但控制器实际可用；
    仅对 suse 豁免 SystemVerification（与 rhel 无 ebtables 同理“如实记录”），不影响其他家族。
    """
    fam = family or config.get("_FAMILY")
    return f" --ignore-preflight-errors={','.join(['SystemVerification'] if fam == 'suse' else [])}" \
        if fam == "suse" else ""


def _kubeadm_init(ssh, config, node_ip, idx):
    """首 master init；返回 (ok, msg, join命令, certificate-key)。EL10 无 ebtables / openSUSE
    cgroup v2 新内核 SystemVerification 误报时豁免重试（如实记录）。"""
    ok, msg = common.run_cmds(ssh, ["mkdir -p /etc/kubernetes"])
    if not ok:
        return False, msg, "", ""
    ok, msg = common.write_remote_file(ssh, "/etc/kubernetes/kubeadm.yaml",
                                     render_kubeadm_config(config, node_ip, idx))
    if not ok:
        return False, msg, "", ""
    base = "kubeadm init --config /etc/kubernetes/kubeadm.yaml --upload-certs"
    ign = _preflight_ignore(config)
    cmd = base + ign
    code, out, err = ssh.exec_cmd(cmd + " 2>&1", print_output=False, timeout=900)
    text = out or err or ""
    if code != 0 and "ebtables" in text:
        context.get_current().log("无 ebtables，preflight 豁免重试（如实记录）", level="warn")
        eb = ",FileExisting--ebtables" if "FileExisting--ebtables" not in ign else ""
        code, out, err = ssh.exec_cmd(
            base + ign + eb + " 2>&1",
            print_output=False, timeout=900)
        text = out or err or ""
    if code != 0:
        # wait-control-plane 超时等失败：附静态 Pod/kubelet 现场，否则卸载后无从定位
        _, diag, _ = ssh.exec_cmd(
            "crictl ps -a 2>/dev/null | head -10; "
            "journalctl -u kubelet --no-pager -n 20 2>/dev/null | tail -20", print_output=False)
        return False, (text[-400:] + " || 现场: " + (diag or "")[-500:]), "", ""
    join, cert_key = _parse_join(text)
    if not join:
        return False, "kubeadm init 成功但未解析到 join 命令", "", ""
    ok, msg = common.run_cmds(ssh, ["mkdir -p /root/.kube",
                                    "cp -f /etc/kubernetes/admin.conf /root/.kube/config"])
    if not ok:
        return False, msg, "", ""
    return True, "", join, cert_key


def _kubevip_manifest(ssh, config):
    """HA master 的 kube-vip static pod manifest（init/join 前写入，ARP 模式）。"""
    code, iface, _ = ssh.exec_cmd("ip route | awk '/default/ {print $5; exit}'", print_output=False)
    iface = (iface or "").strip()
    if not iface:
        return False, "未探测到默认路由网卡"
    return common.run_cmds(ssh, [
        "mkdir -p /etc/kubernetes/manifests",
        f"ctr -n k8s.io run --rm --net-host ghcr.io/kube-vip/kube-vip:{KUBEVIP_VERSION} vip "
        f"/kube-vip manifest pod --interface {iface} --address {config['vip']} "
        f"--controlplane --arp --leaderElection > /etc/kubernetes/manifests/kube-vip.yaml",
        # init 阶段 RBAC 绑定尚未创建，admin.conf(kubernetes-admin) 被拒 → hostPath 源改 super-admin.conf；
        # 容器内 mountPath 必须保持 admin.conf（kube-vip 固定读该路径，flag/env 均无效，实测）
        "sed -i 's|path: /etc/kubernetes/admin.conf|path: /etc/kubernetes/super-admin.conf|' "
        "/etc/kubernetes/manifests/kube-vip.yaml",
        "test -s /etc/kubernetes/manifests/kube-vip.yaml",
    ], timeout=300)


def _wait_nodes_ready(ssh, expected, tries=60, interval=5):
    for _ in range(tries):
        context.check_cancel()
        code, out, _ = ssh.exec_cmd("kubectl get nodes --no-headers 2>/dev/null", print_output=False)
        lines = [l for l in (out or "").splitlines() if l.strip()]
        if len(lines) >= expected and all(len(l.split()) > 1 and l.split()[1] == "Ready" for l in lines):
            return True
        ssh.exec_cmd(f"sleep {interval}", print_output=False)
    return False


def _verify_cluster(ssh, config):
    """kube-system 全 Pod 健康 + 两个 pause 测试 Pod 钉不同节点 Running（CNI 跨节点分配实证）。"""
    # join 后 coredns 等 Pod 需 CNI 分配/启动时间，立即检查会误报 ContainerCreating（真机确证）
    bad = []
    for _ in range(36):
        context.check_cancel()
        code, out, _ = ssh.exec_cmd("kubectl get pods -n kube-system --no-headers", print_output=False)
        bad = [l for l in (out or "").splitlines()
               if l.strip() and "Running" not in l and "Completed" not in l]
        if code == 0 and not bad:
            break
        ssh.exec_cmd("sleep 5", print_output=False)
    if code != 0 or bad:
        return False, "kube-system Pod 180s 未全部就绪: " + "; ".join(bad)[:300]
    nodes = config["node_ips"]
    names = [f"node{i}" for i in range(1, len(nodes) + 1)]
    targets = names[1:3] if len(names) >= 3 else names[:1]
    pod_tpl = """apiVersion: v1
kind: Pod
metadata:
  name: dk-verify-{i}
spec:
  nodeName: {node}
  containers:
  - name: pause
    image: {repo}/pause:3.9
  restartPolicy: Never
"""
    manifests = "\n---\n".join(pod_tpl.format(i=i, node=t, repo=IMAGE_REPO)
                               for i, t in enumerate(targets, 1))
    ok, msg = common.write_remote_file(ssh, "/tmp/dk-k8s-verify.yaml", manifests, eof="DKVERIFY")
    if not ok:
        return False, msg
    ok, msg = common.run_cmds(ssh, ["kubectl apply -f /tmp/dk-k8s-verify.yaml"])
    if not ok:
        return False, msg
    names = " ".join(f"dk-verify-{i}" for i in range(1, len(targets) + 1))
    for _ in range(36):
        context.check_cancel()
        code, out, _ = ssh.exec_cmd(f"kubectl get pods {names} --no-headers 2>/dev/null",
                                    print_output=False)
        lines = [l for l in (out or "").splitlines() if l.strip()]
        if len(lines) == len(targets) and all("Running" in l for l in lines):
            ssh.exec_cmd(f"kubectl delete pods {names} --wait=false", print_output=False)
            return True, ""
        ssh.exec_cmd("sleep 5", print_output=False)
    return False, "测试 Pod 180s 未 Running（CNI 异常）"


def _etcd_snapshot(ssh, config):
    """首 master：etcd 镜像提取 etcdctl + 每日快照定时器（保留 7 天），立即跑一次验证。"""
    code, out, _ = ssh.exec_cmd(
        f"kubeadm config images list --image-repository {IMAGE_REPO} "
        f"--kubernetes-version {config['k8s_ver']} | grep /etcd:", print_output=False)
    etcd_image = (out or "").strip().splitlines()[0] if code == 0 and (out or "").strip() else ""
    if not etcd_image:
        return False, "未解析到 etcd 镜像版本"
    ok, msg = common.run_cmds(ssh, [
        "mkdir -p /tmp/dk-k8s-etcd-mnt",
        f"ctr -n k8s.io images mount {etcd_image} /tmp/dk-k8s-etcd-mnt",
        "cp -f /tmp/dk-k8s-etcd-mnt/usr/local/bin/etcdctl /usr/local/bin/etcdctl",
        "ctr -n k8s.io images unmount /tmp/dk-k8s-etcd-mnt",
        "rmdir /tmp/dk-k8s-etcd-mnt",
        "chmod +x /usr/local/bin/etcdctl",
        "mkdir -p /var/lib/etcd-backup",
    ], timeout=300)
    if not ok:
        return False, msg
    script = """#!/bin/bash
# etcd 快照：每日 03:20（dk-etcd-snapshot.timer），保留 7 天
set -e
TS=$(date +%Y%m%d-%H%M%S)
ETCDCTL_API=3 /usr/local/bin/etcdctl \\
  --endpoints=https://127.0.0.1:2379 \\
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \\
  --cert=/etc/kubernetes/pki/etcd/server.crt \\
  --key=/etc/kubernetes/pki/etcd/server.key \\
  snapshot save /var/lib/etcd-backup/snapshot-$TS.db
find /var/lib/etcd-backup -name 'snapshot-*.db' -mtime +7 -delete
"""
    ok, msg = common.write_remote_file(ssh, "/usr/local/bin/dk-etcd-snapshot.sh", script,
                                     eof="DKSNAP", mode="0755")
    if not ok:
        return False, msg
    service = """[Unit]
Description=etcd snapshot (deploykit)

[Service]
Type=oneshot
ExecStart=/bin/bash /usr/local/bin/dk-etcd-snapshot.sh
"""
    timer = """[Unit]
Description=Daily etcd snapshot

[Timer]
OnCalendar=*-*-* 03:20:00
Persistent=true

[Install]
WantedBy=timers.target
"""
    ok, msg = common.write_remote_file(ssh, "/usr/lib/systemd/system/dk-etcd-snapshot.service",
                                     service, eof="DKSNAP")
    if not ok:
        return False, msg
    ok, msg = common.write_remote_file(ssh, "/usr/lib/systemd/system/dk-etcd-snapshot.timer",
                                     timer, eof="DKSNAP")
    if not ok:
        return False, msg
    return common.run_cmds(ssh, [
        "systemctl daemon-reload",
        "systemctl enable --now dk-etcd-snapshot.timer",
        "systemctl start dk-etcd-snapshot.service",
        "test -s $(ls -1t /var/lib/etcd-backup/snapshot-*.db | head -1)",
    ], timeout=300)


def _skip_rest(config, hosts, from_idx, results, reason):
    ctx = context.get_current()
    for ip in hosts[from_idx:]:
        results[ip] = "failed"
        ctx.host_status(ip, "failed", f"前置节点失败跳过: {reason[:80]}")
    return False


def _prep_all(config, hosts, results, kubevip=False):
    """逐台系统准备 + 镜像（+HA master 的 kube-vip static pod）；失败则其余标记跳过。"""
    ctx = context.get_current()
    n = len(hosts)
    for i, ip in enumerate(hosts, 1):
        context.check_cancel()
        ctx.emit("stage", key="hosts", label=f"({i}/{n}) {ip} 系统准备与镜像",
                 percent=round((i - 1) / n * 60))
        ctx.host_status(ip, "running")
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            results[ip] = "failed"
            ctx.host_status(ip, "failed", "SSH 连接失败")
            return _skip_rest(config, hosts, i, results, "SSH 连接失败")
        try:
            common.firewall_open(ssh, [config["api_port"], 10250, 10251, 10252, 2379, 2380],
                                 udp=[8472])
            ok, msg = _system_prep(ssh, config)
            if ok:
                ok, msg = _ensure_images(ssh, config)
            if ok and kubevip and ip in config["master_ips"]:
                ok, msg = _kubevip_manifest(ssh, config)
        finally:
            ssh.close()
        if not ok:
            results[ip] = "failed"
            ctx.host_status(ip, "failed", msg)
            return _skip_rest(config, hosts, i, results, msg)
        results[ip] = "ok"
        ctx.host_status(ip, "ok", "准备完成")
    return True


def _finish_cluster(config, master, n, ha=False):
    """公共验证尾：全 Ready + Pod 验证（+HA 角色/VIP）+ etcd 快照定时器。"""
    ctx = context.get_current()
    ctx.emit("stage", key="hosts", label="集群验证", percent=85)
    ssh = common.ssh_for(config, master)
    try:
        ok = _wait_nodes_ready(ssh, n)
        msg = "" if ok else "节点 300s 未全部 Ready"
        if ok:
            ok, msg = _verify_cluster(ssh, config)
        if ok and ha:
            code, out, _ = ssh.exec_cmd(
                "kubectl get nodes --no-headers | grep -c control-plane", print_output=False)
            ok = code == 0 and (out or "").strip() == "3"
            msg = "" if ok else "control-plane 节点数不为 3"
            if ok:
                code, _, _ = ssh.exec_cmd(f"ping -c1 -W2 {config['vip']} >/dev/null 2>&1",
                                          print_output=False)
                ok = code == 0
                msg = "" if ok else f"VIP {config['vip']} 不可达"
        if ok:
            ok, msg = _etcd_snapshot(ssh, config)
    finally:
        ssh.close()
    if ok:
        print(f"✅ Kubernetes 集群就绪: {n} 节点 Ready，测试 Pod 通过，etcd 快照已启用")
    else:
        print(f"❌ {msg}")
    return ok


def deploy_kubeadm(config):
    """单 master：全节点准备 → 首台 init + flannel → worker join → 验证 + etcd 快照。"""
    ctx = context.get_current()
    hosts = config["node_ips"]
    n = len(hosts)
    results = config.setdefault("_HOST_RESULTS", {})
    if not _prep_all(config, hosts, results):
        return False
    master = config["master_ips"][0]
    ctx.emit("stage", key="hosts", label=f"{master} kubeadm init", percent=60)
    ssh = common.ssh_for(config, master)
    try:
        ok, msg, join, _ = _kubeadm_init(ssh, config, master, 1)
        if ok:
            ok, msg = _apply_flannel(ssh, config)
    finally:
        ssh.close()
    if not ok:
        results[master] = "failed"
        ctx.host_status(master, "failed", msg)
        return _skip_rest(config, hosts, 1, results, msg)
    ctx.host_status(master, "ok", "控制面就绪")
    for j, ip in enumerate(hosts[1:], 2):
        context.check_cancel()
        ctx.emit("stage", key="hosts", label=f"({j}/{n}) {ip} join", percent=60 + round(j / n * 20))
        ctx.host_status(ip, "running")
        ssh = common.ssh_for(config, ip)
        code, out, err = ssh.exec_cmd(join + f" --node-name node{j}" + _preflight_ignore(config) + " 2>&1",
                                      print_output=False, timeout=600)
        ssh.close()
        results[ip] = "ok" if code == 0 else "failed"
        ctx.host_status(ip, results[ip], "" if code == 0 else (out or err)[-200:])
        if code != 0:
            return False
    return _finish_cluster(config, master, n)


def deploy_kubeadm_ha(config):
    """3 master HA：VIP 空闲检查 → 全节点准备 + kube-vip static pod → 首台 init →
    其余 master（--control-plane）/worker join → 恰 3 台去污点 → 验证 + etcd 快照。"""
    ctx = context.get_current()
    hosts = config["node_ips"]
    masters = config["master_ips"]
    n = len(hosts)
    results = config.setdefault("_HOST_RESULTS", {})
    ssh = common.ssh_for(config, masters[0])
    if ssh is None:
        print("❌ 首 master SSH 连接失败")
        return False
    code, _, _ = ssh.exec_cmd(f"ping -c1 -W2 {config['vip']} >/dev/null 2>&1", print_output=False)
    ssh.close()
    if code == 0:
        print(f"❌ VIP {config['vip']} 已被占用，请更换空闲 IP")
        return False
    if not _prep_all(config, hosts, results, kubevip=True):
        return False
    ctx.emit("stage", key="hosts", label=f"{masters[0]} kubeadm init（HA）", percent=60)
    ssh = common.ssh_for(config, masters[0])
    super_conf = ""
    try:
        ok, msg, join, cert_key = _kubeadm_init(ssh, config, masters[0], 1)
        if ok and not cert_key:
            ok, msg = False, "HA init 未返回 certificate-key"
        if ok:
            ok, msg = _apply_flannel(ssh, config)
        if ok:
            # join 的 master 不生成 super-admin.conf（实测），kube-vip 需从首 master 分发
            _, super_conf, _ = ssh.exec_cmd("cat /etc/kubernetes/super-admin.conf",
                                            print_output=False)
    finally:
        ssh.close()
    if not ok:
        results[masters[0]] = "failed"
        ctx.host_status(masters[0], "failed", msg)
        return _skip_rest(config, hosts, 1, results, msg)
    ctx.host_status(masters[0], "ok", "控制面就绪")
    for j, ip in enumerate(hosts[1:], 2):
        context.check_cancel()
        is_master = ip in masters
        label = "control-plane join" if is_master else "worker join"
        ctx.emit("stage", key="hosts", label=f"({j}/{n}) {ip} {label}",
                 percent=60 + round(j / n * 20))
        ctx.host_status(ip, "running")
        cmd = join + f" --node-name node{j}" + (f" --control-plane --certificate-key {cert_key}" if is_master else "") + _preflight_ignore(config)
        ssh = common.ssh_for(config, ip)
        code, out, err = ssh.exec_cmd(cmd + " 2>&1", print_output=False, timeout=600)
        if code == 0 and is_master and super_conf:
            # 补 super-admin.conf（hostPath 缺失时 kubelet 会自建目录，先 rmdir）+ 重启 kubelet 清 backoff
            ssh.exec_cmd("rmdir /etc/kubernetes/super-admin.conf 2>/dev/null; true",
                         print_output=False)
            wok, wmsg = common.write_remote_file(ssh, "/etc/kubernetes/super-admin.conf",
                                                 super_conf, eof="DKSUPER", mode="0600")
            if wok:
                ssh.exec_cmd("systemctl restart kubelet", print_output=False, timeout=120)
            else:
                code, out = 1, wmsg
        if code == 0 and is_master:
            # join 的 master 默认无 /root/.kube/config，补 copy 保证各 master kubectl 可用
            ssh.exec_cmd("mkdir -p /root/.kube && cp -f /etc/kubernetes/admin.conf /root/.kube/config",
                         print_output=False)
        ssh.close()
        results[ip] = "ok" if code == 0 else "failed"
        ctx.host_status(ip, results[ip], "" if code == 0 else (out or err)[-200:])
        if code != 0:
            return False
    if n == 3:
        ssh = common.ssh_for(config, masters[0])
        ssh.exec_cmd("kubectl taint nodes --all node-role.kubernetes.io/control-plane- "
                     ">/dev/null 2>&1 || true", print_output=False)
        ssh.close()
        print("ℹ️ 恰 3 台：已去 control-plane 污点，master 兼任 worker")
    return _finish_cluster(config, masters[0], n, ha=True)


def query_status(config):
    """首 master kubectl 视角；SSH/kubectl 不可用时降级 kubelet/containerd 服务态。"""
    out = {"component": "kubernetes", "mode": config.get("_MODE", "kubeadm"),
           "nodes": [], "sections": [], "pre": []}
    masters = config.get("master_ips") or (config.get("hosts") or [])[:1]
    deb = False
    for ip in masters:
        ssh = common.ssh_for(config, ip)
        if ssh is None:
            out["nodes"].append({"ip": ip, "state": "stopped",
                                 "detail": "SSH 连接失败", "uptime": ""})
            continue
        try:
            code, nodes, _ = ssh.exec_cmd("kubectl get nodes --no-headers 2>/dev/null",
                                          print_output=False)
            _, pods, _ = ssh.exec_cmd("kubectl get pods -n kube-system --no-headers 2>/dev/null",
                                      print_output=False)
            _, up, _ = ssh.exec_cmd("systemctl show kubelet -p ActiveEnterTimestamp --value",
                                    print_output=False)
            _, act, _ = ssh.exec_cmd("systemctl is-active kubelet containerd | tr '\\n' ' '",
                                     print_output=False)
            fam = common.os_family.detect(ssh)["family"]
            deb = fam == "debian"
        finally:
            ssh.close()
        lines = [l for l in (nodes or "").splitlines() if l.strip()]
        ready = sum(1 for l in lines if len(l.split()) > 1 and l.split()[1] == "Ready")
        plist = [l for l in (pods or "").splitlines() if l.strip()]
        running = sum(1 for l in plist if "Running" in l or "Completed" in l)
        state = "running" if code == 0 and lines and ready == len(lines) else "stopped"
        detail = (f"{ready}/{len(lines)} Ready · {running}/{len(plist)} Pods"
                  if code == 0 and lines else f"kubelet/containerd: {act.strip()}")
        out["nodes"].append({"ip": ip, "state": state, "detail": detail, "uptime": up.strip()})
        if nodes and nodes.strip():
            out["pre"].append({"title": f"{ip} · kubectl get nodes", "text": nodes.strip()})
    kv = [["API 端口", config.get("api_port") or 6443],
          ["Pod 网段", config.get("pod_subnet") or "10.244.0.0/16"],
          ["容器运行时", "containerd（Ubuntu apt）" if deb
           else "containerd（zypper OSS）" if fam == "suse" else f"containerd.io {CONTAINERD_VERSION}"],
          ["CNI", f"flannel {FLANNEL_VERSION}"],
          ["etcd 快照", "dk-etcd-snapshot.timer（每日 03:20，保留 7 天）"],
          ["日志清理", f"kubernetes-log-clean.timer（{common.log_policy_text(config)}）"]]
    if config.get("_MODE") == "kubeadm_ha":
        kv.insert(0, ["API VIP", f"{config.get('vip', '')}:{config.get('api_port') or 6443}（kube-vip）"])
    out["sections"].append({"title": "部署信息", "kv": kv})
    return out


def teardown(config):
    """声明式卸载：kubeadm reset 先行（pre_cmd），rpm/目录/网卡/iptables/fstab 全清。"""
    port = config.get("api_port") or 6443
    rd = bundle_generic.remote_dir("kubernetes")
    vip = config.get("vip")
    # kube-vip 被杀时可能来不及摘除 VIP，卸载时兜底清理（实测残留）
    vip_cmd = (f"ip addr del {vip}/32 dev $(ip route | awk '/default/ {{print $5; exit}}') "
               ">/dev/null 2>&1 || true; ") if vip else ""
    return {
        "pre_cmd": f"kubeadm reset -f --cri-socket {CRI_SOCK} >/dev/null 2>&1 || true",
        "units": ["kubelet", "containerd", "dk-etcd-snapshot"],
        "dirs": ["/etc/kubernetes", "/var/lib/etcd", "/var/lib/kubelet", "/var/lib/containerd",
                 "/var/lib/dockershim", "/etc/cni", "/var/lib/cni", "/run/flannel",
                 "/var/lib/etcd-backup", "/root/.kube", "/etc/containerd", rd, "/tmp/dk-k8s-*"],
        "ports": [port, 10250, 2379, 2380],
        "extra_cmd": (
            "systemctl stop dk-etcd-snapshot.timer >/dev/null 2>&1 || true; "
            "systemctl disable dk-etcd-snapshot.timer >/dev/null 2>&1 || true; "
            "rm -f /usr/lib/systemd/system/dk-etcd-snapshot.timer /etc/systemd/system/dk-etcd-snapshot.timer; "
            "dnf remove -y kubeadm kubelet kubectl cri-tools kubernetes-cni containerd.io >/dev/null 2>&1 || true; "
            "apt-get purge -y kubeadm kubelet kubectl cri-tools kubernetes-cni containerd runc >/dev/null 2>&1 || true; "
            "zypper --non-interactive remove -y kubeadm kubelet kubectl cri-tools kubernetes-cni containerd containerd-ctr >/dev/null 2>&1 || true; "
            f"rm -f {REPO_FILE} {APT_LIST_FILE} {ZYPP_REPO_FILE} /etc/modules-load.d/dk-k8s.conf /etc/sysctl.d/dk-k8s.conf "
            "/usr/local/bin/etcdctl /usr/local/bin/dk-etcd-snapshot.sh /usr/bin/ctr /etc/fstab.bak; "
            "rm -rf /etc/systemd/system/kubelet.service.d; "
            "ip link del cni0 >/dev/null 2>&1 || true; ip link del flannel.1 >/dev/null 2>&1 || true; "
            + vip_cmd +
            "iptables -F >/dev/null 2>&1 || true; iptables -t nat -F >/dev/null 2>&1 || true; "
            "[ -f /etc/fstab.dk-bak ] && { cp -f /etc/fstab.dk-bak /etc/fstab; rm -f /etc/fstab.dk-bak; "
            "swapon -a >/dev/null 2>&1 || true; }; true"),
    }


def _collect_images(helper, params, work, ctx):
    """辅助机收集容器镜像 tar：本地 rpms 装 kubeadm/containerd → 拉取 → export → 零残留清理。

    本地 images_tar 填写则直接复制不拉取。collect_rpms 已删 /tmp/dkbundle，
    故重新上传 work/rpms.tar.gz 到独立目录安装。
    """
    local = params.get("images_tar")
    if local and os.path.exists(local):
        dst = os.path.join(work, "k8s-images.tar")
        shutil.copy2(local, dst)
        ctx.log(f"使用本地镜像 tar: {local}")
        return [("images", dst)]
    ssh = common.SSHClient(helper["ip"], helper.get("ssh_user", "root"),
                           helper.get("ssh_pass", ""),
                           port=int(helper.get("ssh_port") or 22))
    if not ssh.connect():
        raise RuntimeError(f"辅助机 {helper['ip']} SSH 连接失败")
    # 非 root 辅助机由 SSHClient._sudo 透明提权（装包/ctr 导出需 root），不再外层重复包装
    remote = "/tmp/dkimg"
    deb = params.get("_family") == "debian"
    suse = params.get("_family") == "suse"
    dep_tar = "debs.tar.gz" if deb else "rpms.tar.gz"
    try:
        ver = params.get("version") or K8S_VERSION
        if not ssh.upload_file(os.path.join(work, dep_tar), f"{remote}/{dep_tar}"):
            raise RuntimeError(f"辅助机上传 {dep_tar} 失败")
        cmds = [
            f"tar -xzf {remote}/{dep_tar} -C {remote}",
        ]
        for c in cmds:
            code, out, err = ssh.exec_cmd(c, print_output=False, timeout=1800)
            if code != 0:
                raise RuntimeError(f"辅助机镜像收集失败: {c[:80]} → {(err or out)[-300:]}")
        if deb:
            # deb 版本过滤（与部署侧同语义），无 python3-apt 时兑底按包名剔除已装
            script = bundle_generic.FILTER_SCRIPT_DEB.replace("/soft/pg_offline/debs", f"{remote}/debs")
            ok, msg = common.write_remote_file(ssh, f"{remote}/filter_debs.py", script)
            if not ok:
                raise RuntimeError(f"辅助机写过滤脚本失败: {msg}")
            code, _, _ = ssh.exec_cmd(f"python3 {remote}/filter_debs.py", print_output=False, timeout=300)
            if code != 0:
                ssh.exec_cmd(
                    f"cd {remote}/debs && for f in *.deb; do "
                    f"n=$(dpkg-deb -f \"$f\" Package 2>/dev/null); "
                    f"dpkg -s \"$n\" >/dev/null 2>&1 && rm -f \"$f\"; done",
                    print_output=False, timeout=600)
            install = (f"cd {remote}/debs && DEBIAN_FRONTEND=noninteractive "
                       f"apt-get install -y ./*.deb >/dev/null 2>&1 || true")
        else:
            # --alldeps 闭包含比系统已装版本旧的基础包，直接全装会冲突（实测）；
            # 复用离线部署侧 NVR 过滤，无 python3-rpm 时兑底按包名剔除已安装 RPM
            script = bundle_generic.FILTER_SCRIPT.replace("/soft/pg_offline/rpms", f"{remote}/rpms")
            ok, msg = common.write_remote_file(ssh, f"{remote}/filter_rpms.py", script)
            if not ok:
                raise RuntimeError(f"辅助机写过滤脚本失败: {msg}")
            code, _, _ = ssh.exec_cmd(f"python3 {remote}/filter_rpms.py", print_output=False, timeout=300)
            if code != 0:
                ssh.exec_cmd(
                    f"cd {remote}/rpms && for f in *.rpm; do "
                    f"n=$(rpm -qp --qf '%{{NAME}}' \"$f\" 2>/dev/null); "
                    f"rpm -q \"$n\" >/dev/null 2>&1 && rm -f \"$f\"; done",
                    print_output=False, timeout=600)
            install = f"dnf install -y {remote}/rpms/*.rpm >/dev/null 2>&1 || true"
            if suse:
                # openSUSE：zypper 装本地 rpm（--no-gpg-checks 免签名）；ctr CLI 属 containerd-ctr
                # 包且命名为 /usr/sbin/containerd-ctr，建 PATH 内软链供后续 ctr images pull/export
                install = (f"zypper --non-interactive --no-gpg-checks install {remote}/rpms/*.rpm "
                           f">/dev/null 2>&1 || true; ln -sf /usr/sbin/containerd-ctr /usr/bin/ctr")
        cmds = [
            install,
            "command -v kubeadm && command -v containerd",
            # rpm 默认 config 禁用 CRI 插件，kubeadm pull 走 CRI API 会报 unknown service（实测）；
            # 与部署侧同口径生成 default config（CRI 启用）
            "mkdir -p /etc/containerd",
            "containerd config default > /etc/containerd/config.toml",
            "systemctl restart containerd",
            f"kubeadm config images pull --image-repository {IMAGE_REPO} --kubernetes-version v{ver}",
        ]
        for c in cmds:
            code, out, err = ssh.exec_cmd(c, print_output=False, timeout=1800)
            if code != 0:
                raise RuntimeError(f"辅助机镜像收集失败: {c[:80]} → {(err or out)[-300:]}")
        # ghcr 镜像复用部署侧实证链路：DaoCloud 代理优先 + tag 回原名（blob CDN 直连极慢）；
        # flannel-cni-plugin 为 flannel manifest init 容器必需，离线包必须一并收集
        for ref in (f"ghcr.io/flannel-io/flannel:{FLANNEL_VERSION}",
                    f"ghcr.io/flannel-io/flannel-cni-plugin:{FLANNEL_CNI_VERSION}",
                    f"ghcr.io/kube-vip/kube-vip:{KUBEVIP_VERSION}"):
            ok, msg = _pull_image(ssh, ref)
            if not ok:
                raise RuntimeError(f"辅助机镜像拉取失败: {ref} → {msg[-300:]}")
        for c in [f"ctr -n k8s.io images export {remote}/k8s-images.tar $(ctr -n k8s.io images ls -q)",
                  f"test -s {remote}/k8s-images.tar"]:
            code, out, err = ssh.exec_cmd(c, print_output=False, timeout=1800)
            if code != 0:
                raise RuntimeError(f"辅助机镜像导出失败: {c[:80]} → {(err or out)[-300:]}")
        # sftp.get 以登录账号读文件：镜像 tar 由 root(ctr) 导出，非 root 需先放开读权限
        ssh.exec_cmd(f"chmod a+r {remote}/k8s-images.tar", print_output=False)
        dst = os.path.join(work, "k8s-images.tar")
        ssh.sftp.get(f"{remote}/k8s-images.tar", dst)
        ctx.log(f"镜像 tar 收集完成 ({os.path.getsize(dst) >> 20}MB)")
        return [("images", dst)]
    finally:
        # purge/remove 不清镜像存储与配置目录，显式删除保证辅助机零残留
        tail = ["rm -rf /etc/containerd /var/lib/containerd /run/containerd",
                f"rm -rf {remote}"]
        if deb:
            cleanup = ["systemctl stop containerd >/dev/null 2>&1 || true",
                       "apt-get purge -y kubeadm kubelet kubectl cri-tools kubernetes-cni containerd runc "
                       ">/dev/null 2>&1 || true",
                       f"rm -f {APT_LIST_FILE}"] + tail
        elif suse:
            cleanup = ["systemctl stop containerd >/dev/null 2>&1 || true",
                       "zypper --non-interactive remove -y kubeadm kubelet kubectl cri-tools "
                       "kubernetes-cni containerd containerd-ctr >/dev/null 2>&1 || true",
                       f"rm -f {ZYPP_REPO_FILE} /usr/bin/ctr"] + tail
        else:
            cleanup = ["systemctl stop containerd >/dev/null 2>&1 || true",
                       "dnf remove -y kubeadm kubelet kubectl cri-tools kubernetes-cni containerd.io "
                       ">/dev/null 2>&1 || true",
                       f"rm -f {REPO_FILE}"] + tail
        for c in cleanup:
            ssh.exec_cmd(c, print_output=False, timeout=600)
        ssh.close()


def _bundle_rpms(p):
    """debian 辅助机收 deb 闭包（k8s apt 源由 repo_setup 注入）；rhel 保持 NEVRA 锁版本。"""
    fam = p.get("_family")
    if fam == "debian":
        return ("kubeadm kubelet kubectl cri-tools kubernetes-cni containerd runc "
                "conntrack socat iproute2 ethtool iptables ebtables wget tar")
    if fam == "suse":
        # openSUSE：Ali kubernetes-new rpm 源（repo_setup 注入）供 kubeadm/kubelet/kubectl，
        # containerd/containerd-ctr 走发行版 OSS 包（无 containerd.io、无 arch 后缀）；
        # cri-tools/kubernetes-cni/runc 随 kubeadm/containerd 依赖 --download-only 递归闭包解析
        return f"kubeadm kubelet kubectl containerd containerd-ctr {DEPS} wget tar"
    # k8s Ali 源无 arch 子层（四架构同仓），dnf download --resolve 会因异架构候选冲突失败，
    # 包名限定 .$(uname -m)（实测）；containerd.io 锁版本与部署侧一致（裸名会拉 2.x latest）
    return (f"kubeadm.$(uname -m) kubelet.$(uname -m) kubectl.$(uname -m) "
            f"containerd.io-{CONTAINERD_VERSION} {DEPS} wget tar")


def _bundle_repo_setup(p):
    fam = p.get("_family")
    if fam == "debian":
        return ["cat > /etc/apt/sources.list.d/dk-kubernetes.list << 'DKAPTEOF'\n"
                + render_apt_source({"version": p.get("version") or K8S_VERSION}) + "DKAPTEOF",
                "apt-get update >/dev/null 2>&1 || true"]
    if fam == "suse":
        # openSUSE：写 /etc/zypp/repos.d/*.repo（Ali kubernetes-new 源即 OBS rpm-md，gpgcheck=0），
        # refresh 后 zypper install --download-only 才能解析到 kubeadm/kubelet/kubectl 闭包
        return ["cat > " + ZYPP_REPO_FILE + " << 'DKZYPPEOF'\n"
                + render_zypper_repo({"version": p.get("version") or K8S_VERSION}) + "DKZYPPEOF",
                "zypper --non-interactive refresh >/dev/null 2>&1 || true"]
    return ["cat > /etc/yum.repos.d/dk-kubernetes.repo << 'DKREPOEOF'\n"
            + render_repo({"version": p.get("version") or K8S_VERSION}) + "\nDKREPOEOF"]


def _bundle_downloads(p):
    """flannel manifest 收入离线包（部署时不再依赖 raw.githubusercontent 在线可达）。

    控制端多源下载：直连 + gh 代理镜像兑底（raw.github 国内时通时断，真机确证）。"""
    url = p.get("url") or FLANNEL_MANIFEST_URL
    mirrors = [url] + [m + url for m in
                       ("https://ghproxy.net/", "https://gh-proxy.com/", "https://ghfast.top/")]
    return [{"key": "flannel", "label": "获取 flannel manifest",
             "local_param": "flannel_yml",
             "filename": lambda pp: "kube-flannel.yml",
             "urls": lambda pp: mirrors}]


BUNDLE = {
    "component": "kubernetes",
    "downloads": _bundle_downloads,
    "rpms": _bundle_rpms,
    "repo_setup": _bundle_repo_setup,
    "repo_cleanup": lambda p: ([f"rm -f {APT_LIST_FILE}"] if p.get("_family") == "debian"
                               else [f"rm -f {ZYPP_REPO_FILE}"] if p.get("_family") == "suse"
                               else [f"rm -f {REPO_FILE}"]),
    "extras": _collect_images,
    "manifest": lambda p: {"k8s_version": p.get("version") or K8S_VERSION,
                           "flannel_version": FLANNEL_VERSION,
                           "kubevip_version": KUBEVIP_VERSION},
    "name": lambda p, el: (f"kubernetes-offline-{p.get('version') or K8S_VERSION}-{el}-"
                           f"{datetime.now().strftime('%Y%m%d')}.tar.gz"),
}

SPEC = {
    "key": "kubernetes", "name": "Kubernetes", "badge": "K8",
    "desc": "容器编排 · Kubeadm 单 Master / 3 Master HA",
    "modes": MODES,
    "form": FORM,
    "bundle_form": BUNDLE_FORM,
    "build_config": build_config,
    "validate_params": validate_params,
    "validate_overrides": lambda mode, ov: common.validate_overrides(SPEC, mode, ov),
    "validate_package": validate_package,
    "conf_rules": CONF_RULES,
    "preview": preview,
    "status": query_status,
    "run_deploy": lambda mode, config, ctx: runner.run_deploy(SPEC, mode, config, ctx),
    "run_teardown": lambda config, ctx: runner.run_teardown(SPEC, config, ctx),
    "run_bundle": lambda params, ctx: bundle_generic.run_bundle(BUNDLE, params, ctx),
    "teardown": teardown,
    "log_dirs": lambda c: ["/var/log/pods", "/var/log/containers"],
    "script_dir": lambda c: "/usr/local/bin",
    "offline_prepare": lambda config, ctx: bundle_generic.prepare_hosts(
        config, ctx, "kubernetes", TOOL_CHECK),
}


MODES["kubeadm"]["deploy"] = deploy_kubeadm
MODES["kubeadm_ha"]["deploy"] = deploy_kubeadm_ha


def register():
    from .. import registry
    registry.register(SPEC)