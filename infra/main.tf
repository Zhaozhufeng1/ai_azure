# Root composition for the IGM Pilot 1 environment.
# Deploys into an existing resource group where the operator is Owner,
# so that role assignments for managed identities can be created in-scope.

data "azurerm_resource_group" "rg" {
  name = var.resource_group_name
}

locals {
  name_prefix = var.name_prefix
  # Who may use each specialist: its Terraform-managed user group, unless
  # var.delegation_policy overrides it.
  delegation_policy = var.delegation_policy != "" ? var.delegation_policy : jsonencode({
    for agent, group_id in module.identity.agent_user_group_ids : agent => [group_id]
  })
  # The agent registry: every agent, defined once (fields and checks in the
  # file; backend/tests/test_agent_registry.py checks it too).
  registry = yamldecode(file("${path.module}/agents.yaml"))
  # Container apps with their own identity: the supervisor and the specialists
  # (the MCP tool server has its own app in modules/container_apps).
  agent_names = sort([for name, a in local.registry : name if contains(["supervisor", "specialist"], a.kind)])
  specialists = sort([for name, a in local.registry : name if a.kind == "specialist"])
  tools       = sort([for name, a in local.registry : name if a.kind == "tool"])
  # AGENT_LABEL_POLICY (igm_shared/labels.py), keyed by label_as or the name.
  agent_label_policy = jsonencode({
    for name, a in local.registry : try(a.label_as, name) => a.labels if can(a.labels)
  })
  # AGENT_REGISTRY (igm_shared/registry.py): what the agents need at runtime.
  agent_registry = jsonencode({
    for name, a in local.registry : name => merge(
      { kind = a.kind, display_name = a.display_name, description = a.description, owner = a.owner },
      can(a.route) ? { route = trimspace(a.route) } : {},
      try(a.route_fallback, false) ? { route_fallback = true } : {},
    )
  })
  # The registry as GET /governance/agents shows it (modules/kill_switch):
  # who each agent is and who owns it, plus its label policy and user group.
  # Router hints stay internal.
  agent_catalog = jsonencode({
    for name, a in local.registry : name => merge(
      { kind = a.kind, display_name = a.display_name, description = a.description, owner = a.owner },
      can(a.labels) ? { labels = a.labels } : {},
      can(a.user_group) ? { user_group = a.user_group.display_name } : {},
    )
  })
  # One Entra user group per specialist (modules/identity).
  agent_user_groups = { for name in local.specialists : name => local.registry[name].user_group }
  # What each agent's managed identity may call (modules/identity grants
  # exactly these): openai, mcp, content_safety.
  agent_calls = { for name in local.agent_names : name => try(local.registry[name].calls, []) }
  # Image per agent container app (CD sets the variables).
  agent_images = {
    supervisor = var.supervisor_image
    research   = var.research_image
    hr         = var.hr_image
  }
}

# The registry's rules Terraform relies on; a broken file fails the plan.
check "agent_registry" {
  assert {
    condition     = alltrue([for a in values(local.registry) : contains(["supervisor", "specialist", "tool"], a.kind)])
    error_message = "infra/agents.yaml: kind must be supervisor, specialist or tool."
  }
  assert {
    condition     = length([for a in values(local.registry) : a if a.kind == "supervisor"]) == 1
    error_message = "infra/agents.yaml: exactly one agent must have kind supervisor."
  }
  assert {
    condition     = alltrue([for name in local.specialists : can(local.registry[name].labels) && can(local.registry[name].route) && can(local.registry[name].user_group)])
    error_message = "infra/agents.yaml: every specialist needs labels, route and user_group."
  }
  assert {
    condition     = alltrue([for name in local.agent_names : contains(keys(local.agent_images), name)])
    error_message = "infra/agents.yaml: every supervisor/specialist needs an image in local.agent_images (infra/main.tf)."
  }
  assert {
    condition     = alltrue([for name, a in local.registry : !can(a.calls) if a.kind == "tool"])
    error_message = "infra/agents.yaml: a tool has no calls (its identity's roles are in modules/identity, scoped to what each tool reads)."
  }
}

