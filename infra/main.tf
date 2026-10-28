# Root composition for the IGM Pilot 1 environment.
# Deploys into an existing resource group where the operator is Owner,
# so that role assignments for managed identities can be created in-scope.

data "azurerm_resource_group" "rg" {
  name = var.resource_group_name
}

locals {
  name_prefix = var.name_prefix
  agents = {
    supervisor = { port = 8080 }
    research   = { port = 8080 }
    hr         = { port = 8080 }
  }
}

module "core" {
  source              = "./modules/core"
  name_prefix         = local.name_prefix
  location            = var.location
  resource_group_name = data.azurerm_resource_group.rg.name
  tags                = var.tags
}

module "search" {
  source              = "./modules/search"
  name_prefix         = local.name_prefix
  location            = var.location
  resource_group_name = data.azurerm_resource_group.rg.name
  tags                = var.tags
}

module "ai" {
  source               = "./modules/ai"
  name_prefix          = local.name_prefix
  location             = var.location
  resource_group_name  = data.azurerm_resource_group.rg.name
  aoai_chat_model      = var.aoai_chat_model
  aoai_embedding_model = var.aoai_embedding_model
  tags                 = var.tags
}

module "apim" {
  source                           = "./modules/apim"
  name_prefix                      = local.name_prefix
  location                         = var.location
  resource_group_name              = data.azurerm_resource_group.rg.name
  aoai_endpoint                    = module.ai.openai_endpoint
  app_insights_id                  = module.core.app_insights_id
  app_insights_instrumentation_key = module.core.app_insights_instrumentation_key
  tenant_id                        = var.tenant_id
  content_safety_endpoint          = module.core.content_safety_endpoint
  content_safety_key               = module.core.content_safety_key
  search_endpoint                  = module.search.search_endpoint
  key_vault_url                    = module.core.key_vault_url
  storage_docs_endpoint            = module.core.storage_docs_primary_blob_endpoint
  tags                             = var.tags
}

module "network" {
  source              = "./modules/network"
  name_prefix         = local.name_prefix
  location            = var.location
  resource_group_name = data.azurerm_resource_group.rg.name
  tags                = var.tags
  openai_account_id   = module.ai.openai_account_id
  search_service_id   = module.search.search_service_id
  key_vault_id        = module.core.key_vault_id
  storage_docs_id     = module.core.storage_docs_id
  acr_id              = module.core.acr_id
  log_analytics_id    = module.core.log_analytics_id
}

module "messaging" {
  source              = "./modules/messaging"
  name_prefix         = local.name_prefix
  location            = var.location
  resource_group_name = data.azurerm_resource_group.rg.name
  tags                = var.tags
}

module "container_apps" {
  source                               = "./modules/container_apps"
  name_prefix                          = local.name_prefix
  location                             = var.location
  resource_group_name                  = data.azurerm_resource_group.rg.name
  log_analytics_id                     = module.core.log_analytics_id
  agent_image                          = var.agent_image
  mcp_image                            = var.mcp_image
  apim_base_url                        = module.apim.gateway_url
  search_endpoint                      = module.search.search_endpoint
  search_index_name                    = var.search_index_name
  chat_deployment                      = var.aoai_chat_model
  embedding_deployment                 = var.aoai_embedding_model
  aoai_api_version                     = var.aoai_api_version
  web_search_endpoint                  = var.web_search_endpoint
  web_search_api_key                   = var.web_search_api_key
  app_insights_connection_string       = module.core.app_insights_connection_string
  key_vault_url                        = module.core.key_vault_url
  content_safety_endpoint              = module.core.content_safety_endpoint
  content_safety_key                   = module.core.content_safety_key
  storage_docs_endpoint                = module.core.storage_docs_primary_blob_endpoint
  servicebus_fully_qualified_namespace = module.messaging.servicebus_fully_qualified_namespace
  servicebus_topic_name                = module.messaging.servicebus_topic_name
  servicebus_connection_string         = module.messaging.servicebus_connection_string
  apim_subscription_key                = module.apim.subscription_key
  vnet_id                              = module.network.vnet_id
  subnet_container_apps_id             = module.network.subnet_container_apps_id
  tags                                 = var.tags
}

module "identity" {
  source                  = "./modules/identity"
  name_prefix             = local.name_prefix
  location                = var.location
  resource_group_name     = data.azurerm_resource_group.rg.name
  tags                    = var.tags
  agent_principal_ids     = module.container_apps.agent_identity_ids
  mcp_principal_id        = module.container_apps.mcp_identity_principal_id
  openai_account_id       = module.ai.openai_account_id
  search_service_id       = module.search.search_service_id
  key_vault_id            = module.core.key_vault_id
  storage_docs_id         = module.core.storage_docs_id
  acr_id                  = module.core.acr_id
  servicebus_namespace_id = module.messaging.servicebus_namespace_id
  apim_gateway_url        = module.apim.gateway_url
  apim_principal_id       = module.apim.apim_principal_id
  frontend_redirect_uris  = var.frontend_redirect_uris
  azure_ad_groups         = var.azure_ad_groups
}

module "cost" {
  source                = "./modules/cost"
  name_prefix           = local.name_prefix
  resource_group_id     = data.azurerm_resource_group.rg.id
  subscription_id       = var.subscription_id
  contact_emails        = var.cost_alert_emails
  monthly_budget_amount = var.monthly_budget_amount
}

module "monitoring" {
  source                                = "./modules/monitoring"
  name_prefix                           = local.name_prefix
  location                              = var.location
  resource_group_name                   = data.azurerm_resource_group.rg.name
  tags                                  = var.tags
  app_insights_id                       = module.core.app_insights_id
  app_insights_connection_string        = module.core.app_insights_connection_string
  log_analytics_id                      = module.core.log_analytics_id
  apim_id                               = module.apim.apim_id
  aca_environment_id                    = module.container_apps.aca_environment_id
  openai_account_id                     = module.ai.openai_account_id
  search_service_id                     = module.search.search_service_id
  content_safety_id                     = module.core.content_safety_id
  acr_id                                = module.core.acr_id
  key_vault_id                          = module.core.key_vault_id
  storage_docs_id                       = module.core.storage_docs_id
  frontend_storage_id                   = module.core.frontend_storage_id
  frontdoor_profile_id                  = module.waf.frontdoor_profile_id
  frontend_storage_primary_web_endpoint = module.core.frontend_storage_primary_web_endpoint
  apim_gateway_health_url               = "${module.apim.gateway_url}/healthz"
  contact_emails                        = var.cost_alert_emails
}

module "waf" {
  source              = "./modules/waf"
  name_prefix         = local.name_prefix
  location            = var.location
  resource_group_name = data.azurerm_resource_group.rg.name
  apim_gateway_url    = module.apim.gateway_url
  log_analytics_id    = module.core.log_analytics_id
  tags                = var.tags
}
