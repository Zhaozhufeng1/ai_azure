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
variable "aoai_endpoint" { type = string }
variable "app_insights_id" { type = string }
variable "app_insights_connection_string" {
  type      = string
  sensitive = true
}
variable "tenant_id" { type = string }
variable "tags" { type = map(string) }
variable "agents_app_client_id" { type = string }
# Kill switch policy fragment (modules/kill_switch), included by the API policies.
variable "kill_switch_fragment" { type = string }

# Phoenix's managed identity (principal ID), allowed to call /openai on its
# deployment and the eval deployment with its Azure OpenAI token; empty = not
# allowed.
variable "phoenix_principal_id" {
  type    = string
  default = ""
}
# The LLM judge's deployment, and Phoenix's fallback.
variable "eval_deployment" { type = string }
# Phoenix's default deployment: a call to it that is killed or unavailable
# (429, 5xx) goes to eval_deployment instead (policies/aoai.xml).
variable "phoenix_deployment" { type = string }

# APIM is the gateway for user requests (/supervisor) and LLM calls (/openai).
# Both are token-only: no subscription keys exist. The MCP tools call AI Search,
# Key Vault and Storage directly with the MCP managed identity (identity module).
resource "azurerm_api_management" "apim" {
  name                = "apim-${var.name_prefix}"
  location            = var.location
  resource_group_name = var.resource_group_name
  publisher_name      = "STSS Pilot"
  publisher_email     = "zach.zhao@atos.net"
  sku_name            = "Consumption_0"

  identity {
    type = "SystemAssigned"
  }

  # TLS 1.2+ only, client -> APIM (frontend) and APIM -> backends (backend).
  # Cipher suites are platform-managed in the Consumption SKU and left at defaults.
  security {
    enable_frontend_ssl30 = false
    enable_frontend_tls10 = false
    enable_frontend_tls11 = false
    enable_backend_ssl30  = false
    enable_backend_tls10  = false
    enable_backend_tls11  = false
  }

  tags = var.tags
}

# Named values used in policies.
resource "azurerm_api_management_named_value" "tenant_id" {
  name                = "tenant-id"
  resource_group_name = var.resource_group_name
  api_management_name = azurerm_api_management.apim.name
  display_name        = "tenant-id"
  value               = var.tenant_id
  secret              = false
}

# Agents app client ID: the `aud` of Entra v2 access tokens (validate-jwt).
resource "azurerm_api_management_named_value" "agents_app_client_id" {
  name                = "agents-app-client-id"
  resource_group_name = var.resource_group_name
  api_management_name = azurerm_api_management.apim.name
  display_name        = "agents-app-client-id"
  value               = var.agents_app_client_id
  secret              = false
}

# APIM's identity may publish to Application Insights (local auth is disabled
# there, so the logger signs in with it).
resource "azurerm_role_assignment" "apim_telemetry_publisher" {
  scope                = var.app_insights_id
  role_definition_name = "Monitoring Metrics Publisher"
  principal_id         = azurerm_api_management.apim.identity[0].principal_id
}

# Logger for Application Insights, signed in with APIM's system-assigned
# identity (credentials.identityClientId), not the instrumentation key: App
# Insights has local auth disabled. azurerm 3.x's logger takes only a key or
# connection string, so this one is azapi. It has a new name: the old key-based
# logger "appi-<prefix>" is destroyed after the diagnostic below moves here.
# The credentials go in sensitive_body: APIM stores them as a named value and
# returns only a reference, so they are written on create and not compared.
resource "azapi_resource" "appi_logger" {
  type      = "Microsoft.ApiManagement/service/loggers@2022-08-01"
  name      = "appi-mi-${var.name_prefix}"
  parent_id = azurerm_api_management.apim.id

  body = {
    properties = {
      loggerType  = "applicationInsights"
      description = "Application Insights, managed identity"
      resourceId  = var.app_insights_id
    }
  }
  sensitive_body = {
    properties = {
      credentials = {
        connectionString = var.app_insights_connection_string
        identityClientId = "SystemAssigned"
      }
    }
  }

  depends_on = [azurerm_role_assignment.apim_telemetry_publisher]
}

