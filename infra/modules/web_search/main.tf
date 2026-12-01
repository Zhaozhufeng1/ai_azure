# --- Web search: Grounding with Bing Search through an Azure AI Foundry agent ---
# The Bing Search v7 API (api.bing.microsoft.com) was retired in August 2025.
# Its replacement is a tool of a Foundry agent: the agent searches Bing and
# answers with URL citations. This module creates everything except the agent
# itself (a data-plane object, created by the MCP web_search tool on first use):
#
#   Foundry account (AIServices, Entra auth only) -> project -> chat deployment
#   Bing grounding resource -> project connection (holds the Bing key)
#   custom role: agents/threads/runs only, assigned to the MCP identity
#
# Prompts sent to the tool leave Azure for Bing under the Grounding with Bing
# Search terms. The Bing key is read with listKeys and stored in the
# connection, so it also lands in Terraform state (keep state private).

terraform {
  required_providers {
    azapi = {
      source = "Azure/azapi"
    }
    azurerm = {
      source = "hashicorp/azurerm"
    }
  }
}

variable "name_prefix" { type = string }
variable "location" { type = string }
variable "subscription_id" { type = string }
variable "resource_group_id" { type = string }
variable "mcp_principal_id" { type = string }
variable "model_name" { type = string }
variable "model_version" { type = string }
variable "model_capacity" { type = number }
variable "tags" { type = map(string) }

locals {
  account_name = "aif-${var.name_prefix}"
  project_name = "web-search"
}

# Register Microsoft.Bing once. An action (not a managed registration) so that
# destroying this module never unregisters the provider for the subscription.
resource "azapi_resource_action" "register_bing" {
  type        = "Microsoft.Resources/subscriptions@2022-12-01"
  resource_id = "/subscriptions/${var.subscription_id}"
  action      = "providers/Microsoft.Bing/register"
  method      = "POST"
}

resource "azapi_resource" "foundry" {
  type      = "Microsoft.CognitiveServices/accounts@2025-06-01"
  name      = local.account_name
  parent_id = var.resource_group_id
  location  = var.location
  tags      = var.tags

  identity {
    type = "SystemAssigned"
  }

  body = {
    kind = "AIServices"
    sku  = { name = "S0" }
    properties = {
      allowProjectManagement = true
      customSubDomainName    = local.account_name
      publicNetworkAccess    = "Enabled"
      # Entra ID only: no account keys.
      disableLocalAuth = true
    }
  }
}

resource "azapi_resource" "project" {
  type      = "Microsoft.CognitiveServices/accounts/projects@2025-06-01"
  name      = local.project_name
  parent_id = azapi_resource.foundry.id
  location  = var.location
  tags      = var.tags

  identity {
    type = "SystemAssigned"
  }

  body = {
    properties = {
      displayName = "STSS pilot web search"
      description = "Hosts the web search agent (Grounding with Bing Search) used by the MCP web_search tool."
    }
  }

  # ARM allows one write at a time on the account and its children: retry
  # while the account (or a sibling) is still provisioning.
  retry = {
    error_message_regex = ["RequestConflict", "Another operation is in progress"]
  }
}

# The model the web search agent runs on (deployments live on the account).
resource "azapi_resource" "model" {
  type      = "Microsoft.CognitiveServices/accounts/deployments@2025-06-01"
  name      = var.model_name
  parent_id = azapi_resource.foundry.id

  body = {
    sku = {
      name     = "GlobalStandard"
      capacity = var.model_capacity
    }
    properties = {
      model = {
        format  = "OpenAI"
        name    = var.model_name
        version = var.model_version
      }
    }
  }

  retry = {
    error_message_regex = ["RequestConflict", "Another operation is in progress"]
  }

  # Serialize writes on the account (see the project's retry).
  depends_on = [azapi_resource.project]
}

resource "azapi_resource" "bing" {
  type      = "Microsoft.Bing/accounts@2020-06-10"
  name      = "bing-${var.name_prefix}"
  parent_id = var.resource_group_id
  location  = "global"
  tags      = var.tags

  body = {
    kind = "Bing.Grounding"
    sku  = { name = "G1" }
  }

  # azapi has no embedded schema for Microsoft.Bing; ARM still validates it.
  schema_validation_enabled = false

  # Registration (above) is asynchronous: retry until it has finished.
  retry = {
    error_message_regex = ["MissingSubscriptionRegistration", "NoRegisteredProviderFound"]
  }

  depends_on = [azapi_resource_action.register_bing]
}

resource "azapi_resource_action" "bing_keys" {
  type        = "Microsoft.Bing/accounts@2020-06-10"
  resource_id = azapi_resource.bing.id
  action      = "listKeys"
  method      = "POST"

  sensitive_response_export_values = ["key1"]
}

# Project-scoped connection: the agent's Bing tool references its ID.
resource "azapi_resource" "bing_connection" {
  type      = "Microsoft.CognitiveServices/accounts/projects/connections@2025-06-01"
  name      = "bing-grounding"
  parent_id = azapi_resource.project.id

  body = {
    properties = {
      category      = "GroundingWithBingSearch"
      target        = "https://api.bing.microsoft.com/"
      authType      = "ApiKey"
      isSharedToAll = false
      credentials = {
        key = azapi_resource_action.bing_keys.sensitive_output.key1
      }
      metadata = {
        ApiType    = "Azure"
        Location   = "global"
        ResourceId = azapi_resource.bing.id
      }
    }
  }

  retry = {
    error_message_regex = ["RequestConflict", "Another operation is in progress"]
  }

  depends_on = [azapi_resource.model]
}

# Least privilege for the MCP server: create/read/delete agents, threads, runs
# and messages, and resolve connections and deployments. Unlike Foundry User,
# no account keys and no connection secrets.
resource "azurerm_role_definition" "agent_runner" {
  name        = "${var.name_prefix} Foundry agent runner"
  scope       = var.resource_group_id
  description = "Run Foundry agents (agents, threads, runs, messages) in a project, without access to keys or connection secrets."

  permissions {
    actions = []
    data_actions = [
      "Microsoft.CognitiveServices/accounts/AIServices/agents/read",
      "Microsoft.CognitiveServices/accounts/AIServices/agents/write",
      "Microsoft.CognitiveServices/accounts/AIServices/agents/delete",
      "Microsoft.CognitiveServices/accounts/AIServices/connections/read",
      "Microsoft.CognitiveServices/accounts/AIServices/deployments/read",
    ]
  }

  assignable_scopes = [var.resource_group_id]
}

resource "azurerm_role_assignment" "mcp_agent_runner" {
  scope              = azapi_resource.project.id
  role_definition_id = azurerm_role_definition.agent_runner.role_definition_resource_id
  principal_id       = var.mcp_principal_id
}

output "project_endpoint" {
  description = "Foundry project endpoint for the Agents API."
  value       = "https://${local.account_name}.services.ai.azure.com/api/projects/${local.project_name}"
}

output "bing_connection_id" {
  description = "Resource ID of the Bing grounding connection (the agent tool references it)."
  value       = azapi_resource.bing_connection.id
}

output "model_deployment" {
  description = "Deployment the web search agent runs on."
  value       = azapi_resource.model.name
}
