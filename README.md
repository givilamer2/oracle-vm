# oracle-vm

Pull-based Kubernetes deployment for the NTNU Ålesund campus game.

This repository owns the Oracle Cloud VM, the single-node k3s cluster, Argo CD,
the app-of-apps definition, and every runtime secret that is not stored in git.
The game repository (`givilamer2/ntnu-campus-ai-studio`) only builds and pushes
container images to GHCR; it no longer deploys to the VM.

```
game repo push
      │
      ▼
GitHub Actions builds arm64 API + game images ──► GHCR
                                                    │
                                    Argo CD Image Updater polls GHCR (10s)
                                                    │
                              commits new release.tag to this repo
                                                    │
                                      Argo CD pulls and syncs
                                                    │
                          k3s on the Oracle VM: API + game + Caddy + Beszel
```

The game image tag is the **release marker**. The publish workflow runs only on
`main` pushes in `givilamer2/ntnu-campus-ai-studio`; work on `t3` and merge into
`main` to release. It builds and pushes the API image first, then the game image. A new `*-game` tag therefore
proves that both images exist for that commit. The Helm chart derives the API
tag from the same SHA, so API and game always roll together.

## Current links

| Service | URL |
| --- | --- |
| Game / API | https://ntnucampus.duckdns.org |
| Firebase Game (`NTNU-Campus`) | https://ntnu.duckdns.org |
| AI Studio Deploy Switcher | https://deploy.ntnu.duckdns.org |
| Beszel monitor | https://ntnucampus.duckdns.org:9443 |
| Argo CD UI | https://ntnucampus.duckdns.org:9444 |
| T3 tactical board | https://ntnucampus.duckdns.org:9445/d/`<board-token>`/#live |
| Bob's birthday | https://ntnucampus.duckdns.org/bob/ |

Argo CD admin password:

```bash
ssh ubuntu@<vm-ip> \
  "sudo k3s kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' | base64 -d"
```

## Repository layout

| Path | Purpose |
| --- | --- |
| `terraform/` | OCI VM, VCN, firewall, data volume, k3s cloud-init |
| `bootstrap/` | Idempotent k3s/Argo CD install and the one-shot VM migration script |
| `clusters/prod/root-app.yaml` | Argo CD app-of-apps root |
| `clusters/prod/apps/` | The applications, with `ntnu-campus` first |
| `apps/ntnu-campus/` | Helm chart for API, game, Caddy, and Beszel (one chart per deployed app) |
| `apps/bob-birthday/` | Helm chart for the static Bob birthday page |
| `apps/ntnu-campus-firebase/` | Plain manifests for `givilamer2/NTNU-Campus` (built locally on the Oracle VM) |
| `apps/agent-display/` | Plain manifests for the T3 tactical board |
| `bootstrap/image-updater/` | Pinned Argo CD Image Updater install plus its `ImageUpdater` CR |
| `.github/workflows/` | Terraform plan/apply, validation, backup, audit, SSH key, smoke test |

## The first link

`clusters/prod/apps/00-ntnu-campus.yaml` is the first Application. It points at
`apps/ntnu-campus` and tracks `main`. `10-image-updater.yaml` installs the
controller that keeps the first link up to date.

The chart's `values-prod.yaml` is the only file Image Updater writes for that app:

```yaml
release:
  tag: <40-char-sha>-game
```

To pin or roll back manually, change that one value and commit. Argo CD will
sync within a few minutes. Do not use mutable tags.

## Adding another app

