#!/usr/bin/env bash
# state-storage.sh: create the storage that holds the Terraform state.
#
# Run once per state account, before the first `terraform init` with the
# azurerm backend. It is not part of the main Terraform configuration on
# purpose: a configuration must not manage the storage of its own state (and a
# destroy would delete it).
#
# Creates, idempotently:
#   - resource group           (default rg-stss-tfstate)
#   - storage account          (default ststsstfstate): no shared keys (Entra
#                              auth only), no public blobs, TLS 1.2, ZRS
#   - container                (default tfstate), via the control plane
#   - blob versioning, 30-day soft delete for blobs and containers
#   - a CanNotDelete lock on the account
#   - Storage Blob Data Contributor on the container for each principal in
#     STATE_PRINCIPALS (default: the signed-in user)
#   - diagnostic logs (read, write, delete) to STATE_LOG_WORKSPACE_ID, if set
#
# Usage:
#   bash infra/bootstrap/state-storage.sh
#   STATE_ACCOUNT=ststsstfstateprd STATE_RG=rg-stss-tfstate-prd \
#     bash infra/bootstrap/state-storage.sh        # prod: its own account
#
# Environment (all optional):
#   STATE_RG, STATE_ACCOUNT, STATE_CONTAINER, STATE_LOCATION
#   STATE_PRINCIPALS        space-separated object IDs (users or service
#                           principals) that may read and write the state
#   STATE_LOG_WORKSPACE_ID  Log Analytics workspace resource ID for the logs
set -euo pipefail

RG="${STATE_RG:-rg-stss-tfstate}"
ACCOUNT="${STATE_ACCOUNT:-ststsstfstate}"
CONTAINER="${STATE_CONTAINER:-tfstate}"
LOCATION="${STATE_LOCATION:-eastus}"
PRINCIPALS="${STATE_PRINCIPALS:-$(az ad signed-in-user show --query id -o tsv)}"
WORKSPACE_ID="${STATE_LOG_WORKSPACE_ID:-}"
TAGS=(project=stss-pilot1 purpose=terraform-state owner=zach.zhao)

echo "Resource group ${RG} (${LOCATION})"
az group create --name "$RG" --location "$LOCATION" --tags "${TAGS[@]}" --output none

echo "Storage account ${ACCOUNT}"
az storage account create \
  --name "$ACCOUNT" \
  --resource-group "$RG" \
  --location "$LOCATION" \
  --sku Standard_ZRS \
  --kind StorageV2 \
  --https-only true \
  --min-tls-version TLS1_2 \
  --allow-blob-public-access false \
  --allow-shared-key-access false \
  --tags "${TAGS[@]}" \
  --output none
ACCOUNT_ID=$(az storage account show --name "$ACCOUNT" --resource-group "$RG" --query id -o tsv)

echo "Versioning and soft delete"
az storage account blob-service-properties update \
  --account-name "$ACCOUNT" \
  --resource-group "$RG" \
  --enable-versioning true \
  --enable-delete-retention true \
  --delete-retention-days 30 \
  --enable-container-delete-retention true \
  --container-delete-retention-days 30 \
  --output none

# Control plane (ARM): works without data-plane rights, which nobody has yet.
echo "Container ${CONTAINER}"
if [[ "$(az storage container-rm exists --storage-account "$ACCOUNT" --resource-group "$RG" \
  --name "$CONTAINER" --query exists -o tsv)" != "true" ]]; then
  az storage container-rm create \
    --storage-account "$ACCOUNT" \
    --resource-group "$RG" \
    --name "$CONTAINER" \
    --public-access off \
    --output none
fi
CONTAINER_SCOPE="${ACCOUNT_ID}/blobServices/default/containers/${CONTAINER}"

for principal in $PRINCIPALS; do
  echo "Storage Blob Data Contributor on ${CONTAINER} for ${principal}"
  existing=$(az role assignment list \
    --assignee "$principal" \
    --scope "$CONTAINER_SCOPE" \
    --role "Storage Blob Data Contributor" \
    --query "length(@)" -o tsv)
  if [[ "$existing" == "0" ]]; then
    az role assignment create \
      --assignee "$principal" \
      --role "Storage Blob Data Contributor" \
      --scope "$CONTAINER_SCOPE" \
      --output none
  fi
done

echo "Delete lock"
az lock create \
  --name terraform-state-do-not-delete \
  --lock-type CanNotDelete \
  --resource-group "$RG" \
  --resource "$ACCOUNT" \
  --resource-type Microsoft.Storage/storageAccounts \
  --notes "Holds the Terraform state" \
  --output none

if [[ -n "$WORKSPACE_ID" ]]; then
  echo "Diagnostic logs to $(basename "$WORKSPACE_ID")"
  az monitor diagnostic-settings create \
    --name ds-terraform-state \
    --resource "${ACCOUNT_ID}/blobServices/default" \
    --workspace "$WORKSPACE_ID" \
    --logs '[{"category":"StorageRead","enabled":true},{"category":"StorageWrite","enabled":true},{"category":"StorageDelete","enabled":true}]' \
    --output none
fi

echo
echo "Done. Backend settings (infra/env/<stage>/backend.hcl):"
echo "  resource_group_name  = \"${RG}\""
echo "  storage_account_name = \"${ACCOUNT}\""
echo "  container_name       = \"${CONTAINER}\""
echo "  key                  = \"<stage>.tfstate\"   (access-backend.hcl: \"<stage>-access.tfstate\")"
echo "  use_azuread_auth     = true"
echo "Role assignments can take a few minutes to apply before terraform init works."
