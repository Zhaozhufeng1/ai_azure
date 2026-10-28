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
variable "apim_principal_id" { type = string }
variable "frontend_redirect_uris" { type = list(string) }

variable "azure_ad_groups" {
  type = map(object({
    display_name = string
    description  = optional(string)
    members      = optional(list(string))
  }))
  default = {}
}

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
  identifier_uri = "api://igm-pilot-agents"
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

# --- GitHub Actions Authentication ---
# This project uses Azure CLI device code login in GitHub Actions.
# Each team member authenticates with their own Azure AD user account,
# so Azure RBAC is evaluated per-user.
#
# Workflow step:
#   - uses: azure/login@v2
#     with:
#       auth-type: DEVICE_CODE
#       tenant-id: <tenant-id>
#
# The workflow prints a device code. The user opens
# https://microsoft.com/devicelogin, enters the code, and
# authenticates with their own Azure identity.
#
# Azure AD groups (defined below) are used to assign RBAC roles
# to users. Add users to the appropriate group to grant them
# the permissions they need.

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

# MCP managed identity -> Service Bus
resource "azurerm_role_assignment" "mcp_servicebus" {
  scope                = var.servicebus_namespace_id
  role_definition_name = "Azure Service Bus Data Owner"
  principal_id         = var.mcp_principal_id
}

# Agent managed identities -> Key Vault (Key Vault Secrets User)
resource "azurerm_role_assignment" "agent_kv" {
  for_each             = var.agent_principal_ids
  scope                = var.key_vault_id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = each.value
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

# APIM system managed identity -> AI Search (Search Index Data Reader)
resource "azurerm_role_assignment" "apim_search" {
  scope                = var.search_service_id
  role_definition_name = "Search Index Data Reader"
  principal_id         = var.apim_principal_id
}

# APIM system managed identity -> Key Vault (Key Vault Secrets User)
resource "azurerm_role_assignment" "apim_kv" {
  scope                = var.key_vault_id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = var.apim_principal_id
}

# APIM system managed identity -> Storage Blob Data Reader
resource "azurerm_role_assignment" "apim_storage_docs" {
  scope                = var.storage_docs_id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = var.apim_principal_id
}

# --- Azure AD Groups for RBAC ---
# Users added to these groups get Azure permissions assigned below.
# When a team member runs the GitHub Actions workflow with device code login,
# their Azure AD user identity is used, and Azure RBAC is evaluated against
# their user account (or the groups they belong to).

resource "azuread_group" "env" {
  for_each         = var.azure_ad_groups
  display_name     = each.value.display_name
  description      = each.value.description != null ? each.value.description : "Access control group for ${each.key}"
  owners           = [data.azurerm_client_config.current.object_id]
  members          = each.value.members != null ? each.value.members : []
  security_enabled = true
}

# Assign Contributor on the resource group to each Azure AD group.
# Members of these groups will have Contributor permissions when they
# authenticate via device code login in GitHub Actions.
resource "azurerm_role_assignment" "env_group" {
  for_each = {
    for key, group in azuread_group.env : key => group
    if var.resource_group_name != ""
  }

  scope                = "/subscriptions/${data.azurerm_client_config.current.subscription_id}/resourceGroups/${var.resource_group_name}"
  role_definition_name = "Contributor"
  principal_id         = each.value.id
}

data "azurerm_client_config" "current" {}

output "agents_app_id" { value = azuread_application_registration.agents.client_id }
output "agents_app_id_uri" { value = "api://igm-pilot-agents" }
output "frontend_app_id" { value = azuread_application_registration.frontend.client_id }
output "agent_access_scope" { value = "api://igm-pilot-agents/agent_access" }