Apps are one repository each. Small apps start from
[`givilamer2/app-template`](https://github.com/givilamer2/app-template):

```bash
gh repo create <name> --template givilamer2/app-template --public --clone
```

The template already enforces the contract this repo relies on:

- one `linux/arm64` image at `ghcr.io/<owner>/<name>:<full-commit-sha>`;
- publishing on `main` only, with an immutable SHA tag and no `latest`;
- the image listens on port 80, serves its SPA, and answers `GET /healthz`;
- no deploy workflow, SSH key, or cluster credential in the app repo.

Deployment stays here:

1. **Workload.** Add `apps/<name>/` with a Deployment and a ClusterIP Service,
   mirroring `apps/ntnu-campus`: the image pinned to a full SHA, `/healthz`
   readiness and liveness probes.
2. **Route.** Traefik is disabled, so Caddy is the only ingress. Add a site
   block or a `handle /<name>/*` route to the `caddy-config` ConfigMap in
   `apps/ntnu-campus/templates/caddy.yaml`. For a subpath, set the app's Vite
   `base` to match.
3. **Application.** Add `clusters/prod/apps/20-<name>.yaml` pointing at
   `apps/<name>`, then commit. Auto-update is optional: add an
   `applicationRefs` entry with `namePattern: <name>` and the app's image to
   `bootstrap/image-updater/image-updater.yaml`, or pin the tag in values and
   bump it manually.

An app repository never deploys itself, and an image tag is never moved.

## T3 tactical board

`apps/agent-display/` runs
[`givilamer2/agent-display`](https://github.com/givilamer2/agent-display) as a
second app, on `https://<domain>:9445`. It is a different shape from the game:

- **Image:** `ghcr.io/givilamer2/agent-display:<full-sha>`, pinned in
  `apps/agent-display/deployment.yaml` and bumped by commit (no Image Updater
  entry).
- **T3 MCP access:** the board reads the T3 host's MCP endpoint, which is never
  public. `t3-mcp-tunnel.service` forwards it to the node's private IP:
  `ssh -L 10.20.1.122:3773:127.0.0.1:3773 givilamer2@<t3-host>`, using a key
  restricted to `permitopen="127.0.0.1:3773"`.
- **Secrets:** `agent-display-env` in the `agent-display` namespace (board
  token, T3 bearer token, Telegram token). Created out of band, never in git.
- **Token rotation:** `agent-display-token-sync.timer` pulls
  `~/.config/agent-display/env` from the T3 host every 6 hours through a
  second key restricted to `command="cat …env"`, patches the Secret, and only
  restarts the Deployment when the token actually changed.

Both tunnel units and the two keys are host state, not cloud-init. A rebuilt VM
needs `/etc/oracle-vm/t3-{mcp,token}-key`, the matching restricted
`authorized_keys` lines on the T3 host, `t3-mcp-tunnel.service`, and
`agent-display-token-sync.{service,timer}`.

The T3 host is a GCE VM with an ephemeral external IP. When it is stopped and
started that address changes, and both SSH tunnels fail with `Connection timed
out` (the board then shows **NO SIGNAL** while `t3-mcp-tunnel` restart-loops).
Fix it by pointing the units, `/etc/oracle-vm/{t3,idun}-known-hosts`, and
`agent-display-token-sync` at the new address, then restarting both units.
Reserving a static external IP for the T3 host would avoid the repeat.

Get the board's pair URL:

```bash
ssh ubuntu@<vm-ip> "sudo k3s kubectl -n agent-display get secret agent-display-env \
  -o jsonpath='{.data.DISPLAY_TOKEN}' | base64 -d"
# then open https://<domain>:9445/d/<token>/#live
```

## Bootstrap a replacement VM

Terraform creates the VM with a cloud-init that installs k3s and Argo CD and
registers the root Application automatically. Secrets are not in cloud-init.
After Terraform apply:

```bash
# On the VM (private key access is managed outside this repo)
sudo install -d -m 0700 /etc/oracle-vm
sudo install -m 0600 /path/to/git-deploy-key /etc/oracle-vm/git-deploy-key

git clone https://github.com/givilamer2/oracle-vm.git /opt/oracle-vm
sudo /opt/oracle-vm/bootstrap/bootstrap-vm.sh
```

`bootstrap-vm.sh` copies the existing `/etc/ntnu-campus.env` and
`/etc/ntnu-campus-monitor.env` into Kubernetes Secrets, preserves the Caddy
certificate volume, reads the Beszel agent key/token from the hub, and waits for
Argo CD to reconcile. Run it with `--migrate` only when moving an existing
Docker VM; that flag stops Docker/Caddy before k3s takes ports 80/443.

## GitHub configuration

Repository variables:

| Variable | Value |
| --- | --- |
| `GCP_PROJECT_ID` | `mobile-app-dev-515016` |
| `GCP_WORKLOAD_IDENTITY_PROVIDER` | Workload Identity provider resource name |
| `GCP_SERVICE_ACCOUNT` | `ntnu-campus-deployer@mobile-app-dev-515016.iam.gserviceaccount.com` |
| `OCI_REGION` | `eu-amsterdam-1` |
| `OCI_STATE_BUCKET` | `ntnu-campus-tfstate` |
| `OCI_NAMESPACE` | OCI Object Storage namespace |
| `OCI_TENANCY_OCID` | OCI tenancy OCID |
| `OCI_USER_OCID` | OCI Terraform user OCID |
| `OCI_FINGERPRINT` | OCI API key fingerprint |
| `OCI_COMPARTMENT_OCID` | optional; tenancy root when empty |
| `SSH_PUBLIC_KEY` | public deploy key installed on the VM |
| `SSH_ALLOWED_CIDR` | `0.0.0.0/0` for GitHub-hosted runners |
| `DUCKDNS_DOMAIN` | `ntnucampus` |
| `PUBLIC_DOMAIN` | `ntnucampus.duckdns.org` |
| `OCI_BACKUP_BUCKET` | optional; defaults to the state bucket |

Repository secret:

- `SSH_HOST_KEY_FINGERPRINT` — the VM's ED25519 host key fingerprint.

Google Secret Manager holds the long-lived values:

- `ntnu-oci-private-key`
- `ntnu-deploy-ssh-key`
- `ntnu-duckdns-token`
- `ntnu-gemini-api-key`
- `oracle-vm-git-deploy-key` — write deploy key for Argo CD Image Updater

The GitHub OIDC provider must allow `givilamer2/oracle-vm` on `refs/heads/main`.
See [scripts/bootstrap-gcp-secrets.sh](./scripts/bootstrap-gcp-secrets.sh).

## Image Updater write-back

Image Updater authenticates to GitHub with the `argocd/git-creds` Secret:

| Key | Value |
| --- | --- |
| `sshPrivateKey` | private half of a repo deploy key with write access |
| `insecure` | `false` (uses Argo CD's GitHub SSH known-hosts ConfigMap) |

The script creates this from `/etc/oracle-vm/git-deploy-key`. The deploy key's
public half is added under **Settings → Deploy keys → Allow write access**. The
private half is stored in Secret Manager for disaster recovery; it is never
committed here.

GitHub Container Registry packages for `ntnu-campus-ai-studio` are public, so
the cluster does not need a GHCR pull secret. If package visibility changes,
create `ntnu-campus/ghcr-pull` and add `imagePullSecrets` to the chart values.

## Operations

```bash
# Pods and sync state
ssh ubuntu@<vm-ip> "sudo k3s kubectl -n ntnu-campus get pods,svc"
ssh ubuntu@<vm-ip> "sudo k3s kubectl -n argocd get applications"

# Force a sync after a values change
ssh ubuntu@<vm-ip> "sudo k3s kubectl -n argocd patch app ntnu-campus --type merge -p '{\"operation\":{\"sync\":{}}}'"

# Backup (also runs daily from GitHub Actions)
gh workflow run backup.yml
```

See [docs/MIGRATION.md](./docs/MIGRATION.md) for the Docker-to-k3s cutover,
[docs/OPERATIONS.md](./docs/OPERATIONS.md) for troubleshooting and rollback, and
[docs/SECRETS.md](./docs/SECRETS.md) for the secret inventory.
