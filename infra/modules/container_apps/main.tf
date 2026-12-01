variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "log_analytics_id" { type = string }
# The supervisor and the specialists (infra/agents.yaml): one container app and
# one managed identity each.
variable "agents" { type = list(string) }
variable "agent_images" {
  type        = map(string)
  description = "Agent -> container image."

  validation {
    condition     = alltrue([for a in var.agents : contains(keys(var.agent_images), a)])
    error_message = "agent_images needs an image for every agent."
  }
}
variable "mcp_image" { type = string }
# Long-term memory job: image and cron schedule (UTC).
variable "memory_job_image" { type = string }
variable "memory_job_schedule" { type = string }
variable "apim_base_url" { type = string }
variable "search_endpoint" { type = string }
variable "search_index_name" { type = string }
variable "memory_index_name" { type = string }
variable "context_short_memory_tokens" { type = number }
variable "context_long_memory_tokens" { type = number }
variable "chat_deployment" { type = string }
variable "chat_fallback_deployment" { type = string }
variable "embedding_deployment" { type = string }
variable "aoai_api_version" { type = string }
variable "foundry_project_endpoint" { type = string }
variable "bing_connection_id" { type = string }
variable "web_search_agent_model" { type = string }
variable "app_insights_connection_string" { type = string }
variable "key_vault_url" { type = string }
variable "content_safety_endpoint" { type = string }
variable "agents_app_client_id" { type = string }
variable "mcp_app_client_id" { type = string }
variable "mcp_app_id_uri" { type = string }
variable "mcp_api_scope" { type = string }
variable "gateway_app_role" { type = string }
variable "storage_docs_endpoint" { type = string }
variable "servicebus_fully_qualified_namespace" { type = string }
variable "servicebus_topic_name" { type = string }
variable "delegation_policy" { type = string }
variable "key_vault_secret_policy" { type = string }
variable "outbound_terms_secret" { type = string }
variable "task_token_keys" { type = string }
variable "vnet_id" { type = string }
variable "subnet_container_apps_id" { type = string }
variable "kill_switch_state_url" { type = string }
# Outbound HTTP goes through APIM: these are APIM facade URLs (see infra/main.tf).
variable "mcp_server_url" { type = string }
variable "task_store_endpoint" { type = string }
variable "task_store_table" { type = string }
variable "conversation_store_table" { type = string }
variable "feedback_store_table" { type = string }
variable "feedback_blob_endpoint" { type = string }
variable "feedback_container" { type = string }
variable "document_group_sensitivity" { type = string }
variable "agent_label_policy" { type = string }
variable "agent_registry" { type = string }
variable "supervisor_inbox_subscription" { type = string }
# Eval platform (infra/modules/phoenix): where the agents export their
# workflow traces, and the name of the Key Vault secret holding the Phoenix
# system API key (make phoenix-ingest-key). Either "" turns the export off.
variable "phoenix_url" {
  type    = string
  default = ""
}
variable "phoenix_api_key_secret" {
  type    = string
  default = ""
}
variable "key_vault_id" {
  type    = string
  default = ""
}
variable "key_vault_uri" {
  type    = string
  default = ""
}
variable "phoenix_project_name" {
  type    = string
  default = "stss-agents"
}
variable "tags" { type = map(string) }

locals {
  phoenix_export = var.phoenix_url != "" && var.phoenix_api_key_secret != ""
  # Versionless: Container Apps follows the secret's latest version.
  phoenix_api_key_secret_id = "${trimsuffix(var.key_vault_uri, "/")}/secrets/${var.phoenix_api_key_secret}"
  agents                    = var.agents
}

resource "azurerm_container_app_environment" "env" {
  name                       = "cae-${var.name_prefix}"
  location                   = var.location
  resource_group_name        = var.resource_group_name
  log_analytics_workspace_id = var.log_analytics_id
  infrastructure_subnet_id   = var.subnet_container_apps_id
  tags                       = var.tags

  lifecycle {
    ignore_changes = [
      infrastructure_resource_group_name,
    ]
  }
}

