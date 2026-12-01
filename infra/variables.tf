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
  default     = "rg-stss-architecture-design"
}

variable "name_prefix" {
  type        = string
  description = "Short prefix used to name resources."
  default     = "stsspilot"
}

variable "tags" {
  type        = map(string)
  description = "Tags applied to all resources."
  default = {
    costCenter = "stss-pilot1"
    project    = "stss-pilot1"
    env        = "pilot"
    owner      = "zach.zhao"
  }
}

variable "aoai_chat_model" {
  type        = string
  description = "The agents' chat model (deployment named after it): every agent's LLM calls go here first."
  default     = "gpt-6-luna"
}

variable "aoai_chat_model_version" {
  type        = string
  description = "Version of aoai_chat_model."
  default     = "2026-09-22"
}

variable "aoai_fallback_model" {
  type        = string
  description = "The agents' fallback chat model (deployment named after it), the approved paired model in the kill switch manifest: used when aoai_chat_model is killed or unavailable (429, 5xx, timeout). Must differ from aoai_chat_model."
  default     = "gpt-5-mini"

  validation {
    condition     = var.aoai_fallback_model != var.aoai_chat_model
    error_message = "aoai_fallback_model must differ from aoai_chat_model."
  }
}

variable "aoai_fallback_model_version" {
  type        = string
  description = "Version of aoai_fallback_model."
  default     = "2025-08-07"
}

variable "aoai_eval_model" {
  type        = string
  description = "Model of the eval platform's deployment (aoai_eval_deployment)."
  default     = "gpt-5-mini"
}

variable "aoai_eval_model_version" {
  type        = string
  description = "Version of aoai_eval_model."
  default     = "2025-08-07"
}

variable "aoai_eval_deployment" {
  type        = string
  description = "The eval platform's deployment of aoai_eval_model: the LLM judge and Phoenix. Separate quota and kill switch target from the agents'."
  default     = "gpt-5-mini-eval"
}

variable "aoai_phoenix_deployment" {
  type        = string
  description = "Phoenix's default deployment (playground, assistant, LLM evaluators), of aoai_phoenix_model. APIM falls back to aoai_eval_deployment when it is killed or unavailable (429, 5xx). Must differ from aoai_eval_deployment."
  default     = "gpt-6-luna-eval"

  validation {
    condition     = var.aoai_phoenix_deployment != var.aoai_eval_deployment
    error_message = "aoai_phoenix_deployment must differ from aoai_eval_deployment (its fallback)."
  }
}

variable "aoai_phoenix_model" {
  type        = string
  description = "Model of aoai_phoenix_deployment."
  default     = "gpt-6-luna"
}

variable "aoai_phoenix_model_version" {
  type        = string
  description = "Version of aoai_phoenix_model."
  default     = "2026-09-22"
}

variable "aoai_phoenix_capacity" {
  type        = number
  description = "Capacity of aoai_phoenix_deployment (GlobalStandard, thousands of tokens per minute). The same as aoai_eval_capacity, so a fallback doesn't 429 at once. Billed per token, not per unit."
  default     = 500
}

variable "aoai_eval_capacity" {
  type        = number
  description = "Capacity of aoai_eval_deployment (GlobalStandard, thousands of tokens per minute). Phoenix's assistant sends ~10K tokens per request (system prompt and tool definitions), so 10 returned 429 on the first call; 500 leaves room for several assistant turns, playground runs and the LLM judge at once. Billed per token, not per unit."
  default     = 500
}

variable "aoai_embedding_model" {
  type        = string
  description = "Azure OpenAI embedding model name to deploy."
  default     = "text-embedding-3-small"
}

variable "memory_job_image" {
  type        = string
  description = "Container image of the long-term memory job (backend/memory_job)."
  default     = "crstsspilot.azurecr.io/jobs/memory-builder:latest"
}

