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
variable "frontend_storage_id" { type = string }
variable "acr_id" { type = string }
variable "servicebus_topic_id" { type = string }
variable "servicebus_subscription_ids" { type = map(string) }
variable "apim_gateway_url" { type = string }
variable "apim_principal_id" { type = string }
variable "frontend_redirect_uris" { type = list(string) }
# Deployed frontend origins (Front Door, static site), added as SPA redirect URIs.
variable "frontend_public_urls" { type = list(string) }
variable "content_safety_id" { type = string }
variable "preauthorize_azure_cli" { type = bool }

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
  # v2 tokens: `aud` is the client ID and `iss` is .../v2.0 (what auth.py and the
  # APIM policies validate).
  requested_access_token_version = 2
  # Emit the user's security group object IDs: used for AI Search trimming and
  # the delegation policy. Users in >200 groups get an overage claim instead.
  group_membership_claims = ["SecurityGroup"]
}

# Service principals make the apps usable in this tenant: without them users
# cannot sign in to the SPA or get tokens for the APIs.
resource "azuread_service_principal" "agents" {
  client_id = azuread_application_registration.agents.client_id
}

resource "azuread_application_identifier_uri" "agents" {
  application_id = azuread_application_registration.agents.id
  identifier_uri = "api://igm-pilot-agents"
}

# --- Gateway enforcement (APIM -> supervisor) ---
# The supervisor's ingress is public, so it requires a second token proving the
# request came through APIM: APIM's managed identity token for this API, which
# must carry the Gateway app role. Only APIM's identity is assigned the role.
resource "azuread_application_app_role" "gateway" {
  application_id       = azuread_application_registration.agents.id
  role_id              = uuid()
  allowed_member_types = ["Application"]
  value                = "Gateway"
  display_name         = "API gateway"
  description          = "Marks requests forwarded by the IGM API Management gateway."

  lifecycle {
    ignore_changes = [role_id]
  }
}

resource "azuread_app_role_assignment" "apim_gateway" {
  app_role_id         = azuread_application_app_role.gateway.role_id
  principal_object_id = var.apim_principal_id
  resource_object_id  = azuread_service_principal.agents.object_id
}

# --- Agent app role (specialists -> APIM /openai) ---
# Bus tasks carry only an MCP token, so specialists call /openai with their own
# managed identity token for the agents API. The APIM policy (aoai.xml.tpl)
# accepts app-only tokens only with this role.
resource "azuread_application_app_role" "agent" {
  application_id       = azuread_application_registration.agents.id
  role_id              = uuid()
  allowed_member_types = ["Application"]
  value                = "Agent"
  display_name         = "IGM agent"
  description          = "Agent managed identities that call Azure OpenAI through APIM."

  lifecycle {
    ignore_changes = [role_id]
  }
}

resource "azuread_app_role_assignment" "specialist_agent" {
  for_each = { for k, v in var.agent_principal_ids : k => v if k != "supervisor" }

  app_role_id         = azuread_application_app_role.agent.role_id
  principal_object_id = each.value
  resource_object_id  = azuread_service_principal.agents.object_id
}

# Frontend app registration (for user auth).
resource "azuread_application_registration" "frontend" {
  display_name = "${var.name_prefix}-frontend"
  description  = "Frontend chatbot SPA - IGM Pilot"
}

resource "azuread_service_principal" "frontend" {
  client_id = azuread_application_registration.frontend.client_id
}