# One user-assigned managed identity per agent (own Entra ID identity).
resource "azurerm_user_assigned_identity" "agent" {
  for_each            = toset(local.agents)
  name                = "id-${var.name_prefix}-${each.key}"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

resource "azurerm_user_assigned_identity" "mcp" {
  name                = "id-${var.name_prefix}-mcp"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

data "azurerm_client_config" "current" {}

# Each agent reads the Phoenix key secret only (not the vault's other secrets).
resource "azurerm_role_assignment" "agent_phoenix_key" {
  for_each             = local.phoenix_export ? toset(local.agents) : toset([])
  scope                = "${var.key_vault_id}/secrets/${var.phoenix_api_key_secret}"
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.agent[each.key].principal_id
}

# Agent container apps.
resource "azurerm_container_app" "agent" {
  for_each                     = toset(local.agents)
  name                         = "ca-${var.name_prefix}-${each.key}"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = var.resource_group_name
  revision_mode                = "Single"
  # Azure reports the environment's built-in profile; unset, every plan
  # would try to clear it.
  workload_profile_name = "Consumption"
  tags                  = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.agent[each.key].id]
  }

  registry {
    server   = "crstsspilot.azurecr.io"
    identity = azurerm_user_assigned_identity.agent[each.key].id
  }

  # The Phoenix system API key for the trace export: a Key Vault reference
  # read with the agent's identity (Key Vault Secrets User on that secret,
  # infra/modules/phoenix). Rotating the key in Key Vault needs no apply.
  dynamic "secret" {
    for_each = local.phoenix_export ? ["phoenix-api-key"] : []
    content {
      name                = secret.value
      key_vault_secret_id = local.phoenix_api_key_secret_id
      identity            = azurerm_user_assigned_identity.agent[each.key].id
    }
  }

  template {
    # Work arrives on Service Bus, not HTTP: an agent scaled to zero would never
    # wake up for it (the scale rule below is HTTP only), so keep one replica.
    min_replicas = 1
    max_replicas = 3

    container {
      name   = each.key
      image  = var.agent_images[each.key]
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "AGENT_ROLE"
        value = each.key
      }
      env {
        name  = "APIM_BASE_URL"
        value = var.apim_base_url
      }
      env {
        name  = "MCP_SERVER_URL"
        value = var.mcp_server_url
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.agent[each.key].client_id
      }
      env {
        name  = "AZURE_TENANT_ID"
        value = data.azurerm_client_config.current.tenant_id
      }
      env {
        name  = "API_AUDIENCE"
        value = "api://stss-pilot-agents"
      }
      env {
        # v2 tokens carry the client ID as `aud`.
        name  = "API_CLIENT_ID"
        value = var.agents_app_client_id
      }
      env {
        # OBO client: the managed identity signs in as this app (federated credential).
        name  = "AGENTS_APP_CLIENT_ID"
        value = var.agents_app_client_id
      }
      env {
        name  = "MCP_API_SCOPE"
        value = var.mcp_api_scope
      }
      env {
        # Specialists verify the MCP token in each bus task against this API.
        name  = "MCP_API_AUDIENCE"
        value = var.mcp_app_id_uri
      }
      env {
        name  = "MCP_API_CLIENT_ID"
        value = var.mcp_app_client_id
      }
      env {
        # Specialist -> Key Vault key ID used to seal the MCP token in bus tasks.
        name  = "TASK_TOKEN_KEYS"
        value = var.task_token_keys
      }
      env {
        name  = "AOAI_CHAT_DEPLOYMENT"
        value = var.chat_deployment
      }
      env {
        # Approved paired model: AoaiClient.chat falls back to it.
        name  = "AOAI_CHAT_FALLBACK_DEPLOYMENT"
        value = var.chat_fallback_deployment
      }
      env {
        name  = "AOAI_EMBEDDING_DEPLOYMENT"
        value = var.embedding_deployment
      }
      env {
        name  = "AOAI_API_VERSION"
        value = var.aoai_api_version
      }
      env {
        name  = "APP_INSIGHTS_CONNECTION_STRING"
        value = var.app_insights_connection_string
      }
      env {
        name  = "KEY_VAULT_URL"
        value = var.key_vault_url
      }
      env {
        name  = "CONTENT_SAFETY_ENDPOINT"
        value = var.content_safety_endpoint
      }
      env {
        name  = "SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE"
        value = var.servicebus_fully_qualified_namespace
      }
      env {
        name  = "SERVICE_BUS_TOPIC_NAME"
        value = var.servicebus_topic_name
      }
      env {
        name  = "DELEGATION_POLICY"
        value = var.delegation_policy
      }
      env {
        # Asynchronous user requests (supervisor): queued on this subscription,
        # state in this table (through APIM /tables).
        name  = "SUPERVISOR_INBOX_SUBSCRIPTION"
        value = var.supervisor_inbox_subscription
      }
      env {
        name  = "TASK_STORE_ENDPOINT"
        value = var.task_store_endpoint
      }
      env {
        name  = "TASK_STORE_TABLE"
        value = var.task_store_table
      }
      env {
        # Conversation history (supervisor), same endpoint as the task store.
        name  = "CONVERSATION_STORE_TABLE"
        value = var.conversation_store_table
      }
      env {
        # Kept answer ratings (supervisor): this table (same endpoint), and
        # the turns' records in this container through APIM /feedback-blob.
        name  = "FEEDBACK_STORE_TABLE"
        value = var.feedback_store_table
      }
      env {
        name  = "FEEDBACK_BLOB_ENDPOINT"
        value = var.feedback_blob_endpoint
      }
      env {
        name  = "FEEDBACK_CONTAINER"
        value = var.feedback_container
      }
      env {
        name  = "DOCUMENT_GROUP_SENSITIVITY"
        value = var.document_group_sensitivity
      }
      env {
        name  = "AGENT_LABEL_POLICY"
        value = var.agent_label_policy
      }
      env {
        # The agent registry's runtime view (infra/agents.yaml): who the
        # specialists are and when the supervisor routes to them.
        name  = "AGENT_REGISTRY"
        value = var.agent_registry
      }
      env {
        # Long-term memory (supervisor): the memory index, through the APIM
        # /search facade. Empty for the specialists (they search through MCP).
        name  = "SEARCH_ENDPOINT"
        value = each.key == "supervisor" ? var.search_endpoint : ""
      }
      env {
        # Supervisor only (reads memory at each turn, deletes it with history).
        name  = "MEMORY_INDEX_NAME"
        value = each.key == "supervisor" ? var.memory_index_name : ""
      }
      env {
        # Only the supervisor is internet-reachable; it must also receive APIM's
        # managed identity token so a user token alone cannot bypass APIM.
        name  = "REQUIRE_GATEWAY_TOKEN"
        value = each.key == "supervisor" ? "true" : "false"
      }
      env {
        name  = "GATEWAY_APP_ROLE"
        value = var.gateway_app_role
      }
      env {
        # Kill switch state: APIM governance API, read with this app's managed
        # identity token for the agents API.
        name  = "KILL_SWITCH_STATE_URL"
        value = var.kill_switch_state_url
      }
      env {
        name  = "KILL_SWITCH_TOKEN_SCOPE"
        value = "api://stss-pilot-agents/.default"
      }
      # Agent workflow traces, redacted, to the eval platform (telemetry:
      # direct, not through APIM).
      dynamic "env" {
        for_each = local.phoenix_export ? {
          PHOENIX_COLLECTOR_ENDPOINT = var.phoenix_url
          PHOENIX_PROJECT_NAME       = var.phoenix_project_name
        } : {}
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.phoenix_export ? ["PHOENIX_API_KEY"] : []
        content {
          name        = env.value
          secret_name = "phoenix-api-key"
        }
      }
      dynamic "env" {
        # Supervisor only (it builds the context): budgets for the summaries of
        # the user's other conversations and for long-term memories (0 = off).
        for_each = each.key == "supervisor" ? [
          { name = "CONTEXT_SHORT_MEMORY_TOKENS", value = var.context_short_memory_tokens },
          { name = "CONTEXT_LONG_MEMORY_TOKENS", value = var.context_long_memory_tokens },
        ] : []
        content {
          name  = env.value.name
          value = tostring(env.value.value)
        }
      }
    }

    http_scale_rule {
      name                = "http-concurrency"
      concurrent_requests = 50
    }
  }

  ingress {
    # Only the supervisor is reachable from outside the environment: APIM
    # (Consumption, not VNet-integrated) forwards user requests to it. The
    # supervisor validates the user token itself. Specialists and MCP stay internal.
    external_enabled = each.key == "supervisor"
    target_port      = 8080
    transport        = "auto"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  # The Key Vault reference is resolved with the agent's identity on update.
  depends_on = [azurerm_role_assignment.agent_phoenix_key]

  # deploy.yml rolls each app to the commit's image (agents/<app>:<sha>);
  # Terraform keeps :latest only for the first deploy. Without this, every plan
  # after a deploy would roll the apps back to :latest.
  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }
}

