variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "tags" { type = map(string) }
variable "agent_principal_ids" { type = map(string) }
variable "mcp_principal_id" { type = string }
variable "openai_account_id" { type = string }
variable "search_service_id" { type = string }
variable "key_vault_id" { type = string }
variable "storage_docs_id" { type = string }
variable "acr_id" { type = string }
variable "servicebus_namespace_id" { type = string }
variable "apim_gateway_url" { type = string }
variable "frontend_redirect_uris" { type = list(string) }
variable "github_organization" { type = string }
variable "github_repository" { type = string }

# --- Single App Registration for all agents (ABAC model) ---
# All agents share one app registration. Access control is done via
# custom claims in the token (agent_type, allowed_scopes) evaluated
# at the data layer (AI Search, etc.).

resource "azuread_application_registration" "agents" {
  display_name = "${var.name_prefix}-agents"
  description  = "Shared app registration for all IGM Pilot agents (ABAC)"
}

resource "azuread_application_identifier_uri" "agents" {
  application_id = azuread_application_registration.agents.id
  identifier_uri = "api://${azuread_application_registration.agents.client_id}"
}

# Frontend app registration (for user auth).
resource "azuread_application_registration" "frontend" {
  display_name = "${var.name_prefix}-frontend"
  description  = "Frontend chatbot SPA - IGM Pilot"
}

# --- API Scope for frontend → agent OBO flow ---
# The frontend acquires a token for this scope, which carries the user's
# identity (groups, oid) through to the agents.

resource "azuread_application_permission_scope" "agent_access" {
  application_id             = azuread_application_registration.agents.id
  scope_id                   = uuid()
  type                       = "Admin"
  value                      = "agent_access"
  user_consent_description   = "Allows the application to call agent APIs on behalf of the signed-in user."
  user_consent_display_name  = "Access agent APIs"
  admin_consent_description  = "Allows the application to call agent APIs on behalf of the signed-in user."
  admin_consent_display_name = "Access agent APIs"

  lifecycle {
    ignore_changes = [scope_id]
  }
}

# Pre-authorize the frontend app for the agents' scope (OBO flow).
resource "azuread_application_pre_authorized" "frontend_obo" {
  application_id       = azuread_application_registration.agents.id
  authorized_client_id = azuread_application_registration.frontend.client_id

  permission_ids = [
    azuread_application_permission_scope.agent_access.scope_id,
  ]
}

# --- Workload Identity Federation for GitHub Actions ---

resource "azuread_application_federated_identity_credential" "github_frontend" {
  application_id = azuread_application_registration.frontend.id
  display_name   = "github-actions-deploy"
  description    = "GitHub Actions deployment from ${var.github_organization}/${var.github_repository}"
  audiences      = ["api://AzureADTokenExchange"]
  issuer         = "https://token.actions.githubusercontent.com"
  subject        = "repo:${var.github_organization}/${var.github_repository}:environment:pilot"
}

# --- RBAC: Managed identities → Azure resources ---
# All agents use the same managed identity for Azure resource access.
# ABAC policies at the data layer (AI Search) handle fine-grained access.

# Agent managed identities -> Azure OpenAI (Cognitive Services OpenAI User)
resource "azurerm_role_assignment" "agent_aoai" {
  for_each             = var.agent_principal_ids
  scope                = var.openai_account_id
  role_definition_name = "Cognitive Services OpenAI User"
  principal_id         = each.value
}

# MCP managed identity -> Azure OpenAI
resource "azurerm_role_assignment" "mcp_aoai" {
  scope                = var.openai_account_id
  role_definition_name = "Cognitive Services OpenAI User"
  principal_id         = var.mcp_principal_id
}

# MCP managed identity -> AI Search (Search Index Data Reader)
resource "azurerm_role_assignment" "mcp_search" {
  scope                = var.search_service_id
  role_definition_name = "Search Index Data Reader"
  principal_id         = var.mcp_principal_id
}

# Agent managed identities -> Key Vault (Key Vault Secrets User)
resource "azurerm_role_assignment" "agent_kv" {
  for_each             = var.agent_principal_ids
  scope                = var.key_vault_id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = each.value
}

# MCP managed identity -> Key Vault
resource "azurerm_role_assignment" "mcp_kv" {
  scope                = var.key_vault_id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = var.mcp_principal_id
}

# MCP managed identity -> Storage Blob Data Reader (for document retrieval)
resource "azurerm_role_assignment" "mcp_storage_docs" {
  scope                = var.storage_docs_id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = var.mcp_principal_id
}

# Ingestion identity (uses current user) -> Storage Blob Data Reader
resource "azurerm_role_assignment" "ingestion_storage" {
  scope                = var.storage_docs_id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = data.azurerm_client_config.current.object_id
}

# Agent managed identities -> Service Bus (for publishing/consuming messages)
resource "azurerm_role_assignment" "agent_servicebus" {
  for_each             = var.agent_principal_ids
  scope                = var.servicebus_namespace_id
  role_definition_name = "Azure Service Bus Data Owner"
  principal_id         = each.value
}

# MCP managed identity -> Service Bus
resource "azurerm_role_assignment" "mcp_servicebus" {
  scope                = var.servicebus_namespace_id
  role_definition_name = "Azure Service Bus Data Owner"
  principal_id         = var.mcp_principal_id
}

data "azurerm_client_config" "current" {}

output "agents_app_id" { value = azuread_application_registration.agents.client_id }
output "agents_app_id_uri" { value = "api://${azuread_application_registration.agents.client_id}" }
output "frontend_app_id" { value = azuread_application_registration.frontend.client_id }
output "agent_access_scope" { value = "api://${azuread_application_registration.agents.client_id}/agent_access" }