variable "memory_job_schedule" {
  type        = string
  description = "Cron schedule (UTC) of the long-term memory job: one build per run."
  default     = "30 2 * * *"
  validation {
    condition     = length(split(" ", trimspace(var.memory_job_schedule))) == 5
    error_message = "memory_job_schedule: a 5-field cron expression (UTC), e.g. \"30 2 * * *\"."
  }
}

variable "doc_ingest_events_enabled" {
  type        = bool
  description = "Write the docs container's blob events to the queue the doc ingestion Function (backend/ingest_docs) pulls from. Can be on before the code is deployed: events wait in the queue (7 days)."
  default     = false
}

variable "doc_ingest_max_instances" {
  type        = number
  description = "Most instances of the doc ingestion Function at once (Flex Consumption): bounds the embedding calls a burst of uploads makes."
  default     = 2
  validation {
    condition     = var.doc_ingest_max_instances >= 1 && var.doc_ingest_max_instances <= 1000
    error_message = "doc_ingest_max_instances: 1 to 1000."
  }
}

variable "doc_ingest_blob_suffixes" {
  type        = list(string)
  description = "Blob name suffixes the doc ingestion Function receives events for (text documents)."
  default     = [".md", ".txt"]
}

variable "supervisor_image" {
  type        = string
  description = "Container image for the supervisor agent."
  default     = "crstsspilot.azurecr.io/agents/supervisor:latest"
}

variable "research_image" {
  type        = string
  description = "Container image for the research specialist agent."
  default     = "crstsspilot.azurecr.io/agents/research:latest"
}

variable "hr_image" {
  type        = string
  description = "Container image for the HR specialist agent."
  default     = "crstsspilot.azurecr.io/agents/hr:latest"
}

variable "mcp_image" {
  type        = string
  description = "Container image for the MCP server."
  default     = "crstsspilot.azurecr.io/mcp-server:latest"
}

variable "delegation_policy" {
  type        = string
  description = "Override for DELEGATION_POLICY (JSON map of specialist -> allowed Entra group object IDs; an empty list allows any authenticated caller, unlisted specialists are denied). Empty (default) builds it from the specialists' user groups (user_group in infra/agents.yaml)."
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

variable "azure_ad_groups" {
  type = map(object({
    display_name = string
    description  = optional(string)
  }))
  description = "Azure AD groups for RBAC-based access control (Contributor on the resource group). Members are set in infra/access (env/<stage>/people/env/<key>.yaml). Members may also use the platform's APIs (the APIM gate, apim_platform_access.tf)."
  default = {
    developers = {
      display_name = "stss-pilot-developers"
      description  = "Developers with Contributor access to the resource group"
    }
    operators = {
      display_name = "stss-pilot-operators"
      description  = "Operators with Contributor access to the resource group"
    }
    admins = {
      display_name = "stss-pilot-admins"
      description  = "Admins with Contributor access to the resource group"
    }
  }
}

# Every Entra group the platform creates is named <prefix><name> (lower case,
# hyphens): Entra ID Free has no group naming policy, so Terraform enforces it
# (modules/identity/group_rules.tf, and infra/access for team groups). The
# access review (scripts/access_review.py) finds the platform's groups by it.
variable "group_name_prefix" {
  type        = string
  default     = "stss-pilot-"
  description = "Prefix of every Entra group's display name (ends with a hyphen)."

  validation {
    condition     = can(regex("^[a-z0-9]+(-[a-z0-9]+)*-$", var.group_name_prefix))
    error_message = "group_name_prefix must be lower-case words joined by hyphens, ending with a hyphen (e.g. stss-pilot-)."
  }
}

variable "document_groups" {
  type = map(object({
    display_name = string
    description  = string
    # general | confidential | restricted (labels on stored answers).
    sensitivity = optional(string, "confidential")
  }))
  description = "Entra groups for HR document ACLs. Keys are the group names in backend/ingestion_local/sample_docs/manifest.json. Grants document access only (no Azure RBAC)."
  default = {
    "hr-admins" = {
      display_name = "stss-pilot-hr-admins"
      description  = "Read access to all HR documents, including confidential ones (compensation bands, termination process)"
      sensitivity  = "restricted"
    }
    "people-managers" = {
      display_name = "stss-pilot-people-managers"
      description  = "Read access to manager HR documents (termination process)"
      sensitivity  = "confidential"
    }
  }
}

variable "search_index_name" {
  type        = string
  description = "Azure AI Search index name for HR documents."
  default     = "hr-docs"
}

variable "memory_index_name" {
  type        = string
  description = <<-EOT
    Azure AI Search index for users' long-term memory (no default: set it in
    env/<stage>/stage.tfvars). The memory job writes it and the supervisor
    reads and deletes from it, this index only: their MEMORY_INDEX_NAME
    setting and their Search Index Data Contributor roles. Create the index
    first: make memory-index MEMORY_INDEX_NAME=<name>.
  EOT
  validation {
    condition     = can(regex("^[a-z0-9]([a-z0-9]|-[a-z0-9]){0,127}$", var.memory_index_name)) && length(var.memory_index_name) <= 128
    error_message = "memory_index_name: lowercase letters, digits and single dashes, starting and ending with a letter or digit, at most 128 characters."
  }
  validation {
    condition     = var.memory_index_name != var.search_index_name
    error_message = "memory_index_name must differ from search_index_name (the documents index)."
  }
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
  description = "Pre-authorize the Azure CLI for the agents API scope, so `az account get-access-token --resource api://stss-pilot-agents` works (operators, Phase 6 smoke tests). Set false in production if not needed."
  default     = true
}