# --- Long-term memory job (backend/memory_job) ---
# Builds users' long-term memory on a schedule (memory_builder.build_memories),
# separate from the agents and from document ingestion. Own identity: the
# conversations table, the memory index, Content Safety and the Agent app role
# (infra/modules/identity), all reached through the APIM facades. It never
# creates indexes (operators: make memory-index).
resource "azurerm_user_assigned_identity" "memory_job" {
  name                = "id-${var.name_prefix}-memory-builder"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

resource "azurerm_container_app_job" "memory" {
  name                         = "caj-${var.name_prefix}-memory-builder"
  location                     = var.location
  resource_group_name          = var.resource_group_name
  container_app_environment_id = azurerm_container_app_environment.env.id
  # A run handles at most memory_builder.MAX_CONVERSATIONS_PER_RUN conversations
  # (the rest on the next run). A failed run is retried once; the build is
  # idempotent.
  replica_timeout_in_seconds = 3600
  replica_retry_limit        = 1
  workload_profile_name      = "Consumption" # as Azure reports it
  tags                       = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.memory_job.id]
  }

  registry {
    server   = split("/", var.memory_job_image)[0]
    identity = azurerm_user_assigned_identity.memory_job.id
  }

  schedule_trigger_config {
    cron_expression          = var.memory_job_schedule
    parallelism              = 1
    replica_completion_count = 1
  }

  template {
    container {
      name   = "memory-builder"
      image  = var.memory_job_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.memory_job.client_id
      }
      env {
        name  = "AZURE_TENANT_ID"
        value = data.azurerm_client_config.current.tenant_id
      }
      env {
        # /openai through APIM (Agent app role), and the kill switch.
        name  = "APIM_BASE_URL"
        value = var.apim_base_url
      }
      env {
        name  = "API_AUDIENCE"
        value = "api://stss-pilot-agents"
      }
      env {
        name  = "AOAI_CHAT_DEPLOYMENT"
        value = var.chat_deployment
      }
      env {
        # Approved paired model: AoaiClient.chat falls back to it.
        name  = "AOAI_CHAT_FALLBACK_DEPLOYMENT"
        value = var.chat_fallback_deployment
      }
      env {
        name  = "AOAI_EMBEDDING_DEPLOYMENT"
        value = var.embedding_deployment
      }
      env {
        name  = "AOAI_API_VERSION"
        value = var.aoai_api_version
      }
      env {
        name  = "KILL_SWITCH_STATE_URL"
        value = var.kill_switch_state_url
      }
      env {
        name  = "KILL_SWITCH_TOKEN_SCOPE"
        value = "api://stss-pilot-agents/.default"
      }
      env {
        name  = "CONTENT_SAFETY_ENDPOINT"
        value = var.content_safety_endpoint
      }
      env {
        # Conversation history, through APIM /tables.
        name  = "TASK_STORE_ENDPOINT"
        value = var.task_store_endpoint
      }
      env {
        name  = "CONVERSATION_STORE_TABLE"
        value = var.conversation_store_table
      }
      env {
        # The memory index, through APIM /search.
        name  = "SEARCH_ENDPOINT"
        value = var.search_endpoint
      }
      env {
        name  = "MEMORY_INDEX_NAME"
        value = var.memory_index_name
      }
      env {
        # Source groups of the items' labels (labels.group_of).
        name  = "AGENT_LABEL_POLICY"
        value = var.agent_label_policy
      }
      env {
        name  = "DOCUMENT_GROUP_SENSITIVITY"
        value = var.document_group_sensitivity
      }
      env {
        name  = "APP_INSIGHTS_CONNECTION_STRING"
        value = var.app_insights_connection_string
      }
    }
  }

  # deploy.yml rolls the job to the commit's image; Terraform keeps :latest
  # only for the first deploy (as for the apps).
  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }
}

