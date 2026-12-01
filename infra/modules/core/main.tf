terraform {
  required_providers {
    azurerm = {
      source = "hashicorp/azurerm"
    }
    azapi = {
      source = "Azure/azapi"
    }
  }
}

variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "tags" { type = map(string) }
variable "feedback_soft_delete_days" {
  description = "Days a deleted or overwritten rating record blob can be restored (1 to 365)."
  type        = number
  default     = 365
}

resource "azurerm_log_analytics_workspace" "law" {
  name                = "log-${var.name_prefix}"
  location            = var.location
  resource_group_name = var.resource_group_name
  sku                 = "PerGB2018"
  retention_in_days   = 30
  tags                = var.tags
}

# Secretless ingestion: local auth is disabled, so App Insights accepts only
# telemetry signed with an Entra token. The connection string (and its
# instrumentation key) is then only an address: holding it no longer lets
# anyone write telemetry. Every sender's identity holds Monitoring Metrics
# Publisher on this resource: the agents, MCP, memory job and doc-ingest
# Function (modules/identity), APIM's logger (modules/apim) and operators
# running the eval report (infra/access).
resource "azurerm_application_insights" "appi" {
  name                          = "appi-${var.name_prefix}"
  location                      = var.location
  resource_group_name           = var.resource_group_name
  workspace_id                  = azurerm_log_analytics_workspace.law.id
  application_type              = "web"
  local_authentication_disabled = true
  tags                          = var.tags
}

resource "azurerm_key_vault" "kv" {
  name                      = "kv-${var.name_prefix}"
  location                  = var.location
  resource_group_name       = var.resource_group_name
  tenant_id                 = data.azurerm_client_config.current.tenant_id
  sku_name                  = "standard"
  enable_rbac_authorization = true
  tags                      = var.tags
}

# --- Storage accounts: secretless (Entra auth only, no account keys) ---
#
# All three are created through the control plane (azapi), not
# azurerm_storage_account: azurerm 3.x reads the blob/queue data plane with
# the account key on create and on every refresh, which fails with
# KeyBasedAuthenticationNotPermitted once shared keys are disabled. Every
# client (agents, MCP, ingestion, GitHub deploy) signs in with Entra and is
# authorized by RBAC data roles.
locals {
  secretless_storage_body = {
    kind = "StorageV2"
    sku  = { name = "Standard_LRS" }
    properties = {
      accessTier                   = "Hot"
      allowSharedKeyAccess         = false
      defaultToOAuthAuthentication = true
      allowBlobPublicAccess        = false
      allowCrossTenantReplication  = false
      minimumTlsVersion            = "TLS1_2"
      supportsHttpsTrafficOnly     = true
      publicNetworkAccess          = "Enabled" # APIM Consumption reaches them publicly
    }
  }
}

data "azurerm_resource_group" "rg" {
  name = var.resource_group_name
}

# Blob Storage for HR sample documents (ingestion source).
resource "azapi_resource" "docs" {
  type      = "Microsoft.Storage/storageAccounts@2023-01-01"
  name      = "st${var.name_prefix}docs"
  location  = var.location
  parent_id = data.azurerm_resource_group.rg.id
  tags      = var.tags
  body      = local.secretless_storage_body

  response_export_values = ["properties.primaryEndpoints.blob"]
}

resource "azapi_resource" "hrdocs" {
  type      = "Microsoft.Storage/storageAccounts/blobServices/containers@2023-01-01"
  name      = "hr-docs"
  parent_id = "${azapi_resource.docs.id}/blobServices/default"
  body = {
    properties = { publicAccess = "None" }
  }
}

# Table Storage for asynchronous user requests: POST /a2a/tasks records the
# task, the supervisor's inbox worker writes the answer, GET reads it.
# Reached through APIM (/tables).
resource "azapi_resource" "state" {
  type      = "Microsoft.Storage/storageAccounts@2023-01-01"
  name      = "st${var.name_prefix}state"
  location  = var.location
  parent_id = data.azurerm_resource_group.rg.id
  tags      = var.tags
  body      = local.secretless_storage_body

  response_export_values = ["properties.primaryEndpoints.table", "properties.primaryEndpoints.blob"]
}

