variable "subscription_id" {
  type        = string
  description = "Target Azure subscription ID (DAI NA SNDBX RDT)."
}

variable "tenant_id" {
  type        = string
  description = "Entra ID tenant ID (DAINAAtos)."
}

variable "location" {
  type        = string
  description = "Azure region for all resources."
  default     = "eastus"
}

variable "resource_group_name" {
  type        = string
  description = "Existing resource group to deploy into (user is Owner here)."
  default     = "rg-igm-architecture-design"
}

variable "name_prefix" {
  type        = string
  description = "Short prefix used to name resources."
  default     = "igmpilot"
}

variable "tags" {
  type        = map(string)
  description = "Tags applied to all resources."
  default = {
    costCenter = "igm-pilot1"
    project    = "igm-pilot1"
    env        = "pilot"
    owner      = "zach.zhao"
  }
}

variable "aoai_chat_model" {
  type        = string
  description = "Azure OpenAI chat model name to deploy."
  default     = "gpt-5-mini"
}

variable "aoai_embedding_model" {
  type        = string
  description = "Azure OpenAI embedding model name to deploy."
  default     = "text-embedding-3-small"
}

variable "agent_image" {
  type        = string
  description = "Container image reference for agent apps (set after first build)."
  default     = "mcr.microsoft.com/k8se/quickstart:latest"
}

variable "mcp_image" {
  type        = string
  description = "Container image reference for the MCP server."
  default     = "mcr.microsoft.com/k8se/quickstart:latest"
}

variable "frontend_redirect_uris" {
  type        = list(string)
  description = "Redirect URIs for the frontend SPA (OAuth2 implicit/OBO flow)."
  default     = ["http://localhost:5173", "http://localhost:3000"]
}

variable "cost_alert_emails" {
  type        = list(string)
  description = "Email addresses for cost budget alerts."
  default     = ["zach.zhao@atos.net"]
}

variable "monthly_budget_amount" {
  type        = number
  description = "Monthly budget cap in USD for the resource group."
  default     = 500
}

variable "github_organization" {
  type        = string
  description = "GitHub organization name for workload identity federation."
  default     = ""
}

variable "github_repository" {
  type        = string
  description = "GitHub repository name for workload identity federation."
  default     = ""
}

variable "search_index_name" {
  type        = string
  description = "Azure AI Search index name for HR documents."
  default     = "hr-docs"
}

variable "aoai_api_version" {
  type        = string
  description = "Azure OpenAI API version."
  default     = "2024-06-01"
}

variable "web_search_endpoint" {
  type        = string
  description = "Web search API endpoint (e.g. Bing Search v7)."
  default     = "https://api.bing.microsoft.com/v7.0/search"
}

variable "web_search_api_key" {
  type        = string
  description = "Web search API subscription key."
  default     = ""
  sensitive   = true
}

variable "content_safety_endpoint" {
  type        = string
  description = "Azure AI Content Safety endpoint URL."
  default     = ""
}

variable "content_safety_key" {
  type        = string
  description = "Azure AI Content Safety subscription key."
  default     = ""
  sensitive   = true
}
