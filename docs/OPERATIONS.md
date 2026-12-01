# Operations

## Access

```bash
ssh ubuntu@<vm-ip>
sudo k3s kubectl get nodes -o wide
sudo k3s kubectl -n ntnu-campus get pods,svc,deploy
sudo k3s kubectl -n argocd get applications
```

Useful aliases on the VM:

```bash
alias k='sudo k3s kubectl'
```

## Argo CD

- UI: `https://ntnucampus.duckdns.org:9444`
- Username: `admin`
- Password:

```bash
sudo k3s kubectl -n argocd get secret argocd-initial-admin-secret \
  -o jsonpath='{.data.password}' | base64 -d; echo
```

Change the password after first login:

```bash
argocd account update-password
# or via the UI: User Info → Update Password
```

The server runs in insecure HTTP mode behind Caddy. Caddy is the only public TLS
listener. Do not expose `argocd-server` directly.

## Application sync

```bash
# Current state
sudo k3s kubectl -n argocd get app ntnu-campus \
  -o jsonpath='{.status.sync.status} {.status.health.status}{"\n"}'

# Force a sync
sudo k3s kubectl -n argocd patch app ntnu-campus --type merge \
  -p '{"operation":{"sync":{}}}'

# Diff
sudo k3s kubectl -n argocd get app ntnu-campus -o yaml | less
```

The root app (`oracle-vm-root`) owns `clusters/prod/apps`, which owns the
`ntnu-campus` and `argocd-image-updater` Applications. Self-heal is enabled, so
manual `kubectl edit` changes are reverted unless they are also in git.

## Image Updater

```bash
sudo k3s kubectl -n argocd get imageupdater
sudo k3s kubectl -n argocd describe imageupdater ntnu-campus
sudo k3s kubectl -n argocd logs deploy/argocd-image-updater-controller -f
```

The CR tracks `ghcr.io/givilamer2/ntnu-campus-ai-studio:<sha>-game` with the
`newest-build` strategy and writes `release.tag` in
`apps/ntnu-campus/values-prod.yaml` via a Git commit. It uses the
`argocd/git-creds` Secret. Common failures:

| Symptom | Check |
| --- | --- |
| No new commits | Registry tags exist? `git log` on `main`? Controller logs? |
| `could not get creds` | `argocd/git-creds` has `sshPrivateKey` and `insecure=false` |
| SSH host key failure | Argo CD's `argocd-ssh-known-hosts-cm` must include GitHub |
| Push rejected | Deploy key has write access; `main` is not protected against it |
| Values rendered invalid | `release.tag` must be `<40-hex>-game`; Helm fails otherwise |

To roll back, change `release.tag` in `values-prod.yaml` to the previous
`<sha>-game`, commit, and let Argo CD sync. Do not edit the live Deployment.

## Caddy and TLS

Caddy stores ACME data on the persistent volume:

```
/var/lib/ntnu-campus/caddy/caddy
```

The container mounts that directory at `/data`; Caddy's `XDG_DATA_HOME` is
`/data`, so certificates live in `/data/caddy`. Losing this directory forces a
new ACME order; Let's Encrypt rate limits apply, so keep it.

```bash
sudo k3s kubectl -n ntnu-campus logs deploy/caddy -f
sudo k3s kubectl -n ntnu-campus rollout restart deploy/caddy
```

Caddy listens on 8080/8443/9443/9444 inside the pod. The LoadBalancer Service
maps public 80→8080, 443→8443, 9443→9443, 9444→9444. k3s ServiceLB binds those
host ports.

## Database and backups

SQLite lives on the persistent block volume at:

```
/var/lib/ntnu-campus/db/campus.sqlite
```

The API container mounts the same directory at `/data`. The API writes daily
snapshots to `/var/lib/ntnu-campus/db/backups/` and keeps seven days.

Off-site backups run from `.github/workflows/backup.yml` daily at 02:17 UTC and
on demand:

```bash
gh workflow run backup.yml
```

It runs a consistent snapshot inside the API pod, copies it off the VM over
SSH, and uploads it to OCI Object Storage under `ntnu-campus-backups/`.

Manual snapshot:

```bash
sudo k3s kubectl -n ntnu-campus exec deploy/ntnu-campus-api -- \
  bun run /app/server/backup-cli.ts --db /data/campus.sqlite \
  --out /data/backups/manual-$(date -u +%Y%m%dT%H%M%SZ).sqlite
```

## Beszel

- UI: `https://ntnucampus.duckdns.org:9443`
- Hub data: `/var/lib/ntnu-campus/beszel`
- Agent data: `/var/lib/ntnu-campus/beszel_agent`
- Agent socket: `/var/lib/ntnu-campus/beszel_socket/beszel.sock`

The hub and agent share the socket directory through a hostPath volume. The
agent runs with `hostNetwork` and `hostPID` so host CPU/memory/disk/network
metrics are visible. The hub is not exposed except through Caddy on 9443.

If the agent pod is waiting for its Secret, run the bootstrap script again:

```bash
sudo /opt/oracle-vm/bootstrap/bootstrap-vm.sh
```

## Node and k3s

```bash
sudo systemctl status k3s
sudo journalctl -u k3s -f
sudo k3s kubectl get nodes -o wide
sudo k3s kubectl top nodes
```

k3s is installed with Traefik disabled. ServiceLB, CoreDNS, local-path storage,
and metrics-server remain enabled. The public ports are bound by Caddy's
LoadBalancer Service.

Upgrades are deliberately manual. Pin versions in Terraform and the chart:

- k3s: `terraform/k3s_version` and `bootstrap/install-k3s.sh`
- Argo CD: `terraform/argocd_version` and `bootstrap/install-argocd.sh`
- Image Updater: `bootstrap/image-updater/install.yaml`
- Caddy/Beszel: `apps/ntnu-campus/values.yaml`

## Firewall

OCI security list allows 22, 80, 443, 9443, and 9444. The Ubuntu image's
iptables INPUT chain rejects other traffic. Cloud-init and the bootstrap script
add the accept rule for the public ports:

```bash
sudo iptables -S INPUT
sudo netfilter-persistent save
```

Do not open the k3s API (6443), kubelet (10250), or Beszel hub (8090) publicly.

## Troubleshooting

```bash
# Events for the namespace
sudo k3s kubectl -n ntnu-campus get events --sort-by=.lastTimestamp

# A pod that is Pending/CrashLooping
sudo k3s kubectl -n ntnu-campus describe pod <pod>
sudo k3s kubectl -n ntnu-campus logs <pod> --previous

# Check that the API sees the database
sudo k3s kubectl -n ntnu-campus exec deploy/ntnu-campus-api -- ls -la /data

# API check from the VM, bypassing the public ingress
sudo k3s kubectl -n ntnu-campus port-forward svc/api 13001:3000 &
curl -fsS http://127.0.0.1:13001/api/health
kill %1 2>/dev/null || true
```

## Disaster recovery

1. Restore the repo from git; it contains every manifest and the pinned image tag.
2. Recreate the VM with Terraform (new instance) and let cloud-init install k3s
   and Argo CD.
3. Restore `/etc/ntnu-campus.env`, `/etc/ntnu-campus-monitor.env`, the Caddy
   data directory, and `/var/lib/ntnu-campus/db` from the data volume backup.
4. Restore `/etc/oracle-vm/git-deploy-key` from Secret Manager.
5. Run `sudo /opt/oracle-vm/bootstrap/bootstrap-vm.sh` and verify.

If the data volume still exists, attach it to the new instance before starting
the API. Never initialize it.
