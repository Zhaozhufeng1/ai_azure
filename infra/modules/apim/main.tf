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
variable "agents_app_client_id" { type = string }
variable "aoai_rate_limit_calls" { type = number }
variable "aoai_rate_limit_period" { type = number }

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

# Inbound policy: validate Entra JWT, rate-limit. See policies/aoai.xml.tpl.
resource "azurerm_api_management_api_policy" "aoai" {
  api_name            = azurerm_api_management_api.aoai.name
  api_management_name = azurerm_api_management.apim.name
  resource_group_name = var.resource_group_name
  xml_content = templatefile("${path.module}/policies/aoai.xml.tpl", {
    rate_limit_calls  = var.aoai_rate_limit_calls
    rate_limit_period = var.aoai_rate_limit_period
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

# Release each tool API to make it online.
resource "azurerm_api_management_api_release" "tool" {
  for_each = local.tool_backends

  name   = "release-${each.key}-${var.name_prefix}"
  api_id = azurerm_api_management_api.tool[each.key].id
}

# Pass-through operations for the aoai + tool APIs. An API with no operations
# 404s every request, and the gateway does not match method "*", so each
# (API, HTTP method) pair gets its own "/*" wildcard operation.
locals {
  passthrough_apis = merge(
    { aoai = azurerm_api_management_api.aoai.name },
    { for k, api in azurerm_api_management_api.tool : k => api.name },
  )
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

# Generate one subscription key per tool backend.
resource "azurerm_api_management_subscription" "tool" {
  for_each = local.tool_backends

  resource_group_name = var.resource_group_name
  api_management_name = azurerm_api_management.apim.name
  display_name        = "${each.key} subscription"
  api_id              = azurerm_api_management_api.tool[each.key].id
  # The provider defaults to "submitted", which the gateway rejects.
  state         = "active"
  allow_tracing = false
}

# Shared subscription key for agent container apps. No api_id/product_id, so
# the key is scoped to all APIs (aoai, tools, and agent facades).
resource "azurerm_api_management_subscription" "shared" {
  resource_group_name = var.resource_group_name
  api_management_name = azurerm_api_management.apim.name
  display_name        = "Shared agents subscription"
  # The provider defaults to "submitted", which the gateway rejects.
  state         = "active"
  allow_tracing = false
}

output "gateway_url" { value = azurerm_api_management.apim.gateway_url }
output "apim_name" { value = azurerm_api_management.apim.name }
output "apim_id" { value = azurerm_api_management.apim.id }
output "apim_principal_id" { value = azurerm_api_management.apim.identity[0].principal_id }
output "agents_app_client_id_named_value" {
  value = azurerm_api_management_named_value.agents_app_client_id.name
}
output "subscription_key" { value = azurerm_api_management_subscription.shared.primary_key }