module "core" {
  source              = "./modules/core"
  name_prefix         = local.name_prefix
  location            = var.location
  resource_group_name = data.azurerm_resource_group.rg.name
  tags                = var.tags
}

module "search" {
  source              = "./modules/search"
  name_prefix         = local.name_prefix
  location            = var.location
  resource_group_name = data.azurerm_resource_group.rg.name
  tags                = var.tags
}

module "ai" {
  source                = "./modules/ai"
  name_prefix           = local.name_prefix
  location              = var.location
  resource_group_name   = data.azurerm_resource_group.rg.name
  aoai_chat_model       = var.aoai_chat_model
  aoai_chat_version     = var.aoai_chat_model_version
  aoai_fallback_model   = var.aoai_fallback_model
  aoai_fallback_version = var.aoai_fallback_model_version
  aoai_eval_model       = var.aoai_eval_model
  aoai_eval_version     = var.aoai_eval_model_version
  aoai_embedding_model  = var.aoai_embedding_model
  aoai_eval_deployment  = var.aoai_eval_deployment
  aoai_eval_capacity    = var.aoai_eval_capacity
  # Phoenix's default model; falls back to the eval deployment (APIM).
  aoai_phoenix_deployment = var.aoai_phoenix_deployment
  aoai_phoenix_model      = var.aoai_phoenix_model
  aoai_phoenix_version    = var.aoai_phoenix_model_version
  aoai_phoenix_capacity   = var.aoai_phoenix_capacity
  tags                    = var.tags
}

module "apim" {
  source                         = "./modules/apim"
  name_prefix                    = local.name_prefix
  location                       = var.location
  resource_group_name            = data.azurerm_resource_group.rg.name
  aoai_endpoint                  = module.ai.openai_endpoint
  app_insights_id                = module.core.app_insights_id
  app_insights_connection_string = module.core.app_insights_connection_string
  tenant_id                      = var.tenant_id
  agents_app_client_id           = module.identity.agents_app_id
  kill_switch_fragment           = module.kill_switch.fragment_name
  # Phoenix's managed identity may call /openai with its Azure OpenAI token.
  phoenix_principal_id = local.phoenix_llm ? module.phoenix[0].principal_id : ""
  eval_deployment      = module.ai.eval_deployment
  # Phoenix's default deployment; APIM falls back to eval_deployment.
  phoenix_deployment = module.ai.phoenix_deployment
  tags               = var.tags
}

module "network" {
  source              = "./modules/network"
  name_prefix         = local.name_prefix
  location            = var.location
  resource_group_name = data.azurerm_resource_group.rg.name
  tags                = var.tags
  openai_account_id   = module.ai.openai_account_id
  search_service_id   = module.search.search_service_id
  key_vault_id        = module.core.key_vault_id
  storage_docs_id     = module.core.storage_docs_id
  acr_id              = module.core.acr_id
  log_analytics_id    = module.core.log_analytics_id
}

module "messaging" {
  source              = "./modules/messaging"
  name_prefix         = local.name_prefix
  location            = var.location
  resource_group_name = data.azurerm_resource_group.rg.name
  specialists         = local.specialists
  tags                = var.tags
}

