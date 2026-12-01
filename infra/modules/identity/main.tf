variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "tags" { type = map(string) }
variable "agent_principal_ids" { type = map(string) }

# Agent -> what its managed identity may call (infra/agents.yaml, calls).
# Granted exactly: an agent that does not list a service gets no role on it.
variable "agent_calls" {
  type = map(list(string))

  validation {
    condition     = alltrue(flatten([for calls in values(var.agent_calls) : [for c in calls : contains(["openai", "mcp", "content_safety"], c)]]))
    error_message = "agents.yaml calls: each entry must be openai, mcp or content_safety."
  }
  validation {
    # One federated credential per agent that calls MCP, on the agents app:
    # Entra allows 20 per app registration.
    condition     = length([for calls in values(var.agent_calls) : 1 if contains(calls, "mcp")]) <= 20
    error_message = "agents.yaml calls: at most 20 agents may call mcp (20 federated credentials per app registration)."
  }
}
variable "mcp_principal_id" { type = string }
# The memory job's managed identity (container_apps module).
variable "memory_job_principal_id" { type = string }
# The doc ingestion Function's managed identity (doc_ingest module).
variable "doc_ingest_principal_id" { type = string }
# The kill-switch job's managed identity (kill_switch_automation module).
variable "kill_switch_job_principal_id" { type = string }
# Application Insights (core module): local auth is disabled, so its senders
# need Monitoring Metrics Publisher on it.
variable "app_insights_id" { type = string }
variable "openai_account_id" { type = string }
variable "search_service_id" { type = string }
variable "search_index_name" { type = string }
variable "memory_index_name" { type = string }
variable "key_vault_id" { type = string }
# Secrets named in KEY_VAULT_SECRET_POLICY: the only ones MCP may read.
variable "key_vault_secret_names" { type = list(string) }
variable "storage_docs_id" { type = string }
variable "acr_id" { type = string }
variable "servicebus_topic_id" { type = string }
variable "servicebus_subscription_ids" { type = map(string) }
# Supervisor inbox subscription (user requests queued by POST /a2a/tasks).
variable "servicebus_supervisor_inbox_id" { type = string }
# Storage account and table holding asynchronous task state.
variable "state_storage_id" { type = string }
variable "task_table_name" { type = string }
variable "conversation_table_name" { type = string }
variable "feedback_table_name" { type = string }
variable "feedback_container_name" { type = string }
variable "apim_principal_id" { type = string }
variable "frontend_redirect_uris" { type = list(string) }
# Deployed frontend origins (Front Door, static site), added as SPA redirect URIs.
variable "frontend_public_urls" { type = list(string) }
variable "content_safety_id" { type = string }
variable "preauthorize_azure_cli" { type = bool }
# Owners of the Entra objects this module creates (groups and service
# principals; app registration owners are set by infra/access): the operators
# and the CI apply identity. Explicit, so a CI run never makes itself the only
# owner. Object IDs, from env/<stage>/stage.tfvars.
variable "entra_owner_ids" { type = list(string) }

variable "azure_ad_groups" {
  type = map(object({
    display_name = string
    description  = optional(string)
  }))
  default = {}
}

# --- Single App Registration for all agents (ABAC model) ---
# All agents share one app registration. Access control is done via
# custom claims in the token (agent_type, allowed_scopes) evaluated
# at the data layer (AI Search, etc.).

resource "azuread_application_registration" "agents" {
  display_name = "${var.name_prefix}-agents"
  description  = "Shared app registration for all STSS Pilot agents (ABAC)"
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
  # Any user of the tenant can get a token for the agents API: assigning the
  # app to a group needs Entra ID P1, and per-user assignment does not scale
  # (nor reach members of nested team groups). APIM decides who may use the
  # APIs instead (fragment stss-platform-access, root apim_platform_access.tf):
  # a token with an app role (agents, tools, ingestion users), or a user in an
  # agent user group or an environment group (groups claim, transitive).
  app_role_assignment_required = false
  owners                       = var.entra_owner_ids
}

resource "azuread_application_identifier_uri" "agents" {
  application_id = azuread_application_registration.agents.id
  identifier_uri = "api://stss-pilot-agents"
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
  description          = "Marks requests forwarded by the STSS API Management gateway."

  lifecycle {
    ignore_changes = [role_id]
  }
}

resource "azuread_app_role_assignment" "apim_gateway" {
  app_role_id         = azuread_application_app_role.gateway.role_id
  principal_object_id = var.apim_principal_id
  resource_object_id  = azuread_service_principal.agents.object_id
}

