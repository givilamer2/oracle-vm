#!/usr/bin/env bash
# Verify the public, pull-based deployment from any machine.
set -euo pipefail

DOMAIN="${1:-${PUBLIC_DOMAIN:-ntnucampus.duckdns.org}}"

check() {
  local label="$1"
  local url="$2"
  local expected="${3:-200}"
  local code
  code="$(curl -sS -o /dev/null -w '%{http_code}' --connect-timeout 5 --max-time 15 "$url" || true)"
  printf '%-24s %s -> %s\n' "$label" "$url" "$code"
  if [ "$code" != "$expected" ]; then
    echo "FAILED: $label returned $code (expected $expected)" >&2
    return 1
  fi
}

check "game root" "https://${DOMAIN}/"
check "game health" "https://${DOMAIN}/healthz"
check "api health" "https://${DOMAIN}/api/health"

API_HEALTH="$(curl -fsS --max-time 15 "https://${DOMAIN}/api/health")"
if ! jq -e '.ok == true' >/dev/null <<<"$API_HEALTH"; then
  echo "FAILED: API health payload: $API_HEALTH" >&2
  exit 1
fi

check "beszel monitor" "https://${DOMAIN}:9443/" 200
check "argocd ui" "https://${DOMAIN}:9444/" 200

echo
echo "Public checks passed for https://${DOMAIN}"
