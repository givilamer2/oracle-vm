#!/usr/bin/env bash
# One-shot migration/bootstrap for the Oracle VM.
#
# Run on the VM as the ubuntu user:
#
#   sudo /opt/oracle-vm/bootstrap/bootstrap-vm.sh --migrate
#
# --migrate stops the legacy Docker/Caddy stack before k3s takes the public
# ports. Without it, the script refuses to run if Docker or Caddy are active.
#
# Required for Image Updater write-back:
#   /etc/oracle-vm/git-deploy-key  (private key of the read/write deploy key)
#
# The script never stores secrets in git. It copies the existing env files into
# Kubernetes Secrets and reads the Beszel agent credentials from the hub after it
# starts.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

MIGRATE=0
for arg in "$@"; do
  case "$arg" in
    --migrate) MIGRATE=1 ;;
    -h|--help)
      sed -n '2,20p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

DATA_MOUNT=/var/lib/ntnu-campus
CADDY_DATA=/var/lib/caddy/.local/share/caddy
K3S_VERSION="${K3S_VERSION:-v1.37.2+k3s1}"
ARGOCD_VERSION="${ARGOCD_VERSION:-v3.6.3}"
ROOT_APP_URL="${ROOT_APP_URL:-https://raw.githubusercontent.com/givilamer2/oracle-vm/main/clusters/prod/root-app.yaml}"
GIT_DEPLOY_KEY_FILE="${GIT_DEPLOY_KEY_FILE:-/etc/oracle-vm/git-deploy-key}"
MONITOR_ENV_FILE=/etc/ntnu-campus-monitor.env
APP_ENV_FILE=/etc/ntnu-campus.env
APP_NAMESPACE=ntnu-campus
ARGOCD_NAMESPACE=argocd

as_root() {
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  else
    sudo -n "$@"
  fi
}

kubectl_as_root() {
  as_root k3s kubectl "$@"
}

find_data_device() {
  for candidate in /dev/oracleoci/oraclevdb /dev/oracleoci/oraclevdc /dev/sdb /dev/vdb; do
    if [ -b "$candidate" ]; then
      echo "$candidate"
      return 0
    fi
  done
  return 1
}

wait_for_kubectl() {
  for _attempt in $(seq 1 60); do
    if kubectl_as_root get node >/dev/null 2>&1; then
      return 0
    fi
    sleep 5
  done
  return 1
}

wait_for_http() {
  local url="$1"
  for _attempt in $(seq 1 60); do
    if curl -fsS --max-time 5 "$url" >/dev/null 2>&1; then
      return 0
    fi
    sleep 3
  done
  return 1
}

echo "==> Preparing data volume"
DATA_DEVICE="$(find_data_device || true)"
as_root mkdir -p "$DATA_MOUNT"
if [ -n "$DATA_DEVICE" ]; then
  if ! as_root blkid "$DATA_DEVICE" >/dev/null 2>&1; then
    echo "Formatting new data volume $DATA_DEVICE"
    as_root mkfs.ext4 -F "$DATA_DEVICE"
  fi
  if ! mountpoint -q "$DATA_MOUNT"; then
    as_root mount "$DATA_DEVICE" "$DATA_MOUNT"
  fi
  if ! grep -q "$DATA_DEVICE" /etc/fstab; then
    echo "$DATA_DEVICE $DATA_MOUNT ext4 defaults,nofail 0 2" | as_root tee -a /etc/fstab >/dev/null
  fi
else
  echo "WARNING: no data volume found; SQLite will live on the boot disk." >&2
fi

if [ "$MIGRATE" -ne 1 ]; then
  if systemctl is-active --quiet docker 2>/dev/null || systemctl is-active --quiet caddy 2>/dev/null; then
    echo "Docker or Caddy is still active. Re-run with --migrate to cut over." >&2
    exit 1
  fi
fi

if [ "$MIGRATE" -eq 1 ]; then
  echo "==> Stopping legacy Docker/Caddy stack"
  if command -v docker >/dev/null 2>&1; then
    legacy_containers="$(as_root docker ps -aq 2>/dev/null || true)"
    if [ -n "$legacy_containers" ]; then
      # shellcheck disable=SC2086
      as_root docker update --restart=no $legacy_containers >/dev/null 2>&1 || true
      # shellcheck disable=SC2086
      as_root docker stop $legacy_containers >/dev/null 2>&1 || true
    fi
  fi
  as_root systemctl stop caddy docker >/dev/null 2>&1 || true
  as_root systemctl disable caddy docker >/dev/null 2>&1 || true
fi

echo "==> Ensuring the public ports are accepted"
if ! as_root iptables -C INPUT -p tcp -m multiport --dports 80,443,9443,9444 -j ACCEPT 2>/dev/null; then
  as_root iptables -I INPUT 1 -p tcp -m multiport --dports 80,443,9443,9444 -j ACCEPT
fi
as_root netfilter-persistent save >/dev/null 2>&1 || true

