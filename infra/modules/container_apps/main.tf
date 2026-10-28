variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "log_analytics_id" { type = string }
variable "agent_image" { type = string }
variable "mcp_image" { type = string }
variable "apim_base_url" { type = string }
variable "search_endpoint" { type = string }
variable "search_index_name" { type = string }
variable "chat_deployment" { type = string }
variable "embedding_deployment" { type = string }
variable "aoai_api_version" { type = string }
variable "web_search_endpoint" { type = string }
variable "web_search_api_key" { type = string }
variable "app_insights_connection_string" { type = string }
variable "key_vault_url" { type = string }
variable "content_safety_endpoint" { type = string }
variable "content_safety_key" { type = string }
variable "storage_docs_endpoint" { type = string }
variable "servicebus_fully_qualified_namespace" { type = string }
variable "servicebus_topic_name" { type = string }
variable "apim_subscription_key" { type = string }
variable "servicebus_connection_string" {
  type    = string
  default = ""
}
variable "vnet_id" { type = string }
variable "subnet_container_apps_id" { type = string }
variable "tags" { type = map(string) }

locals {
  agents = ["supervisor", "research", "hr"]
}

resource "azurerm_container_app_environment" "env" {
  name                       = "cae-${var.name_prefix}"
  location                   = var.location
  resource_group_name        = var.resource_group_name
  log_analytics_workspace_id = var.log_analytics_id
  infrastructure_subnet_id   = var.subnet_container_apps_id
  tags                       = var.tags

  lifecycle {
    ignore_changes = [
      infrastructure_resource_group_name,
    ]
  }
}

# One user-assigned managed identity per agent (own Entra ID identity).
resource "azurerm_user_assigned_identity" "agent" {
  for_each            = toset(local.agents)
  name                = "id-${var.name_prefix}-${each.key}"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

resource "azurerm_user_assigned_identity" "mcp" {
  name                = "id-${var.name_prefix}-mcp"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

data "azurerm_client_config" "current" {}

locals {
  mcp_url = "https://ca-${var.name_prefix}-mcp.${azurerm_container_app_environment.env.default_domain}"
  agent_urls = {
    supervisor = "https://ca-${var.name_prefix}-supervisor.${azurerm_container_app_environment.env.default_domain}"
    research   = "https://ca-${var.name_prefix}-research.${azurerm_container_app_environment.env.default_domain}"
    hr         = "https://ca-${var.name_prefix}-hr.${azurerm_container_app_environment.env.default_domain}"
  }
}

# Agent container apps.
resource "azurerm_container_app" "agent" {
  for_each                     = toset(local.agents)
  name                         = "ca-${var.name_prefix}-${each.key}"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = var.resource_group_name
  revision_mode                = "Single"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.agent[each.key].id]
  }

  template {
    min_replicas = 0
    max_replicas = 3

    container {
      name   = each.key
      image  = var.agent_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "AGENT_ROLE"
        value = each.key
      }
      env {
        name  = "APIM_BASE_URL"
        value = var.apim_base_url
      }
      env {
        name  = "MCP_SERVER_URL"
        value = local.mcp_url
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.agent[each.key].client_id
      }
      env {
        name  = "AZURE_TENANT_ID"
        value = data.azurerm_client_config.current.tenant_id
      }
      env {
        name  = "API_AUDIENCE"
        value = "api://igm-pilot-agents"
      }
      env {
        name  = "AOAI_CHAT_DEPLOYMENT"
        value = var.chat_deployment
      }
      env {
        name  = "AOAI_EMBEDDING_DEPLOYMENT"
        value = var.embedding_deployment
      }
      env {
        name  = "AOAI_API_VERSION"
        value = var.aoai_api_version
      }
      env {
        name  = "SPECIALIST_RESEARCH_URL"
        value = local.agent_urls["research"]
      }
      env {
        name  = "SPECIALIST_HR_URL"
        value = local.agent_urls["hr"]
      }
      env {
        name  = "APP_INSIGHTS_CONNECTION_STRING"
        value = var.app_insights_connection_string
      }
      env {
        name  = "KEY_VAULT_URL"
        value = var.key_vault_url
      }
      env {
        name  = "CONTENT_SAFETY_ENDPOINT"
        value = var.content_safety_endpoint
      }
      env {
        name  = "CONTENT_SAFETY_KEY"
        value = var.content_safety_key
      }
      env {
        name  = "SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE"
        value = var.servicebus_fully_qualified_namespace
      }
      env {
        name  = "SERVICE_BUS_TOPIC_NAME"
        value = var.servicebus_topic_name
      }
      env {
        name  = "APIM_SUBSCRIPTION_KEY"
        value = var.apim_subscription_key
      }
      env {
        name  = "SERVICE_BUS_CONNECTION_STRING"
        value = var.servicebus_connection_string
      }
    }

    http_scale_rule {
      name                = "http-concurrency"
      concurrent_requests = 50
    }
  }

  ingress {
    external_enabled = false
    target_port      = 8080
    transport        = "auto"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }
}