module "container_apps" {
  source              = "./modules/container_apps"
  name_prefix         = local.name_prefix
  location            = var.location
  resource_group_name = data.azurerm_resource_group.rg.name
  log_analytics_id    = module.core.log_analytics_id
  agents              = local.agent_names
  agent_images        = local.agent_images
  mcp_image           = var.mcp_image
  memory_job_image    = var.memory_job_image
  memory_job_schedule = var.memory_job_schedule
  apim_base_url       = module.apim.gateway_url
  # Outbound HTTP goes through APIM facades (apim_outbound.tf), not the services.
  search_endpoint                      = "${module.apim.gateway_url}/search"
  search_index_name                    = var.search_index_name
  memory_index_name                    = var.memory_index_name
  context_short_memory_tokens          = var.context_short_memory_tokens
  context_long_memory_tokens           = var.context_long_memory_tokens
  chat_deployment                      = module.ai.chat_deployment
  chat_fallback_deployment             = module.ai.fallback_deployment
  embedding_deployment                 = var.aoai_embedding_model
  aoai_api_version                     = var.aoai_api_version
  foundry_project_endpoint             = replace(module.web_search.project_endpoint, "/^https://[^/]+/", "${module.apim.gateway_url}/foundry/")
  bing_connection_id                   = module.web_search.bing_connection_id
  web_search_agent_model               = module.web_search.model_deployment
  app_insights_connection_string       = module.core.app_insights_connection_string
  key_vault_url                        = "${module.apim.gateway_url}/keyvault"
  content_safety_endpoint              = "${module.apim.gateway_url}/content-safety"
  storage_docs_endpoint                = "${module.apim.gateway_url}/blob"
  agents_app_client_id                 = module.identity.agents_app_id
  mcp_app_client_id                    = module.identity.mcp_app_id
  mcp_app_id_uri                       = module.identity.mcp_app_id_uri
  mcp_api_scope                        = module.identity.mcp_api_scope
  gateway_app_role                     = module.identity.gateway_app_role
  servicebus_fully_qualified_namespace = module.messaging.servicebus_fully_qualified_namespace
  servicebus_topic_name                = module.messaging.servicebus_topic_name
  delegation_policy                    = local.delegation_policy
  key_vault_secret_policy              = var.key_vault_secret_policy
  outbound_terms_secret                = var.outbound_terms_secret
  task_token_keys = jsonencode({
    for agent, key in module.identity.task_token_key_names : agent => "${module.apim.gateway_url}/keyvault/keys/${key}"
  })
  vnet_id                       = module.network.vnet_id
  subnet_container_apps_id      = module.network.subnet_container_apps_id
  kill_switch_state_url         = "${module.apim.gateway_url}/governance/kill-switch"
  mcp_server_url                = "${module.apim.gateway_url}/mcp"
  task_store_endpoint           = "${module.apim.gateway_url}/tables"
  task_store_table              = module.core.task_table_name
  conversation_store_table      = module.core.conversation_table_name
  feedback_store_table          = module.core.feedback_table_name
  feedback_blob_endpoint        = "${module.apim.gateway_url}/feedback-blob"
  feedback_container            = module.core.feedback_container_name
  document_group_sensitivity    = module.identity.document_group_sensitivity
  agent_label_policy            = local.agent_label_policy
  agent_registry                = local.agent_registry
  supervisor_inbox_subscription = module.messaging.servicebus_supervisor_inbox_name
  # Agent workflow traces to the eval platform (off until phoenix_export_enabled).
  phoenix_url            = local.phoenix_url
  phoenix_api_key_secret = local.phoenix_api_key_secret
  phoenix_project_name   = var.phoenix_project_name
  key_vault_id           = module.core.key_vault_id
  key_vault_uri          = module.core.key_vault_url
  tags                   = var.tags
}

# Event-driven document ingestion (backend/ingest_docs): blob events of the
# docs container -> Event Grid -> a Flex Consumption Function -> the documents
# index. Separate from ingest_local.py (operators) and the memory job.
module "doc_ingest" {
  source                         = "./modules/doc_ingest"
  name_prefix                    = local.name_prefix
  location                       = var.location
  resource_group_name            = data.azurerm_resource_group.rg.name
  tags                           = var.tags
  storage_docs_id                = module.core.storage_docs_id
  docs_container_name            = "hr-docs"
  app_insights_connection_string = module.core.app_insights_connection_string
  apim_base_url                  = module.apim.gateway_url
  search_index_name              = var.search_index_name
  embedding_deployment           = var.aoai_embedding_model
  aoai_api_version               = var.aoai_api_version
  kill_switch_state_url          = "${module.apim.gateway_url}/governance/kill-switch"
  maximum_instance_count         = var.doc_ingest_max_instances
  events_enabled                 = var.doc_ingest_events_enabled
  blob_suffixes                  = var.doc_ingest_blob_suffixes
}

