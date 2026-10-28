variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "aoai_endpoint" { type = string }
variable "app_insights_id" { type = string }
variable "app_insights_instrumentation_key" { type = string }
variable "tenant_id" { type = string }
variable "tags" { type = map(string) }
variable "content_safety_endpoint" { type = string }
variable "content_safety_key" { type = string }
variable "search_endpoint" { type = string }
variable "key_vault_url" { type = string }
variable "storage_docs_endpoint" { type = string }

# APIM is the governance gateway: all LLM / tool / agent calls route through it.
resource "azurerm_api_management" "apim" {
  name                = "apim-${var.name_prefix}"
  location            = var.location
  resource_group_name = var.resource_group_name
  publisher_name      = "IGM Pilot"
  publisher_email     = "zach.zhao@atos.net"
  sku_name            = "Consumption_0"

  identity {
    type = "SystemAssigned"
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

# Named values for Azure AI Content Safety.
resource "azurerm_api_management_named_value" "content_safety_endpoint" {
  name                = "content-safety-endpoint"
  resource_group_name = var.resource_group_name
  api_management_name = azurerm_api_management.apim.name
  display_name        = "content-safety-endpoint"
  value               = var.content_safety_endpoint
  secret              = false
}

resource "azurerm_api_management_named_value" "content_safety_key" {
  name                = "content-safety-key"
  resource_group_name = var.resource_group_name
  api_management_name = azurerm_api_management.apim.name
  display_name        = "content-safety-key"
  value               = var.content_safety_key
  secret              = true
}

# Logger for Application Insights.
resource "azurerm_api_management_logger" "appi" {
  name                = "appi-${var.name_prefix}"
  resource_group_name = var.resource_group_name
  api_management_name = azurerm_api_management.apim.name
  resource_id         = var.app_insights_id

  application_insights {
    instrumentation_key = var.app_insights_instrumentation_key
  }
}

# Diagnostic setting: send APIM logs to Application Insights.
resource "azurerm_api_management_diagnostic" "appi" {
  identifier                = "applicationinsights"
  resource_group_name       = var.resource_group_name
  api_management_name       = azurerm_api_management.apim.name
  api_management_logger_id  = azurerm_api_management_logger.appi.id
  always_log_errors         = true
  log_client_ip             = true
  http_correlation_protocol = "W3C"
  verbosity                 = "information"

  backend_request {}
  backend_response {}
  frontend_request {}
  frontend_response {}

  operation_name_format = "Url"
}

# API facade for Azure AI Foundry (OpenAI) models.
resource "azurerm_api_management_api" "aoai" {
  name                  = "aoai"
  resource_group_name   = var.resource_group_name
  api_management_name   = azurerm_api_management.apim.name
  revision              = "1"
  display_name          = "Azure OpenAI (AI Foundry)"
  path                  = "openai"
  protocols             = ["https"]
  subscription_required = true

  service_url = "${trimsuffix(var.aoai_endpoint, "/")}/openai"
}

# Inbound policy: validate Entra JWT, rate-limit, log. See policies/aoai.xml.
resource "azurerm_api_management_api_policy" "aoai" {
  api_name            = azurerm_api_management_api.aoai.name
  api_management_name = azurerm_api_management.apim.name
  resource_group_name = var.resource_group_name
  xml_content         = file("${path.module}/policies/aoai.xml")
}

# API facade for agent endpoints (supervisor, specialists, MCP).
resource "azurerm_api_management_api" "agents" {
  name                  = "agents"
  resource_group_name   = var.resource_group_name
  api_management_name   = azurerm_api_management.apim.name
  revision              = "1"
  display_name          = "IGM Agents"
  path                  = "agents"
  protocols             = ["https"]
  subscription_required = true
}

# Inbound policy for the agents API.
resource "azurerm_api_management_api_policy" "agents" {
  api_name            = azurerm_api_management_api.agents.name
  api_management_name = azurerm_api_management.apim.name
  resource_group_name = var.resource_group_name
  xml_content         = file("${path.module}/policies/agent.xml")
}

# Named values for MCP tool backend URLs (used by backend policies).
resource "azurerm_api_management_named_value" "search_endpoint" {
  name                = "search-endpoint"
  resource_group_name = var.resource_group_name
  api_management_name = azurerm_api_management.apim.name
  display_name        = "search-endpoint"
  value               = var.search_endpoint
  secret              = false
}

resource "azurerm_api_management_named_value" "key_vault_url" {
  name                = "key-vault-url"
  resource_group_name = var.resource_group_name
  api_management_name = azurerm_api_management.apim.name
  display_name        = "key-vault-url"
  value               = var.key_vault_url
  secret              = false
}

resource "azurerm_api_management_named_value" "storage_docs_endpoint" {
  name                = "storage-docs-endpoint"
  resource_group_name = var.resource_group_name
  api_management_name = azurerm_api_management.apim.name
  display_name        = "storage-docs-endpoint"
  value               = var.storage_docs_endpoint
  secret              = false
}

# MCP tool backends — each gets its own API facade, policy, and subscription key.
# To add a new tool, add an entry to this map.
locals {
  tool_backends = {
    search = {
      display_name    = "AI Search"
      path            = "search"
      service_url     = var.search_endpoint
      policy_template = "mi_auth"
      policy_vars = {
        mi_resource = "https://search.azure.com"
      }
    }
    key_vault = {
      display_name    = "Key Vault"
      path            = "secrets"
      service_url     = var.key_vault_url
      policy_template = "mi_auth"
      policy_vars = {
        mi_resource = "https://vault.azure.net"
      }
    }
    storage = {
      display_name    = "Storage"
      path            = "storage"
      service_url     = var.storage_docs_endpoint
      policy_template = "mi_auth"
      policy_vars = {
        mi_resource = "https://storage.azure.com"
      }
    }
  }
}

# Generate one API facade per tool backend.
resource "azurerm_api_management_api" "tool" {
  for_each = local.tool_backends

  name                  = each.key
  resource_group_name   = var.resource_group_name
  api_management_name   = azurerm_api_management.apim.name
  revision              = "1"
  display_name          = each.value.display_name
  path                  = each.value.path
  protocols             = ["https"]
  subscription_required = true

  service_url = each.value.service_url
}

# Generate one policy per tool backend from the specified template.
resource "azurerm_api_management_api_policy" "tool" {
  for_each = local.tool_backends

  api_name            = azurerm_api_management_api.tool[each.key].name
  api_management_name = azurerm_api_management.apim.name
  resource_group_name = var.resource_group_name
  xml_content = templatefile(
    "${path.module}/policies/${each.value.policy_template}.tpl",
    each.value.policy_vars
  )
}

# Generate one subscription key per tool backend.
resource "azurerm_api_management_subscription" "tool" {
  for_each = local.tool_backends

  resource_group_name = var.resource_group_name
  api_management_name = azurerm_api_management.apim.name
  display_name        = "${each.key} subscription"
  api_id              = azurerm_api_management_api.tool[each.key].id
}

# Agents subscription — used by agents and MCP server as the shared key for all APIM calls.
resource "azurerm_api_management_subscription" "agents" {
  resource_group_name = var.resource_group_name
  api_management_name = azurerm_api_management.apim.name
  display_name        = "Agents subscription"
  api_id              = azurerm_api_management_api.agents.id
}

output "gateway_url" { value = azurerm_api_management.apim.gateway_url }
output "apim_name" { value = azurerm_api_management.apim.name }
output "apim_id" { value = azurerm_api_management.apim.id }
output "apim_principal_id" { value = azurerm_api_management.apim.identity[0].principal_id }
output "subscription_key" { value = azurerm_api_management_subscription.agents.primary_key }
