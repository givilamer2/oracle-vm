#!/usr/bin/env bash
# Install the NTNU IDUN SSH tunnel on the Oracle VM.
#
# The tunnel makes https://llm.hpc.ntnu.no reachable at the node's private IP
# on port 18443. The API pod resolves the real hostname to that address via the
# Helm hostAliases, so TLS certificate validation still works.
#
# Prerequisites (provisioned out of band, never committed):
#   /etc/oracle-vm/idun-tunnel-key      private SSH key authorised on the relay
#   /etc/oracle-vm/idun-known-hosts     pinned host key for the relay
#
# Usage:
#   sudo TUNNEL_HOST=relay.example.com TUNNEL_USER=ubuntu \
#     ./install-idun-tunnel.sh
set -euo pipefail

# The relay is the t3code VM. Its external IP is ephemeral: after that VM
# is stopped and started, pass the new address explicitly (and re-key
# /etc/oracle-vm/idun-known-hosts). A static IP avoids the repeat.
TUNNEL_HOST="${TUNNEL_HOST:?set TUNNEL_HOST to the t3code relay address}"
TUNNEL_USER="${TUNNEL_USER:-givilamer2}"
NODE_IP="${NODE_IP:-$(hostname -I | awk '{print $1}')}"
KEY_FILE=/etc/oracle-vm/idun-tunnel-key
KNOWN_HOSTS=/etc/oracle-vm/idun-known-hosts
UNIT_FILE=/etc/systemd/system/idun-tunnel.service
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root (sudo)." >&2
  exit 1
fi
if [ ! -s "$KEY_FILE" ] || [ ! -s "$KNOWN_HOSTS" ]; then
  echo "Missing $KEY_FILE or $KNOWN_HOSTS." >&2
  exit 1
fi

chmod 0600 "$KEY_FILE" "$KNOWN_HOSTS"
sed -e "s|__NODE_IP__|$NODE_IP|g" \
  -e "s|__TUNNEL_USER__|$TUNNEL_USER|g" \
  -e "s|__TUNNEL_HOST__|$TUNNEL_HOST|g" \
  "$SCRIPT_DIR/idun-tunnel.service" > "$UNIT_FILE"
chmod 0644 "$UNIT_FILE"

systemctl daemon-reload
systemctl enable idun-tunnel.service
systemctl restart idun-tunnel.service
sleep 2
systemctl --no-pager --lines=5 status idun-tunnel.service
ss -lnt | grep -q "$NODE_IP:18443"
echo "IDUN tunnel listening on $NODE_IP:18443"
