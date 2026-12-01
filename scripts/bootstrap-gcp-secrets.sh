#!/usr/bin/env bash
# One-time Google Cloud bootstrap for the oracle-vm GitHub workflows.
#
# Run this in Google Cloud Shell after uploading the secret files to:
#   ~/ntnu-secrets/oci_api_key.pem
#   ~/ntnu-secrets/deploy_key
#   ~/ntnu-secrets/duckdns_token
#   ~/ntnu-secrets/gemini_api_key
#   ~/ntnu-secrets/oracle_vm_git_deploy_key   (optional but needed for image updates)
#
# Then:
#   GCP_PROJECT_ID=your-project-id bash scripts/bootstrap-gcp-secrets.sh
#
# The script creates Secret Manager secrets, a service account, and a GitHub
# OIDC workload identity pool/provider restricted to the oracle-vm main branch.
set -euo pipefail

PROJECT_ID="${GCP_PROJECT_ID:?Set GCP_PROJECT_ID to your Google Cloud project ID}"
REPO="${GITHUB_REPO:-givilamer2/oracle-vm}"
SECRETS_DIR="${SECRETS_DIR:-$HOME/ntnu-secrets}"
POOL="${WIF_POOL:-ntnu-campus-github}"
PROVIDER="${WIF_PROVIDER:-github}"
SA_NAME="${SA_NAME:-ntnu-campus-deployer}"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

for file in oci_api_key.pem deploy_key duckdns_token gemini_api_key; do
  if [ ! -s "$SECRETS_DIR/$file" ]; then
    echo "Missing $SECRETS_DIR/$file" >&2
    exit 1
  fi
done

echo "Using project: $PROJECT_ID"
gcloud config set project "$PROJECT_ID" >/dev/null

echo "Enabling APIs..."
gcloud services enable \
  secretmanager.googleapis.com \
  iamcredentials.googleapis.com \
  sts.googleapis.com \
  iam.googleapis.com >/dev/null

echo "Creating service account..."
if ! gcloud iam service-accounts describe "$SA_EMAIL" >/dev/null 2>&1; then
  gcloud iam service-accounts create "$SA_NAME" \
    --display-name="NTNU Campus GitHub deployer" >/dev/null
fi

echo "Creating/updating Secret Manager secrets..."
create_or_update_secret() {
  local name="$1"
  local file="$2"
  if gcloud secrets describe "$name" >/dev/null 2>&1; then
    gcloud secrets versions add "$name" --data-file="$file" >/dev/null
  else
    gcloud secrets create "$name" \
      --replication-policy=automatic \
      --data-file="$file" >/dev/null
  fi
  gcloud secrets add-iam-policy-binding "$name" \
    --member="serviceAccount:$SA_EMAIL" \
    --role="roles/secretmanager.secretAccessor" >/dev/null
}

create_or_update_secret "ntnu-oci-private-key" "$SECRETS_DIR/oci_api_key.pem"
create_or_update_secret "ntnu-deploy-ssh-key" "$SECRETS_DIR/deploy_key"
create_or_update_secret "ntnu-duckdns-token" "$SECRETS_DIR/duckdns_token"
create_or_update_secret "ntnu-gemini-api-key" "$SECRETS_DIR/gemini_api_key"
if [ -s "$SECRETS_DIR/oracle_vm_git_deploy_key" ]; then
  create_or_update_secret "oracle-vm-git-deploy-key" "$SECRETS_DIR/oracle_vm_git_deploy_key"
else
  echo "Skipping oracle-vm-git-deploy-key (file not provided)." >&2
fi

echo "Creating Workload Identity Pool..."
if ! gcloud iam workload-identity-pools describe "$POOL" --location=global >/dev/null 2>&1; then
  gcloud iam workload-identity-pools create "$POOL" \
    --location=global \
    --display-name="GitHub Actions" >/dev/null
fi

echo "Creating/updating GitHub OIDC provider..."
CONDITION="assertion.repository=='${REPO}' && assertion.ref=='refs/heads/main'"
if gcloud iam workload-identity-pools providers describe "$PROVIDER" \
  --location=global --workload-identity-pool="$POOL" >/dev/null 2>&1; then
  gcloud iam workload-identity-pools providers update-oidc "$PROVIDER" \
    --location=global \
    --workload-identity-pool="$POOL" \
    --attribute-condition="$CONDITION" >/dev/null
else
  gcloud iam workload-identity-pools providers create-oidc "$PROVIDER" \
    --location=global \
    --workload-identity-pool="$POOL" \
    --display-name="GitHub OIDC" \
    --issuer-uri="https://token.actions.githubusercontent.com" \
    --attribute-mapping="google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref" \
    --attribute-condition="$CONDITION" >/dev/null
fi

PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"
echo "Binding the repository to the service account..."
gcloud iam service-accounts add-iam-policy-binding "$SA_EMAIL" \
  --role="roles/iam.workloadIdentityUser" \
  --member="principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL}/attribute.repository/${REPO}" >/dev/null

cat <<OUTPUT

Google Cloud setup complete.

Add these repository variables in GitHub:
  GCP_PROJECT_ID=$PROJECT_ID
  GCP_WORKLOAD_IDENTITY_PROVIDER=projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL}/providers/${PROVIDER}
  GCP_SERVICE_ACCOUNT=$SA_EMAIL

GitHub variables page:
  https://github.com/${REPO}/settings/variables/actions

Secrets created:
  ntnu-oci-private-key
  ntnu-deploy-ssh-key
  ntnu-duckdns-token
  ntnu-gemini-api-key
  oracle-vm-git-deploy-key (when provided)

The WIF condition allows only workflows on refs/heads/main.
OUTPUT
