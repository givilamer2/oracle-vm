#!/usr/bin/env bash
# Install Argo CD and register the app-of-apps root Application.
#
# Argo CD is only a bootstrap dependency. After the root Application is
# accepted, every workload (including Argo CD Image Updater) is pulled from
# git by Argo CD.
set -euo pipefail

ARGOCD_VERSION="${ARGOCD_VERSION:-v3.6.3}"
ROOT_APP_URL="${ROOT_APP_URL:-https://raw.githubusercontent.com/givilamer2/oracle-vm/main/clusters/prod/root-app.yaml}"

if [ "$(id -u)" -ne 0 ]; then
  echo "install-argocd.sh must run as root (use sudo -n)." >&2
  exit 1
fi

if ! command -v k3s >/dev/null 2>&1; then
  echo "k3s is not installed; run bootstrap/install-k3s.sh first." >&2
  exit 1
fi

for _attempt in $(seq 1 60); do
  if k3s kubectl get node >/dev/null 2>&1; then
    break
  fi
  sleep 5
done
if ! k3s kubectl get node >/dev/null 2>&1; then
  echo "k3s is not ready." >&2
  exit 1
fi

k3s kubectl create namespace argocd --dry-run=client -o yaml | k3s kubectl apply -f -
k3s kubectl apply --server-side --force-conflicts -n argocd -f "https://raw.githubusercontent.com/argoproj/argo-cd/${ARGOCD_VERSION}/manifests/install.yaml"

# Caddy terminates TLS for the Argo CD UI on :9444, so argocd-server must speak
# plain HTTP behind the proxy.
k3s kubectl -n argocd patch configmap argocd-cmd-params-cm --type merge \
  -p '{"data":{"server.insecure":"true"}}' >/dev/null
k3s kubectl -n argocd rollout restart deployment/argocd-server >/dev/null
k3s kubectl -n argocd rollout status deployment/argocd-server --timeout=300s

# A pull-based deploy is only as fast as its poll. Ten seconds for both the
# application reconciliation and the git repository check keeps push-to-live
# short; Image Updater polls GHCR at the same cadence.
k3s kubectl -n argocd patch configmap argocd-cm --type merge \
  -p '{"data":{"timeout.reconciliation":"10s","timeout.reconciliation.repositories":"10s"}}' >/dev/null
k3s kubectl -n argocd rollout restart statefulset/argocd-application-controller >/dev/null
k3s kubectl -n argocd rollout status statefulset/argocd-application-controller --timeout=300s
k3s kubectl -n argocd rollout restart deployment/argocd-repo-server >/dev/null
k3s kubectl -n argocd rollout status deployment/argocd-repo-server --timeout=300s

# The root Application is public; no repository credentials are needed for the
# read path. Image Updater needs the write-only deploy key created separately by
# scripts/bootstrap-vm.sh.
k3s kubectl apply -f "$ROOT_APP_URL"

k3s kubectl -n argocd get applications
echo
echo "Argo CD initial admin password:"
k3s kubectl -n argocd get secret argocd-initial-admin-secret \
  -o jsonpath='{.data.password}' 2>/dev/null | base64 -d || true
echo