# --- Agent app role (-> APIM /openai) ---
# APIM /openai admits only tokens carrying this role (policies/aoai.xml), so
# users reach the LLM only through the agents. Holders: every agent's managed
# identity, and (assigned by infra/access) the GitHub deploy identity and the
# ingestion users.
resource "azuread_application_app_role" "agent" {
  application_id       = azuread_application_registration.agents.id
  role_id              = uuid()
  allowed_member_types = ["Application", "User"]
  value                = "Agent"
  display_name         = "STSS agent"
  description          = "Calls Azure OpenAI through APIM: agent identities, CI ingestion and ingestion operators."

  lifecycle {
    ignore_changes = [role_id]
  }
}

# Only the agents whose calls list openai (infra/agents.yaml).
resource "azuread_app_role_assignment" "agent_role" {
  for_each = { for k, id in var.agent_principal_ids : k => id if contains(lookup(var.agent_calls, k, []), "openai") }

  app_role_id         = azuread_application_app_role.agent.role_id
  principal_object_id = each.value
  resource_object_id  = azuread_service_principal.agents.object_id
}

moved {
  from = azuread_app_role_assignment.specialist_agent
  to   = azuread_app_role_assignment.agent_role
}

# Every service polls the kill switch with a token for the agents app. APIM's
# platform access gate (root apim_platform_access.tf) admits an app token only
# with an app role, so each gets this one: it reads the kill switch, and
# without Agent /openai answers 403. The agents hold it whatever their calls
# list (they fail closed without the state); MCP and the kill-switch job too.
resource "azuread_application_app_role" "kill_switch_reader" {
  application_id       = azuread_application_registration.agents.id
  role_id              = uuid()
  allowed_member_types = ["Application"]
  value                = "KillSwitch.Read"
  display_name         = "STSS kill switch reader"
  description          = "Reads the kill switch state through APIM; no access to /openai or the agents."

  lifecycle {
    ignore_changes = [role_id]
  }
}

resource "azuread_app_role_assignment" "agent_kill_switch_reader" {
  for_each = var.agent_principal_ids

  app_role_id         = azuread_application_app_role.kill_switch_reader.role_id
  principal_object_id = each.value
  resource_object_id  = azuread_service_principal.agents.object_id
}

resource "azuread_app_role_assignment" "mcp_kill_switch_reader" {
  app_role_id         = azuread_application_app_role.kill_switch_reader.role_id
  principal_object_id = var.mcp_principal_id
  resource_object_id  = azuread_service_principal.agents.object_id
}

# The kill-switch job (automatic containment) reads the state to verify the
# kill it engaged. Writing the state is granted in infra/access, not here.
resource "azuread_app_role_assignment" "kill_switch_job_reader" {
  app_role_id         = azuread_application_app_role.kill_switch_reader.role_id
  principal_object_id = var.kill_switch_job_principal_id
  resource_object_id  = azuread_service_principal.agents.object_id
}

# Frontend app registration (for user auth).
resource "azuread_application_registration" "frontend" {
  display_name = "${var.name_prefix}-frontend"
  description  = "Frontend chatbot SPA - STSS Pilot"
}

resource "azuread_service_principal" "frontend" {
  client_id = azuread_application_registration.frontend.client_id
  owners    = var.entra_owner_ids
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
  description                    = "MCP tool server API - STSS Pilot"
  requested_access_token_version = 2
  # OBO tokens carry the user's groups; MCP uses them for document ACLs.
  group_membership_claims = ["SecurityGroup"]
}

resource "azuread_application_identifier_uri" "mcp" {
  application_id = azuread_application_registration.mcp.id
  identifier_uri = "api://stss-pilot-mcp"
}