# MCP server container app.
resource "azurerm_container_app" "mcp" {
  name                         = "ca-${var.name_prefix}-mcp"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = var.resource_group_name
  revision_mode                = "Single"
  # Azure reports the environment's built-in profile; unset, every plan
  # would try to clear it.
  workload_profile_name = "Consumption"
  tags                  = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.mcp.id]
  }

  registry {
    server   = "crstsspilot.azurecr.io"
    identity = azurerm_user_assigned_identity.mcp.id
  }

  template {
    min_replicas = 0
    max_replicas = 3

    container {
      name   = "mcp"
      image  = var.mcp_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "SEARCH_ENDPOINT"
        value = var.search_endpoint
      }
      env {
        name  = "SEARCH_INDEX_NAME"
        value = var.search_index_name
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.mcp.client_id
      }
      env {
        name  = "AZURE_TENANT_ID"
        value = data.azurerm_client_config.current.tenant_id
      }
      env {
        # MCP accepts only OBO tokens minted for its own API.
        name  = "API_AUDIENCE"
        value = var.mcp_app_id_uri
      }
      env {
        name  = "API_CLIENT_ID"
        value = var.mcp_app_client_id
      }
      # web_search: Foundry agent with Grounding with Bing Search (MCP identity,
      # custom "Foundry agent runner" role on the project; no key).
      env {
        name  = "FOUNDRY_PROJECT_ENDPOINT"
        value = var.foundry_project_endpoint
      }
      env {
        name  = "BING_CONNECTION_ID"
        value = var.bing_connection_id
      }
      env {
        name  = "WEB_SEARCH_AGENT_MODEL"
        value = var.web_search_agent_model
      }
      env {
        name  = "APP_INSIGHTS_CONNECTION_STRING"
        value = var.app_insights_connection_string
      }
      env {
        name  = "KEY_VAULT_URL"
        value = var.key_vault_url
      }
      env {
        name  = "CONTENT_SAFETY_ENDPOINT"
        value = var.content_safety_endpoint
      }
      env {
        name  = "STORAGE_DOCS_ENDPOINT"
        value = var.storage_docs_endpoint
      }
      env {
        name  = "KEY_VAULT_SECRET_POLICY"
        value = var.key_vault_secret_policy
      }
      env {
        # Outbound check on web_search: the restricted-term list's secret.
        name  = "OUTBOUND_TERMS_SECRET"
        value = var.outbound_terms_secret
      }
      env {
        # Kill switch identity (agent_id "mcp").
        name  = "AGENT_ROLE"
        value = "mcp"
      }
      env {
        # Kill switch state: APIM governance API, read with this app's managed
        # identity token for the agents API.
        name  = "KILL_SWITCH_STATE_URL"
        value = var.kill_switch_state_url
      }
      env {
        name  = "KILL_SWITCH_TOKEN_SCOPE"
        value = "api://stss-pilot-agents/.default"
      }
    }
  }

  ingress {
    # Reached through APIM /mcp (Consumption APIM is not VNet-integrated, so it
    # needs a public endpoint). MCP validates the OBO token itself, and APIM
    # admits only tokens issued to the agents app.
    external_enabled = true
    target_port      = 8080
    transport        = "auto"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  # deploy.yml rolls each app to the commit's image (agents/<app>:<sha>);
  # Terraform keeps :latest only for the first deploy. Without this, every plan
  # after a deploy would roll the apps back to :latest.
  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }
}

output "aca_environment_id" { value = azurerm_container_app_environment.env.id }
output "agent_fqdns" {
  value = { for k, a in azurerm_container_app.agent : k => a.ingress[0].fqdn }
}
output "mcp_fqdn" { value = azurerm_container_app.mcp.ingress[0].fqdn }
output "agent_identity_ids" {
  value = { for k, i in azurerm_user_assigned_identity.agent : k => i.principal_id }
}
output "mcp_identity_principal_id" { value = azurerm_user_assigned_identity.mcp.principal_id }
output "mcp_identity_client_id" { value = azurerm_user_assigned_identity.mcp.client_id }
output "agent_identity_client_ids" {
  value = { for k, i in azurerm_user_assigned_identity.agent : k => i.client_id }
}
output "memory_job_name" { value = azurerm_container_app_job.memory.name }
output "memory_job_principal_id" { value = azurerm_user_assigned_identity.memory_job.principal_id }
output "memory_job_client_id" { value = azurerm_user_assigned_identity.memory_job.client_id }
output "aca_env_default_domain" { value = azurerm_container_app_environment.env.default_domain }
