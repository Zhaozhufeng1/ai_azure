# --- Automatic containment: Sentinel -> playbook -> kill-switch job ---
#
#   detection rule (here)  --incident-->  automation rule (here, behind `enabled`)
#     --> playbook la-<prefix>-kill-switch (Logic App, system identity)
#           maps the incident's analytics rule to one kill (kill_map below),
#           emails the approvers (Approve / Reject, `approval_timeout`; no answer
#           = nothing engaged), then starts the job with that kill, waits for
#           it, and comments on the incident
#     --> job caj-<prefix>-kill-switch (manual trigger, own identity)
#           python -m stss_kill_switch engage <scope> <target> --reason "auto: ..."
#           --incident SENTINEL-<n> --verify
#     --> APIM named value kill-switch-state (new version) --> every service
#
# The job runs the same CLI as operators: manifest validation, ETag concurrency,
# versioning and --verify are not re-implemented in the playbook. In automation
# mode (KILL_SWITCH_AUTOMATION_ALLOWED) the CLI itself only engages the kills in
# kill_map, never global or the supervisor agent, never releases, and allows at
# most `max_automatic_kills_per_hour` (backend/kill_switch/stss_kill_switch/automation.py).
#
# No inbound endpoint anywhere: the playbook starts the job through ARM with its
# managed identity; the job has no ingress.
#
# Roles: AcrPull here (as the curator); the KillSwitch.Read app role in
# infra/modules/identity; who may write the kill state and start the job, and
# Sentinel's permission to run the playbook, in infra/access (operators only:
# whoever holds them can switch the platform off).
#
# Approval: Office 365 Outlook "Send approval email" through the API connection
# con-<prefix>-office365. That connector has no managed identity option: an
# operator authorizes it once in the portal with the sending mailbox account
# (Azure keeps that delegated token). Until then, or if the token expires,
# approval fails and nothing is engaged (the failed-containment alert fires).
#
# Three steps, as doc_ingest's events: apply (resources), `make access-apply`
# (grants) and authorize the Outlook connection, then set
# kill_switch_automation_enabled = true and apply again (the automation rule,
# which needs Sentinel's permission on the playbook).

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
variable "subscription_id" { type = string }
variable "tags" { type = map(string) }
variable "aca_environment_id" { type = string }
variable "acr_id" { type = string }
variable "acr_login_server" { type = string }
variable "image" {
  type        = string
  description = "Kill-switch job image (backend/kill_switch/Dockerfile; deploy.yml rolls it)."
}
variable "apim_name" { type = string }
variable "apim_gateway_url" { type = string }
# The workspace with Sentinel onboarded (rules, automation rule, playbook logs).
variable "sentinel_workspace_id" { type = string }
variable "enabled" {
  type        = bool
  description = "Create the automation rule (after infra/access has granted the roles)."
}
variable "web_egress_min_blocks" {
  type        = number
  description = "Outbound-check blocks in 15 minutes that trigger automatic containment of web search."
}
variable "web_egress_min_users" {
  type        = number
  description = "Distinct users among those blocks (one user probing is a user problem, not a component one)."
}
variable "max_automatic_kills_per_hour" { type = number }
variable "approval_required" {
  type        = bool
  description = "Ask the approvers before engaging (Outlook approval email)."
}
variable "approvers" {
  type        = list(string)
  description = "Individual approver email addresses: the approval email goes to them, and only their answers count."
}
variable "approval_timeout" {
  type        = string
  description = "How long to wait for an answer (ISO 8601 duration). No answer = nothing engaged."
}

data "azurerm_resource_group" "rg" {
  name = var.resource_group_name
}

data "azurerm_client_config" "current" {}

# --- Detection: the rule that may trigger automatic containment ---
# Separate from the per-user rules in modules/monitoring: those describe one
# user's behaviour (a kill switch would stop everyone). This one fires when the
# outbound check blocks web queries from several users in a short window, which
# points at the component (prompt injection, a leaking prompt, a bad release).