resource "azapi_resource" "supervisor_tasks" {
  type      = "Microsoft.Storage/storageAccounts/tableServices/tables@2023-01-01"
  name      = "supervisortasks"
  parent_id = "${azapi_resource.state.id}/tableServices/default"
}

# Conversation history per user (stss_shared/conversation_store.py): written by
# the supervisor's inbox worker, read and deleted through the supervisor's
# owner-only /conversations routes. One partition per user (Entra object ID).
resource "azapi_resource" "conversations" {
  type      = "Microsoft.Storage/storageAccounts/tableServices/tables@2023-01-01"
  name      = "conversations"
  parent_id = "${azapi_resource.state.id}/tableServices/default"
}

# Answer ratings, kept after the user deletes the conversation
# (stss_shared/feedback_store.py): one row per rated turn and user (the rating,
# the user, the question and answer) in this table, and the turn's workflow
# (<oid>/<turn>.record.json, written by the supervisor) and audit envelope
# (<oid>/<turn>.trace.json, written by the turn curator) in the container.
# Nothing deletes them: no history delete, purge or lifecycle rule reaches
# this table or container.
resource "azapi_resource" "feedback_table" {
  type      = "Microsoft.Storage/storageAccounts/tableServices/tables@2023-01-01"
  name      = "feedback"
  parent_id = "${azapi_resource.state.id}/tableServices/default"
}

# Blob protection for the rating records: every overwrite keeps the previous
# version, and a deleted blob or container can be restored for
# feedback_soft_delete_days. Only the feedback container holds blobs here.
# Every account has its blob service ("default"), so it is updated
# (azapi_update_resource), not created: azapi_resource fails with "Resource
# already exists". Destroying this resource leaves the settings as they are.
locals {
  state_blob_service_id = "${azapi_resource.state.id}/blobServices/default"
}

resource "azapi_update_resource" "state_blob_service" {
  type        = "Microsoft.Storage/storageAccounts/blobServices@2023-01-01"
  resource_id = local.state_blob_service_id
  body = {
    properties = {
      isVersioningEnabled = true
      deleteRetentionPolicy = {
        enabled = true
        days    = var.feedback_soft_delete_days
      }
      containerDeleteRetentionPolicy = {
        enabled = true
        days    = var.feedback_soft_delete_days
      }
    }
  }
}

resource "azapi_resource" "feedback_container" {
  type      = "Microsoft.Storage/storageAccounts/blobServices/containers@2023-01-01"
  name      = "feedback"
  parent_id = local.state_blob_service_id
  body = {
    properties = { publicAccess = "None" }
  }

  # Created once its account protects blobs.
  depends_on = [azapi_update_resource.state_blob_service]
}

# Who read, wrote or deleted what in the state tables (task state and
# conversation history), including administrators: Log Analytics
# (StorageTableLogs). Logs only; no metrics.
resource "azurerm_monitor_diagnostic_setting" "state_tables" {
  name                       = "ds-${var.name_prefix}-state-tables"
  target_resource_id         = "${azapi_resource.state.id}/tableServices/default"
  log_analytics_workspace_id = azurerm_log_analytics_workspace.law.id

  enabled_log {
    category = "StorageRead"
  }
  enabled_log {
    category = "StorageWrite"
  }
  enabled_log {
    category = "StorageDelete"
  }
  # Azure lists every category; state the metrics, off, or each plan removes them.
  metric {
    category = "Capacity"
    enabled  = false
  }
  metric {
    category = "Transaction"
    enabled  = false
  }
}