echo "==> Preparing persistent directories"
as_root mkdir -p "$DATA_MOUNT/db" "$DATA_MOUNT/caddy" "$DATA_MOUNT/beszel" \
  "$DATA_MOUNT/beszel_socket" "$DATA_MOUNT/beszel_agent"
as_root chown -R 1000:1000 "$DATA_MOUNT/db" "$DATA_MOUNT/caddy" "$DATA_MOUNT/beszel" \
  "$DATA_MOUNT/beszel_socket" "$DATA_MOUNT/beszel_agent"

# Preserve the existing Let's Encrypt certificate data so the cutover does not
# depend on a fresh ACME challenge. The Caddy image uses /data/caddy.
if [ -d "$CADDY_DATA" ] && [ ! -d "$DATA_MOUNT/caddy/caddy" ]; then
  echo "==> Copying Caddy certificate data"
  as_root cp -a "$CADDY_DATA" "$DATA_MOUNT/caddy/caddy"
  as_root chown -R 1000:1000 "$DATA_MOUNT/caddy"
fi

echo "==> Installing/reconciling k3s"
as_root env INSTALL_K3S_VERSION="$K3S_VERSION" bash "$SCRIPT_DIR/install-k3s.sh"
wait_for_kubectl

echo "==> Creating Kubernetes Secrets"
kubectl_as_root create namespace "$APP_NAMESPACE" --dry-run=client -o yaml | kubectl_as_root apply -f -
kubectl_as_root create namespace "$ARGOCD_NAMESPACE" --dry-run=client -o yaml | kubectl_as_root apply -f -

if [ -s "$APP_ENV_FILE" ]; then
  kubectl_as_root -n "$APP_NAMESPACE" create secret generic ntnu-campus-env \
    --from-env-file="$APP_ENV_FILE" --dry-run=client -o yaml | kubectl_as_root apply -f -
else
  echo "WARNING: $APP_ENV_FILE is missing; the API will start without OAuth/email/Gemini settings." >&2
fi

if [ -r "$MONITOR_ENV_FILE" ] || as_root test -r "$MONITOR_ENV_FILE"; then
  MONITOR_EMAIL="$(as_root sed -n 's/^MONITOR_EMAIL=//p' "$MONITOR_ENV_FILE" | head -n 1 || true)"
  MONITOR_PASSWORD="$(as_root sed -n 's/^MONITOR_PASSWORD=//p' "$MONITOR_ENV_FILE" | head -n 1 || true)"
  if [ -n "$MONITOR_EMAIL" ] && [ -n "$MONITOR_PASSWORD" ]; then
    kubectl_as_root -n "$APP_NAMESPACE" create secret generic beszel-admin \
      --from-literal=USER_EMAIL="$MONITOR_EMAIL" \
      --from-literal=USER_PASSWORD="$MONITOR_PASSWORD" \
      --dry-run=client -o yaml | kubectl_as_root apply -f -
  else
    echo "WARNING: MONITOR_EMAIL/MONITOR_PASSWORD are empty; Beszel login will not be created." >&2
  fi
else
  echo "WARNING: $MONITOR_ENV_FILE is missing; Beszel login will not be created." >&2
fi

if [ -s "$GIT_DEPLOY_KEY_FILE" ]; then
  kubectl_as_root -n "$ARGOCD_NAMESPACE" create secret generic git-creds \
    --from-file=sshPrivateKey="$GIT_DEPLOY_KEY_FILE" \
    --from-literal=insecure=false \
    --dry-run=client -o yaml | kubectl_as_root apply -f -
else
  echo "WARNING: $GIT_DEPLOY_KEY_FILE is missing; Image Updater cannot commit new tags." >&2
fi

echo "==> Installing Argo CD and the app-of-apps root Application"
as_root env ARGOCD_VERSION="$ARGOCD_VERSION" ROOT_APP_URL="$ROOT_APP_URL" \
  bash "$SCRIPT_DIR/install-argocd.sh"

# The hostPath directories may have been created by kubelet before this script
# chowned them. Restart the workloads so their containers re-open the paths.
for deployment in caddy ntnu-campus-api ntnu-campus-game beszel beszel-agent; do
  kubectl_as_root -n "$APP_NAMESPACE" rollout restart "deployment/$deployment" >/dev/null 2>&1 || true
done

echo "==> Waiting for the game namespace workloads"
for _attempt in $(seq 1 60); do
  if kubectl_as_root -n "$APP_NAMESPACE" get service beszel >/dev/null 2>&1 \
    && kubectl_as_root -n "$APP_NAMESPACE" get deployment beszel >/dev/null 2>&1; then
    break
  fi
  sleep 5
done