resource "azurerm_sentinel_alert_rule_scheduled" "web_egress" {
  name                       = "${var.name_prefix}-auto-web-egress"
  log_analytics_workspace_id = var.sentinel_workspace_id
  display_name               = "STSS: Web egress blocked across users (automatic containment)"
  description                = "The outbound check blocked web search queries holding internal content for several users within 15 minutes. Mapped to automatic containment: route *:web_search is killed by the kill-switch playbook (when enabled). Investigate, then release with python -m stss_kill_switch release route '*:web_search'."
  severity                   = "High"
  enabled                    = true
  query_frequency            = "PT5M"
  query_period               = "PT15M"
  trigger_operator           = "GreaterThan"
  trigger_threshold          = 0
  tactics                    = ["Exfiltration"]
  query                      = <<-KQL
    AppTraces
    | where AppRoleName startswith "stss-pilot."
    | where tostring(Properties.event_category) == "security"
    | where tostring(Properties.event_type) == "outbound_blocked"
    | summarize Blocks = count(), Users = dcount(tostring(Properties.caller_oid)),
                Rules = make_set(tostring(Properties.rule), 5)
    | extend Tool = "web_search"
    | where Blocks >= ${var.web_egress_min_blocks} and Users >= ${var.web_egress_min_users}
  KQL

  # What the incident is about, for the playbook comment and the analyst.
  custom_details = {
    Tool   = "Tool"
    Blocks = "Blocks"
    Users  = "Users"
  }
}

locals {
  # Analytics rule -> the one kill it may engage. The automation rule runs the
  # playbook only for these rules; the job's allowlist is built from the values.
  kill_rules = {
    (azurerm_sentinel_alert_rule_scheduled.web_egress.id) = {
      scope    = "route"
      target   = "*:web_search"
      approval = var.approval_required
    }
  }
  # Incidents report rule IDs in varying case: the playbook compares lower case.
  kill_map = { for id, kill in local.kill_rules : lower(id) => kill }
  allowed  = join(",", distinct([for kill in values(local.kill_rules) : "${kill.scope}:${kill.target}"]))
}

# --- The job: the kill switch CLI with its own identity ---

resource "azurerm_user_assigned_identity" "job" {
  name                = "id-${var.name_prefix}-kill-switch"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

resource "azurerm_role_assignment" "job_pull" {
  scope                = var.acr_id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.job.principal_id
}

resource "azurerm_container_app_job" "kill_switch" {
  name                         = "caj-${var.name_prefix}-kill-switch"
  location                     = var.location
  resource_group_name          = var.resource_group_name
  container_app_environment_id = var.aca_environment_id
  replica_timeout_in_seconds   = 600
  # No automatic retry: a failed engage is reported (incident comment, failed
  # playbook run, alert) and decided by a person, not repeated blindly.
  replica_retry_limit   = 0
  workload_profile_name = "Consumption" # as Azure reports it
  tags                  = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.job.id]
  }

  registry {
    server   = var.acr_login_server
    identity = azurerm_user_assigned_identity.job.id
  }

  manual_trigger_config {
    parallelism              = 1
    replica_completion_count = 1
  }

  template {
    container {
      name   = "kill-switch"
      image  = var.image
      cpu    = 0.25
      memory = "0.5Gi"
      # The playbook overrides the arguments with `engage ...` per execution.
      command = ["python", "-m", "stss_kill_switch"]
      args    = ["status"]

      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.job.client_id
      }
      env {
        name  = "AZURE_SUBSCRIPTION_ID"
        value = var.subscription_id
      }
      env {
        name  = "RESOURCE_GROUP"
        value = var.resource_group_name
      }
      env {
        name  = "APIM_NAME"
        value = var.apim_name
      }
      env {
        name  = "APIM_BASE_URL"
        value = var.apim_gateway_url
      }
      env {
        # --verify reads GET /governance/kill-switch with this identity
        # (KillSwitch.Read app role, infra/modules/identity).
        name  = "KILL_SWITCH_TOKEN_SCOPE"
        value = "api://stss-pilot-agents/.default"
      }
      env {
        # Automation mode: only these kills, never release (automation.py).
        name  = "KILL_SWITCH_AUTOMATION_ALLOWED"
        value = local.allowed
      }
      env {
        name  = "KILL_SWITCH_AUTOMATION_MAX_PER_HOUR"
        value = tostring(var.max_automatic_kills_per_hour)
      }
    }
  }

  # deploy.yml / make rollout set the image tag.
  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }

  depends_on = [azurerm_role_assignment.job_pull]
}

# --- The playbook (Logic App, Consumption) ---

