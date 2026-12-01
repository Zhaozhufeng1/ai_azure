# Unified Audit Envelope: one stored record per conversation turn.
#
#   - Custom table StssTurnEnvelope_CL (Sentinel reads it in place: same workspace).
#   - Data collection endpoint + rule: the curator's Logs Ingestion API target.
#   - Workspace functions (four): StssTurnEnvelopes(start, end) (assembly; the
#     curator runs it), StssTurnEnvelope (stored envelopes, deduplicated),
#     StssTurnTimeline(turn_id) (live drill-down, no lag) and StssRecentTurns
#     (the latest turns, with their Phoenix trace links); plus a hunting query.
#   - Scheduled Container Apps job running backend/audit_envelope/curator, with its own
#     managed identity: Log Analytics Reader (query), Monitoring Metrics
#     Publisher on the rule (ingest), AcrPull, and for rated turns (it copies
#     their envelopes into the rating records) Storage Table Data Contributor
#     on the feedback table and Storage Blob Data Contributor on the feedback
#     container only.
#   - Diagnostic settings the envelope reads that the platform did not export:
#     per-container-app metrics (CPU, memory, replicas, restarts) and Azure
#     OpenAI RequestResponse logs.
#
# Called from infra/main.tf as module "audit_envelope".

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
# Given, not looked up: a data source in this module is read late whenever the
# container apps change (depends_on), which made these IDs unknown and replaced
# the diagnostic settings on every apply.
variable "subscription_id" { type = string }
variable "tags" { type = map(string) }
variable "log_analytics_id" { type = string }
variable "log_analytics_workspace_guid" { type = string }
variable "aca_environment_id" { type = string }
variable "acr_id" { type = string }
variable "acr_login_server" { type = string }
variable "openai_account_id" { type = string }
# Rated turns (curator step 5): the kept ratings and their records.
variable "state_storage_id" { type = string }
variable "state_table_endpoint" { type = string }
variable "state_blob_endpoint" { type = string }
variable "feedback_table_name" { type = string }
variable "feedback_container_name" { type = string }

