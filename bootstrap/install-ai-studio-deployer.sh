#!/usr/bin/env bash
# Install or update the AI Studio Repo Switcher & On-VM Builder service.
#
# Prerequisites:
#   /etc/oracle-vm/ai-studio-git-key    SSH key with read access to target GitHub repos
#
# Usage:
#   sudo ./bootstrap/install-ai-studio-deployer.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root (sudo)." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$SCRIPT_DIR/ai-studio-deployer"
NODE_IP="${NODE_IP:-$(hostname -I | awk '{print $1}')}"
ENV_FILE=/etc/oracle-vm/ai-studio-deployer.env
KNOWN_HOSTS=/etc/oracle-vm/github-known-hosts
UNIT_FILE=/etc/systemd/system/ai-studio-deployer.service

install -d -m 0700 /etc/oracle-vm
install -d -m 0755 /var/lib/ai-studio-deployer/builds

if [ ! -s "$KNOWN_HOSTS" ]; then
  ssh-keyscan -T 10 -t ed25519,rsa github.com > "$KNOWN_HOSTS"
  chmod 0644 "$KNOWN_HOSTS"
fi

if [ ! -s "$ENV_FILE" ]; then
  token="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  umask 077
  cat > "$ENV_FILE" <<EOF
BIND_HOST=${NODE_IP}
BIND_PORT=18888
DEPLOY_TOKEN=${token}
LIVE_URL=https://ntnu.duckdns.org
DEFAULT_REPO=https://github.com/givilamer2/NTNU-Campus
DEFAULT_BRANCH=main
DEFAULT_POLL_SEC=45
EOF
  chmod 0600 "$ENV_FILE"
  echo "Generated new deployer token in $ENV_FILE"
fi

install -m 0755 "$APP_DIR/ai-studio-switch" /usr/local/bin/ai-studio-switch
install -m 0644 "$APP_DIR/ai-studio-deployer.service" "$UNIT_FILE"

systemctl daemon-reload
systemctl enable ai-studio-deployer.service
systemctl restart ai-studio-deployer.service
sleep 2
systemctl --no-pager --lines=5 status ai-studio-deployer.service
ss -lnt | grep -q "${NODE_IP}:18888"
echo "ai-studio-deployer listening on ${NODE_IP}:18888"