locals {
  arm          = "https://management.azure.com"
  jobs_api     = "2024-03-01"
  sentinel_api = "/subscriptions/${var.subscription_id}/providers/Microsoft.Web/locations/${var.location}/managedApis/azuresentinel"
  msi = {
    type     = "ManagedServiceIdentity"
    audience = "https://management.azure.com/"
  }
  office365_api = "/subscriptions/${var.subscription_id}/providers/Microsoft.Web/locations/${var.location}/managedApis/office365"
  sentinel_host = {
    connection = { name = "@parameters('$connections')['azuresentinel']['connectionId']" }
  }
  office365_host = {
    connection = { name = "@parameters('$connections')['office365']['connectionId']" }
  }
  incident    = "triggerBody()?['object']?['properties']"
  incident_id = "@triggerBody()?['object']?['id']"

  # Logic App expressions start with @; HCL interpolates only ${...}.
  definition = {
    "$schema"      = "https://schema.management.azure.com/providers/Microsoft.Logic/schemas/2016-06-01/workflowdefinition.json#"
    contentVersion = "1.0.0.0"
    parameters = {
      "$connections"  = { type = "Object", defaultValue = {} }
      killMap         = { type = "Object", defaultValue = {} }
      jobId           = { type = "String", defaultValue = "" }
      approvers       = { type = "Array", defaultValue = [] }
      approvalTimeout = { type = "String", defaultValue = "PT15M" }
    }
    triggers = {
      Microsoft_Sentinel_incident = {
        type = "ApiConnectionWebhook"
        inputs = {
          body = { callback_url = "@{listCallbackUrl()}" }
          host = local.sentinel_host
          path = "/incident-creation"
        }
      }
    }
    actions = {
      Initialize_status = {
        type     = "InitializeVariable"
        runAfter = {}
        inputs   = { variables = [{ name = "status", type = "string", value = "NotStarted" }] }
      }
      # NotRequired | Approve | Reject | NoAnswer | ApprovalFailed | UnknownApprover
      Initialize_decision = {
        type     = "InitializeVariable"
        runAfter = { Initialize_status = ["Succeeded"] }
        inputs   = { variables = [{ name = "decision", type = "string", value = "NotRequired" }] }
      }
      Initialize_approver = {
        type     = "InitializeVariable"
        runAfter = { Initialize_decision = ["Succeeded"] }
        inputs   = { variables = [{ name = "approver", type = "string", value = "" }] }
      }
      # The incident's analytics rules that have a kill mapped.
      Matching_rules = {
        type     = "Query"
        runAfter = { Initialize_approver = ["Succeeded"] }
        inputs = {
          from  = "@coalesce(triggerBody()?['object']?['properties']?['relatedAnalyticRuleIds'], createArray())"
          where = "@contains(parameters('killMap'), toLower(item()))"
        }
      }
      Mapped = {
        type       = "If"
        runAfter   = { Matching_rules = ["Succeeded"] }
        expression = { and = [{ greater = ["@length(body('Matching_rules'))", 0] }] }
        actions = {
          Kill = {
            type     = "Compose"
            runAfter = {}
            inputs   = "@parameters('killMap')[toLower(first(body('Matching_rules')))]"
          }
          # Ask the approvers when the mapped kill requires it. The email
          # waits up to approval_timeout; no answer means nothing is engaged.
          Ask_approval = {
            type       = "If"
            runAfter   = { Kill = ["Succeeded"] }
            expression = { and = [{ equals = ["@outputs('Kill')?['approval']", true] }] }
            actions = {
              Send_approval_email = {
                type     = "ApiConnectionWebhook"
                runAfter = {}
                limit    = { timeout = var.approval_timeout }
                inputs = {
                  host = local.office365_host
                  path = "/approvalmail/$subscriptions"
                  body = {
                    NotificationUrl = "@{listCallbackUrl()}"
                    Message = {
                      To                         = "@{join(parameters('approvers'), ';')}"
                      Subject                    = "[STSS kill switch] Approve automatic containment: @{outputs('Kill')?['scope']} @{outputs('Kill')?['target']} (incident @{${local.incident}?['incidentNumber']})"
                      Options                    = "Approve, Reject"
                      Importance                 = "High"
                      HideHTMLMessage            = false
                      ShowHTMLConfirmationDialog = true
                      Body                       = "<p>Sentinel raised incident <b>@{${local.incident}?['incidentNumber']}</b> (@{${local.incident}?['severity']}): <b>@{${local.incident}?['title']}</b>.</p><p>Automatic containment wants to engage the kill switch <code>@{outputs('Kill')?['scope']} @{outputs('Kill')?['target']}</code> for <b>every user</b> until an operator releases it.</p><p><a href=\"@{${local.incident}?['incidentUrl']}\">Open the incident</a></p><p><b>Approve</b> engages it now. <b>Reject</b> engages nothing. <b>No answer within @{parameters('approvalTimeout')}</b> engages nothing and raises the 'Automatic containment failed' alert so an operator decides.</p>"
                    }
                  }
                }
              }
              # Only a listed approver's answer counts (an approval link can be forwarded).
              Record_answer = {
                type     = "SetVariable"
                runAfter = { Send_approval_email = ["Succeeded"] }
                inputs = {
                  name  = "decision"
                  value = "@{if(contains(parameters('approvers'), toLower(coalesce(body('Send_approval_email')?['UserEmailAddress'], ''))), coalesce(body('Send_approval_email')?['SelectedOption'], 'NoAnswer'), 'UnknownApprover')}"
                }
              }
              Record_approver = {
                type     = "SetVariable"
                runAfter = { Record_answer = ["Succeeded"] }
                inputs = {
                  name  = "approver"
                  value = "@{coalesce(body('Send_approval_email')?['UserEmailAddress'], '')}"
                }
              }
              Record_no_answer = {
                type     = "SetVariable"
                runAfter = { Send_approval_email = ["TimedOut"] }
                inputs   = { name = "decision", value = "NoAnswer" }
              }
              Record_approval_error = {
                type     = "SetVariable"
                runAfter = { Send_approval_email = ["Failed"] }
                inputs   = { name = "decision", value = "ApprovalFailed" }
              }
            }
            else = { actions = {} }
          }
          Approved = {
            type     = "If"
            runAfter = { Ask_approval = ["Succeeded", "Failed"] }
            expression = {
              or = [
                { equals = ["@variables('decision')", "NotRequired"] },
                { equals = ["@variables('decision')", "Approve"] },
              ]
            }
            actions = {
              # The job's current container (image set by deploy.yml, env from
              # Terraform), so the execution only changes the arguments.
              Get_job = {
                type     = "Http"
                runAfter = {}
                inputs = {
                  method         = "GET"
                  uri            = "${local.arm}@{parameters('jobId')}?api-version=${local.jobs_api}"
                  authentication = local.msi
                }
              }
              Start_job = {
                type     = "Http"
                runAfter = { Get_job = ["Succeeded"] }
                inputs = {
                  method         = "POST"
                  uri            = "${local.arm}@{parameters('jobId')}/start?api-version=${local.jobs_api}"
                  authentication = local.msi
                  body = {
                    containers = [
                      "@setProperty(first(body('Get_job')?['properties']?['template']?['containers']), 'args', createArray('engage', outputs('Kill')?['scope'], outputs('Kill')?['target'], '--reason', concat('auto: Sentinel ', string(triggerBody()?['object']?['properties']?['title']), if(empty(variables('approver')), '', concat(' (approved by ', variables('approver'), ')'))), '--incident', concat('SENTINEL-', string(triggerBody()?['object']?['properties']?['incidentNumber'])), '--verify'))",
                    ]
                  }
                }
              }
              Wait_for_execution = {
                type       = "Until"
                runAfter   = { Start_job = ["Succeeded"] }
                expression = "@contains(createArray('Succeeded', 'Failed', 'Stopped', 'Degraded'), variables('status'))"
                limit      = { count = 60, timeout = "PT20M" }
                actions = {
                  Delay = {
                    type     = "Wait"
                    runAfter = {}
                    inputs   = { interval = { count = 15, unit = "Second" } }
                  }
                  Get_execution = {
                    type     = "Http"
                    runAfter = { Delay = ["Succeeded"] }
                    inputs = {
                      method         = "GET"
                      uri            = "${local.arm}@{parameters('jobId')}/executions/@{body('Start_job')?['name']}?api-version=${local.jobs_api}"
                      authentication = local.msi
                    }
                  }
                  Set_status = {
                    type     = "SetVariable"
                    runAfter = { Get_execution = ["Succeeded"] }
                    inputs = {
                      name  = "status"
                      value = "@{coalesce(body('Get_execution')?['properties']?['status'], 'Unknown')}"
                    }
                  }
                }
              }
            }
            else = { actions = {} }
          }
          # Runs whatever happened above: the analyst always sees the outcome.
          Comment_result = {
            type = "ApiConnection"
            runAfter = {
              Approved = ["Succeeded", "Failed", "TimedOut", "Skipped"]
            }
            inputs = {
              host   = local.sentinel_host
              method = "post"
              path   = "/Incidents/Comment"
              body = {
                incidentArmId = local.incident_id
                message       = "<p><b>Automatic containment</b>: kill <code>@{outputs('Kill')?['scope']} @{outputs('Kill')?['target']}</code>. Approval: <b>@{variables('decision')}</b>@{if(empty(variables('approver')), '', concat(' by ', variables('approver')))}. Kill-switch job execution <code>@{coalesce(body('Start_job')?['name'], 'not started')}</code>: <b>@{variables('status')}</b>.</p><p>Status: <code>python -m stss_kill_switch status</code>. A person releases the kill after root cause and approval: <code>python -m stss_kill_switch release @{outputs('Kill')?['scope']} '@{outputs('Kill')?['target']}' --verify</code>.</p>"
              }
            }
          }
          Fail_unless_succeeded = {
            type     = "If"
            runAfter = { Comment_result = ["Succeeded", "Failed"] }
            # A rejection is a person's decision, not a failure; anything
            # else that did not end in a confirmed kill raises the alert.
            expression = {
              and = [
                { not = { equals = ["@variables('status')", "Succeeded"] } },
                { not = { equals = ["@variables('decision')", "Reject"] } },
              ]
            }
            actions = {
              Containment_failed = {
                type     = "Terminate"
                runAfter = {}
                inputs = {
                  runStatus = "Failed"
                  runError = {
                    code    = "ContainmentFailed"
                    message = "Approval: @{variables('decision')}; kill-switch job status: @{variables('status')}"
                  }
                }
              }
            }
          }
        }
        else = {
          actions = {
            Comment_not_mapped = {
              type     = "ApiConnection"
              runAfter = {}
              inputs = {
                host   = local.sentinel_host
                method = "post"
                path   = "/Incidents/Comment"
                body = {
                  incidentArmId = local.incident_id
                  message       = "<p>No automatic containment is mapped to this incident's analytics rule: no kill was engaged.</p>"
                }
              }
            }
          }
        }
      }
    }
  }
}