# User-facing agent API in APIM, created after container_apps so we know the
# ACA domain. Only the supervisor is exposed to users, and it only accepts and
# queues requests: every agent receives its work from Service Bus. Outbound
# HTTP from the agents and MCP goes through the facades in apim_outbound.tf.
locals {
  aca_domain = module.container_apps.aca_env_default_domain
  agent_urls = {
    supervisor = "https://ca-${var.name_prefix}-supervisor.${local.aca_domain}"
  }
}

resource "azurerm_api_management_api" "agent_facade" {
  for_each = local.agent_urls

  name                = each.key
  resource_group_name = data.azurerm_resource_group.rg.name
  api_management_name = module.apim.apim_name
  revision            = "1"
  display_name        = "IGM Supervisor"
  path                = each.key
  protocols           = ["https"]
  # Browser clients cannot keep a subscription key secret; the user's Entra
  # token (validate-jwt in agent.xml) is the gate for this API.
  subscription_required = false

  service_url = each.value
}

# One wildcard operation per (API, HTTP method). The gateway does not match
# method "*" (requests fail with 404 OperationNotFound), so each verb needs its
# own operation; url_template "/*" matches any path depth.
locals {
  agent_facade_methods = ["GET", "POST", "PUT", "PATCH", "DELETE"]
  agent_facade_operations = {
    for pair in setproduct(keys(local.agent_urls), local.agent_facade_methods) :
    "${pair[0]}-${lower(pair[1])}" => { api = pair[0], method = pair[1] }
  }
}

resource "azurerm_api_management_api_operation" "agent_facade_catch_all" {
  for_each = local.agent_facade_operations

  api_name            = azurerm_api_management_api.agent_facade[each.value.api].name
  api_management_name = module.apim.apim_name
  resource_group_name = data.azurerm_resource_group.rg.name
  operation_id        = "catch-all-${lower(each.value.method)}"
  display_name        = "Catch All ${each.value.method}"
  method              = each.value.method
  url_template        = "/*"
  description         = "Forwards all ${each.value.method} requests to ${each.value.api}."
}

resource "azurerm_api_management_api_policy" "agent_facade" {
  for_each = local.agent_urls

  api_name            = azurerm_api_management_api.agent_facade[each.key].name
  api_management_name = module.apim.apim_name
  resource_group_name = data.azurerm_resource_group.rg.name
  xml_content = templatefile("${path.module}/modules/apim/policies/agent.xml", {
    kill_switch_fragment     = module.kill_switch.fragment_name
    platform_access_fragment = azurerm_api_management_policy_fragment.platform_access.name
  })

  # The policy references the {{agents-app-client-id}} named value.
  depends_on = [module.apim]
}

# Release each agent facade API to make it online.
resource "azurerm_api_management_api_release" "agent_facade" {
  for_each = local.agent_urls

  name   = "release-${each.key}-${var.name_prefix}"
  api_id = azurerm_api_management_api.agent_facade[each.key].id
}

# Web search for the MCP web_search tool: a Foundry agent with Grounding with
# Bing Search (the Bing Search v7 API it replaces was retired in 2025).
module "web_search" {
  source            = "./modules/web_search"
  name_prefix       = local.name_prefix
  location          = var.location
  subscription_id   = var.subscription_id
  resource_group_id = data.azurerm_resource_group.rg.id
  mcp_principal_id  = module.container_apps.mcp_identity_principal_id
  model_name        = var.web_search_model
  model_version     = var.web_search_model_version
  model_capacity    = var.web_search_model_capacity
  tags              = var.tags
}