# Eval platform (infra/modules/phoenix): the KQL functions link each turn to
# its trace (PhoenixTraceUrl), and the curator copies the ratings to it
# (phoenix_feedback.py) with the Phoenix key from Key Vault. "" turns each off.
# phoenix_url: Phoenix's internal ingress (the curator's API calls);
# phoenix_public_url: the Front Door URL people open (links).
variable "phoenix_url" {
  type    = string
  default = ""
}
variable "phoenix_public_url" {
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

variable "container_apps" {
  description = "Short names of the container apps (ca-<prefix>-<name>) whose metrics the envelope reads: the agents and tools of infra/agents.yaml."
  type        = list(string)
}

variable "curator_image" {
  description = "Curator image (build and push backend/audit_envelope/curator before the first run)."
  type        = string
  default     = "crstsspilot.azurecr.io/audit/turn-curator:latest"
}

variable "curator_schedule" {
  description = "Cron schedule (UTC) of the curator job."
  type        = string
  default     = "*/10 * * * *"
}

variable "curator_lag_minutes" {
  description = "How long after a turn ends before it is curated: platform logs and metrics arrive last."
  type        = number
  default     = 15
}

variable "curator_catchup_minutes" {
  description = "Window each run covers; turns already stored are skipped, so missed runs inside it are caught up."
  type        = number
  default     = 120
}

variable "envelope_retention_days" {
  description = "Interactive (queryable) retention of StssTurnEnvelope_CL."
  type        = number
  default     = 90
}

variable "envelope_total_retention_days" {
  description = "Total retention of StssTurnEnvelope_CL, including long-term (archive) retention."
  type        = number
  default     = 365
}

locals {
  table  = "StssTurnEnvelope_CL"
  stream = "Custom-${local.table}"

  # Column order and types match the StssTurnEnvelopes output plus the
  # curator's own columns (CuratedAt, CuratorVersion, TruncatedColumns).
  # Documented in backend/audit_envelope/schema/envelope.schema.json.
  envelope_columns = [
    { name = "TimeGenerated", type = "datetime", description = "When the turn ended (EndedAt)" },
    { name = "SchemaVersion", type = "string", description = "Envelope schema version" },
    { name = "TurnId", type = "string", description = "Conversation turn ID (X-Turn-Id)" },
    { name = "ConversationId", type = "string", description = "Conversation ID (X-Conversation-Id), empty if the client sent none" },
    { name = "TraceId", type = "string", description = "W3C trace ID: OperationId in App Insights tables" },
    { name = "TaskId", type = "string", description = "Server task ID the client polls (from turn_completed); empty for turns that ended in the POST" },
    { name = "CallerOid", type = "string", description = "Entra object ID of the user (from the validated token)" },
    { name = "ClientIp", type = "string", description = "Caller IP (first X-Forwarded-For hop)" },
    { name = "EntryAgent", type = "string", description = "Agent that served the turn (supervisor)" },
    { name = "StartedAt", type = "datetime", description = "Turn start" },
    { name = "EndedAt", type = "datetime", description = "Turn end" },
    { name = "DurationMs", type = "real", description = "Turn duration as measured by the entry agent" },
    { name = "Outcome", type = "string", description = "completed | blocked_input | censored_output | killed | error | incomplete" },
    { name = "Agents", type = "dynamic", description = "Agent and tool services in the turn's trace" },
    { name = "RoutedTo", type = "string", description = "Specialists the supervisor routed to" },
    { name = "LlmCalls", type = "int", description = "Azure OpenAI calls" },
    { name = "PromptTokens", type = "long", description = "Prompt tokens, all chat calls" },
    { name = "CompletionTokens", type = "long", description = "Completion tokens, all chat calls" },
    { name = "TotalTokens", type = "long", description = "Total tokens, chat and embeddings" },
    { name = "SpanCount", type = "int", description = "Spans in the turn's trace" },
    { name = "FailedSpanCount", type = "int", description = "Spans that failed" },
    { name = "SecurityEventCount", type = "int", description = "Security events in the turn" },
    { name = "ExceptionCount", type = "int", description = "Exceptions in the turn" },
    { name = "PromptRedacted", type = "string", description = "User prompt after redaction" },
    { name = "AnswerRedacted", type = "string", description = "Final answer after redaction" },
    { name = "ToolCalls", type = "dynamic", description = "MCP tool calls: tool, duration, success, result count" },
    { name = "GatewayCalls", type = "dynamic", description = "APIM requests: API, result, APIM request ID" },
    { name = "Spans", type = "dynamic", description = "Agent trace: every span with its attributes" },
    { name = "AppLogs", type = "dynamic", description = "Application logs of the trace" },
    { name = "SecurityEvents", type = "dynamic", description = "Security events of the trace" },
    { name = "Exceptions", type = "dynamic", description = "Exceptions of the trace" },
    { name = "ContainerLogs", type = "dynamic", description = "Container console lines tagged with the turn" },
    { name = "Replicas", type = "dynamic", description = "Container replicas that logged for the turn" },
    { name = "PlatformLogs", type = "dynamic", description = "Window-correlated platform logs (container system, Key Vault, Search, OpenAI, Service Bus)" },
    { name = "PlatformMetrics", type = "dynamic", description = "Window-correlated platform metrics of the resources the turn used" },
    { name = "EdgeRequests", type = "dynamic", description = "Front Door access log entries from the caller's IP in the window" },
    { name = "CuratedAt", type = "datetime", description = "When the curator wrote the envelope" },
    { name = "CuratorVersion", type = "string", description = "Curator version" },
    { name = "TruncatedColumns", type = "dynamic", description = "Columns trimmed to the column size limit, as Column:kept/total" },
  ]

  phoenix_sync = var.phoenix_url != "" && var.phoenix_api_key_secret != ""

  container_app_ids = {
    for app in var.container_apps : app => join("/", [
      "/subscriptions/${var.subscription_id}",
      "resourceGroups/${var.resource_group_name}",
      "providers/Microsoft.App/containerApps/ca-${var.name_prefix}-${app}",
    ])
  }
}

# --- Storage: custom table, ingestion endpoint and rule ---

resource "azapi_resource" "envelope_table" {
  type      = "Microsoft.OperationalInsights/workspaces/tables@2022-10-01"
  name      = local.table
  parent_id = var.log_analytics_id
  body = {
    properties = {
      schema = {
        name = local.table
        columns = [
          for c in local.envelope_columns : { name = c.name, type = c.type, description = c.description }
        ]
      }
      retentionInDays      = var.envelope_retention_days
      totalRetentionInDays = var.envelope_total_retention_days
    }
  }
}

resource "azurerm_monitor_data_collection_endpoint" "envelope" {
  name                = "dce-${var.name_prefix}-audit"
  location            = var.location
  resource_group_name = var.resource_group_name
  description         = "Logs Ingestion endpoint for the turn-envelope curator"
  tags                = var.tags
}

resource "azurerm_monitor_data_collection_rule" "envelope" {
  name                        = "dcr-${var.name_prefix}-turn-envelope"
  location                    = var.location
  resource_group_name         = var.resource_group_name
  data_collection_endpoint_id = azurerm_monitor_data_collection_endpoint.envelope.id
  description                 = "Turn envelopes from the curator job to ${local.table}"
  tags                        = var.tags

  destinations {
    log_analytics {
      name                  = "workspace"
      workspace_resource_id = var.log_analytics_id
    }
  }

  data_flow {
    streams       = [local.stream]
    destinations  = ["workspace"]
    transform_kql = "source"
    output_stream = local.stream
  }

  stream_declaration {
    stream_name = local.stream
    dynamic "column" {
      for_each = local.envelope_columns
      content {
        name = column.value.name
        type = column.value.type
      }
    }
  }

  depends_on = [azapi_resource.envelope_table]
}

# --- Workspace functions ---

resource "azurerm_log_analytics_saved_search" "turn_envelopes" {
  name                       = "${var.name_prefix}-fn-turn-envelopes"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Audit"
  display_name               = "Turn envelopes, assembled from source tables"
  function_alias             = "StssTurnEnvelopes"
  function_parameters        = ["start:datetime", "end:datetime"]
  query                      = file("${path.module}/kql/turn_envelopes.kql")
}

resource "azurerm_log_analytics_saved_search" "turn_envelope" {
  name                       = "${var.name_prefix}-fn-turn-envelope"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Audit"
  display_name               = "Turn envelopes, stored (latest per turn)"
  function_alias             = "StssTurnEnvelope"
  query                      = templatefile("${path.module}/kql/turn_envelope_latest.kql", { phoenix_url = var.phoenix_public_url })
  depends_on                 = [azapi_resource.envelope_table]
}

resource "azurerm_log_analytics_saved_search" "turn_timeline" {
  name                       = "${var.name_prefix}-fn-turn-timeline"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Audit"
  display_name               = "Turn timeline (live, one turn)"
  function_alias             = "StssTurnTimeline"
  function_parameters        = ["turn_id:string", "lookback:timespan=1d"]
  query                      = templatefile("${path.module}/kql/turn_timeline.kql", { phoenix_url = var.phoenix_public_url })
}

resource "azurerm_log_analytics_saved_search" "recent_turns" {
  name                       = "${var.name_prefix}-fn-recent-turns"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Audit"
  display_name               = "Recent turns with their prompts (live)"
  function_alias             = "StssRecentTurns"
  function_parameters        = ["caller_oid:string", "lookback:timespan=3h"]
  query                      = templatefile("${path.module}/kql/turn_recent.kql", { phoenix_url = var.phoenix_public_url })
}

# Shows under Sentinel > Hunting.
resource "azurerm_log_analytics_saved_search" "hunt_flagged_turns" {
  name                       = "${var.name_prefix}-hunt-flagged-turns"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "Hunting Queries"
  display_name               = "STSS: conversation turns with security events, failures or blocked content"
  query                      = <<-QUERY
    StssTurnEnvelope
    | where SecurityEventCount > 0 or ExceptionCount > 0 or FailedSpanCount > 0
        or Outcome in ("blocked_input", "censored_output", "error", "incomplete")
    | project TimeGenerated, TurnId, ConversationId, CallerOid, ClientIp, Outcome,
              SecurityEventCount, ExceptionCount, FailedSpanCount, RoutedTo, TotalTokens,
              PromptRedacted, SecurityEvents
    | order by TimeGenerated desc
  QUERY
  depends_on                 = [azurerm_log_analytics_saved_search.turn_envelope]
}

# --- Curator job ---

resource "azurerm_user_assigned_identity" "curator" {
  name                = "id-${var.name_prefix}-turn-curator"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

resource "azurerm_role_assignment" "curator_query" {
  scope                = var.log_analytics_id
  role_definition_name = "Log Analytics Reader"
  principal_id         = azurerm_user_assigned_identity.curator.principal_id
}

resource "azurerm_role_assignment" "curator_ingest" {
  scope                = azurerm_monitor_data_collection_rule.envelope.id
  role_definition_name = "Monitoring Metrics Publisher"
  principal_id         = azurerm_user_assigned_identity.curator.principal_id
}

resource "azurerm_role_assignment" "curator_pull" {
  scope                = var.acr_id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.curator.principal_id
}

# Rated turns: read the pending ratings and mark them, write each turn's
# envelope next to its rating record. Not the conversation history.
resource "azurerm_role_assignment" "curator_feedback_table" {
  scope                = "${var.state_storage_id}/tableServices/default/tables/${var.feedback_table_name}"
  role_definition_name = "Storage Table Data Contributor"
  principal_id         = azurerm_user_assigned_identity.curator.principal_id
}

resource "azurerm_role_assignment" "curator_feedback_container" {
  scope                = "${var.state_storage_id}/blobServices/default/containers/${var.feedback_container_name}"
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.curator.principal_id
}

# Ratings to Phoenix: the Phoenix key secret only.
resource "azurerm_role_assignment" "curator_phoenix_key" {
  count                = local.phoenix_sync ? 1 : 0
  scope                = "${var.key_vault_id}/secrets/${var.phoenix_api_key_secret}"
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.curator.principal_id
}

resource "azurerm_container_app_job" "curator" {
  name                         = "caj-${var.name_prefix}-turn-curator"
  location                     = var.location
  resource_group_name          = var.resource_group_name
  container_app_environment_id = var.aca_environment_id
  replica_timeout_in_seconds   = 600
  replica_retry_limit          = 1
  workload_profile_name        = "Consumption" # as Azure reports it
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.curator.id]
  }

  registry {
    server   = var.acr_login_server
    identity = azurerm_user_assigned_identity.curator.id
  }

  dynamic "secret" {
    for_each = local.phoenix_sync ? ["phoenix-api-key"] : []
    content {
      name                = secret.value
      key_vault_secret_id = "${trimsuffix(var.key_vault_uri, "/")}/secrets/${var.phoenix_api_key_secret}"
      identity            = azurerm_user_assigned_identity.curator.id
    }
  }

  schedule_trigger_config {
    cron_expression          = var.curator_schedule
    parallelism              = 1
    replica_completion_count = 1
  }

  template {
    container {
      name   = "curator"
      image  = var.curator_image
      cpu    = 0.25
      memory = "0.5Gi"

      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.curator.client_id
      }
      env {
        name  = "LOG_ANALYTICS_WORKSPACE_ID"
        value = var.log_analytics_workspace_guid
      }
      env {
        name  = "LOGS_INGESTION_ENDPOINT"
        value = azurerm_monitor_data_collection_endpoint.envelope.logs_ingestion_endpoint
      }
      env {
        name  = "DCR_IMMUTABLE_ID"
        value = azurerm_monitor_data_collection_rule.envelope.immutable_id
      }
      env {
        name  = "DCR_STREAM_NAME"
        value = local.stream
      }
      env {
        name  = "LAG_MINUTES"
        value = tostring(var.curator_lag_minutes)
      }
      env {
        name  = "CATCHUP_MINUTES"
        value = tostring(var.curator_catchup_minutes)
      }
      env {
        # Rated turns (step 5), on the account's own endpoints: the curator
        # is not an agent and calls Azure directly, as it does Log Analytics.
        name  = "FEEDBACK_TABLE_ENDPOINT"
        value = trimsuffix(var.state_table_endpoint, "/")
      }
      env {
        name  = "FEEDBACK_BLOB_ENDPOINT"
        value = trimsuffix(var.state_blob_endpoint, "/")
      }
      env {
        name  = "FEEDBACK_TABLE"
        value = var.feedback_table_name
      }
      env {
        name  = "FEEDBACK_CONTAINER"
        value = var.feedback_container_name
      }
      # Ratings to the eval platform (step 7): the API inside the environment,
      # the links on the rating rows to what people open.
      dynamic "env" {
        for_each = local.phoenix_sync ? ["PHOENIX_URL"] : []
        content {
          name  = env.value
          value = var.phoenix_url
        }
      }
      dynamic "env" {
        for_each = local.phoenix_sync && var.phoenix_public_url != "" ? ["PHOENIX_PUBLIC_URL"] : []
        content {
          name  = env.value
          value = var.phoenix_public_url
        }
      }
      dynamic "env" {
        for_each = local.phoenix_sync ? ["PHOENIX_API_KEY"] : []
        content {
          name        = env.value
          secret_name = "phoenix-api-key"
        }
      }
    }
  }

  # The job pulls its image and queries with this identity from its first run.
  depends_on = [
    azurerm_role_assignment.curator_query,
    azurerm_role_assignment.curator_ingest,
    azurerm_role_assignment.curator_pull,
    azurerm_role_assignment.curator_feedback_table,
    azurerm_role_assignment.curator_feedback_container,
    azurerm_role_assignment.curator_phoenix_key,
    azurerm_log_analytics_saved_search.turn_envelopes,
  ]

  # Created with curator_image; after that deploy.yml (and make rollout) set
  # the image to the commit's tag. Without this, every apply would reset it.
  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }
}

