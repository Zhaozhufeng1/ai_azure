variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "tags" { type = map(string) }
variable "app_insights_id" { type = string }
variable "app_insights_connection_string" { type = string }
variable "log_analytics_id" { type = string }
variable "apim_id" { type = string }
variable "aca_environment_id" { type = string }
variable "openai_account_id" { type = string }
variable "search_service_id" { type = string }
variable "content_safety_id" { type = string }
variable "acr_id" { type = string }
variable "key_vault_id" { type = string }
variable "storage_docs_id" { type = string }
variable "frontend_storage_id" { type = string }
variable "frontdoor_profile_id" { type = string }
variable "frontend_storage_primary_web_endpoint" { type = string }
variable "apim_gateway_health_url" { type = string }
variable "contact_emails" { type = list(string) }
variable "servicebus_namespace_id" { type = string }
# Hourly LLM token budget (all agents) for the token-budget alert.
variable "llm_token_budget_per_hour" { type = number }

# --- Action Group ---

resource "azurerm_monitor_action_group" "main" {
  name                = "${var.name_prefix}-monitoring-ag"
  resource_group_name = var.resource_group_name
  short_name          = "stss-monitor"
  email_receiver {
    name          = "notify"
    email_address = var.contact_emails[0]
  }
}

# --- Metric Alerts ---