# The Sentinel connector, authenticated with the playbook's managed identity
# (no stored credential). parameterValueType is not in the 2016-06-01 schema.
resource "azapi_resource" "sentinel_connection" {
  type      = "Microsoft.Web/connections@2016-06-01"
  name      = "con-${var.name_prefix}-sentinel"
  location  = var.location
  parent_id = data.azurerm_resource_group.rg.id
  tags      = var.tags

  schema_validation_enabled = false
  body = {
    properties = {
      displayName        = "Microsoft Sentinel (kill-switch playbook, managed identity)"
      api                = { id = local.sentinel_api }
      parameterValueType = "Alternative"
    }
  }
}

# The approval email. Office 365 Outlook has no managed identity option: after
# the first apply an operator authorizes it once (portal: API connections ->
# con-<prefix>-office365 -> Edit API connection -> Authorize -> Save) with the
# mailbox that sends the approval emails (a shared or service mailbox, not a
# person's). Unauthorized, approval fails closed: nothing is engaged.
resource "azapi_resource" "office365_connection" {
  type      = "Microsoft.Web/connections@2016-06-01"
  name      = "con-${var.name_prefix}-office365"
  location  = var.location
  parent_id = data.azurerm_resource_group.rg.id
  tags      = var.tags

  schema_validation_enabled = false
  body = {
    properties = {
      displayName = "Office 365 Outlook (kill-switch approval emails)"
      api         = { id = local.office365_api }
    }
  }
}

