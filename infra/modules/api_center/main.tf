# Azure API Center: the agent catalog (agent registry step 3).
#
# Every agent of infra/agents.yaml is registered as an API with custom
# metadata (agent kind, owner, sensitivity, egress, groups), one version, and
# a link to its live status (GET /governance/agents). The catalog is a copy of
# the registry, written on apply: agents.yaml stays the source of truth, and
# nothing on the request path reads API Center.
#
# Agents are registered with kind "rest": API Center's "Agent" asset type
# (A2A agents, agent cards) exists only in the portal; ARM (latest
# 2024-06-01-preview) and `az apic` offer graphql, grpc, rest, soap, webhook
# and websocket only. Switch kind when ARM supports agents.
#
# Free plan (the default for a new service on 2024-03-01, which has no SKU):
# up to 200 assets, no SLA or support. The resource provider
# Microsoft.ApiCenter must be registered in the subscription first
# (`az provider register -n Microsoft.ApiCenter`, subscription scope).

terraform {
  required_providers {
    azapi = {
      source = "Azure/azapi"
    }
  }
}

variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_id" { type = string }
variable "tags" { type = map(string) }

# The registry: yamldecode(infra/agents.yaml), agent name -> entry.
variable "agents" { type = any }

# GET /governance/agents (live status, linked from every entry).
variable "governance_agents_url" { type = string }

variable "lifecycle_stage" {
  type        = string
  default     = "development"
  description = "API Center lifecycle stage of every agent's version."

  validation {
    condition     = contains(["design", "development", "testing", "preview", "production", "deprecated", "retired"], var.lifecycle_stage)
    error_message = "lifecycle_stage must be an API Center lifecycle stage."
  }
}

locals {
  api_version = "2024-03-01"

  # Custom metadata, one schema each (API Center validates every entry).
  # `enum` lists the allowed values; the schema sent to API Center expresses
  # them as oneOf/const, the only form it accepts for predefined choices
  # (`enum` is rejected: "Invalid metadata schema").
  metadata = {
    "agent-kind" = {
      title = "Agent kind"
      type  = "string"
      enum  = ["supervisor", "specialist", "tool"]
    }
    "owner" = {
      title = "Owner"
      type  = "string"
    }
    "sensitivity-default" = {
      title = "Default sensitivity"
      type  = "string"
      enum  = ["general", "confidential", "restricted"]
    }
    "sensitivity-max" = {
      title = "Maximum sensitivity"
      type  = "string"
      enum  = ["general", "confidential", "restricted"]
    }
    "egress" = {
      title = "Data egress"
      type  = "string"
      enum  = ["internal", "external"]
    }
    "agent-group" = {
      title = "Agent group"
      type  = "string"
    }
    "user-group" = {
      title = "Entra user group"
      type  = "string"
    }
  }

  # Agent name -> API Center API (names need 3+ characters: "agent-hr").
  apis = {
    for name, a in var.agents : name => {
      api_name    = "agent-${name}"
      title       = a.display_name
      summary     = a.description
      description = "STSS agent \"${name}\" (${a.kind}), owned by ${a.owner}. Defined in infra/agents.yaml; live kill switch status at GET /governance/agents."
      custom = merge(
        { "agent-kind" = a.kind, "owner" = a.owner },
        can(a.labels) ? {
          "sensitivity-default" = a.labels.default
          "sensitivity-max"     = a.labels.max
          "egress"              = a.labels.egress
          "agent-group"         = a.labels.group
        } : {},
        can(a.user_group) ? { "user-group" = a.user_group.display_name } : {},
      )
    }
  }
}

resource "azapi_resource" "service" {
  type      = "Microsoft.ApiCenter/services@${local.api_version}"
  name      = "apic-${var.name_prefix}"
  parent_id = var.resource_group_id
  location  = var.location
  tags      = var.tags
  body      = { properties = {} }
}

resource "azapi_resource" "metadata" {
  for_each  = local.metadata
  type      = "Microsoft.ApiCenter/services/metadataSchemas@${local.api_version}"
  name      = each.key
  parent_id = azapi_resource.service.id
  body = {
    properties = {
      schema = jsonencode(merge(
        { title = each.value.title, type = each.value.type },
        can(each.value.enum) ? { oneOf = [for v in each.value.enum : { const = v, description = "" }] } : {},
      ))
      assignedTo = [{ entity = "api", required = false, deprecated = false }]
    }
  }
}

resource "azapi_resource" "agent" {
  for_each  = local.apis
  type      = "Microsoft.ApiCenter/services/workspaces/apis@${local.api_version}"
  name      = each.value.api_name
  parent_id = "${azapi_resource.service.id}/workspaces/default"
  body = {
    properties = {
      title            = each.value.title
      summary          = each.value.summary
      description      = each.value.description
      kind             = "rest"
      contacts         = [{ name = var.agents[each.key].owner }]
      customProperties = each.value.custom
      externalDocumentation = [{
        title       = "Live status (kill switch)"
        description = "GET /governance/agents: every agent's status and the kills that apply to it."
        url         = var.governance_agents_url
      }]
    }
  }

  # Custom properties are validated against the schemas.
  depends_on = [azapi_resource.metadata]
}

resource "azapi_resource" "agent_version" {
  for_each = local.apis
  type     = "Microsoft.ApiCenter/services/workspaces/apis/versions@${local.api_version}"
  # Names need 3+ characters; the title shows "v1".
  name      = "version-1"
  parent_id = azapi_resource.agent[each.key].id
  body = {
    properties = {
      title          = "v1"
      lifecycleStage = var.lifecycle_stage
    }
  }
}

output "service_name" { value = azapi_resource.service.name }
output "service_id" { value = azapi_resource.service.id }
