#!/usr/bin/env bash
# Read-only audit of the tenancy against Oracle Cloud Always Free limits.
# Prints a report only; it never creates, changes, or deletes anything.
set -euo pipefail

: "${OCI_private_key_path:?OCI API signing key file was not prepared}"
: "${OCI_tenancy_ocid:?OCI_TENANCY_OCID is required}"
: "${OCI_user_ocid:?OCI_USER_OCID is required}"
: "${OCI_fingerprint:?OCI_FINGERPRINT is required}"
: "${OCI_region:?OCI_REGION is required}"

compartment="${OCI_COMPARTMENT_OCID:-$OCI_tenancy_ocid}"

oci_config="${RUNNER_TEMP:-/tmp}/oci/audit_config"
cat > "$oci_config" <<CONFIG
[DEFAULT]
user=$OCI_user_ocid
fingerprint=$OCI_fingerprint
key_file=$OCI_private_key_path
tenancy=$OCI_tenancy_ocid
region=$OCI_region
CONFIG
chmod 600 "$oci_config"
export OCI_CLI_CONFIG_FILE="$oci_config"

oci_cli() {
  oci "$@"
}

echo "=== Always Free audit: region $OCI_region ==="

echo
echo "--- Compute instances ---"
oci_cli compute instance list \
  --compartment-id "$compartment" \
  --all \
  --query 'data[].{name:"display-name",shape:shape,state:"lifecycle-state",ocpus:"shape-config".ocpus,memGB:"shape-config"."memory-in-gbs"}' \
  --output table

echo
echo "--- Boot volumes (Always Free includes 200 GB total block storage) ---"
oci_cli bv boot-volume list \
  --compartment-id "$compartment" \
  --all \
  --query 'data[].{name:"display-name",sizeGB:"size-in-gbs",state:"lifecycle-state"}' \
  --output table

echo
echo "--- Block volumes ---"
oci_cli bv volume list \
  --compartment-id "$compartment" \
  --all \
  --query 'data[].{name:"display-name",sizeGB:"size-in-gbs",state:"lifecycle-state"}' \
  --output table

echo
echo "--- Reserved public IPs (Always Free includes 2) ---"
oci_cli network public-ip list \
  --compartment-id "$compartment" \
  --scope REGION \
  --all \
  --query 'data[].{ip:"ip-address",lifetime:lifetime,state:"lifecycle-state"}' \
  --output table

echo
echo "--- Object Storage buckets (Always Free includes 20 GB + 50k requests) ---"
oci_cli os bucket list \
  --compartment-id "$compartment" \
  --namespace "${OCI_NAMESPACE:?OCI_NAMESPACE is required}" \
  --query 'data[].{name:name,storageTier:"storage-tier"}' \
  --output table

echo
echo "--- Always Free eligibility for this tenancy ---"
oci_cli limits resource-availability get \
  --service-name compute \
  --limit-name standard-a1-core-count \
  --compartment-id "$compartment" \
  --availability-domain "$(oci_cli iam availability-domain list --compartment-id "$compartment" --query 'data[0].name' --raw-output)" \
  --output table || echo "(A1 core availability not reported for this compartment)"

echo
echo "=== Audit complete (read-only) ==="