resource "azurerm_monitor_metric_alert" "apim_5xx" {
  name                = "${var.name_prefix}-apim-5xx-alert"
  resource_group_name = var.resource_group_name
  scopes              = [var.apim_id]
  description         = "Alert when APIM returns excessive 5xx errors"
  frequency           = "PT5M"
  severity            = 2
  window_size         = "PT15M"
  criteria {
    metric_namespace = "Microsoft.ApiManagement/service"
    metric_name      = "Requests"
    aggregation      = "Total"
    operator         = "GreaterThan"
    threshold        = 10
    dimension {
      name     = "GatewayResponseCodeCategory"
      operator = "Include"
      values   = ["5xx"]
    }
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

resource "azurerm_monitor_metric_alert" "apim_4xx" {
  name                = "${var.name_prefix}-apim-4xx-alert"
  resource_group_name = var.resource_group_name
  scopes              = [var.apim_id]
  description         = "Alert when APIM sees excessive 4xx"
  frequency           = "PT5M"
  severity            = 3
  window_size         = "PT15M"
  criteria {
    metric_namespace = "Microsoft.ApiManagement/service"
    metric_name      = "Requests"
    aggregation      = "Total"
    operator         = "GreaterThan"
    threshold        = 50
    dimension {
      name     = "GatewayResponseCodeCategory"
      operator = "Include"
      values   = ["4xx"]
    }
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

resource "azurerm_monitor_metric_alert" "apim_latency" {
  name                = "${var.name_prefix}-apim-latency-alert"
  resource_group_name = var.resource_group_name
  scopes              = [var.apim_id]
  description         = "Alert when APIM backend latency exceeds 5s"
  frequency           = "PT5M"
  severity            = 2
  window_size         = "PT15M"
  criteria {
    metric_namespace = "Microsoft.ApiManagement/service"
    metric_name      = "BackendDuration"
    aggregation      = "Average"
    operator         = "GreaterThan"
    threshold        = 5000
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

resource "azurerm_monitor_metric_alert" "aca_cpu" {
  name                = "${var.name_prefix}-aca-cpu-alert"
  resource_group_name = var.resource_group_name
  scopes              = [var.aca_environment_id]
  description         = "Alert when ACA environment CPU usage is high"
  frequency           = "PT5M"
  severity            = 3
  window_size         = "PT15M"
  criteria {
    metric_namespace = "Microsoft.App/managedEnvironments"
    metric_name      = "IngressCpuPercentage"
    aggregation      = "Average"
    operator         = "GreaterThan"
    threshold        = 80
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

resource "azurerm_monitor_metric_alert" "kv_throttling" {
  name                = "${var.name_prefix}-kv-throttling-alert"
  resource_group_name = var.resource_group_name
  scopes              = [var.key_vault_id]
  description         = "Alert when Key Vault requests are being throttled"
  frequency           = "PT5M"
  severity            = 2
  window_size         = "PT15M"
  criteria {
    metric_namespace = "Microsoft.KeyVault/vaults"
    metric_name      = "ServiceApiResult"
    aggregation      = "Total"
    operator         = "GreaterThan"
    threshold        = 0
    dimension {
      name     = "ActivityName"
      operator = "Include"
      values   = ["Throttling"]
    }
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

resource "azurerm_monitor_metric_alert" "storage_docs_availability" {
  name                = "${var.name_prefix}-storage-docs-availability-alert"
  resource_group_name = var.resource_group_name
  scopes              = [var.storage_docs_id]
  description         = "Alert when docs storage availability drops below 99.9%"
  frequency           = "PT5M"
  window_size         = "PT15M"
  criteria {
    metric_namespace = "Microsoft.Storage/storageAccounts"
    metric_name      = "Availability"
    aggregation      = "Average"
    operator         = "LessThan"
    threshold        = 99.9
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

resource "azurerm_monitor_metric_alert" "storage_frontend_availability" {
  name                = "${var.name_prefix}-storage-frontend-availability-alert"
  resource_group_name = var.resource_group_name
  scopes              = [var.frontend_storage_id]
  description         = "Alert when frontend storage availability drops below 99.9%"
  frequency           = "PT5M"
  window_size         = "PT15M"
  criteria {
    metric_namespace = "Microsoft.Storage/storageAccounts"
    metric_name      = "Availability"
    aggregation      = "Average"
    operator         = "LessThan"
    threshold        = 99.9
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

resource "azurerm_monitor_metric_alert" "waf_blocked" {
  name                = "${var.name_prefix}-waf-blocked-alert"
  resource_group_name = var.resource_group_name
  scopes              = [var.frontdoor_profile_id]
  description         = "Alert when Front Door sees high request volume"
  frequency           = "PT5M"
  severity            = 2
  window_size         = "PT15M"
  criteria {
    metric_namespace = "Microsoft.Cdn/profiles"
    metric_name      = "RequestCount"
    aggregation      = "Total"
    operator         = "GreaterThan"
    threshold        = 10000
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

resource "azurerm_monitor_metric_alert" "waf_rate_limited" {
  name                = "${var.name_prefix}-waf-rate-limited-alert"
  resource_group_name = var.resource_group_name
  scopes              = [var.frontdoor_profile_id]
  description         = "Alert when Front Door 4xx errors are high"
  frequency           = "PT5M"
  severity            = 3
  window_size         = "PT15M"
  criteria {
    metric_namespace = "Microsoft.Cdn/profiles"
    metric_name      = "RequestCount"
    aggregation      = "Total"
    operator         = "GreaterThan"
    threshold        = 5000
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

# --- Smart Detection ---

resource "azurerm_application_insights_smart_detection_rule" "failure_anomalies" {
  name                    = "Abnormal rise in exception volume"
  application_insights_id = var.app_insights_id
  enabled                 = true
}

resource "azurerm_application_insights_smart_detection_rule" "performance_degradation" {
  name                    = "Degradation in server response time"
  application_insights_id = var.app_insights_id
  enabled                 = true
}

resource "azurerm_application_insights_smart_detection_rule" "dependency_latency" {
  name                    = "Degradation in dependency duration"
  application_insights_id = var.app_insights_id
  enabled                 = true
}

resource "azurerm_application_insights_smart_detection_rule" "trace_severity" {
  name                    = "Degradation in trace severity ratio"
  application_insights_id = var.app_insights_id
  enabled                 = true
}

resource "azurerm_application_insights_smart_detection_rule" "memory_leak" {
  name                    = "Potential memory leak detected"
  application_insights_id = var.app_insights_id
  enabled                 = true
}

# --- Activity Log Alerts ---

resource "azurerm_monitor_activity_log_alert" "resource_deletion" {
  name                = "${var.name_prefix}-resource-deletion-alert"
  resource_group_name = var.resource_group_name
  scopes              = [var.apim_id]
  description         = "Alert when APIM is deleted or modified"
  criteria {
    operation_name = "Microsoft.ApiManagement/service/delete"
    category       = "Administrative"
    resource_id    = var.apim_id
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

resource "azurerm_monitor_activity_log_alert" "kv_access_change" {
  name                = "${var.name_prefix}-kv-access-change-alert"
  resource_group_name = var.resource_group_name
  scopes              = [var.key_vault_id]
  description         = "Alert when Key Vault access policies or RBAC assignments change"
  criteria {
    operation_name = "Microsoft.KeyVault/vaults/write"
    category       = "Administrative"
    resource_id    = var.key_vault_id
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

resource "azurerm_monitor_activity_log_alert" "security_policy_change" {
  name                = "${var.name_prefix}-security-policy-alert"
  resource_group_name = var.resource_group_name
  scopes              = [var.frontdoor_profile_id]
  description         = "Alert when WAF/Front Door security policies change"
  criteria {
    operation_name = "Microsoft.Cdn/profiles/write"
    category       = "Administrative"
    resource_id    = var.frontdoor_profile_id
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

# --- Diagnostic Settings ---

resource "azurerm_monitor_diagnostic_setting" "key_vault" {
  name                       = "ds-${var.name_prefix}-kv"
  target_resource_id         = var.key_vault_id
  log_analytics_workspace_id = var.log_analytics_id
  enabled_log {
    category = "AuditEvent"
  }
  metric {
    category = "AllMetrics"
    enabled  = true
  }
}

resource "azurerm_monitor_diagnostic_setting" "storage_docs" {
  name                       = "ds-${var.name_prefix}-storage-docs"
  target_resource_id         = var.storage_docs_id
  log_analytics_workspace_id = var.log_analytics_id
  metric {
    category = "Transaction"
    enabled  = true
  }
  # Azure lists every category; state it, off, or each plan removes it.
  metric {
    category = "Capacity"
    enabled  = false
  }
}

resource "azurerm_monitor_diagnostic_setting" "storage_frontend" {
  name                       = "ds-${var.name_prefix}-storage-frontend"
  target_resource_id         = var.frontend_storage_id
  log_analytics_workspace_id = var.log_analytics_id
  metric {
    category = "Transaction"
    enabled  = true
  }
  # Azure lists every category; state it, off, or each plan removes it.
  metric {
    category = "Capacity"
    enabled  = false
  }
}

resource "azurerm_monitor_diagnostic_setting" "acr" {
  name                       = "ds-${var.name_prefix}-acr"
  target_resource_id         = var.acr_id
  log_analytics_workspace_id = var.log_analytics_id
  enabled_log {
    category = "ContainerRegistryRepositoryEvents"
  }
  enabled_log {
    category = "ContainerRegistryLoginEvents"
  }
  metric {
    category = "AllMetrics"
    enabled  = true
  }
}

resource "azurerm_monitor_diagnostic_setting" "apim" {
  name                       = "ds-${var.name_prefix}-apim"
  target_resource_id         = var.apim_id
  log_analytics_workspace_id = var.log_analytics_id
  enabled_log {
    category = "GatewayLogs"
  }
  metric {
    category = "AllMetrics"
    enabled  = true
  }
}

resource "azurerm_monitor_diagnostic_setting" "openai" {
  name                       = "ds-${var.name_prefix}-openai"
  target_resource_id         = var.openai_account_id
  log_analytics_workspace_id = var.log_analytics_id
  enabled_log {
    category = "Audit"
  }
  metric {
    category = "AllMetrics"
    enabled  = true
  }
}

resource "azurerm_monitor_diagnostic_setting" "search" {
  name                       = "ds-${var.name_prefix}-search"
  target_resource_id         = var.search_service_id
  log_analytics_workspace_id = var.log_analytics_id
  enabled_log {
    category = "OperationLogs"
  }
  metric {
    category = "AllMetrics"
    enabled  = true
  }
}

resource "azurerm_monitor_diagnostic_setting" "content_safety" {
  name                       = "ds-${var.name_prefix}-content-safety"
  target_resource_id         = var.content_safety_id
  log_analytics_workspace_id = var.log_analytics_id
  enabled_log {
    category = "Audit"
  }
  metric {
    category = "AllMetrics"
    enabled  = true
  }
}

resource "azurerm_monitor_diagnostic_setting" "aca" {
  name                       = "ds-${var.name_prefix}-aca"
  target_resource_id         = var.aca_environment_id
  log_analytics_workspace_id = var.log_analytics_id
  enabled_log {
    category = "ContainerAppConsoleLogs"
  }
  metric {
    category = "AllMetrics"
    enabled  = true
  }
}

# --- Sentinel ---

resource "azurerm_sentinel_log_analytics_workspace_onboarding" "sentinel" {
  workspace_id = var.log_analytics_id
}

resource "azurerm_sentinel_alert_rule_scheduled" "apim_brute_force" {
  name                       = "${var.name_prefix}-apim-brute-force"
  log_analytics_workspace_id = var.log_analytics_id
  display_name               = "APIM Brute Force Detection"
  severity                   = "High"
  enabled                    = true
  depends_on                 = [azurerm_sentinel_log_analytics_workspace_onboarding.sentinel]
  query                      = <<-QUERY
    AppRequests
    | where AppRoleName contains "apim-${var.name_prefix}"
    | where ResultCode == "401"
    | summarize FailedAttempts = count() by bin(TimeGenerated, 5m)
    | where FailedAttempts > 20
  QUERY
  query_frequency            = "PT5M"
  query_period               = "PT5M"
  trigger_operator           = "GreaterThan"
  trigger_threshold          = 0
}

resource "azurerm_sentinel_alert_rule_scheduled" "waf_blocked_spike" {
  name                       = "${var.name_prefix}-waf-blocked-spike"
  log_analytics_workspace_id = var.log_analytics_id
  display_name               = "WAF Blocked Requests Spike"
  severity                   = "Medium"
  enabled                    = true
  depends_on                 = [azurerm_sentinel_log_analytics_workspace_onboarding.sentinel]
  query                      = <<-QUERY
    AzureDiagnostics
    | where Category == "FrontDoorWebApplicationFirewallLog"
    | summarize BlockedCount = count() by bin(TimeGenerated, 5m)
    | where BlockedCount > 50
  QUERY
  query_frequency            = "PT5M"
  query_period               = "PT5M"
  trigger_operator           = "GreaterThan"
  trigger_threshold          = 0
}

# --- Log Search Alerts on application telemetry ---
# Metric names and fields come from stss_shared/telemetry.py.

locals {
  app_alerts = {
    specialist_failures = {
      description = "Specialist tasks failing (error, unauthorized, expired or crashed)"
      severity    = 2
      window      = "PT15M"
      threshold   = 5
      measure     = "Failures"
      query       = <<-KQL
        AppMetrics
        | where Name == "agent.tasks"
        | where tostring(Properties.outcome) != "success"
        | summarize Failures = sum(Sum)
      KQL
    }
    specialist_timeouts = {
      description = "Supervisor timing out waiting for specialists (Service Bus delivery or worker down)"
      severity    = 2
      window      = "PT15M"
      threshold   = 3
      measure     = "Timeouts"
      query       = <<-KQL
        AppMetrics
        | where Name == "agent.fanout.results"
        | where tostring(Properties.outcome) == "timeout"
        | summarize Timeouts = sum(Sum)
      KQL
    }
    llm_failures = {
      description = "Azure OpenAI calls failing (APIM 401/403/429, model errors, timeouts)"
      severity    = 2
      window      = "PT15M"
      threshold   = 5
      measure     = "Failed"
      query       = <<-KQL
        AppMetrics
        | where Name == "llm.request.duration"
        | where tostring(Properties.success) == "false"
        | summarize Failed = sum(ItemCount)
      KQL
    }
    llm_token_budget = {
      description = "LLM token use over the hourly budget"
      severity    = 3
      window      = "PT1H"
      threshold   = var.llm_token_budget_per_hour
      measure     = "Tokens"
      query       = <<-KQL
        AppMetrics
        | where Name == "llm.tokens.total"
        | summarize Tokens = sum(Sum)
      KQL
    }
    app_exceptions = {
      description = "Unhandled exceptions in the agents or MCP server"
      severity    = 3
      window      = "PT15M"
      threshold   = 10
      measure     = "Exceptions"
      query       = <<-KQL
        AppExceptions
        | where AppRoleName startswith "${local.app_role_prefix}"
        | summarize Exceptions = count()
      KQL
    }
    security_event_spike = {
      description = "Spike in application security events (see Sentinel incidents for specifics)"
      severity    = 3
      window      = "PT15M"
      threshold   = 50
      measure     = "Events"
      query       = <<-KQL
        ${local.kql_security_events}
        | summarize Events = count()
      KQL
    }
  }
}

resource "azurerm_monitor_scheduled_query_rules_alert_v2" "app" {
  for_each = local.app_alerts

  name                    = "${var.name_prefix}-${replace(each.key, "_", "-")}"
  resource_group_name     = var.resource_group_name
  location                = var.location
  scopes                  = [var.log_analytics_id]
  description             = each.value.description
  severity                = each.value.severity
  evaluation_frequency    = each.value.window == "PT1H" ? "PT15M" : "PT5M"
  window_duration         = each.value.window
  auto_mitigation_enabled = true
  tags                    = var.tags

  criteria {
    query                   = each.value.query
    time_aggregation_method = "Total"
    metric_measure_column   = each.value.measure
    operator                = "GreaterThan"
    threshold               = each.value.threshold

    failing_periods {
      minimum_failing_periods_to_trigger_alert = 1
      number_of_evaluation_periods             = 1
    }
  }

  action {
    action_groups = [azurerm_monitor_action_group.main.id]
  }
}

# --- Service Bus ---
# Operational logs only: no message bodies (which carry sealed task tokens).

resource "azurerm_monitor_diagnostic_setting" "servicebus" {
  name                       = "ds-${var.name_prefix}-servicebus"
  target_resource_id         = var.servicebus_namespace_id
  log_analytics_workspace_id = var.log_analytics_id
  enabled_log {
    category = "OperationalLogs"
  }
  metric {
    category = "AllMetrics"
    enabled  = true
  }
}

resource "azurerm_monitor_metric_alert" "servicebus_dead_letters" {
  name                = "${var.name_prefix}-servicebus-dead-letters"
  resource_group_name = var.resource_group_name
  scopes              = [var.servicebus_namespace_id]
  description         = "Messages in a dead-letter queue: unauthorized, crashed or expired tasks"
  frequency           = "PT5M"
  severity            = 3
  window_size         = "PT15M"
  criteria {
    metric_namespace = "Microsoft.ServiceBus/namespaces"
    metric_name      = "DeadletteredMessages"
    aggregation      = "Maximum"
    operator         = "GreaterThan"
    threshold        = 0
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

resource "azurerm_monitor_metric_alert" "servicebus_backlog" {
  name                = "${var.name_prefix}-servicebus-backlog"
  resource_group_name = var.resource_group_name
  scopes              = [var.servicebus_namespace_id]
  description         = "Tasks piling up: specialists not receiving (scaled to zero or failing)"
  frequency           = "PT5M"
  severity            = 2
  window_size         = "PT15M"
  criteria {
    metric_namespace = "Microsoft.ServiceBus/namespaces"
    metric_name      = "ActiveMessages"
    aggregation      = "Maximum"
    operator         = "GreaterThan"
    threshold        = 20
  }
  action { action_group_id = azurerm_monitor_action_group.main.id }
}

# --- Sentinel: application security rules ---
# Built on security events from stss_shared.telemetry.security_event() (AppTraces).
# Entities map the caller (Entra object ID) and IP so incidents link to them.

locals {
  sentinel_app_rules = {
    task_token_tampering = {
      display_name = "STSS: Task token tampering"
      description  = "A specialist could not open a sealed task token: tampering, replay or a forged Service Bus message. Any occurrence is suspicious."
      severity     = "High"
      frequency    = "PT5M"
      period       = "PT5M"
      tactics      = ["CredentialAccess", "DefenseEvasion"]
      query        = <<-KQL
        ${local.kql_security_events}
        | where EventType == "task_token_invalid"
        | extend CallerOid = tostring(Properties.claimed_caller_oid), TaskId = tostring(Properties.task_id)
        | project TimeGenerated, Agent, Reason, CallerOid, TaskId, ClientIp
      KQL
    }
    gateway_bypass = {
      display_name = "STSS: Supervisor called around APIM"
      description  = "Repeated calls to the supervisor's public ingress without APIM's gateway token."
      severity     = "Medium"
      frequency    = "PT5M"
      period       = "PT15M"
      tactics      = ["DefenseEvasion", "InitialAccess"]
      query        = <<-KQL
        ${local.kql_security_events}
        | where EventType == "gateway_bypass"
        | summarize Attempts = count(), Reasons = make_set(Reason, 5), CallerOid = take_any(CallerOid) by ClientIp
        | where Attempts >= 3
      KQL
    }
    token_rejections = {
      display_name = "STSS: Burst of rejected tokens"
      description  = "Many invalid, expired or app-only tokens from one IP: token guessing or replay."
      severity     = "Medium"
      frequency    = "PT5M"
      period       = "PT15M"
      tactics      = ["CredentialAccess"]
      query        = <<-KQL
        ${local.kql_security_events}
        | where EventType in ("token_rejected", "app_token_as_user", "task_token_rejected")
        | summarize Attempts = count(), Reasons = make_set(Reason, 5), CallerOid = take_any(CallerOid) by ClientIp
        | where Attempts > 10
      KQL
    }
    delegation_denials = {
      display_name = "STSS: Repeated delegation denials"
      description  = "A user repeatedly asks for specialists their groups do not allow: probing for access."
      severity     = "Medium"
      frequency    = "PT15M"
      period       = "PT1H"
      tactics      = ["PrivilegeEscalation", "Discovery"]
      query        = <<-KQL
        ${local.kql_security_events}
        | where EventType == "delegation_denied"
        | summarize Denials = count(), Targets = make_set(tostring(Properties.target), 5), ClientIp = take_any(ClientIp) by CallerOid
        | where Denials >= 5
      KQL
    }
    outbound_blocked = {
      display_name = "STSS: Query to the web blocked"
      description  = "The outbound check stopped a web search query that held a restricted term, personal data or an amount: internal content nearly left the tenant. Review the user's recent turns."
      severity     = "Medium"
      frequency    = "PT15M"
      period       = "PT1H"
      tactics      = ["Exfiltration"]
      query        = <<-KQL
        ${local.kql_security_events}
        | where EventType in ("outbound_blocked", "context_withheld")
        | summarize Blocks = count(), Rules = make_set(tostring(Properties.rule), 5), ClientIp = take_any(ClientIp) by CallerOid
        | where Blocks >= 1
      KQL
    }
    harmful_content = {
      display_name = "STSS: Repeated harmful content from a user"
      description  = "Content Safety blocked several prompts or tool inputs from the same user: possible abuse or jailbreak attempts."
      severity     = "Medium"
      frequency    = "PT15M"
      period       = "PT1H"
      tactics      = ["Execution"]
      query        = <<-KQL
        ${local.kql_security_events}
        | where EventType == "content_blocked"
        | where tostring(Properties.direction) != "output"
        | summarize Blocks = count(), Categories = make_set(tostring(Properties.categories), 5), ClientIp = take_any(ClientIp) by CallerOid
        | where Blocks >= 3
      KQL
    }
    rate_limit_abuse = {
      display_name = "STSS: Sustained rate limiting of a user"
      description  = "A user hit the per-user rate limit many times: scripted use or denial of wallet."
      severity     = "Low"
      frequency    = "PT15M"
      period       = "PT1H"
      tactics      = ["Impact"]
      query        = <<-KQL
        ${local.kql_security_events}
        | where EventType == "rate_limited"
        | summarize Hits = count(), ClientIp = take_any(ClientIp) by CallerOid
        | where Hits > 20
      KQL
    }
    secret_access_denied = {
      display_name = "STSS: Repeated Key Vault secret access denials"
      description  = "A user repeatedly asks the MCP key_vault tool for secrets their groups may not read: probing for credentials."
      severity     = "Medium"
      frequency    = "PT15M"
      period       = "PT1H"
      tactics      = ["CredentialAccess", "Discovery"]
      query        = <<-KQL
        ${local.kql_security_events}
        | where EventType == "secret_access_denied"
        | summarize Denials = count(), Secrets = make_set(tostring(Properties.secret_name), 10), ClientIp = take_any(ClientIp) by CallerOid
        | where Denials >= 3
      KQL
    }
    openai_unauthorized = {
      display_name = "STSS: Unauthorized Azure OpenAI callers"
      description  = "APIM rejected many /openai calls with 403: a valid tenant token without the Agent role or a user scope is trying to use the models."
      severity     = "Medium"
      frequency    = "PT5M"
      period       = "PT15M"
      tactics      = ["Impact", "CredentialAccess"]
      query        = <<-KQL
        AppRequests
        | where AppRoleName contains "${local.apim_role}"
        | where Url has "/openai/" and ResultCode == "403"
        | summarize Rejections = count() by bin(TimeGenerated, 5m)
        | where Rejections > 10
        | extend CallerOid = "", ClientIp = ""
      KQL
    }
  }
}

resource "azurerm_sentinel_alert_rule_scheduled" "app" {
  for_each = local.sentinel_app_rules

  name                       = "${var.name_prefix}-${replace(each.key, "_", "-")}"
  log_analytics_workspace_id = var.log_analytics_id
  display_name               = each.value.display_name
  description                = each.value.description
  severity                   = each.value.severity
  enabled                    = true
  query_frequency            = each.value.frequency
  query_period               = each.value.period
  trigger_operator           = "GreaterThan"
  trigger_threshold          = 0
  tactics                    = each.value.tactics
  query                      = each.value.query
  depends_on                 = [azurerm_sentinel_log_analytics_workspace_onboarding.sentinel]

  entity_mapping {
    entity_type = "Account"
    field_mapping {
      identifier  = "AadUserId"
      column_name = "CallerOid"
    }
  }

  entity_mapping {
    entity_type = "IP"
    field_mapping {
      identifier  = "Address"
      column_name = "ClientIp"
    }
  }
}

# --- Shared KQL ---
# The Python apps report as AppRoleName "stss-pilot.<service>" (service.namespace
# + service.name in stss_shared/telemetry.py); APIM as "apim-<prefix> <region>".
# Security events are AppTraces written by stss_shared.telemetry.security_event().

locals {
  app_role_prefix = "stss-pilot."
  apim_role       = "apim-${var.name_prefix}"

  kql_security_events = <<-KQL
    AppTraces
    | where AppRoleName startswith "${local.app_role_prefix}"
    | where tostring(Properties.event_category) == "security"
    | extend EventType = tostring(Properties.event_type),
             Reason = tostring(Properties.reason),
             CallerOid = tostring(Properties.caller_oid),
             ClientIp = tostring(Properties.client_ip),
             Agent = tostring(Properties.agent)
  KQL
}

# --- Saved Searches ---

resource "azurerm_log_analytics_saved_search" "agent_traces" {
  name                       = "${var.name_prefix}-agent-traces"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Pilot"
  display_name               = "Agent Logs"
  query                      = <<-QUERY
    AppTraces
    | where AppRoleName startswith "${local.app_role_prefix}"
    | project TimeGenerated, AppRoleName, SeverityLevel, Message, OperationId, Properties
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "conversations" {
  name                       = "${var.name_prefix}-conversations"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Pilot"
  display_name               = "Agent Conversations (redacted)"
  query                      = <<-QUERY
    AppTraces
    | where AppRoleName startswith "${local.app_role_prefix}"
    | where tostring(Properties.event_category) == "conversation"
    | project TimeGenerated, AppRoleName, OperationId,
              TaskId = tostring(Properties.task_id),
              CallerOid = tostring(Properties.caller_oid),
              Prompt = tostring(Properties.prompt_redacted),
              Answer = tostring(Properties.answer_redacted)
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "security_events" {
  name                       = "${var.name_prefix}-security-events"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Pilot"
  display_name               = "Application Security Events"
  query                      = <<-QUERY
    ${local.kql_security_events}
    | project TimeGenerated, EventType, Reason, CallerOid, ClientIp, Agent, SeverityLevel, Properties
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "token_usage" {
  name                       = "${var.name_prefix}-token-usage"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Pilot"
  display_name               = "Token Consumption by Agent"
  query                      = <<-QUERY
    AppMetrics
    | where Name == "llm.tokens.total"
    | summarize TotalTokens = sum(Sum)
        by Agent = tostring(Properties.agent), Deployment = tostring(Properties.deployment),
           bin(TimeGenerated, 1h)
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "waf_activity" {
  name                       = "${var.name_prefix}-waf-activity"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Pilot"
  display_name               = "WAF Blocked & Rate Limited Requests"
  query                      = <<-QUERY
    AzureDiagnostics
    | where Category == "FrontDoorWebApplicationFirewallLog"
    | project TimeGenerated, ClientIP = column_ifexists("clientIP_s", ""), Action = column_ifexists("action_s", ""), RuleName = column_ifexists("ruleName_s", ""), PolicyName = column_ifexists("policyName_s", ""), Details = column_ifexists("details_msg_s", "")
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "frontdoor_traffic" {
  name                       = "${var.name_prefix}-frontdoor-traffic"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Pilot"
  display_name               = "Front Door Traffic Overview"
  query                      = <<-QUERY
    AzureDiagnostics
    | where Category == "FrontDoorAccessLog"
    | project TimeGenerated, ClientIP = column_ifexists("clientIP_s", ""), Method = column_ifexists("httpMethod_s", ""),
              Protocol = column_ifexists("protocol_s", ""), StatusCode = column_ifexists("httpStatusCode_d", real(null)),
              Url = column_ifexists("requestUri_s", ""), OriginResponse = column_ifexists("originResponseStatusCode_d", real(null)),
              WAFAction = column_ifexists("wafAction_s", "")
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "apim_errors" {
  name                       = "${var.name_prefix}-apim-errors"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Pilot"
  display_name               = "APIM Errors (4xx & 5xx)"
  query                      = <<-QUERY
    AppRequests
    | where AppRoleName contains "${local.apim_role}"
    | where Success == false
    | project TimeGenerated, Name, ResultCode, Url, DurationMs, Id
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "apim_latency" {
  name                       = "${var.name_prefix}-apim-latency"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Pilot"
  display_name               = "APIM Slow Requests (>3s)"
  query                      = <<-QUERY
    AppRequests
    | where AppRoleName contains "${local.apim_role}"
    | where DurationMs > 3000
    | project TimeGenerated, Name, ResultCode, DurationMs, Url
    | order by DurationMs desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "apim_traffic" {
  name                       = "${var.name_prefix}-apim-traffic"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Pilot"
  display_name               = "APIM Traffic by API"
  query                      = <<-QUERY
    AppRequests
    | where AppRoleName contains "${local.apim_role}"
    | summarize RequestCount = count(), AvgDuration = avg(DurationMs), ErrorCount = countif(Success == false) by Name, bin(TimeGenerated, 1h)
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "apim_auth_failures" {
  name                       = "${var.name_prefix}-apim-auth-failures"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "STSS Pilot"
  display_name               = "APIM Auth Failures (401/403)"
  query                      = <<-QUERY
    AppRequests
    | where AppRoleName contains "${local.apim_role}"
    | where ResultCode in ("401", "403")
    | project TimeGenerated, Name, ResultCode, Url, IpAddress = ClientIP
    | order by TimeGenerated desc
  QUERY
}

# --- Workbook ---
# Every panel queries the Log Analytics workspace (App Insights is
# workspace-based, so app telemetry, APIM, WAF and Sentinel data are all there).

locals {
  workbook_panels = [
    { title = "Requests by app", viz = "timechart", query = <<-KQL
        AppRequests
        | where AppRoleName startswith "${local.app_role_prefix}" or AppRoleName contains "${local.apim_role}"
        | summarize Requests = count() by AppRoleName, bin(TimeGenerated, 15m)
      KQL
    },
    { title = "Failed requests by app", viz = "timechart", query = <<-KQL
        AppRequests
        | where AppRoleName startswith "${local.app_role_prefix}" or AppRoleName contains "${local.apim_role}"
        | where Success == false
        | summarize Failures = count() by AppRoleName, bin(TimeGenerated, 15m)
      KQL
    },
    { title = "LLM tokens by agent", viz = "timechart", query = <<-KQL
        AppMetrics
        | where Name == "llm.tokens.total"
        | summarize Tokens = sum(Sum) by Agent = tostring(Properties.agent), bin(TimeGenerated, 1h)
      KQL
    },
    { title = "LLM average latency (ms) by agent", viz = "timechart", query = <<-KQL
        AppMetrics
        | where Name == "llm.request.duration"
        | summarize AvgMs = sum(Sum) / sum(ItemCount) by Agent = tostring(Properties.agent), bin(TimeGenerated, 15m)
      KQL
    },
    { title = "Specialist task outcomes", viz = "barchart", query = <<-KQL
        AppMetrics
        | where Name == "agent.tasks"
        | summarize Tasks = sum(Sum) by Subscription = tostring(Properties.subscription), Outcome = tostring(Properties.outcome)
      KQL
    },
    { title = "Supervisor results per specialist", viz = "barchart", query = <<-KQL
        AppMetrics
        | where Name == "agent.fanout.results"
        | summarize Results = sum(Sum) by Target = tostring(Properties.target), Outcome = tostring(Properties.outcome)
      KQL
    },
    { title = "Security events by type", viz = "timechart", query = <<-KQL
        ${local.kql_security_events}
        | summarize Events = count() by EventType, bin(TimeGenerated, 15m)
      KQL
    },
    { title = "Latest security events", viz = "table", query = <<-KQL
        ${local.kql_security_events}
        | project TimeGenerated, EventType, Reason, CallerOid, ClientIp, Agent
        | top 50 by TimeGenerated desc
      KQL
    },
    { title = "Sentinel incidents", viz = "table", query = <<-KQL
        SecurityIncident
        | summarize arg_max(TimeGenerated, *) by IncidentNumber
        | project TimeGenerated, IncidentNumber, Title, Severity, Status
        | top 50 by TimeGenerated desc
      KQL
    },
  ]
}

resource "azurerm_application_insights_workbook" "stss_operations" {
  # Stable GUID: uuid() would replace the workbook on every apply.
  name                = uuidv5("url", "https://stss-pilot/${var.name_prefix}/workbook/operations")
  resource_group_name = var.resource_group_name
  location            = var.location
  display_name        = "STSS Pilot Operations Dashboard"
  source_id           = lower(var.log_analytics_id)
  data_json = jsonencode({
    version = "Notebook/1.0"
    items = concat(
      [{
        type    = 1
        name    = "header"
        content = { json = "## STSS Pilot Operations\nAgent health, LLM usage, specialist outcomes and security events (app telemetry, APIM and Sentinel)." }
      }],
      [for i, p in local.workbook_panels : {
        type = 3
        name = "panel-${i}"
        content = {
          version                 = "KqlItem/1.0"
          title                   = p.title
          query                   = p.query
          size                    = 0
          visualization           = p.viz
          timeContext             = { durationMs = 86400000 }
          queryType               = 0
          resourceType            = "microsoft.operationalinsights/workspaces"
          crossComponentResources = [var.log_analytics_id]
        }
      }]
    )
    fallbackResourceIds = [var.log_analytics_id]
    "$schema"           = "https://github.com/Microsoft/Application-Insights-Workbooks/blob/master/schema/workbook.json"
  })
  tags = var.tags
}

# --- Dashboard ---

resource "azurerm_portal_dashboard" "stss_operations" {
  name                = "${var.name_prefix}-operations-dashboard"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
  dashboard_properties = jsonencode({
    lenses = {
      "0" : {
        order = 0
        parts = {
          "0" : {
            position = { x = 0, y = 0, rowSpan = 2, colSpan = 2 }
            metadata = {
              type = "Extension/HubsExtension/PartType/MarkdownPart"
              settings = {
                content = {
                  settings = {
                    content  = "# STSS Pilot\n## Operations Dashboard\n\n**Environment:** Pilot\n**Resource Group:** ${var.resource_group_name}"
                    title    = "STSS Pilot Overview"
                    subtitle = "Real-time monitoring"
                  }
                }
              }
            }
          }
        }
      }
    }
    metadata = {
      model = {
        timeRange = {
          value = {
            relative = { duration = 24, timeUnit = 1 }
          }
          type = "MsPortalFx.Composition.Configuration.ValueTypes.TimeRange"
        }
        filterLocale = { value = "en-us" }
        filters = {
          value = {
            MsPortalFx_TimeRange = {
              model = {
                format      = "utc"
                granularity = "auto"
                relative    = "24h"
              }
            }
          }
        }
      }
    }
  })
}

resource "azurerm_log_analytics_query_pack" "stss" {
  name                = "${var.name_prefix}-query-pack"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

# Query pack queries need GUID names; uuidv5 keeps them stable across applies.
locals {
  pack_queries = {
    agent_performance = {
      display_name = "Agent Performance Summary"
      categories   = ["monitor"]
      description  = "Request count, error rate and duration per agent"
      body         = <<-KQL
        AppRequests
        | where AppRoleName startswith "${local.app_role_prefix}"
        | summarize RequestCount = count(), ErrorCount = countif(Success == false),
                    ErrorRate = (countif(Success == false) * 100.0) / count(),
                    AvgDurationMs = avg(DurationMs), P95DurationMs = percentile(DurationMs, 95),
                    MaxDurationMs = max(DurationMs)
            by AppRoleName, bin(TimeGenerated, 1h)
        | order by TimeGenerated desc
      KQL
    }
    token_consumption = {
      display_name = "Token Consumption by Agent"
      categories   = ["monitor"]
      description  = "LLM tokens (prompt, completion, total) per agent and deployment"
      body         = <<-KQL
        AppMetrics
        | where Name in ("llm.tokens.total", "llm.tokens.prompt", "llm.tokens.completion")
        | summarize Tokens = sum(Sum)
            by Name, Agent = tostring(Properties.agent), Deployment = tostring(Properties.deployment),
               bin(TimeGenerated, 1h)
        | order by TimeGenerated desc
      KQL
    }
    llm_latency = {
      display_name = "LLM Latency and Failures"
      categories   = ["monitor"]
      description  = "Azure OpenAI call latency and failure count per agent"
      body         = <<-KQL
        AppMetrics
        | where Name == "llm.request.duration"
        | summarize Calls = sum(ItemCount), AvgMs = sum(Sum) / sum(ItemCount), MaxMs = max(Max),
                    Failed = sumif(ItemCount, tostring(Properties.success) == "false")
            by Agent = tostring(Properties.agent), Operation = tostring(Properties.operation),
               bin(TimeGenerated, 1h)
        | order by TimeGenerated desc
      KQL
    }
    specialist_outcomes = {
      display_name = "Specialist Task Outcomes"
      categories   = ["monitor"]
      description  = "Tasks per specialist by outcome (success, error, unauthorized, expired, crashed)"
      body         = <<-KQL
        AppMetrics
        | where Name == "agent.tasks"
        | summarize Tasks = sum(Sum)
            by Subscription = tostring(Properties.subscription), Outcome = tostring(Properties.outcome),
               bin(TimeGenerated, 1h)
        | order by TimeGenerated desc
      KQL
    }
    security_events = {
      display_name = "Security Events Summary"
      categories   = ["security"]
      description  = "App security events, APIM auth failures and WAF blocks"
      body         = <<-KQL
        union (
          ${local.kql_security_events}
          | project TimeGenerated, Source = "App", EventType, Detail = Reason, CallerOid, IpAddress = ClientIp
        ), (
          AppRequests
          | where AppRoleName contains "${local.apim_role}"
          | where ResultCode in ("401", "403")
          | project TimeGenerated, Source = "APIM", EventType = strcat("APIM_", ResultCode),
                    Detail = Url, CallerOid = "", IpAddress = ClientIP
        ), (
          AzureDiagnostics
          | where Category == "FrontDoorWebApplicationFirewallLog"
          | project TimeGenerated, Source = "WAF", EventType = "WAF_Blocked",
                    Detail = strcat(column_ifexists("action_s", ""), " - ", column_ifexists("ruleName_s", "")), CallerOid = "", IpAddress = column_ifexists("clientIP_s", "")
        )
        | order by TimeGenerated desc
      KQL
    }
    content_safety = {
      display_name = "Content Safety Moderation Events"
      categories   = ["security"]
      description  = "Inputs blocked and answers censored by Content Safety (text redacted)"
      body         = <<-KQL
        ${local.kql_security_events}
        | where EventType == "content_blocked"
        | project TimeGenerated, Agent, CallerOid,
                  Direction = tostring(Properties.direction),
                  Categories = tostring(Properties.categories),
                  Severity = tostring(Properties.severity),
                  Text = tostring(Properties.text_redacted)
        | order by TimeGenerated desc
      KQL
    }
    rate_limiting = {
      display_name = "Rate Limiting Events"
      categories   = ["monitor"]
      description  = "Callers that hit the per-user rate limit"
      body         = <<-KQL
        ${local.kql_security_events}
        | where EventType == "rate_limited"
        | summarize Hits = count() by CallerOid, ClientIp, Agent, bin(TimeGenerated, 15m)
        | order by TimeGenerated desc
      KQL
    }
  }
}

resource "azurerm_log_analytics_query_pack_query" "stss" {
  for_each = local.pack_queries

  name          = uuidv5("url", "https://stss-pilot/${var.name_prefix}/query/${each.key}")
  query_pack_id = azurerm_log_analytics_query_pack.stss.id
  display_name  = each.value.display_name
  categories    = each.value.categories
  description   = each.value.description
  body          = each.value.body
}

# --- Availability Tests ---

resource "azurerm_application_insights_standard_web_test" "frontend_availability" {
  name                    = "${var.name_prefix}-frontend-availability"
  resource_group_name     = var.resource_group_name
  location                = var.location
  application_insights_id = var.app_insights_id
  description             = "Ping test for frontend static website availability"
  enabled                 = true
  frequency               = 300
  timeout                 = 30
  retry_enabled           = true
  geo_locations           = ["us-tx-sn1-azr", "us-il-ch1-azr", "us-va-ash-azr", "emea-gb-db3-azr"]
  request {
    url = var.frontend_storage_primary_web_endpoint
  }
  # The provider adds the hidden-link tag from application_insights_id.
  tags = var.tags
}

resource "azurerm_application_insights_standard_web_test" "apim_availability" {
  name                    = "${var.name_prefix}-apim-availability"
  resource_group_name     = var.resource_group_name
  location                = var.location
  application_insights_id = var.app_insights_id
  description             = "Ping test for APIM gateway health endpoint"
  enabled                 = true
  frequency               = 300
  timeout                 = 30
  retry_enabled           = true
  geo_locations           = ["us-tx-sn1-azr", "us-il-ch1-azr", "us-va-ash-azr", "emea-gb-db3-azr"]
  request {
    url = var.apim_gateway_health_url
  }
  # The provider adds the hidden-link tag from application_insights_id.
  tags = var.tags
}

# --- Outputs ---

output "action_group_id" { value = azurerm_monitor_action_group.main.id }
# The workspace, once Sentinel is onboarded (for rules created in other modules).
output "sentinel_workspace_id" {
  value = azurerm_sentinel_log_analytics_workspace_onboarding.sentinel.workspace_id
}
output "workbook_id" { value = azurerm_application_insights_workbook.stss_operations.id }
output "dashboard_id" { value = azurerm_portal_dashboard.stss_operations.id }
output "query_pack_id" { value = azurerm_log_analytics_query_pack.stss.id }
