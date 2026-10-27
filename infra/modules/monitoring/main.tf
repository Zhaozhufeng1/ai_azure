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

# --- Action Group ---

resource "azurerm_monitor_action_group" "main" {
  name                = "${var.name_prefix}-monitoring-ag"
  resource_group_name = var.resource_group_name
  short_name          = "igm-monitor"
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
}

resource "azurerm_monitor_diagnostic_setting" "storage_frontend" {
  name                       = "ds-${var.name_prefix}-storage-frontend"
  target_resource_id         = var.frontend_storage_id
  log_analytics_workspace_id = var.log_analytics_id
  metric {
    category = "Transaction"
    enabled  = true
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

# --- Saved Searches ---

resource "azurerm_log_analytics_saved_search" "agent_traces" {
  name                       = "${var.name_prefix}-agent-traces"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "IGM Pilot"
  display_name               = "Agent Conversation Traces"
  query                      = <<-QUERY
    AppTraces
    | where AppRoleName startswith "ca-${var.name_prefix}"
    | where Message contains "agent" or Message contains "conversation"
    | project TimeGenerated, AppRoleName, Message, SeverityLevel
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "token_usage" {
  name                       = "${var.name_prefix}-token-usage"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "IGM Pilot"
  display_name               = "Token Consumption by Agent"
  query                      = <<-QUERY
    AppMetrics
    | where AppRoleName startswith "ca-${var.name_prefix}"
    | where Name == "llm.tokens.total"
    | summarize TotalTokens = sum(Value) by AppRoleName, bin(TimeGenerated, 1h)
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "waf_activity" {
  name                       = "${var.name_prefix}-waf-activity"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "IGM Pilot"
  display_name               = "WAF Blocked & Rate Limited Requests"
  query                      = <<-QUERY
    AzureDiagnostics
    | where Category == "FrontDoorWebApplicationFirewallLog"
    | project TimeGenerated, ClientIP = clientIP_s, Action = action_s, RuleName = ruleName_s, PolicyName = policyName_s, Details = details_msg_s
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "frontdoor_traffic" {
  name                       = "${var.name_prefix}-frontdoor-traffic"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "IGM Pilot"
  display_name               = "Front Door Traffic Overview"
  query                      = <<-QUERY
    AzureDiagnostics
    | where Category == "FrontDoorAccessLog"
    | project TimeGenerated, ClientIP = clientIP_s, Method = httpMethod_s,
              Protocol = protocol_s, StatusCode = httpStatusCode_d,
              Url = requestUri_s, OriginResponse = originResponseStatusCode_d,
              WAFAction = wafAction_s
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "apim_errors" {
  name                       = "${var.name_prefix}-apim-errors"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "IGM Pilot"
  display_name               = "APIM Errors (4xx & 5xx)"
  query                      = <<-QUERY
    AppRequests
    | where AppRoleName contains "apim-${var.name_prefix}"
    | where Success == false
    | project TimeGenerated, Name, ResultCode, Url, DurationMs, Id
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "apim_latency" {
  name                       = "${var.name_prefix}-apim-latency"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "IGM Pilot"
  display_name               = "APIM Slow Requests (>3s)"
  query                      = <<-QUERY
    AppRequests
    | where AppRoleName contains "apim-${var.name_prefix}"
    | where DurationMs > 3000
    | project TimeGenerated, Name, ResultCode, DurationMs, Url
    | order by DurationMs desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "apim_traffic" {
  name                       = "${var.name_prefix}-apim-traffic"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "IGM Pilot"
  display_name               = "APIM Traffic by API"
  query                      = <<-QUERY
    AppRequests
    | where AppRoleName contains "apim-${var.name_prefix}"
    | summarize RequestCount = count(), AvgDuration = avg(DurationMs), ErrorCount = countif(Success == false) by Name, bin(TimeGenerated, 1h)
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_saved_search" "apim_auth_failures" {
  name                       = "${var.name_prefix}-apim-auth-failures"
  log_analytics_workspace_id = var.log_analytics_id
  category                   = "IGM Pilot"
  display_name               = "APIM Auth Failures (401/403)"
  query                      = <<-QUERY
    AppRequests
    | where AppRoleName contains "apim-${var.name_prefix}"
    | where ResultCode in ("401", "403")
    | project TimeGenerated, Name, ResultCode, Url, IpAddress = clientIP
    | order by TimeGenerated desc
  QUERY
}

# --- Workbook ---

resource "azurerm_application_insights_workbook" "igm_operations" {
  name                = uuid()
  resource_group_name = var.resource_group_name
  location            = var.location
  display_name        = "IGM Pilot Operations Dashboard"
  data_json = jsonencode({
    version = "Notebook/1.0"
    items = [
      {
        type    = 1
        content = { json = "## IGM Pilot Operations Dashboard\n\n### Overview\nThis workbook provides a consolidated view of all IGM Pilot services, including agent health, API performance, token consumption, and security events." }
        name    = "header"
      }
    ]
    fallbackResourceIds = [var.log_analytics_id]
    fromTemplateId      = "sentinel-Workbook"
    "$schema"           = "https://github.com/Microsoft/Application-Insights-Workbooks/blob/master/schema/workbook.json"
  })
  tags = var.tags
}

# --- Dashboard ---

resource "azurerm_portal_dashboard" "igm_operations" {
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
                    content  = "# IGM Pilot\n## Operations Dashboard\n\n**Environment:** Pilot\n**Resource Group:** ${var.resource_group_name}"
                    title    = "IGM Pilot Overview"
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

resource "azurerm_log_analytics_query_pack" "igm" {
  name                = "${var.name_prefix}-query-pack"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

resource "azurerm_log_analytics_query_pack_query" "agent_performance" {
  name          = uuid()
  query_pack_id = azurerm_log_analytics_query_pack.igm.id
  display_name  = "Agent Performance Summary"
  categories    = ["monitor"]
  description   = "Shows request count, error rate, and average duration per agent"
  body          = <<-QUERY
    AppRequests
    | where AppRoleName startswith "ca-${var.name_prefix}"
    | summarize RequestCount = count(), ErrorCount = countif(Success == false), ErrorRate = (countif(Success == false) * 100.0) / count(), AvgDurationMs = avg(DurationMs), P95DurationMs = percentile(DurationMs, 95), MaxDurationMs = max(DurationMs) by AppRoleName, bin(TimeGenerated, 1h)
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_query_pack_query" "token_consumption" {
  name          = uuid()
  query_pack_id = azurerm_log_analytics_query_pack.igm.id
  display_name  = "Token Consumption by Agent"
  categories    = ["monitor"]
  description   = "Shows total token consumption per agent over time"
  body          = <<-QUERY
    AppMetrics
    | where AppRoleName startswith "ca-${var.name_prefix}"
    | where Name == "llm.tokens.total"
    | summarize TotalTokens = sum(Value) by AppRoleName, bin(TimeGenerated, 1h)
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_query_pack_query" "security_events" {
  name          = uuid()
  query_pack_id = azurerm_log_analytics_query_pack.igm.id
  display_name  = "Security Events Summary"
  categories    = ["security"]
  description   = "Shows security-related events from APIM auth failures and WAF blocks"
  body          = <<-QUERY
    union (
      AppRequests
      | where AppRoleName contains "apim-${var.name_prefix}"
      | where ResultCode in ("401", "403")
      | project TimeGenerated, EventType = "APIM_AuthFailure", Detail = strcat(ResultCode, " - ", Url), IpAddress = clientIP
    ), (
      AzureDiagnostics
      | where Category == "FrontDoorWebApplicationFirewallLog"
      | project TimeGenerated, EventType = "WAF_Blocked", Detail = strcat(action_s, " - ", ruleName_s), IpAddress = clientIP_s
    )
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_query_pack_query" "content_safety" {
  name          = uuid()
  query_pack_id = azurerm_log_analytics_query_pack.igm.id
  display_name  = "Content Safety Moderation Events"
  categories    = ["security"]
  description   = "Shows content safety moderation results and blocked content"
  body          = <<-QUERY
    AppTraces
    | where AppRoleName startswith "ca-${var.name_prefix}"
    | where Message contains "content_safety" or Message contains "moderation"
    | project TimeGenerated, AppRoleName, Message, SeverityLevel
    | order by TimeGenerated desc
  QUERY
}

resource "azurerm_log_analytics_query_pack_query" "rate_limiting" {
  name          = uuid()
  query_pack_id = azurerm_log_analytics_query_pack.igm.id
  display_name  = "Rate Limiting Events"
  categories    = ["monitor"]
  description   = "Shows rate limiting events and throttled requests"
  body          = <<-QUERY
    AppTraces
    | where AppRoleName startswith "ca-${var.name_prefix}"
    | where Message contains "rate_limit" or Message contains "throttl"
    | project TimeGenerated, AppRoleName, Message, SeverityLevel
    | order by TimeGenerated desc
  QUERY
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
  tags = merge(var.tags, { "hidden-link:${var.app_insights_id}" = "Resource" })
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
  tags = merge(var.tags, { "hidden-link:${var.app_insights_id}" = "Resource" })
}

# --- Outputs ---

output "action_group_id" { value = azurerm_monitor_action_group.main.id }
output "workbook_id" { value = azurerm_application_insights_workbook.igm_operations.id }
output "dashboard_id" { value = azurerm_portal_dashboard.igm_operations.id }
output "query_pack_id" { value = azurerm_log_analytics_query_pack.igm.id }
