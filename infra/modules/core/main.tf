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

resource "azurerm_log_analytics_workspace" "law" {
  name                = "log-${var.name_prefix}"
  location            = var.location
  resource_group_name = var.resource_group_name
  sku                 = "PerGB2018"
  retention_in_days   = 30
  tags                = var.tags
}

resource "azurerm_application_insights" "appi" {
  name                = "appi-${var.name_prefix}"
  location            = var.location
  resource_group_name = var.resource_group_name
  workspace_id        = azurerm_log_analytics_workspace.law.id
  application_type    = "web"
  tags                = var.tags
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

# Blob Storage for HR sample documents (ingestion source).
resource "azurerm_storage_account" "docs" {
  name                     = "st${var.name_prefix}docs"
  location                 = var.location
  resource_group_name      = var.resource_group_name
  account_tier             = "Standard"
  account_replication_type = "LRS"
  tags                     = var.tags
}

resource "azurerm_storage_container" "hrdocs" {
  name                  = "hr-docs"
  storage_account_name  = azurerm_storage_account.docs.name
  container_access_type = "private"
}

# Table Storage for asynchronous user requests: POST /a2a/tasks records the
# task, the supervisor's inbox worker writes the answer, GET reads it. Entra
# auth only (no shared keys); reached through APIM (/tables).
resource "azurerm_storage_account" "state" {
  name                            = "st${var.name_prefix}state"
  location                        = var.location
  resource_group_name             = var.resource_group_name
  account_tier                    = "Standard"
  account_replication_type        = "LRS"
  shared_access_key_enabled       = false
  default_to_oauth_authentication = true
  min_tls_version                 = "TLS1_2"
  tags                            = var.tags
}

# Created through the control plane (azapi): azurerm 3.x creates tables with
# the shared key, which this account disables.
resource "azapi_resource" "supervisor_tasks" {
  type      = "Microsoft.Storage/storageAccounts/tableServices/tables@2023-01-01"
  name      = "supervisortasks"
  parent_id = "${azurerm_storage_account.state.id}/tableServices/default"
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
resource "azurerm_storage_account" "frontend" {
  name                     = "st${var.name_prefix}web"
  location                 = var.location
  resource_group_name      = var.resource_group_name
  account_tier             = "Standard"
  account_replication_type = "LRS"
  static_website {
    index_document     = "index.html"
    error_404_document = "index.html"
  }
  tags = var.tags
}

data "azurerm_client_config" "current" {}

output "log_analytics_id" { value = azurerm_log_analytics_workspace.law.id }
output "log_analytics_workspace_guid" { value = azurerm_log_analytics_workspace.law.workspace_id }
output "app_insights_id" { value = azurerm_application_insights.appi.id }
output "app_insights_instrumentation_key" {
  value     = azurerm_application_insights.appi.instrumentation_key
  sensitive = true
}
output "app_insights_connection_string" {
  value     = azurerm_application_insights.appi.connection_string
  sensitive = true
}
output "key_vault_id" { value = azurerm_key_vault.kv.id }
output "key_vault_url" { value = azurerm_key_vault.kv.vault_uri }
output "storage_docs_id" { value = azurerm_storage_account.docs.id }
output "storage_docs_primary_blob_endpoint" { value = azurerm_storage_account.docs.primary_blob_endpoint }
output "state_storage_id" { value = azurerm_storage_account.state.id }
output "state_table_endpoint" { value = azurerm_storage_account.state.primary_table_endpoint }
output "task_table_name" { value = azapi_resource.supervisor_tasks.name }
output "acr_id" { value = azurerm_container_registry.acr.id }
output "acr_login_server" { value = azurerm_container_registry.acr.login_server }
output "frontend_storage_id" { value = azurerm_storage_account.frontend.id }
output "frontend_storage_primary_web_endpoint" { value = azurerm_storage_account.frontend.primary_web_endpoint }
output "content_safety_endpoint" { value = azurerm_cognitive_account.content_safety.endpoint }
output "content_safety_id" { value = azurerm_cognitive_account.content_safety.id }