# MSAL redirects back to window.location.origin after sign-in.
resource "azuread_application_redirect_uris" "frontend_spa" {
  application_id = azuread_application_registration.frontend.id
  type           = "SPA"
  redirect_uris  = distinct(concat(var.frontend_redirect_uris, var.frontend_public_urls))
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

# Pre-authorize the Azure CLI for the agents' scope, so operators and the
# Phase 6 smoke tests can get a user token with `az account get-access-token`.
# Adds little exposure: any tenant user can already get this token through the
# public frontend SPA. The token is still checked by validate-jwt and the
# delegation policy like any other user token.
resource "azuread_application_pre_authorized" "azure_cli" {
  count = var.preauthorize_azure_cli ? 1 : 0

  application_id       = azuread_application_registration.agents.id
  authorized_client_id = "04b07795-8ddb-461a-bbee-02f9e1bf7b46" # Microsoft Azure CLI

  permission_ids = [
    azuread_application_permission_scope.agent_access.scope_id,
  ]
}

# --- MCP server API (OBO target) ---
# Specialists exchange the user's agents token for an MCP-only token (OBO), so
# MCP accepts only tokens minted for it and a leaked agents token cannot be
# replayed against the tools directly.

resource "azuread_application_registration" "mcp" {
  display_name                   = "${var.name_prefix}-mcp"
  description                    = "MCP tool server API - IGM Pilot"
  requested_access_token_version = 2
  # OBO tokens carry the user's groups; MCP uses them for document ACLs.
  group_membership_claims = ["SecurityGroup"]
}

resource "azuread_application_identifier_uri" "mcp" {
  application_id = azuread_application_registration.mcp.id
  identifier_uri = "api://igm-pilot-mcp"
}

resource "azuread_service_principal" "mcp" {
  client_id = azuread_application_registration.mcp.client_id
}

resource "azuread_application_permission_scope" "tool_access" {
  application_id             = azuread_application_registration.mcp.id
  scope_id                   = uuid()
  type                       = "Admin"
  value                      = "tool_access"
  user_consent_description   = "Allows agents to call MCP tools on behalf of the signed-in user."
  user_consent_display_name  = "Access MCP tools"
  admin_consent_description  = "Allows agents to call MCP tools on behalf of the signed-in user."
  admin_consent_display_name = "Access MCP tools"

  lifecycle {
    ignore_changes = [scope_id]
  }
}

# Pre-authorize the agents app as an OBO client of the MCP API (no consent prompt).
resource "azuread_application_pre_authorized" "agents_mcp" {
  application_id       = azuread_application_registration.mcp.id
  authorized_client_id = azuread_application_registration.agents.client_id

  permission_ids = [
    azuread_application_permission_scope.tool_access.scope_id,
  ]
}

# Federated identity credentials: agent managed identities sign in as the agents
# app (OBO client) without a secret. The supervisor exchanges the user token for
# an MCP token before publishing a bus task; the specialists still do OBO on
# their HTTP A2A endpoints.
resource "azuread_application_federated_identity_credential" "agent_obo" {
  for_each = var.agent_principal_ids

  application_id = azuread_application_registration.agents.id
  display_name   = "${var.name_prefix}-${each.key}-mi"
  description    = "Managed identity of the ${each.key} agent (OBO client)"
  audiences      = ["api://AzureADTokenExchange"]
  issuer         = "https://login.microsoftonline.com/${data.azurerm_client_config.current.tenant_id}/v2.0"
  subject        = each.value
}

# --- GitHub Actions Authentication ---
# OIDC (workload identity federation) deploy identity: see github.tf.
# Azure AD groups (defined below) grant RBAC roles to people.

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

# Agent managed identities -> Service Bus (least privilege).
# Each agent may send to the agent-tasks topic (supervisor: requests,
# specialists: replies) and receive only from its own subscription.
# MCP does not use Service Bus and gets no role.
resource "azurerm_role_assignment" "agent_servicebus_send" {
  for_each             = var.agent_principal_ids
  scope                = var.servicebus_topic_id
  role_definition_name = "Azure Service Bus Data Sender"
  principal_id         = each.value
}

resource "azurerm_role_assignment" "agent_servicebus_receive" {
  for_each             = var.agent_principal_ids
  scope                = var.servicebus_subscription_ids[each.key]
  role_definition_name = "Azure Service Bus Data Receiver"
  principal_id         = each.value
}

# Agent + MCP managed identities -> Content Safety (keyless moderation calls)
resource "azurerm_role_assignment" "agent_content_safety" {
  for_each             = var.agent_principal_ids
  scope                = var.content_safety_id
  role_definition_name = "Cognitive Services User"
  principal_id         = each.value
}

resource "azurerm_role_assignment" "mcp_content_safety" {
  scope                = var.content_safety_id
  role_definition_name = "Cognitive Services User"
  principal_id         = var.mcp_principal_id
}

# Agent managed identities -> Key Vault (Key Vault Secrets User)
resource "azurerm_role_assignment" "agent_kv" {
  for_each             = var.agent_principal_ids
  scope                = var.key_vault_id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = each.value
}

# --- Task token keys (sealing MCP tokens in Service Bus messages) ---
# One RSA key per specialist. The supervisor wraps each task's token key with the
# target specialist's key; only that specialist's identity may unwrap it, so
# topic readers, the portal explorer and the dead-letter queue see ciphertext.
locals {
  specialists = toset([for k in keys(var.agent_principal_ids) : k if k != "supervisor"])
}

# The deployer creates the keys (data plane; the vault uses RBAC).
resource "azurerm_role_assignment" "deployer_kv_crypto" {
  scope                = var.key_vault_id
  role_definition_name = "Key Vault Crypto Officer"
  principal_id         = data.azurerm_client_config.current.object_id
}

resource "azurerm_key_vault_key" "task_token" {
  for_each = local.specialists

  name         = "task-token-${each.key}"
  key_vault_id = var.key_vault_id
  key_type     = "RSA"
  key_size     = 3072
  key_opts     = ["wrapKey", "unwrapKey"]

  depends_on = [azurerm_role_assignment.deployer_kv_crypto]
}

# Supervisor: wrap with every specialist's key. (The built-in role also allows
# unwrap; the supervisor already holds the original user token.)
resource "azurerm_role_assignment" "supervisor_task_token" {
  for_each             = local.specialists
  scope                = azurerm_key_vault_key.task_token[each.key].resource_versionless_id
  role_definition_name = "Key Vault Crypto Service Encryption User"
  principal_id         = var.agent_principal_ids["supervisor"]
}

# Each specialist: its own key only.
resource "azurerm_role_assignment" "specialist_task_token" {
  for_each             = local.specialists
  scope                = azurerm_key_vault_key.task_token[each.key].resource_versionless_id
  role_definition_name = "Key Vault Crypto Service Encryption User"
  principal_id         = var.agent_principal_ids[each.key]
}

# Ingestion runs as the current user (`make ingest`): it uploads the sample
# documents to the docs container, so it needs write access, not just read.
resource "azurerm_role_assignment" "ingestion_storage" {
  scope                = var.storage_docs_id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = data.azurerm_client_config.current.object_id
}

# Ingestion with Entra auth (no SEARCH_API_KEY): create/update the index...
resource "azurerm_role_assignment" "ingestion_search_service" {
  scope                = var.search_service_id
  role_definition_name = "Search Service Contributor"
  principal_id         = data.azurerm_client_config.current.object_id
}

# ...and upload documents to it (Phase 6.10 reads the document count).
resource "azurerm_role_assignment" "ingestion_search_data" {
  scope                = var.search_service_id
  role_definition_name = "Search Index Data Contributor"
  principal_id         = data.azurerm_client_config.current.object_id
}

# Deployer -> frontend static website ($web), for `make deploy-frontend`.
resource "azurerm_role_assignment" "deployer_frontend_storage" {
  scope                = var.frontend_storage_id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = data.azurerm_client_config.current.object_id
}

# APIM system managed identity -> Azure OpenAI. The /openai API policy
# (aoai.xml) authenticates to AOAI with APIM's managed identity.
resource "azurerm_role_assignment" "apim_aoai" {
  scope                = var.openai_account_id
  role_definition_name = "Cognitive Services OpenAI User"
  principal_id         = var.apim_principal_id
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

# Agent managed identities -> ACR (AcrPull for container image pulls)
resource "azurerm_role_assignment" "agent_acr" {
  for_each             = var.agent_principal_ids
  scope                = var.acr_id
  role_definition_name = "AcrPull"
  principal_id         = each.value
}

# MCP managed identity -> ACR (AcrPull for container image pulls)
resource "azurerm_role_assignment" "mcp_acr" {
  scope                = var.acr_id
  role_definition_name = "AcrPull"
  principal_id         = var.mcp_principal_id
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
output "gateway_app_role" { value = azuread_application_app_role.gateway.value }
output "task_token_keys" {
  value = jsonencode({ for k, key in azurerm_key_vault_key.task_token : k => key.versionless_id })
}
output "mcp_app_id" { value = azuread_application_registration.mcp.client_id }
output "mcp_app_id_uri" { value = "api://igm-pilot-mcp" }
output "mcp_api_scope" { value = "api://igm-pilot-mcp/tool_access" }
