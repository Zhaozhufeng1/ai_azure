variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "aoai_chat_model" { type = string }
variable "aoai_embedding_model" { type = string }
variable "aoai_eval_deployment" { type = string }
variable "aoai_eval_capacity" { type = number }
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

  # 100K tokens per minute. One chatbot question is a supervisor call plus up
  # to two specialist calls, so 10 would 429 with a few concurrent users.
  # GlobalStandard bills per token, not per unit of capacity.
  scale {
    type     = "GlobalStandard"
    capacity = 100
  }
}

# The eval platform's own deployment of the chat model: the LLM judge
# (igm-eval) and Phoenix (playground, assistant, LLM evaluators). Its own
# quota, so evals never take the agents' tokens; and its own model kill.
resource "azurerm_cognitive_deployment" "eval" {
  name                 = var.aoai_eval_deployment
  cognitive_account_id = azurerm_cognitive_account.openai.id
  # Azure's default content filter; set so plans don't try to remove it.
  rai_policy_name = "Microsoft.DefaultV2"

  model {
    format  = "OpenAI"
    name    = var.aoai_chat_model
    version = "2025-08-07"
  }

  scale {
    type     = "GlobalStandard"
    capacity = var.aoai_eval_capacity
  }

  # One deployment operation on the account at a time (409 otherwise).
  depends_on = [azurerm_cognitive_deployment.chat]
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
output "eval_deployment" { value = azurerm_cognitive_deployment.eval.name }