# Recover the Beszel agent key/token from the running hub. The hub keeps these
# in SQLite, so this is idempotent across re-runs and preserves existing history.
if ! kubectl_as_root -n "$APP_NAMESPACE" get secret beszel-agent >/dev/null 2>&1; then
  if kubectl_as_root -n "$APP_NAMESPACE" get service beszel >/dev/null 2>&1; then
    echo "==> Reading Beszel agent credentials from the hub"
    KUBECONFIG=/home/ubuntu/.kube/config k3s kubectl -n "$APP_NAMESPACE" \
      port-forward svc/beszel 18090:8090 >/tmp/oracle-vm-beszel-port-forward.log 2>&1 &
    PF_PID=$!
    trap 'kill "$PF_PID" >/dev/null 2>&1 || true' EXIT
    if wait_for_http "http://127.0.0.1:18090/api/beszel/first-run"; then
      if [ -z "${MONITOR_EMAIL:-}" ] || [ -z "${MONITOR_PASSWORD:-}" ]; then
        MONITOR_EMAIL="$(kubectl_as_root -n "$APP_NAMESPACE" get secret beszel-admin \
          -o jsonpath='{.data.USER_EMAIL}' 2>/dev/null | base64 -d 2>/dev/null || true)"
        MONITOR_PASSWORD="$(kubectl_as_root -n "$APP_NAMESPACE" get secret beszel-admin \
          -o jsonpath='{.data.USER_PASSWORD}' 2>/dev/null | base64 -d 2>/dev/null || true)"
      fi
      LOGIN_BODY="$(jq -nc --arg identity "${MONITOR_EMAIL:-}" --arg password "${MONITOR_PASSWORD:-}" \
        '{identity:$identity,password:$password}')"
      LOGIN_JSON="$(curl -fsS --max-time 10 -X POST \
        -H 'Content-Type: application/json' --data "$LOGIN_BODY" \
        http://127.0.0.1:18090/api/collections/users/auth-with-password 2>/dev/null || true)"
      AUTH_TOKEN="$(printf '%s' "$LOGIN_JSON" | jq -r '.token // empty' 2>/dev/null || true)"
      if [ -n "$AUTH_TOKEN" ]; then
        INFO_JSON="$(curl -fsS --max-time 10 -H "Authorization: $AUTH_TOKEN" \
          http://127.0.0.1:18090/api/beszel/info 2>/dev/null || true)"
        BESZEL_KEY="$(printf '%s' "$INFO_JSON" | jq -r '.key // empty' 2>/dev/null || true)"
        TOKEN_JSON="$(curl -fsS --max-time 10 -H "Authorization: $AUTH_TOKEN" \
          http://127.0.0.1:18090/api/beszel/universal-token 2>/dev/null || true)"
        BESZEL_TOKEN="$(printf '%s' "$TOKEN_JSON" | jq -r 'select(.active == true) | .token // empty' 2>/dev/null || true)"
        if [ -z "$BESZEL_TOKEN" ]; then
          TOKEN_JSON="$(curl -fsS --max-time 10 -X POST \
            -H "Authorization: $AUTH_TOKEN" -H 'Content-Type: application/json' \
            --data '{"enable":1,"permanent":1}' \
            http://127.0.0.1:18090/api/beszel/universal-token 2>/dev/null || true)"
          BESZEL_TOKEN="$(printf '%s' "$TOKEN_JSON" | jq -r '.token // empty' 2>/dev/null || true)"
        fi
        if [ -n "$BESZEL_KEY" ] && [ -n "$BESZEL_TOKEN" ]; then
          kubectl_as_root -n "$APP_NAMESPACE" create secret generic beszel-agent \
            --from-literal=KEY="$BESZEL_KEY" \
            --from-literal=TOKEN="$BESZEL_TOKEN" \
            --dry-run=client -o yaml | kubectl_as_root apply -f -
          kubectl_as_root -n "$APP_NAMESPACE" rollout restart deployment/beszel-agent >/dev/null 2>&1 || true
        else
          echo "WARNING: could not read Beszel agent credentials; the agent will wait for its Secret." >&2
        fi
      else
        echo "WARNING: Beszel login failed; the agent will wait for its Secret." >&2
      fi
    else
      echo "WARNING: Beszel hub did not become reachable; the agent will wait for its Secret." >&2
    fi
    kill "$PF_PID" >/dev/null 2>&1 || true
    trap - EXIT
  fi
fi

echo "==> Current workloads"
kubectl_as_root -n "$APP_NAMESPACE" get pods,svc 2>/dev/null || true
kubectl_as_root -n "$ARGOCD_NAMESPACE" get applications 2>/dev/null || true

cat <<EOF

Bootstrap complete.

  Game:      https://${DOMAIN:-ntnucampus.duckdns.org}
  Monitor:   https://${DOMAIN:-ntnucampus.duckdns.org}:9443
  Argo CD:   https://${DOMAIN:-ntnucampus.duckdns.org}:9444

Argo CD admin password:
  sudo k3s kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' | base64 -d

If Image Updater cannot push, verify:
  sudo k3s kubectl -n argocd get secret git-creds
  sudo k3s kubectl -n argocd logs deploy/argocd-image-updater-controller

EOF
