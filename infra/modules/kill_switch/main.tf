# Kill switch (Mode 1): the APIM side and its detection rules.
#
#   named value kill-switch-state      base64 JSON state, written by the CLI
#                                      (Terraform sets the initial empty state
#                                      and then ignores the value)
#   named value kill-switch-agent-ids  "<client id>=<agent_id>;..." so the
#                                      fragment can tell which agent's managed
#                                      identity called /openai
#   policy fragment stss-kill-switch    the inline check, included by the agent
#                                      (supervisor), aoai and outbound facade
#                                      (passthrough) policies
#   API governance                     GET /governance/kill-switch: the state
#                                      for the services' in-process checks
#                                      (Entra token for the agents API);
#                                      GET /governance/agents: the agent
#                                      registry with each agent's live kill
#                                      switch status
#   Sentinel rules + saved search      kill switch engaged / failing closed /
#                                      blocked traffic
#
# Used from infra/main.tf as module "kill_switch". The enforcement package, its
# events and the CLI that writes the state are in backend/kill_switch.

terraform {
  required_providers {
    azurerm = {
      source = "hashicorp/azurerm"
    }
  }
}

variable "name_prefix" { type = string }
variable "resource_group_name" { type = string }
variable "apim_name" { type = string }
variable "apim_id" { type = string }
variable "apim_gateway_url" { type = string }

# Workspace ID once Sentinel is onboarded (monitoring output
# sentinel_workspace_id), so the rules are created after onboarding.
variable "sentinel_workspace_id" { type = string }

# agent_id -> client ID of the agent's user-assigned managed identity.
variable "agent_client_ids" { type = map(string) }

# The agent registry as GET /governance/agents shows it: JSON, agent name ->
# kind, display name, description, owner, labels, user group (infra/main.tf,
# local.agent_catalog, from infra/agents.yaml).
variable "agent_catalog" { type = string }

# The platform access gate (root apim_platform_access.tf): the policy fragment
# both governance policies include after validate-jwt.
variable "platform_access_fragment" { type = string }

locals {
  empty_state = base64encode(jsonencode({ version = 0, updated_at = "", kills = [] }))
  agent_ids = join(";", [
    for agent, client_id in var.agent_client_ids : "${client_id}=${agent}"
  ])
}

resource "azurerm_api_management_named_value" "state" {
  name                = "kill-switch-state"
  resource_group_name = var.resource_group_name
  api_management_name = var.apim_name
  display_name        = "kill-switch-state"
  value               = local.empty_state
  secret              = false

  # Owned by the kill switch CLI after creation: `terraform apply` must never
  # silently release an engaged kill.
  lifecycle {
    ignore_changes = [value]
  }
}

resource "azurerm_api_management_named_value" "agent_ids" {
  name                = "kill-switch-agent-ids"
  resource_group_name = var.resource_group_name
  api_management_name = var.apim_name
  display_name        = "kill-switch-agent-ids"
  value               = local.agent_ids
  secret              = false
}

resource "azurerm_api_management_policy_fragment" "kill_switch" {
  api_management_id = var.apim_id
  name              = "stss-kill-switch"
  description       = "STSS kill switch: Agent / Route / Model / Global check (503 when killed)."
  format            = "xml"
  value             = file("${path.module}/policies/kill_switch_fragment.xml")

  # The fragment references both named values.
  depends_on = [
    azurerm_api_management_named_value.state,
    azurerm_api_management_named_value.agent_ids,
  ]
}

# --- Governance API: the state for the services ---

resource "azurerm_api_management_api" "governance" {
  name                = "governance"
  resource_group_name = var.resource_group_name
  api_management_name = var.apim_name
  revision            = "1"
  display_name        = "STSS Governance"
  path                = "governance"
  protocols           = ["https"]
  # Token-only like the other APIs (validate-jwt in governance.xml).
  subscription_required = false
}

resource "azurerm_api_management_api_operation" "kill_switch_state" {
  api_name            = azurerm_api_management_api.governance.name
  api_management_name = var.apim_name
  resource_group_name = var.resource_group_name
  operation_id        = "get-kill-switch"
  display_name        = "Kill switch state"
  method              = "GET"
  url_template        = "/kill-switch"
  description         = "The kill switch state polled by every service."
}

resource "azurerm_api_management_api_policy" "governance" {
  api_name            = azurerm_api_management_api.governance.name
  api_management_name = var.apim_name
  resource_group_name = var.resource_group_name
  xml_content = templatefile("${path.module}/policies/governance.xml", {
    platform_access_fragment = var.platform_access_fragment
  })

  # Also references {{tenant-id}} and {{agents-app-client-id}} (apim module).
  depends_on = [azurerm_api_management_named_value.state]
}

# GET /governance/agents: the registry (embedded at deploy time) merged with
# the live kill switch state. Its own operation policy, which skips the API
# policy above (that one answers every request with the kill switch state).
resource "azurerm_api_management_api_operation" "agents" {
  api_name            = azurerm_api_management_api.governance.name
  api_management_name = var.apim_name
  resource_group_name = var.resource_group_name
  operation_id        = "get-agents"
  display_name        = "Agent registry"
  method              = "GET"
  url_template        = "/agents"
  description         = "Every registered agent, its owner, and whether the kill switch blocks it."
}

