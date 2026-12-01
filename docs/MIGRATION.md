# Docker → k3s migration

This is the coordinated cutover from the legacy Docker/Caddy deployment to the
pull-based k3s + Argo CD deployment. It is intentionally explicit: the script
stops the live stack, so do it while the game repo is not actively publishing.

## What changes

| Before | After |
| --- | --- |
| GitHub Actions SSHes to the VM and runs `docker run` | GitHub Actions only pushes images to GHCR |
| Caddy is a systemd service | Caddy is a Deployment behind a k3s LoadBalancer Service |
| Docker containers named `ntnu-campus-*` | Pods managed by Argo CD |
| Deploy on every `t3` push | Image Updater commits a new `release.tag`; Argo CD pulls it |
| Beszel hub/agent as Docker containers | Beszel hub/agent as Kubernetes Deployments |
| Deploy rollback via a shell script | Git revert of `apps/ntnu-campus/values-prod.yaml` |

The data volume, SQLite database, Caddy certificate data, Beszel SQLite data,
OCI networking, and public IP are preserved.

## Prerequisites

1. The new `oracle-vm` repo is pushed and its GitHub variables/secrets are set.
2. The game repo PR that removes the Oracle deploy workflow and adds
   `publish.yml` is merged into `main`, **or** the old
   `.github/workflows/deploy.yml` is disabled in GitHub Actions. The old workflow
   re-enables Docker/Caddy and will fight k3s.
3. `oracle-vm-git-deploy-key` exists in Secret Manager and its public half is a
   write-enabled deploy key on `givilamer2/oracle-vm`.
4. The new image pair is published. The publish workflow pushes the API image,
   then the game image; the game tag is the release marker.
5. Run the Terraform workflow manually with `apply=true` once to add TCP 9444
   (Argo CD UI) to the OCI security list. It also plans the `metadata` ignore,
   so the existing VM is not replaced.

## Preflight backup

```bash
ssh ubuntu@<vm-ip> 'set -e
  docker inspect --format "{{.Config.Image}}" ntnu-campus-api
  docker inspect --format "{{.Config.Image}}" ntnu-campus-game
  sudo cp -a /var/lib/ntnu-campus/db /var/lib/ntnu-campus/db.pre-k3s
  sudo cp -a /etc/ntnu-campus.env /root/ntnu-campus.env.pre-k3s
  sudo cp -a /etc/ntnu-campus-monitor.env /root/ntnu-campus-monitor.env.pre-k3s
  sudo cp -a /var/lib/caddy/.local/share/caddy /root/caddy.pre-k3s
  sudo ls -lh /var/lib/ntnu-campus/db/campus.sqlite'
```

Also create an explicit SQLite snapshot with the existing API:

```bash
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
ssh ubuntu@<vm-ip> "docker exec ntnu-campus-api bun run /app/server/backup-cli.ts \
  --db /data/campus.sqlite --out /data/backups/pre-k3s-${stamp}.sqlite"
```

## Cutover

```bash
# 1. Put the Image Updater write key on the VM. Do not commit it.
scp /path/to/oracle-vm-git-deploy-key ubuntu@<vm-ip>:/tmp/oracle-vm-git-deploy-key
ssh ubuntu@<vm-ip> 'sudo install -d -m 0700 /etc/oracle-vm &&
  sudo install -m 0600 /tmp/oracle-vm-git-deploy-key /etc/oracle-vm/git-deploy-key &&
  rm -f /tmp/oracle-vm-git-deploy-key'

# 2. Clone the deployment repo on the VM.
ssh ubuntu@<vm-ip> 'git clone https://github.com/givilamer2/oracle-vm.git /opt/oracle-vm ||
  git -C /opt/oracle-vm pull --ff-only'

# 3. Run the migration. This stops Docker/Caddy, installs k3s, copies certs,
#    creates Secrets, installs Argo CD, and applies the root Application.
ssh ubuntu@<vm-ip> 'sudo /opt/oracle-vm/bootstrap/bootstrap-vm.sh --migrate'
```

The script is idempotent. It does not format or delete the data volume. It only
formats a block device if `blkid` reports no filesystem, which is the same
guard the old deploy script used.

## Verify

From a trusted machine:

```bash
curl -fsS https://ntnucampus.duckdns.org/api/health | jq .
curl -fsS -o /dev/null -w '%{http_code}\n' https://ntnucampus.duckdns.org/
curl -fsS -o /dev/null -w '%{http_code}\n' https://ntnucampus.duckdns.org:9443/
curl -fsS -o /dev/null -w '%{http_code}\n' https://ntnucampus.duckdns.org:9444/
```

On the VM:

```bash
sudo k3s kubectl -n ntnu-campus get pods,svc,deploy
sudo k3s kubectl -n argocd get applications
sudo k3s kubectl -n argocd get imageupdater
sudo k3s kubectl -n argocd logs deploy/argocd-image-updater-controller --tail=100
```

Expected:

- `oracle-vm-root` is Synced/Healthy.
- `ntnu-campus` is Synced/Healthy.
- `argocd-image-updater` is Synced/Healthy.
- `ntnu-campus-api`, `ntnu-campus-game`, `caddy`, `beszel`, and
  `beszel-agent` pods are Running.
- The Argo CD UI shows the first link `ntnu-campus`.

## First image update

Push a harmless commit to the game repo's `main` branch. The publish workflow
should push `<sha>-api` and then `<sha>-game`. Image Updater polls every 10
seconds and Argo CD reconciles every 10 seconds, so within about half a minute
`values-prod.yaml`
should gain a commit from `argocd-image-updater` and the pods should roll:

```bash
git -C /opt/oracle-vm log --oneline -3
ssh ubuntu@<vm-ip> 'sudo k3s kubectl -n ntnu-campus get deploy -w'
```

## Rollback to Docker

Data is untouched by the rollback. If the k3s stack is unhealthy:

```bash
ssh ubuntu@<vm-ip> 'set -e
  sudo systemctl stop k3s
  sudo systemctl disable k3s
  sudo systemctl enable --now docker
  sudo systemctl enable --now caddy
  # The migration set restart=no on old containers; start the known pair.
  sudo docker start ntnu-campus-api ntnu-campus-game ntnu-campus-monitor ntnu-campus-monitor-agent
  curl -fsS http://127.0.0.1:3001/api/health
  curl -fsS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:3000/'
```

If the old containers were removed, run the previous deploy script from the game
repo checkout on the VM, or `docker run` the last known good pair from the
preflight backup notes. Do not delete `/var/lib/ntnu-campus`.

Re-enable the old workflow only for the duration of the rollback. The target
state is the new repo's pull-based pipeline.

## Removing the legacy stack later

After a stable observation period:

```bash
# On the VM
sudo docker rm -f ntnu-campus-api ntnu-campus-game ntnu-campus-monitor ntnu-campus-monitor-agent
sudo apt-get purge -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo apt-get autoremove -y
sudo rm -f /etc/caddy/Caddyfile
sudo apt-get purge -y caddy
```

Keep the Caddy certificate copy under `/var/lib/ntnu-campus/caddy/caddy`; the
in-cluster Caddy uses it. Keep `/var/lib/ntnu-campus/db` forever.
