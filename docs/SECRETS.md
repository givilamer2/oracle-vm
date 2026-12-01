# Secrets

Nothing in this repository is a secret. The long-lived values live in Google
Secret Manager and are copied to Kubernetes Secrets by the bootstrap script.

## Google Secret Manager

| Secret | Purpose | Used by |
| --- | --- | --- |
| `ntnu-oci-private-key` | OCI API signing key | Terraform, audit |
| `ntnu-deploy-ssh-key` | SSH key for the `ubuntu` user | Backup workflow, SSH-key workflow |
| `ntnu-duckdns-token` | DuckDNS update token | Terraform workflow |
| `ntnu-gemini-api-key` | Gemini fallback key for NPC dialogue | Game runtime env |
| `oracle-vm-git-deploy-key` | Write deploy key for Image Updater | Bootstrap only |

GitHub Actions authenticates with Workload Identity Federation, so no Google
service-account key is stored in GitHub. The OIDC provider is restricted to
`givilamer2/oracle-vm` on `refs/heads/main`.

## Kubernetes Secrets

| Namespace | Secret | Keys | Created by |
| --- | --- | --- | --- |
| `ntnu-campus` | `ntnu-campus-env` | all `/etc/ntnu-campus.env` keys, including `NTNU_LLM_API_KEY` and `NTNU_LLM_MODEL` | `bootstrap-vm.sh` |
| `ntnu-campus` | `beszel-admin` | `USER_EMAIL`, `USER_PASSWORD` | `bootstrap-vm.sh` |
| `ntnu-campus` | `beszel-agent` | `KEY`, `TOKEN` | `bootstrap-vm.sh` (reads hub) |
| `argocd` | `git-creds` | `sshPrivateKey`, `insecure` | `bootstrap-vm.sh` |

The `git-creds` public half is a deploy key on this repository with write
access. Image Updater commits `values-prod.yaml` with it. Rotate by generating a
new key pair, adding the public half as a new deploy key, updating
`/etc/oracle-vm/git-deploy-key`, and re-running the bootstrap script. Remove the
old deploy key after a successful update.

## Adding an SSH user key

```bash
gh workflow run add-ssh-key.yml -f public_key='ssh-ed25519 AAAA... user@example.com'
```

The workflow appends the key to `ubuntu` only. It does not change Terraform,
cloud-init, the instance, or the data volume.

## Rotating the monitor password

The Beszel hub stores the first user's password hash in SQLite. Changing the
Kubernetes Secret alone does not change an existing login. Either:

- change the password in the Beszel UI, then update `/etc/ntnu-campus-monitor.env`
  and the `beszel-admin` Secret; or
- delete the first-run user only if you intend to recreate the hub account.

## Rotating the deploy SSH key

1. Create a new SSH key pair.
2. Add the public half to Terraform's `SSH_PUBLIC_KEY` (or use the add-SSH-key
   workflow for the live VM).
3. Update `ntnu-deploy-ssh-key` in Secret Manager.
4. Run the backup workflow and confirm it connects before removing the old key.

Because the existing instance has `ignore_changes = [metadata]`, Terraform will
not replace it when the public key variable changes. Use the SSH-key workflow
for the live VM, and keep Terraform's value correct for replacement instances.

## Rotating the Image Updater deploy key

```bash
ssh ubuntu@<vm-ip> 'sudo install -m 0600 /path/to/new-key /etc/oracle-vm/git-deploy-key'
ssh ubuntu@<vm-ip> 'sudo /opt/oracle-vm/bootstrap/bootstrap-vm.sh'
```

The bootstrap script recreates `argocd/git-creds` and Argo CD Image Updater picks
it up on its next reconciliation.

## Never commit

- `.env`, `*.pem`, `*.key`, kubeconfigs
- `values-prod.yaml` is **not** secret; it contains only the release tag and
  public domain
- Terraform state and plans (`*.tfstate`, `tfplan`)

The IDUN tunnel key lives only at `/etc/oracle-vm/idun-tunnel-key` on the VM; see [IDUN_TUNNEL.md](./IDUN_TUNNEL.md).