module "identity" {
  source                  = "./modules/identity"
  name_prefix             = local.name_prefix
  location                = var.location
  resource_group_name     = data.azurerm_resource_group.rg.name
  tags                    = var.tags
  agent_principal_ids     = module.container_apps.agent_identity_ids
  mcp_principal_id        = module.container_apps.mcp_identity_principal_id
  memory_job_principal_id = module.container_apps.memory_job_principal_id
  doc_ingest_principal_id = module.doc_ingest.principal_id
  app_insights_id         = module.core.app_insights_id
  openai_account_id       = module.ai.openai_account_id
  search_service_id       = module.search.search_service_id
  search_index_name       = var.search_index_name
  memory_index_name       = var.memory_index_name
  key_vault_id            = module.core.key_vault_id
  # The key_vault tool's secrets, and the outbound check's term list.
  key_vault_secret_names = concat(
    keys(jsondecode(var.key_vault_secret_policy)),
    var.outbound_terms_secret != "" ? [var.outbound_terms_secret] : [],
  )
  storage_docs_id                = module.core.storage_docs_id
  frontend_storage_id            = module.core.frontend_storage_id
  acr_id                         = module.core.acr_id
  servicebus_topic_id            = module.messaging.servicebus_topic_id
  servicebus_subscription_ids    = module.messaging.servicebus_subscription_ids
  servicebus_supervisor_inbox_id = module.messaging.servicebus_supervisor_inbox_id
  state_storage_id               = module.core.state_storage_id
  task_table_name                = module.core.task_table_name
  conversation_table_name        = module.core.conversation_table_name
  feedback_table_name            = module.core.feedback_table_name
  feedback_container_name        = module.core.feedback_container_name
  apim_gateway_url               = module.apim.gateway_url
  apim_principal_id              = module.apim.apim_principal_id
  frontend_redirect_uris         = var.frontend_redirect_uris
  frontend_public_urls = [
    module.waf.frontdoor_endpoint,
    trimsuffix(module.core.frontend_storage_primary_web_endpoint, "/"),
  ]
  content_safety_id      = module.core.content_safety_id
  azure_ad_groups        = var.azure_ad_groups
  document_groups        = var.document_groups
  agent_user_groups      = local.agent_user_groups
  agent_calls            = local.agent_calls
  group_name_prefix      = var.group_name_prefix
  preauthorize_azure_cli = var.preauthorize_azure_cli
  # Members, user assignments and the GitHub identities: infra/access.
  entra_owner_ids = var.entra_owner_ids
  # The kill-switch job's identity (KillSwitch.Read for --verify).
  kill_switch_job_principal_id = module.kill_switch_automation.job_principal_id
}

module "cost" {
  source                = "./modules/cost"
  name_prefix           = local.name_prefix
  resource_group_id     = data.azurerm_resource_group.rg.id
  subscription_id       = var.subscription_id
  contact_emails        = var.cost_alert_emails
  monthly_budget_amount = var.monthly_budget_amount
}

module "monitoring" {
  source                                = "./modules/monitoring"
  name_prefix                           = local.name_prefix
  location                              = var.location
  resource_group_name                   = data.azurerm_resource_group.rg.name
  tags                                  = var.tags
  app_insights_id                       = module.core.app_insights_id
  app_insights_connection_string        = module.core.app_insights_connection_string
  log_analytics_id                      = module.core.log_analytics_id
  apim_id                               = module.apim.apim_id
  aca_environment_id                    = module.container_apps.aca_environment_id
  openai_account_id                     = module.ai.openai_account_id
  search_service_id                     = module.search.search_service_id
  content_safety_id                     = module.core.content_safety_id
  acr_id                                = module.core.acr_id
  key_vault_id                          = module.core.key_vault_id
  storage_docs_id                       = module.core.storage_docs_id
  frontend_storage_id                   = module.core.frontend_storage_id
  frontdoor_profile_id                  = module.waf.frontdoor_profile_id
  frontend_storage_primary_web_endpoint = module.core.frontend_storage_primary_web_endpoint
  # APIM's built-in gateway status endpoint (no API is mounted at /healthz).
  apim_gateway_health_url   = "${module.apim.gateway_url}/internal-status-0123456789abcdef"
  contact_emails            = var.cost_alert_emails
  servicebus_namespace_id   = module.messaging.servicebus_namespace_id
  llm_token_budget_per_hour = var.llm_token_budget_per_hour
}