# The same for the rating records (feedback container): who read or changed them.
resource "azurerm_monitor_diagnostic_setting" "state_blobs" {
  name                       = "ds-${var.name_prefix}-state-blobs"
  target_resource_id         = local.state_blob_service_id
  log_analytics_workspace_id = azurerm_log_analytics_workspace.law.id

  enabled_log {
    category = "StorageRead"
  }
  enabled_log {
    category = "StorageWrite"
  }
  enabled_log {
    category = "StorageDelete"
  }
  # Azure lists every category; state the metrics, off, or each plan removes them.
  metric {
    category = "Capacity"
    enabled  = false
  }
  metric {
    category = "Transaction"
    enabled  = false
  }
}

# Container Registry for agent/MCP/frontend images.
resource "azurerm_container_registry" "acr" {
  name                = "cr${var.name_prefix}"
  location            = var.location
  resource_group_name = var.resource_group_name
  sku                 = "Premium"
  admin_enabled       = false
  tags                = var.tags
}

# Azure AI Content Safety for prompt moderation.
resource "azurerm_cognitive_account" "content_safety" {
  name                = "cs-${var.name_prefix}"
  location            = var.location
  resource_group_name = var.resource_group_name
  kind                = "ContentSafety"
  sku_name            = "F0"
  # Required for Entra (managed identity) auth, which the agents and MCP use.
  # Without it the endpoint is a generated regional name, not cs-<prefix>.
  custom_subdomain_name = "cs-${var.name_prefix}"
  tags                  = var.tags
}

# Storage Account for frontend static website hosting.
resource "azapi_resource" "frontend" {
  type      = "Microsoft.Storage/storageAccounts@2023-01-01"
  name      = "st${var.name_prefix}web"
  location  = var.location
  parent_id = data.azurerm_resource_group.rg.id
  tags      = var.tags
  body      = local.secretless_storage_body

  response_export_values = ["properties.primaryEndpoints.web"]
}

# The static website switch is a data-plane setting (Blob service
# properties) with no ARM property, so it is set once with the Azure CLI as
# the deployer (Entra sign-in, never the account key). Idempotent; reruns
# only if the account is replaced.
resource "terraform_data" "frontend_static_website" {
  triggers_replace = [azapi_resource.frontend.id]

  provisioner "local-exec" {
    command = <<-EOT
      az storage blob service-properties update \
        --account-name ${azapi_resource.frontend.name} \
        --auth-mode login \
        --static-website \
        --index-document index.html \
        --404-document index.html
    EOT
  }
}

data "azurerm_client_config" "current" {}

output "log_analytics_id" { value = azurerm_log_analytics_workspace.law.id }
output "log_analytics_workspace_guid" { value = azurerm_log_analytics_workspace.law.workspace_id }
output "app_insights_id" { value = azurerm_application_insights.appi.id }
output "app_insights_connection_string" {
  value     = azurerm_application_insights.appi.connection_string
  sensitive = true
}
output "key_vault_id" { value = azurerm_key_vault.kv.id }
output "key_vault_url" { value = azurerm_key_vault.kv.vault_uri }
output "storage_docs_id" { value = azapi_resource.docs.id }
output "storage_docs_primary_blob_endpoint" { value = azapi_resource.docs.output.properties.primaryEndpoints.blob }
output "state_storage_id" { value = azapi_resource.state.id }
output "state_table_endpoint" { value = azapi_resource.state.output.properties.primaryEndpoints.table }
output "task_table_name" { value = azapi_resource.supervisor_tasks.name }
output "conversation_table_name" { value = azapi_resource.conversations.name }
output "state_blob_endpoint" { value = azapi_resource.state.output.properties.primaryEndpoints.blob }
output "feedback_table_name" { value = azapi_resource.feedback_table.name }
output "feedback_container_name" { value = azapi_resource.feedback_container.name }
output "acr_id" { value = azurerm_container_registry.acr.id }
output "acr_login_server" { value = azurerm_container_registry.acr.login_server }
output "frontend_storage_id" { value = azapi_resource.frontend.id }
output "frontend_storage_primary_web_endpoint" { value = azapi_resource.frontend.output.properties.primaryEndpoints.web }
output "content_safety_endpoint" { value = azurerm_cognitive_account.content_safety.endpoint }
output "content_safety_id" { value = azurerm_cognitive_account.content_safety.id }
