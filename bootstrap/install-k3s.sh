#!/usr/bin/env bash
# Install or reconcile the single-node k3s runtime on the Oracle VM.
#
# This script is idempotent. It is used both by cloud-init on a replacement
# instance and by scripts/bootstrap-vm.sh when migrating the existing Docker VM.
set -euo pipefail

K3S_VERSION="${INSTALL_K3S_VERSION:-${K3S_VERSION:-v1.37.2+k3s1}}"
K3S_CONFIG=/etc/rancher/k3s/config.yaml

if [ "$(id -u)" -ne 0 ]; then
  echo "install-k3s.sh must run as root (use sudo -n)." >&2
  exit 1
fi

install -d -m 0755 /etc/rancher/k3s
if [ ! -s "$K3S_CONFIG" ]; then
  cat >"$K3S_CONFIG" <<'EOF'
write-kubeconfig-mode: "0644"
disable:
  - traefik
node-label:
  - "oracle-vm/node=true"
EOF
fi

if ! command -v k3s >/dev/null 2>&1; then
  echo "Installing k3s ${K3S_VERSION}..."
  curl -fsSL https://get.k3s.io | INSTALL_K3S_VERSION="$K3S_VERSION" sh -
fi

systemctl enable --now k3s

for _attempt in $(seq 1 60); do
  if k3s kubectl get node >/dev/null 2>&1; then
    break
  fi
  sleep 5
done

if ! k3s kubectl get node >/dev/null 2>&1; then
  echo "k3s did not become ready." >&2
  systemctl status k3s --no-pager >&2 || true
  exit 1
fi

ln -sf /usr/local/bin/k3s /usr/local/bin/kubectl
install -d -m 0755 -o ubuntu -g ubuntu /home/ubuntu/.kube
install -m 0600 -o ubuntu -g ubuntu /etc/rancher/k3s/k3s.yaml /home/ubuntu/.kube/config

k3s kubectl get nodes -o wide