resource "azapi_resource" "playbook" {
  type      = "Microsoft.Logic/workflows@2019-05-01"
  name      = "la-${var.name_prefix}-kill-switch"
  location  = var.location
  parent_id = data.azurerm_resource_group.rg.id
  tags      = var.tags

  identity {
    type = "SystemAssigned"
  }

  body = {
    properties = {
      state      = "Enabled"
      definition = local.definition
      parameters = {
        "$connections" = {
          value = {
            azuresentinel = {
              connectionId   = azapi_resource.sentinel_connection.id
              connectionName = azapi_resource.sentinel_connection.name
              id             = local.sentinel_api
              connectionProperties = {
                authentication = { type = "ManagedServiceIdentity" }
              }
            }
            office365 = {
              connectionId   = azapi_resource.office365_connection.id
              connectionName = azapi_resource.office365_connection.name
              id             = local.office365_api
            }
          }
        }
        killMap         = { value = local.kill_map }
        jobId           = { value = azurerm_container_app_job.kill_switch.id }
        approvers       = { value = [for a in var.approvers : lower(a)] }
        approvalTimeout = { value = var.approval_timeout }
      }
    }
  }
}

# --- Sentinel: run the playbook for the mapped rules' incidents ---
# Behind `enabled`: Sentinel must first hold Automation Contributor on this
# resource group (infra/access), or it cannot run the playbook.