resource "azuread_service_principal" "mcp" {
  client_id = azuread_application_registration.mcp.client_id
  owners    = var.entra_owner_ids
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
# an MCP token before publishing a bus task; the specialists use that token
# as is (no HTTP task endpoint, no exchange of their own). Only the agents
# whose calls list mcp (infra/agents.yaml; today the supervisor); at most 20
# (validated on agent_calls).
resource "azuread_application_federated_identity_credential" "agent_obo" {
  for_each = { for k, id in var.agent_principal_ids : k => id if contains(lookup(var.agent_calls, k, []), "mcp") }

  application_id = azuread_application_registration.agents.id
  display_name   = "${var.name_prefix}-${each.key}-mi"
  description    = "Managed identity of the ${each.key} agent (OBO client)"
  audiences      = ["api://AzureADTokenExchange"]
  issuer         = "https://login.microsoftonline.com/${data.azurerm_client_config.current.tenant_id}/v2.0"
  subject        = each.value
}

# --- GitHub Actions and people ---
# The GitHub OIDC identities (deploy, plan, apply) and everything people may
# do (group members, app role assignments, data-plane roles for operators) are
# in infra/access, applied by an operator: CI never manages its own
# identities or anyone's access. The Azure AD groups below are only created
# here.

# --- RBAC: Managed identities → Azure resources ---
# No agent or MCP identity has an Azure OpenAI role: they call it only through
# APIM /openai (apim_aoai below), which checks the Agent app role.

# --- MCP tools: direct data access with the MCP identity (no APIM, no keys) ---
# Each grant is scoped to what the tool reads. The tools still apply the
# caller's ACLs (group_ids, KEY_VAULT_SECRET_POLICY); these roles bound what
# even a buggy tool could read.

# ai_search: the documents index only.
resource "azurerm_role_assignment" "mcp_search_index" {
  scope                = "${var.search_service_id}/indexes/${var.search_index_name}"
  role_definition_name = "Search Index Data Reader"
  principal_id         = var.mcp_principal_id
}

# storage_docs: the docs container only.
resource "azurerm_role_assignment" "mcp_storage_docs" {
  scope                = "${var.storage_docs_id}/blobServices/default/containers/hr-docs"
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = var.mcp_principal_id
}

# key_vault: each secret named in KEY_VAULT_SECRET_POLICY, nothing else (no
# vault-wide list or read). A secret must exist before it is added to the policy.
resource "azurerm_role_assignment" "mcp_kv_secret" {
  for_each             = toset(var.key_vault_secret_names)
  scope                = "${var.key_vault_id}/secrets/${each.key}"
  role_definition_name = "Key Vault Secrets User"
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

# The supervisor also receives from its inbox (requests accepted by POST /a2a/tasks).
resource "azurerm_role_assignment" "supervisor_inbox_receive" {
  scope                = var.servicebus_supervisor_inbox_id
  role_definition_name = "Azure Service Bus Data Receiver"
  principal_id         = var.agent_principal_ids["supervisor"]
}

# Supervisor -> the task state table only (submitted / working / completed).
resource "azurerm_role_assignment" "supervisor_task_table" {
  scope                = "${var.state_storage_id}/tableServices/default/tables/${var.task_table_name}"
  role_definition_name = "Storage Table Data Contributor"
  principal_id         = var.agent_principal_ids["supervisor"]
}

# Supervisor -> the conversation history table only (write turns, owner-only
# reads and deletes, the daily purge).
resource "azurerm_role_assignment" "supervisor_conversation_table" {
  scope                = "${var.state_storage_id}/tableServices/default/tables/${var.conversation_table_name}"
  role_definition_name = "Storage Table Data Contributor"
  principal_id         = var.agent_principal_ids["supervisor"]
}

# Supervisor -> the kept answer ratings only (feedback_store.py): one row per
# rating in the feedback table, the turn's record blob in the feedback
# container. The curator adds the envelopes (infra/modules/audit_envelope).
resource "azurerm_role_assignment" "supervisor_feedback_table" {
  scope                = "${var.state_storage_id}/tableServices/default/tables/${var.feedback_table_name}"
  role_definition_name = "Storage Table Data Contributor"
  principal_id         = var.agent_principal_ids["supervisor"]
}

resource "azurerm_role_assignment" "supervisor_feedback_container" {
  scope                = "${var.state_storage_id}/blobServices/default/containers/${var.feedback_container_name}"
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = var.agent_principal_ids["supervisor"]
}

# Supervisor -> the long-term memory index only (filtered retrieval at each
# turn, deletes with the user's history). The memory job builds the items.
# The index is created by operators (`make memory-index`); the role is scoped
# to its name, not the service.
resource "azurerm_role_assignment" "supervisor_memory_index" {
  scope                = "${var.search_service_id}/indexes/${var.memory_index_name}"
  role_definition_name = "Search Index Data Contributor"
  principal_id         = var.agent_principal_ids["supervisor"]
}

# --- Memory job (caj-<prefix>-memory-builder, backend/memory_job) ---
# Builds long-term memory once a day. Only what the build needs: the
# conversation history table (read turns and the opt-in, write the "built"
# marker), the memory index (write items), Content Safety (moderate facts),
# the Agent app role (/openai through APIM, and the kill switch), image pull.
# No Search service role: it cannot create, change or delete indexes.
resource "azurerm_role_assignment" "memory_job_conversation_table" {
  scope                = "${var.state_storage_id}/tableServices/default/tables/${var.conversation_table_name}"
  role_definition_name = "Storage Table Data Contributor"
  principal_id         = var.memory_job_principal_id
}

resource "azurerm_role_assignment" "memory_job_memory_index" {
  scope                = "${var.search_service_id}/indexes/${var.memory_index_name}"
  role_definition_name = "Search Index Data Contributor"
  principal_id         = var.memory_job_principal_id
}

resource "azurerm_role_assignment" "memory_job_content_safety" {
  scope                = var.content_safety_id
  role_definition_name = "Cognitive Services User"
  principal_id         = var.memory_job_principal_id
}

resource "azurerm_role_assignment" "memory_job_acr" {
  scope                = var.acr_id
  role_definition_name = "AcrPull"
  principal_id         = var.memory_job_principal_id
}

resource "azuread_app_role_assignment" "memory_job_agent_role" {
  app_role_id         = azuread_application_app_role.agent.role_id
  principal_object_id = var.memory_job_principal_id
  resource_object_id  = azuread_service_principal.agents.object_id
}

# --- Doc ingestion Function (func-<prefix>-doc-ingest, backend/ingest_docs) ---
# Indexes one blob per Event Grid event. Only what that needs: read the docs
# container (blob and metadata), write the documents index (upsert, find by
# source_blob, delete), the Agent app role (/openai embeddings through APIM,
# and the kill switch). No Search service role: it cannot change the index
# definition (operators: make doc-index, stss_shared.doc_index).
resource "azurerm_role_assignment" "doc_ingest_storage_docs" {
  scope                = "${var.storage_docs_id}/blobServices/default/containers/hr-docs"
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = var.doc_ingest_principal_id
}

resource "azurerm_role_assignment" "doc_ingest_search_index" {
  scope                = "${var.search_service_id}/indexes/${var.search_index_name}"
  role_definition_name = "Search Index Data Contributor"
  principal_id         = var.doc_ingest_principal_id
}

resource "azuread_app_role_assignment" "doc_ingest_agent_role" {
  app_role_id         = azuread_application_app_role.agent.role_id
  principal_object_id = var.doc_ingest_principal_id
  resource_object_id  = azuread_service_principal.agents.object_id
}

# Agent managed identities -> Content Safety (keyless moderation calls).
# Only the agents whose calls list content_safety (infra/agents.yaml; today
# the supervisor). MCP's own role is mcp_content_safety.
resource "azurerm_role_assignment" "agent_content_safety" {
  for_each             = { for k, id in var.agent_principal_ids : k => id if contains(lookup(var.agent_calls, k, []), "content_safety") }
  scope                = var.content_safety_id
  role_definition_name = "Cognitive Services User"
  principal_id         = each.value
}

resource "azurerm_role_assignment" "mcp_content_safety" {
  scope                = var.content_safety_id
  role_definition_name = "Cognitive Services User"
  principal_id         = var.mcp_principal_id
}

# Telemetry senders -> Application Insights. Local auth is disabled there, so
# the exporters sign in with these identities (stss_shared.telemetry for the
# agents, MCP and memory job; APPLICATIONINSIGHTS_AUTHENTICATION_STRING for the
# doc-ingest Function host). The role name says "metrics" but covers all
# telemetry. APIM's logger has its own grant (modules/apim).
locals {
  telemetry_senders = merge(
    { for k, id in var.agent_principal_ids : "agent-${k}" => id },
    {
      mcp        = var.mcp_principal_id
      memory_job = var.memory_job_principal_id
      doc_ingest = var.doc_ingest_principal_id
    },
  )
}

resource "azurerm_role_assignment" "telemetry_publisher" {
  for_each             = local.telemetry_senders
  scope                = var.app_insights_id
  role_definition_name = "Monitoring Metrics Publisher"
  principal_id         = each.value
}

# Agents read no secrets: their only Key Vault access is the task-token keys below.

# --- Task token keys (sealing MCP tokens in Service Bus messages) ---
# One RSA key per agent. The supervisor wraps each task's token key with the
# target specialist's key; only that specialist's identity may unwrap it, so
# topic readers, the portal explorer and the dead-letter queue see ciphertext.
# The supervisor's own key seals the MCP token in its inbox messages (user
# requests queued by POST /a2a/tasks): only the supervisor may unwrap those.
locals {
  specialists = toset([for k in keys(var.agent_principal_ids) : k if k != "supervisor"])
}

# Whoever applies creates the keys (data plane; the vault uses RBAC): Key
# Vault Crypto Officer for the operators and the CI apply identity is granted
# by infra/access, not here.

resource "azurerm_key_vault_key" "task_token" {
  for_each = toset(keys(var.agent_principal_ids))

  name         = "task-token-${each.key}"
  key_vault_id = var.key_vault_id
  key_type     = "RSA"
  key_size     = 3072
  key_opts     = ["wrapKey", "unwrapKey"]

}

# Supervisor: wrap with every specialist's key. (The built-in role also allows
# unwrap; the supervisor already holds the original user token.)
resource "azurerm_role_assignment" "supervisor_task_token" {
  for_each             = local.specialists
  scope                = azurerm_key_vault_key.task_token[each.key].resource_versionless_id
  role_definition_name = "Key Vault Crypto Service Encryption User"
  principal_id         = var.agent_principal_ids["supervisor"]
}

# Each agent: its own key (the supervisor's for its inbox). Same address as
# when only specialists had keys, so existing assignments are kept.
resource "azurerm_role_assignment" "specialist_task_token" {
  for_each             = toset(keys(var.agent_principal_ids))
  scope                = azurerm_key_vault_key.task_token[each.key].resource_versionless_id
  role_definition_name = "Key Vault Crypto Service Encryption User"
  principal_id         = var.agent_principal_ids[each.key]
}

# APIM system managed identity -> Azure OpenAI: the only OpenAI role assignment
# (local auth is disabled). The /openai API policy (aoai.xml) authenticates to
# AOAI with APIM's managed identity.
resource "azurerm_role_assignment" "apim_aoai" {
  scope                = var.openai_account_id
  role_definition_name = "Cognitive Services OpenAI User"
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

# Operators' data-plane roles (ingestion: docs blob and search; deployer: the
# static website) are granted by infra/access.

# --- Azure AD Groups for RBAC ---
# People added to these groups (by infra/access) get the Azure permissions
# assigned below, when they sign in as themselves (az login, the portal).
# GitHub Actions never uses these: CI/CD signs in with its own OIDC
# identities (infra/access/github.tf).

resource "azuread_group" "env" {
  for_each         = var.azure_ad_groups
  display_name     = each.value.display_name
  description      = each.value.description != null ? each.value.description : "Access control group for ${each.key}"
  owners           = var.entra_owner_ids
  security_enabled = true
}

# Assign Contributor on the resource group to each Azure AD group.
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
output "agents_app_id_uri" { value = "api://stss-pilot-agents" }
output "frontend_app_id" { value = azuread_application_registration.frontend.client_id }
output "agent_access_scope" { value = "api://stss-pilot-agents/agent_access" }
output "gateway_app_role" { value = azuread_application_app_role.gateway.value }
output "task_token_keys" {
  value = jsonencode({ for k, key in azurerm_key_vault_key.task_token : k => key.versionless_id })
}
# Agent -> task token key name, for key IDs addressed through APIM /keyvault.
output "task_token_key_names" {
  value = { for k, key in azurerm_key_vault_key.task_token : k => key.name }
}
output "mcp_app_id" { value = azuread_application_registration.mcp.client_id }
output "mcp_app_id_uri" { value = "api://stss-pilot-mcp" }
output "mcp_api_scope" { value = "api://stss-pilot-mcp/tool_access" }

# Read by infra/access (remote state) to assign people and CI identities.
output "access_targets" {
  description = "Entra objects infra/access assigns people and CI identities to."
  value = {
    agents_sp_object_id = azuread_service_principal.agents.object_id
    app_role_ids = {
      user  = azuread_application_app_role.user.role_id
      agent = azuread_application_app_role.agent.role_id
    }
    # App registration IDs (/applications/<object id>), for app owners.
    application_ids = {
      agents   = azuread_application_registration.agents.id
      frontend = azuread_application_registration.frontend.id
      mcp      = azuread_application_registration.mcp.id
    }
    # Team groups created by infra/access are named <prefix>team-<name>.
    group_name_prefix = var.group_name_prefix
    group_ids = {
      agent_users = { for k, g in azuread_group.agent_users : k => g.object_id }
      documents   = { for k, g in azuread_group.documents : k => g.object_id }
      env         = { for k, g in azuread_group.env : k => g.object_id }
    }
  }
}
