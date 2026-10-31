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

variable "supervisor_image" {
  type        = string
  description = "Container image for the supervisor agent."
  default     = "crigmpilot.azurecr.io/agents/supervisor:latest"
}

variable "research_image" {
  type        = string
  description = "Container image for the research specialist agent."
  default     = "crigmpilot.azurecr.io/agents/research:latest"
}

variable "hr_image" {
  type        = string
  description = "Container image for the HR specialist agent."
  default     = "crigmpilot.azurecr.io/agents/hr:latest"
}

variable "mcp_image" {
  type        = string
  description = "Container image for the MCP server."
  default     = "crigmpilot.azurecr.io/mcp-server:latest"
}

variable "aoai_rate_limit_calls" {
  type        = number
  description = "Max Azure OpenAI calls through APIM per renewal period. All agents share one subscription key, so this is a system-wide ceiling."
  default     = 600
}

variable "aoai_rate_limit_period" {
  type        = number
  description = "Renewal period for aoai_rate_limit_calls, in seconds."
  default     = 60
}

variable "agent_user_groups" {
  type = map(object({
    display_name = string
    description  = string
  }))
  description = "One Entra user group per specialist (key = specialist). DELEGATION_POLICY is built from their IDs: only members may have work delegated to that specialist."
  default = {
    hr = {
      display_name = "igm-pilot-hr-agent-users"
      description  = "May use the HR specialist agent (HR policy questions). Which HR documents they see is decided by the document groups."
    }
    research = {
      display_name = "igm-pilot-research-agent-users"
      description  = "May use the research specialist agent (public web research)."
    }
  }
}

variable "agent_user_group_members" {
  type        = map(list(string))
  description = "Members of each agent user group: specialist -> user object IDs. Set in terraform.tfvars (see terraform.tfvars.example). Authoritative: members added outside Terraform are removed on apply."
  default     = {}
}

variable "delegation_policy" {
  type        = string
  description = "Override for DELEGATION_POLICY (JSON map of specialist -> allowed Entra group object IDs; an empty list allows any authenticated caller, unlisted specialists are denied). Empty (default) builds it from agent_user_groups."
  default     = ""

  validation {
    condition     = var.delegation_policy == "" || can(tomap(jsondecode(var.delegation_policy)))
    error_message = "delegation_policy must be empty or a JSON object."
  }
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

variable "github_federated_identities" {
  type = map(object({
    repository  = string
    environment = string
    description = optional(string)
  }))
  description = "GitHub federated identity credentials for workload identity federation. Key is the credential name. Defaults are built dynamically from github_organization/github_repository."
  default     = {}
}

variable "azure_ad_groups" {
  type = map(object({
    display_name = string
    description  = optional(string)
    members      = optional(list(string))
  }))
  description = "Azure AD groups for RBAC-based access control. Add users to these groups to grant them Azure permissions."
  default = {
    developers = {
      display_name = "igm-pilot-developers"
      description  = "Developers with Contributor access to the resource group"
    }
    operators = {
      display_name = "igm-pilot-operators"
      description  = "Operators with Contributor access to the resource group"
    }
    admins = {
      display_name = "igm-pilot-admins"
      description  = "Admins with Contributor access to the resource group"
    }
  }
}

variable "document_groups" {
  type = map(object({
    display_name = string
    description  = string
  }))
  description = "Entra groups for HR document ACLs. Keys are the group names in backend/ingestion/sample_docs/manifest.json. Grants document access only (no Azure RBAC)."
  default = {
    "hr-admins" = {
      display_name = "igm-pilot-hr-admins"
      description  = "Read access to all HR documents, including confidential ones (compensation bands, termination process)"
    }
    "people-managers" = {
      display_name = "igm-pilot-people-managers"
      description  = "Read access to manager HR documents (termination process)"
    }
  }
}

variable "document_group_members" {
  type        = map(list(string))
  description = "Members of each document group: group key -> user object IDs (az ad user show --id <upn> --query id -o tsv). Authoritative: members added outside Terraform are removed on apply."
  default     = {}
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

variable "web_search_model" {
  type        = string
  description = "Chat model the web search agent (Grounding with Bing Search) runs on, deployed in the web search Foundry account."
  default     = "gpt-4.1-mini"
}

variable "web_search_model_version" {
  type        = string
  description = "Version of web_search_model."
  default     = "2025-04-14"
}

variable "web_search_model_capacity" {
  type        = number
  description = "GlobalStandard capacity (thousands of tokens per minute) of the web search model deployment."
  default     = 10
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

variable "preauthorize_azure_cli" {
  type        = bool
  description = "Pre-authorize the Azure CLI for the agents API scope, so `az account get-access-token --resource api://igm-pilot-agents` works (operators, Phase 6 smoke tests). Set false in production if not needed."
  default     = true
}

variable "llm_token_budget_per_hour" {
  type        = number
  description = "Hourly LLM token budget across all agents; the llm-token-budget alert fires above it."
  default     = 500000
}

variable "key_vault_secret_policy" {
  type        = string
  description = "JSON map of Key Vault secret name -> Entra group object IDs allowed to read it through the MCP key_vault tool. Unlisted secrets are denied; an empty list allows any authenticated user. Default denies all."
  default     = "{}"

  validation {
    condition     = can(tomap(jsondecode(var.key_vault_secret_policy)))
    error_message = "key_vault_secret_policy must be a JSON object."
  }
}