resource "azurerm_sentinel_automation_rule" "containment" {
  count = var.enabled ? 1 : 0

  # The name must be a GUID: stable per prefix.
  name                       = uuidv5("url", "https://stss-pilot/${var.name_prefix}/kill-switch-automation")
  log_analytics_workspace_id = var.sentinel_workspace_id
  display_name               = "STSS: Automatic containment (kill switch)"
  order                      = 1
  triggers_on                = "Incidents"
  triggers_when              = "Created"

  condition_json = jsonencode([
    {
      conditionType = "Property"
      conditionProperties = {
        propertyName   = "IncidentRelatedAnalyticRuleIds"
        operator       = "Contains"
        propertyValues = keys(local.kill_rules)
      }
    }
  ])

  action_playbook {
    order        = 1
    logic_app_id = azapi_resource.playbook.id
    tenant_id    = data.azurerm_client_config.current.tenant_id
  }

  lifecycle {
    precondition {
      condition     = !var.approval_required || length(var.approvers) > 0
      error_message = "kill_switch_approvers is empty: list the approvers before enabling automatic containment (or set kill_switch_auto_approval = false)."
    }
  }
}

# --- Evidence and a failed-containment alert ---

resource "azurerm_monitor_diagnostic_setting" "playbook" {
  name                       = "ds-${var.name_prefix}-kill-switch-playbook"
  target_resource_id         = azapi_resource.playbook.id
  log_analytics_workspace_id = var.sentinel_workspace_id

  enabled_log {
    category = "WorkflowRuntime"
  }
  # Azure lists every category; state it, off, or each plan removes it.
  metric {
    category = "AllMetrics"
    enabled  = false
  }
}

# A playbook run that did not succeed: the job failed or timed out, could not
# start (roles missing), or the playbook itself failed. column_ifexists: the
# Logic Apps columns appear in AzureDiagnostics only after the first run.
resource "azurerm_sentinel_alert_rule_scheduled" "containment_failed" {
  name                       = "${var.name_prefix}-kill-switch-automation-failed"
  log_analytics_workspace_id = var.sentinel_workspace_id
  display_name               = "STSS: Automatic containment failed"
  description                = "The kill-switch playbook ran for an incident but the kill was not confirmed: no approver answered in time, the approval email failed (Outlook connection not authorized or expired), the answer came from someone not listed, or the job failed, timed out or never started. The component is NOT contained: decide, engage the kill by hand if needed (python -m stss_kill_switch engage ...), and check the playbook run history and the incident comment."
  severity                   = "High"
  enabled                    = true
  query_frequency            = "PT5M"
  query_period               = "PT15M"
  trigger_operator           = "GreaterThan"
  trigger_threshold          = 0
  tactics                    = ["Impact"]
  query                      = <<-KQL
    AzureDiagnostics
    | where ResourceProvider == "MICROSOFT.LOGIC" and Category == "WorkflowRuntime"
    | where OperationName == "Microsoft.Logic/workflows/workflowRunCompleted"
    | extend Workflow = tostring(column_ifexists("resource_workflowName_s", "")),
             Status = tostring(column_ifexists("status_s", ""))
    | where Workflow =~ "${azapi_resource.playbook.name}" and Status != "Succeeded"
    | summarize Runs = count(), Statuses = make_set(Status, 5), LastRun = max(TimeGenerated)
    | where Runs > 0
  KQL

  depends_on = [azurerm_monitor_diagnostic_setting.playbook]
}

output "job_id" { value = azurerm_container_app_job.kill_switch.id }
output "job_name" { value = azurerm_container_app_job.kill_switch.name }
output "job_principal_id" { value = azurerm_user_assigned_identity.job.principal_id }
output "playbook_id" { value = azapi_resource.playbook.id }
output "playbook_principal_id" { value = azapi_resource.playbook.identity[0].principal_id }
output "detection_rule_id" { value = azurerm_sentinel_alert_rule_scheduled.web_egress.id }