# MCP server container app.
resource "azurerm_container_app" "mcp" {
  name                         = "ca-${var.name_prefix}-mcp"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = var.resource_group_name
  revision_mode                = "Single"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.mcp.id]
  }

  template {
    min_replicas = 0
    max_replicas = 3

    container {
      name   = "mcp"
      image  = var.mcp_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "APIM_BASE_URL"
        value = var.apim_base_url
      }
      env {
        name  = "SEARCH_ENDPOINT"
        value = var.search_endpoint
      }
      env {
        name  = "SEARCH_INDEX_NAME"
        value = var.search_index_name
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.mcp.client_id
      }
      env {
        name  = "AZURE_TENANT_ID"
        value = data.azurerm_client_config.current.tenant_id
      }
      env {
        name  = "API_AUDIENCE"
        value = "api://igm-pilot-agents"
      }
      env {
        name  = "WEB_SEARCH_ENDPOINT"
        value = var.web_search_endpoint
      }
      env {
        name  = "WEB_SEARCH_API_KEY"
        value = var.web_search_api_key
      }
      env {
        name  = "APP_INSIGHTS_CONNECTION_STRING"
        value = var.app_insights_connection_string
      }
      env {
        name  = "KEY_VAULT_URL"
        value = var.key_vault_url
      }
      env {
        name  = "CONTENT_SAFETY_ENDPOINT"
        value = var.content_safety_endpoint
      }
      env {
        name  = "CONTENT_SAFETY_KEY"
        value = var.content_safety_key
      }
      env {
        name  = "STORAGE_DOCS_ENDPOINT"
        value = var.storage_docs_endpoint
      }
      env {
        name  = "SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE"
        value = var.servicebus_fully_qualified_namespace
      }
      env {
        name  = "SERVICE_BUS_TOPIC_NAME"
        value = var.servicebus_topic_name
      }
      env {
        name  = "APIM_SUBSCRIPTION_KEY"
        value = var.apim_subscription_key
      }
      env {
        name  = "SERVICE_BUS_CONNECTION_STRING"
        value = var.servicebus_connection_string
      }
    }
  }

  ingress {
    external_enabled = false
    target_port      = 8080
    transport        = "auto"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }
}

output "aca_environment_id" { value = azurerm_container_app_environment.env.id }
output "agent_fqdns" {
  value = { for k, a in azurerm_container_app.agent : k => a.ingress[0].fqdn }
}
output "mcp_fqdn" { value = azurerm_container_app.mcp.ingress[0].fqdn }
output "agent_identity_ids" {
  value = { for k, i in azurerm_user_assigned_identity.agent : k => i.principal_id }
}
output "mcp_identity_principal_id" { value = azurerm_user_assigned_identity.mcp.principal_id }
output "mcp_identity_client_id" { value = azurerm_user_assigned_identity.mcp.client_id }
output "agent_identity_client_ids" {
  value = { for k, i in azurerm_user_assigned_identity.agent : k => i.client_id }
}
output "aca_env_default_domain" { value = azurerm_container_app_environment.env.default_domain }