# --- Platform telemetry the envelope reads ---

# Per-app CPU, memory, replicas and restarts (the environment's own setting
# only exports environment-level ingress metrics) -> AzureMetrics.
resource "azurerm_monitor_diagnostic_setting" "container_app" {
  for_each                   = local.container_app_ids
  name                       = "ds-${var.name_prefix}-${each.key}-metrics"
  target_resource_id         = each.value
  log_analytics_workspace_id = var.log_analytics_id
  metric {
    category = "AllMetrics"
    enabled  = true
  }
}

# Azure OpenAI per-request logs (the monitoring module exports Audit only).
resource "azurerm_monitor_diagnostic_setting" "openai_requests" {
  name                       = "ds-${var.name_prefix}-openai-requests"
  target_resource_id         = var.openai_account_id
  log_analytics_workspace_id = var.log_analytics_id
  enabled_log {
    category = "RequestResponse"
  }
  # Azure lists every category; state it, off, or each plan removes it.
  metric {
    category = "AllMetrics"
    enabled  = false
  }
}

output "table_name" { value = local.table }
output "logs_ingestion_endpoint" { value = azurerm_monitor_data_collection_endpoint.envelope.logs_ingestion_endpoint }
output "dcr_immutable_id" { value = azurerm_monitor_data_collection_rule.envelope.immutable_id }
output "curator_job_name" { value = azurerm_container_app_job.curator.name }
output "curator_identity_client_id" { value = azurerm_user_assigned_identity.curator.client_id }