# Kill switch (Mode 1): APIM named values, policy fragment, governance API and
# Sentinel rules. Engage / release with `python -m igm_kill_switch`.
module "kill_switch" {
  source                = "./modules/kill_switch"
  name_prefix           = local.name_prefix
  resource_group_name   = data.azurerm_resource_group.rg.name
  apim_name             = module.apim.apim_name
  apim_id               = module.apim.apim_id
  apim_gateway_url      = module.apim.gateway_url
  sentinel_workspace_id = module.monitoring.sentinel_workspace_id
  agent_catalog         = local.agent_catalog
  # The platform access gate, included by both governance policies.
  platform_access_fragment = azurerm_api_management_policy_fragment.platform_access.name
  agent_client_ids = merge(
    module.container_apps.agent_identity_client_ids,
    { mcp = module.container_apps.mcp_identity_client_id },
    local.phoenix_llm ? { phoenix = module.phoenix[0].client_id } : {},
  )
}

# Automatic containment: Sentinel incident -> playbook -> kill-switch job
# (python -m igm_kill_switch engage ...). Roles in infra/access; the automation
# rule only with kill_switch_automation_enabled (after make access-apply).
module "kill_switch_automation" {
  source                       = "./modules/kill_switch_automation"
  name_prefix                  = local.name_prefix
  location                     = var.location
  resource_group_name          = data.azurerm_resource_group.rg.name
  subscription_id              = var.subscription_id
  tags                         = var.tags
  aca_environment_id           = module.container_apps.aca_environment_id
  acr_id                       = module.core.acr_id
  acr_login_server             = module.core.acr_login_server
  image                        = var.kill_switch_job_image
  apim_name                    = module.apim.apim_name
  apim_gateway_url             = module.apim.gateway_url
  sentinel_workspace_id        = module.monitoring.sentinel_workspace_id
  enabled                      = var.kill_switch_automation_enabled
  web_egress_min_blocks        = var.kill_switch_auto_web_egress_min_blocks
  web_egress_min_users         = var.kill_switch_auto_web_egress_min_users
  max_automatic_kills_per_hour = var.kill_switch_auto_max_per_hour
  approval_required            = var.kill_switch_auto_approval
  approvers                    = var.kill_switch_approvers
  approval_timeout             = var.kill_switch_approval_timeout
}

# Unified Audit Envelope: one stored record per conversation turn
# (custom table, ingestion rule, curator job, workspace functions).
module "audit_envelope" {
  source                       = "./modules/audit_envelope"
  name_prefix                  = local.name_prefix
  location                     = var.location
  resource_group_name          = data.azurerm_resource_group.rg.name
  subscription_id              = var.subscription_id
  tags                         = var.tags
  log_analytics_id             = module.core.log_analytics_id
  log_analytics_workspace_guid = module.core.log_analytics_workspace_guid
  aca_environment_id           = module.container_apps.aca_environment_id
  container_apps               = concat(local.agent_names, local.tools)
  acr_id                       = module.core.acr_id
  acr_login_server             = module.core.acr_login_server
  openai_account_id            = module.ai.openai_account_id
  # Rated turns: the curator copies their envelopes into the rating records.
  state_storage_id        = module.core.state_storage_id
  state_table_endpoint    = module.core.state_table_endpoint
  state_blob_endpoint     = module.core.state_blob_endpoint
  feedback_table_name     = module.core.feedback_table_name
  feedback_container_name = module.core.feedback_container_name
  # Turn links to Phoenix traces; ratings copied to Phoenix (curator step 7).
  phoenix_url            = local.phoenix_url
  phoenix_public_url     = local.phoenix_public_url
  phoenix_api_key_secret = local.phoenix_api_key_secret
  key_vault_id           = module.core.key_vault_id
  key_vault_uri          = module.core.key_vault_url
  # Its diagnostic settings target the container apps by name.
  depends_on = [module.container_apps]
}