resource "azurerm_api_management_api_operation_policy" "agents" {
  api_name            = azurerm_api_management_api.governance.name
  api_management_name = var.apim_name
  resource_group_name = var.resource_group_name
  operation_id        = azurerm_api_management_api_operation.agents.operation_id
  xml_content = templatefile("${path.module}/policies/governance_agents.xml", {
    registry_b64             = base64encode(var.agent_catalog)
    platform_access_fragment = var.platform_access_fragment
  })

  # Also references {{tenant-id}} and {{agents-app-client-id}} (apim module).
  depends_on = [azurerm_api_management_named_value.state]
}

resource "azurerm_api_management_api_release" "governance" {
  name   = "release-governance-${var.name_prefix}"
  api_id = azurerm_api_management_api.governance.id
}

# --- Detection: Sentinel rules on the kill switch events ---
# Events come from stss_kill_switch (kill_switch_state_changed,
# kill_switch_blocked) through stss_shared.telemetry.security_event(), and from
# the fragment's trace (source stss-kill-switch) in APIM's AppTraces.

locals {
  kql_kill_switch_events = <<-KQL
    AppTraces
    | where AppRoleName startswith "stss-pilot."
    | where tostring(Properties.event_category) == "security"
    | extend EventType = tostring(Properties.event_type),
             Reason = tostring(Properties.reason),
             Agent = tostring(Properties.agent),
             Version = tostring(Properties.version),
             Kills = tostring(Properties.kills),
             Incidents = tostring(Properties.incident_ids)
    | where EventType startswith "kill_switch_"
  KQL

  kill_switch_rules = {
    engaged = {
      display_name = "STSS: Kill switch engaged"
      description  = "A new kill switch state with engaged kills is being enforced. One alert per state version; confirm it matches an approved containment action."
      severity     = "High"
      frequency    = "PT5M"
      period       = "PT10M"
      tactics      = ["Impact"]
      query        = <<-KQL
        ${local.kql_kill_switch_events}
        | where EventType == "kill_switch_state_changed" and Kills != ""
        | summarize FirstSeen = min(TimeGenerated), Replicas = dcount(AppRoleName),
                    Services = make_set(AppRoleName, 10) by Version, Kills, Incidents
      KQL
    }
    fail_closed = {
      display_name = "STSS: Kill switch failing closed (state unavailable)"
      description  = "A service cannot read the kill switch state and refuses all work. Check APIM /governance/kill-switch and KILL_SWITCH_TOKEN_SCOPE (managed identity token)."
      severity     = "Medium"
      frequency    = "PT5M"
      period       = "PT10M"
      tactics      = ["Impact"]
      query        = <<-KQL
        ${local.kql_kill_switch_events}
        | where EventType == "kill_switch_blocked" and tostring(Properties.kill_reason) has "unavailable"
        | summarize Blocked = count() by Agent
      KQL
    }
    blocked_traffic = {
      display_name = "STSS: Calls blocked by the kill switch"
      description  = "Evidence that a killed scope is still being requested (and refused). Sustained traffic to a killed agent can indicate automation that needs to be stopped at the source."
      severity     = "Low"
      frequency    = "PT15M"
      period       = "PT15M"
      tactics      = ["Impact"]
      query        = <<-KQL
        ${local.kql_kill_switch_events}
        | where EventType == "kill_switch_blocked"
        | extend Point = tostring(Properties.enforcement_point),
                 Scope = strcat(tostring(Properties.scope), ":", tostring(Properties.target))
        | summarize Blocked = count(), Points = make_set(Point, 10) by Scope, Agent
        | where Blocked >= 10
      KQL
    }
  }
}

resource "azurerm_sentinel_alert_rule_scheduled" "kill_switch" {
  for_each = local.kill_switch_rules

  name                       = "${var.name_prefix}-kill-switch-${replace(each.key, "_", "-")}"
  log_analytics_workspace_id = var.sentinel_workspace_id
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
}

resource "azurerm_log_analytics_saved_search" "kill_switch" {
  name                       = "${var.name_prefix}-kill-switch-activity"
  log_analytics_workspace_id = var.sentinel_workspace_id
  category                   = "STSS Pilot"
  display_name               = "Kill switch activity"
  query                      = <<-KQL
    union
      (${local.kql_kill_switch_events}
       | project TimeGenerated, Source = AppRoleName, EventType, Version, Kills,
                 Point = tostring(Properties.enforcement_point), Reason),
      (AppTraces
       | where Message startswith "Kill switch blocked"
       | project TimeGenerated, Source = AppRoleName, EventType = "apim_blocked",
                 Version = "", Kills = tostring(Properties.kill_switch_scope),
                 Point = "apim", Reason = Message)
    | order by TimeGenerated desc
  KQL
}

output "fragment_name" {
  description = "Policy fragment to include in APIM API policies."
  value       = azurerm_api_management_policy_fragment.kill_switch.name
}

output "state_named_value_id" {
  description = "The kill-switch-state named value (scope of the kill switch writer role, infra/access)."
  value       = azurerm_api_management_named_value.state.id
}

output "state_url" {
  description = "KILL_SWITCH_STATE_URL for the services."
  value       = "${trimsuffix(var.apim_gateway_url, "/")}/governance/kill-switch"
}