# Global (all APIs) policy: strips backend-identifying response headers and
# returns generic error bodies. API policies run it through <base />.
resource "azurerm_api_management_policy" "global" {
  api_management_id = azurerm_api_management.apim.id
  xml_content       = file("${path.module}/policies/global.xml")
}

# Diagnostic setting: send APIM logs to Application Insights.
resource "azurerm_api_management_diagnostic" "appi" {
  identifier                = "applicationinsights"
  resource_group_name       = var.resource_group_name
  api_management_name       = azurerm_api_management.apim.name
  api_management_logger_id  = azapi_resource.appi_logger.id
  always_log_errors         = true
  log_client_ip             = true
  http_correlation_protocol = "W3C"
  verbosity                 = "information"

  # The turn IDs after the agent policy validated them: APIM's own request
  # records join the turn's audit envelope (backend/audit_envelope/).
  backend_request {
    headers_to_log = ["X-Turn-Id", "X-Conversation-Id"]
  }
  # No backend_response / frontend_* blocks: empty ones log nothing and are
  # not returned by Azure, so every plan would add them again.

  operation_name_format = "Url"
}

# API facade for Azure AI Foundry (OpenAI) models.
resource "azurerm_api_management_api" "aoai" {
  name                = "aoai"
  resource_group_name = var.resource_group_name
  api_management_name = azurerm_api_management.apim.name
  revision            = "1"
  display_name        = "Azure OpenAI (AI Foundry)"
  path                = "openai"
  protocols           = ["https"]
  # The Entra token (validate-jwt + Agent app role in aoai.xml) is the gate:
  # no subscription key.
  subscription_required = false

  service_url = "${trimsuffix(var.aoai_endpoint, "/")}/openai"
}

# Inbound policy: validate Entra JWT, require the Agent app role. See policies/aoai.xml.
resource "azurerm_api_management_api_policy" "aoai" {
  api_name            = azurerm_api_management_api.aoai.name
  api_management_name = azurerm_api_management.apim.name
  resource_group_name = var.resource_group_name
  xml_content = templatefile("${path.module}/policies/aoai.xml", {
    kill_switch_fragment = var.kill_switch_fragment
    phoenix_principal_id = var.phoenix_principal_id
    eval_deployment      = var.eval_deployment
    phoenix_deployment   = var.phoenix_deployment
  })

  # The policy references {{agents-app-client-id}} and {{tenant-id}}.
  depends_on = [
    azurerm_api_management_named_value.agents_app_client_id,
    azurerm_api_management_named_value.tenant_id,
  ]
}

# Release the AOAI API to make it online.
resource "azurerm_api_management_api_release" "aoai" {
  name   = "release-aoai-${var.name_prefix}"
  api_id = azurerm_api_management_api.aoai.id
}

# Pass-through operations for the aoai API. An API with no operations
# 404s every request, and the gateway does not match method "*", so each
# (API, HTTP method) pair gets its own "/*" wildcard operation.
locals {
  passthrough_apis    = { aoai = azurerm_api_management_api.aoai.name }
  passthrough_methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"]
  passthrough_operations = {
    for pair in setproduct(keys(local.passthrough_apis), local.passthrough_methods) :
    "${pair[0]}-${lower(pair[1])}" => { api = pair[0], method = pair[1] }
  }
}

resource "azurerm_api_management_api_operation" "passthrough" {
  for_each = local.passthrough_operations

  api_name            = local.passthrough_apis[each.value.api]
  api_management_name = azurerm_api_management.apim.name
  resource_group_name = var.resource_group_name
  operation_id        = "passthrough-${lower(each.value.method)}"
  display_name        = "Passthrough ${each.value.method}"
  method              = each.value.method
  url_template        = "/*"
  description         = "Forwards all ${each.value.method} requests to the ${each.value.api} backend."
}

output "gateway_url" { value = azurerm_api_management.apim.gateway_url }
output "apim_name" { value = azurerm_api_management.apim.name }
output "apim_id" { value = azurerm_api_management.apim.id }
output "apim_principal_id" { value = azurerm_api_management.apim.identity[0].principal_id }
output "agents_app_client_id_named_value" {
  value = azurerm_api_management_named_value.agents_app_client_id.name
}