variable "llm_token_budget_per_hour" {
  type        = number
  description = "Hourly LLM token budget across all agents; the llm-token-budget alert fires above it."
  default     = 500000
}

variable "outbound_terms_secret" {
  type        = string
  description = "Key Vault secret holding the restricted-term list for the outbound check on web search (a JSON list of strings, owned by HR; set with az keyvault secret set, never in git or state). Set this only once the secret exists: the MCP identity is then granted read on that secret alone. Empty = no term list (personal data and amounts are still blocked)."
  default     = ""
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

variable "entra_owner_ids" {
  type        = list(string)
  description = "Owners of the Entra groups and service principals this configuration creates: the operators and the CI apply identity (object IDs). Explicit, so a CI run never makes itself the only owner. Set in env/<stage>/stage.tfvars; the CI apply identity's ID comes from infra/access (output github_object_ids.apply)."
}

# --- Automatic containment (modules/kill_switch_automation) ---

variable "kill_switch_job_image" {
  type        = string
  description = "Container image of the kill-switch job (backend/kill_switch/Dockerfile)."
  default     = "crstsspilot.azurecr.io/jobs/kill-switch:latest"
}

variable "kill_switch_automation_enabled" {
  type        = bool
  description = "Create the Sentinel automation rule that runs the containment playbook. Set after `make access-apply` has granted its roles."
  default     = false
}

variable "kill_switch_auto_web_egress_min_blocks" {
  type        = number
  description = "Outbound-check blocks within 15 minutes that trigger automatic containment of web search."
  default     = 5
}

variable "kill_switch_auto_web_egress_min_users" {
  type        = number
  description = "Distinct users among those blocks (a single user is a user problem, not a component one)."
  default     = 2
}

variable "kill_switch_auto_max_per_hour" {
  type        = number
  description = "Most automatic kills the job engages per hour; beyond that it refuses and an operator decides."
  default     = 3
}

variable "kill_switch_auto_approval" {
  type        = bool
  description = "Ask the approvers (Outlook approval email) before an automatic kill is engaged."
  default     = true
}

variable "kill_switch_approvers" {
  type        = list(string)
  description = "Individual email addresses of the approvers of automatic kills: the approval email goes to them and only their answers count (a distribution-list address would receive it, but its members' answers would not match). Required before kill_switch_automation_enabled when approval is on."
  default     = []
}

variable "kill_switch_approval_timeout" {
  type        = string
  description = "How long the playbook waits for an approval (ISO 8601). No answer = nothing engaged and the failed-containment alert fires."
  default     = "PT15M"

  validation {
    condition     = can(regex("^PT([0-9]+H)?([0-9]+M)?$", var.kill_switch_approval_timeout)) && var.kill_switch_approval_timeout != "PT"
    error_message = "kill_switch_approval_timeout: an ISO 8601 duration in hours and/or minutes, e.g. PT15M or PT1H."
  }
}

# --- Eval platform (Arize Phoenix, infra/modules/phoenix) ---

variable "phoenix_enabled" {
  type        = bool
  description = "Deploy Phoenix (UI, its PostgreSQL trace store, the evals workbook). Its database is never destroyed (prevent_destroy)."
  default     = false
}

variable "phoenix_export_enabled" {
  type        = bool
  description = "Agents export their workflow traces to Phoenix and the curator copies ratings to it. Only after `make phoenix-ingest-key` stored the key in Key Vault."
  default     = false
}

variable "phoenix_image" {
  type        = string
  description = "Phoenix image (backend/eval/phoenix)."
  default     = "crstsspilot.azurecr.io/eval/phoenix:latest"
}

variable "phoenix_project_name" {
  type        = string
  description = "Phoenix project the agents' traces go to."
  default     = "stss-agents"
}

variable "phoenix_postgres_sku" {
  type        = string
  description = "PostgreSQL flexible server SKU of the trace store."
  default     = "B_Standard_B2ms"
}

variable "phoenix_llm_enabled" {
  type        = bool
  description = "Phoenix's prompt playground, assistant and LLM evaluators on aoai_phoenix_deployment (gpt-6-luna-eval), falling back in APIM to aoai_eval_deployment (gpt-5-mini-eval), through APIM /openai, as Phoenix's managed identity (no key). The assistant's web, shell and GitHub tools stay off."
  default     = false
}

variable "phoenix_postgres_location" {
  type        = string
  description = "Region of the trace store's PostgreSQL server; empty = location. Its private endpoint stays in the VNet. Check with az postgres flexible-server list-skus -l <region> (reason must be empty). Cannot be changed after creation (prevent_destroy)."
  default     = ""
}

# --- Agent catalog (Azure API Center, infra/modules/api_center) ---

variable "api_center_enabled" {
  type        = bool
  description = "Register the agents of infra/agents.yaml in Azure API Center (Free plan). The resource provider Microsoft.ApiCenter must be registered in the subscription first: az provider register -n Microsoft.ApiCenter."
  default     = false
}

variable "api_center_lifecycle_stage" {
  type        = string
  description = "API Center lifecycle stage of the agents' versions (development, testing, production, ...)."
  default     = "development"
}

variable "context_short_memory_tokens" {
  type        = number
  description = "Supervisor's CONTEXT_SHORT_MEMORY_TOKENS: token budget (about 4 characters each) for the summaries of the user's other conversations of the last SHORT_TERM_DAYS, newest first. 0 = off (the default): summaries are neither read nor written. The current conversation (CONTEXT_CURRENT_TURNS) is separate."
  default     = 0

  validation {
    condition     = var.context_short_memory_tokens >= 0 && floor(var.context_short_memory_tokens) == var.context_short_memory_tokens
    error_message = "context_short_memory_tokens: a whole number, 0 or more."
  }
}

variable "context_long_memory_tokens" {
  type        = number
  description = "Supervisor's CONTEXT_LONG_MEMORY_TOKENS: token budget for long-term memories (opted-in users only). 0 = off. Also capped by MEMORY_ITEMS (5) items of at most 300 characters, so about 400 tokens are used at most."
  default     = 30000

  validation {
    condition     = var.context_long_memory_tokens >= 0 && floor(var.context_long_memory_tokens) == var.context_long_memory_tokens
    error_message = "context_long_memory_tokens: a whole number, 0 or more."
  }
}
