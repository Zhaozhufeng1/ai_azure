variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "aoai_chat_model" { type = string }
variable "aoai_embedding_model" { type = string }
variable "tags" { type = map(string) }

# Azure AI Foundry backs the OpenAI models exposed (behind APIM) to the agents.
resource "azurerm_cognitive_account" "openai" {
  name                  = "aoai-${var.name_prefix}"
  location              = var.location
  resource_group_name   = var.resource_group_name
  kind                  = "OpenAI"
  sku_name              = "S0"
  custom_subdomain_name = "aoai-${var.name_prefix}"
  # Entra ID only: no API keys. APIM's managed identity is the only principal
  # with an OpenAI role (identity module), so APIM /openai is the only way in.
  local_auth_enabled = false
  tags               = var.tags
}

resource "azurerm_cognitive_deployment" "chat" {
  name                 = var.aoai_chat_model
  cognitive_account_id = azurerm_cognitive_account.openai.id

  model {
    format  = "OpenAI"
    name    = var.aoai_chat_model
    version = "2025-08-07"
  }

  scale {
    type     = "GlobalStandard"
    capacity = 10
  }
}

resource "azurerm_cognitive_deployment" "embedding" {
  name                 = var.aoai_embedding_model
  cognitive_account_id = azurerm_cognitive_account.openai.id

  model {
    format  = "OpenAI"
    name    = var.aoai_embedding_model
    version = "1"
  }

  scale {
    type     = "Standard"
    capacity = 1
  }
}

output "openai_endpoint" { value = azurerm_cognitive_account.openai.endpoint }
output "openai_account_id" { value = azurerm_cognitive_account.openai.id }
