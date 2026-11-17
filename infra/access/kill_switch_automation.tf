# --- Automatic containment: who may switch the platform off ---
# The kill-switch job (caj-<prefix>-kill-switch) writes the kill state; the
# containment playbook (la-<prefix>-kill-switch) starts that job; Sentinel runs
# the playbook. Granted here, by an operator, never by CI: the platform's apply
# identity must not be able to give itself (or anything it creates) the power
# to stop the platform. Resources: infra/modules/kill_switch_automation.
#
# Skipped until the platform state has the targets (platform apply first).

locals {
  ks = try(local.t.kill_switch_automation, null)
  # One switch for every resource below.
  ks_count = local.ks == null ? 0 : 1
}

# The kill state only: read, write and list the one named value. Not API
# Management Service Contributor (which could change every API and policy).
resource "azurerm_role_definition" "kill_switch_writer" {
  count = local.ks_count

  name        = "${var.name_prefix} Kill switch writer"
  scope       = local.t.resource_group_id
  description = "Read and write the APIM named value kill-switch-state (automatic containment). Nothing else in API Management."

  permissions {
    actions = [
      "Microsoft.ApiManagement/service/namedValues/read",
      "Microsoft.ApiManagement/service/namedValues/write",
      "Microsoft.ApiManagement/service/namedValues/listValue/action",
    ]
  }

  assignable_scopes = [local.t.resource_group_id]
}

resource "azurerm_role_assignment" "kill_switch_writer" {
  count = local.ks_count

  scope              = local.ks.named_value_id
  role_definition_id = azurerm_role_definition.kill_switch_writer[0].role_definition_resource_id
  principal_id       = local.ks.job_principal_id
}

# Start the one job and read its executions: the playbook cannot change the
# job's definition (image, identity, environment, allowlist).
resource "azurerm_role_definition" "kill_switch_job_starter" {
  count = local.ks_count

  name        = "${var.name_prefix} Kill switch job starter"
  scope       = local.t.resource_group_id
  description = "Start the kill-switch Container Apps job and read its executions (containment playbook). Cannot change the job."

  permissions {
    actions = [
      "Microsoft.App/jobs/read",
      "Microsoft.App/jobs/start/action",
      "Microsoft.App/jobs/executions/read",
    ]
  }

  assignable_scopes = [local.t.resource_group_id]
}

resource "azurerm_role_assignment" "kill_switch_job_starter" {
  count = local.ks_count

  scope              = local.ks.job_id
  role_definition_id = azurerm_role_definition.kill_switch_job_starter[0].role_definition_resource_id
  principal_id       = local.ks.playbook_principal_id
}

# The playbook reads the incident and comments on it.
resource "azurerm_role_assignment" "kill_switch_playbook_responder" {
  count = local.ks_count

  scope                = local.ks.sentinel_workspace_id
  role_definition_name = "Microsoft Sentinel Responder"
  principal_id         = local.ks.playbook_principal_id
}

# Sentinel's own service principal (Azure Security Insights, the same app ID in
# every tenant) may run playbooks in this resource group: what lets the
# automation rule start the playbook.
data "azuread_service_principal" "security_insights" {
  count     = local.ks_count
  client_id = "98785600-1bb7-4fb9-b9fa-19afe2c8a360"
}

resource "azurerm_role_assignment" "sentinel_runs_playbooks" {
  count = local.ks_count

  scope                = local.t.resource_group_id
  role_definition_name = "Microsoft Sentinel Automation Contributor"
  principal_id         = data.azuread_service_principal.security_insights[0].object_id
}