module "waf" {
  source              = "./modules/waf"
  name_prefix         = local.name_prefix
  location            = var.location
  resource_group_name = data.azurerm_resource_group.rg.name
  apim_gateway_url    = module.apim.gateway_url
  frontend_web_host   = trimsuffix(replace(module.core.frontend_storage_primary_web_endpoint, "https://", ""), "/")
  log_analytics_id    = module.core.log_analytics_id
  # Phoenix's endpoint under the same WAF policy.
  extra_waf_domain_ids = var.phoenix_enabled ? [module.phoenix[0].frontdoor_endpoint_id] : []
  tags                 = var.tags
}

# Eval platform: Arize Phoenix with its own store of agent workflow traces
# (redacted, kept forever), Entra sign-in, and the evals workbook. Two steps:
# phoenix_enabled deploys it; after `make phoenix-ingest-key` stored the
# agents' key in Key Vault, phoenix_export_enabled turns the export on.
locals {
  # Inside the environment (the agents' exporter, the curator's API calls)...
  phoenix_url = var.phoenix_enabled ? module.phoenix[0].internal_url : ""
  # ...and what people open (Front Door): links in KQL, ratings, outputs.
  phoenix_public_url = var.phoenix_enabled ? module.phoenix[0].url : ""
  # The Key Vault secret `make phoenix-ingest-key` writes.
  phoenix_api_key_secret = var.phoenix_enabled && var.phoenix_export_enabled ? "phoenix-ingest-key" : ""
  # Phoenix's LLM features on the eval deployment (APIM /openai).
  phoenix_llm = var.phoenix_enabled && var.phoenix_llm_enabled
}

module "phoenix" {
  source = "./modules/phoenix"
  count  = var.phoenix_enabled ? 1 : 0

  name_prefix                 = local.name_prefix
  location                    = var.location
  resource_group_name         = data.azurerm_resource_group.rg.name
  tags                        = var.tags
  aca_environment_id          = module.container_apps.aca_environment_id
  aca_env_default_domain      = module.container_apps.aca_env_default_domain
  acr_id                      = module.core.acr_id
  acr_login_server            = module.core.acr_login_server
  vnet_id                     = module.network.vnet_id
  subnet_private_endpoints_id = module.network.subnet_private_endpoints_id
  log_analytics_id            = module.core.log_analytics_id
  action_group_id             = module.monitoring.action_group_id
  entra_owner_ids             = var.entra_owner_ids
  image                       = var.phoenix_image
  frontdoor_profile_id        = module.waf.frontdoor_profile_id
  frontdoor_profile_guid      = module.waf.frontdoor_profile_guid
  postgres_sku                = var.phoenix_postgres_sku
  postgres_location           = var.phoenix_postgres_location
  llm_endpoint                = local.phoenix_llm ? module.apim.gateway_url : ""
}

# Agent catalog: the agents of infra/agents.yaml in Azure API Center (Free),
# with their metadata and a link to GET /governance/agents. A copy written on
# apply; nothing on the request path reads it.
module "api_center" {
  source = "./modules/api_center"
  count  = var.api_center_enabled ? 1 : 0

  name_prefix           = local.name_prefix
  location              = var.location
  resource_group_id     = data.azurerm_resource_group.rg.id
  tags                  = var.tags
  agents                = local.registry
  governance_agents_url = "${module.apim.gateway_url}/governance/agents"
  lifecycle_stage       = var.api_center_lifecycle_stage
}
