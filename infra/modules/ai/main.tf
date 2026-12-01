variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "aoai_chat_model" { type = string }
variable "aoai_chat_version" { type = string }
variable "aoai_fallback_model" { type = string }
variable "aoai_fallback_version" { type = string }
variable "aoai_eval_model" { type = string }
variable "aoai_eval_version" { type = string }
variable "aoai_embedding_model" { type = string }
variable "aoai_eval_deployment" { type = string }
variable "aoai_eval_capacity" { type = number }
variable "aoai_phoenix_deployment" { type = string }
variable "aoai_phoenix_model" { type = string }
variable "aoai_phoenix_version" { type = string }
variable "aoai_phoenix_capacity" { type = number }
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

# The agents' fallback (approved paired model): AoaiClient.chat switches to
# it when the primary is killed or unavailable. This was the agents' only chat
# deployment (gpt-5-mini) before gpt-6-luna; the moved block keeps it in place.
moved {
  from = azurerm_cognitive_deployment.chat
  to   = azurerm_cognitive_deployment.chat_fallback
}

resource "azurerm_cognitive_deployment" "chat_fallback" {
  name                 = var.aoai_fallback_model
  cognitive_account_id = azurerm_cognitive_account.openai.id

  model {
    format  = "OpenAI"
    name    = var.aoai_fallback_model
    version = var.aoai_fallback_version
  }

  # 100K tokens per minute. One chatbot question is a supervisor call plus up
  # to two specialist calls, so 10 would 429 with a few concurrent users.
  # GlobalStandard bills per token, not per unit of capacity.
  scale {
    type     = "GlobalStandard"
    capacity = 100
  }
}

# The agents' chat model: every agent's LLM calls go here first.
resource "azurerm_cognitive_deployment" "chat_primary" {
  name                 = var.aoai_chat_model
  cognitive_account_id = azurerm_cognitive_account.openai.id
  # Azure's default content filter; set so plans don't try to remove it.
  rai_policy_name = "Microsoft.DefaultV2"

  model {
    format  = "OpenAI"
    name    = var.aoai_chat_model
    version = var.aoai_chat_version
  }

  # Same capacity as the fallback, so a switch doesn't 429 at once.
  scale {
    type     = "GlobalStandard"
    capacity = 100
  }

  # One deployment operation on the account at a time (409 otherwise).
  depends_on = [azurerm_cognitive_deployment.chat_fallback]
}

# The eval platform's own deployment of the chat model: the LLM judge
# (stss-eval) and Phoenix (playground, assistant, LLM evaluators). Its own
# quota, so evals never take the agents' tokens; and its own model kill.
resource "azurerm_cognitive_deployment" "eval" {
  name                 = var.aoai_eval_deployment
  cognitive_account_id = azurerm_cognitive_account.openai.id
  # Azure's default content filter; set so plans don't try to remove it.
  rai_policy_name = "Microsoft.DefaultV2"

  model {
    format  = "OpenAI"
    name    = var.aoai_eval_model
    version = var.aoai_eval_version
  }

  scale {
    type     = "GlobalStandard"
    capacity = var.aoai_eval_capacity
  }

  # One deployment operation on the account at a time (409 otherwise).
  depends_on = [azurerm_cognitive_deployment.chat_primary]
}

# Phoenix's default model (playground, assistant, LLM evaluators). APIM
# (policies/aoai.xml) falls back to the eval deployment when this one is
# killed or unavailable. Not the LLM judge's: that stays on the eval
# deployment, so judge scores remain comparable across releases.
resource "azurerm_cognitive_deployment" "phoenix" {
  name                 = var.aoai_phoenix_deployment
  cognitive_account_id = azurerm_cognitive_account.openai.id
  # Azure's default content filter; set so plans don't try to remove it.
  rai_policy_name = "Microsoft.DefaultV2"

  model {
    format  = "OpenAI"
    name    = var.aoai_phoenix_model
    version = var.aoai_phoenix_version
  }

  scale {
    type     = "GlobalStandard"
    capacity = var.aoai_phoenix_capacity
  }

  # One deployment operation on the account at a time (409 otherwise).
  depends_on = [azurerm_cognitive_deployment.eval]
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
output "phoenix_deployment" { value = azurerm_cognitive_deployment.phoenix.name }
output "chat_deployment" { value = azurerm_cognitive_deployment.chat_primary.name }
output "fallback_deployment" { value = azurerm_cognitive_deployment.chat_fallback.name }
