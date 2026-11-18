# --- Settings: env/<stage>/access.tfvars (committed) ---

variable "subscription_id" {
  type        = string
  description = "Subscription of the stage."
}

variable "tenant_id" {
  type        = string
  description = "Entra tenant."
}

variable "name_prefix" {
  type        = string
  description = "Same name_prefix as the stage's platform configuration (names the GitHub identities and custom roles)."
}

variable "main_state" {
  type = object({
    resource_group_name  = string
    storage_account_name = string
    container_name       = string
    key                  = string
  })
  description = "The stage's platform state (env/<stage>/backend.hcl): read for its access_targets output. The CI identities also get access to this container."
}

variable "github_organization" {
  type        = string
  description = "GitHub owner of the repository the CI identities trust."
}

variable "github_repository" {
  type        = string
  description = "GitHub repository the CI identities trust."
}

variable "github_environments" {
  type = object({
    deploy = string # images, rollout, SPA (deploy.yml)
    plan   = string # terraform plan, read-only (ci.yml, cd.yml)
    apply  = string # terraform apply (cd.yml), required reviewers
  })
  description = "GitHub environment each CI identity trusts (the federated credential subject)."
}

variable "github_apply_reviewers" {
  type        = list(number)
  default     = []
  description = "GitHub user IDs (numbers: gh api users/<login> --jq .id) who must approve each apply (the apply environment). Private repositories support this only on GitHub Enterprise; leave empty otherwise."
}

variable "github_repository_variables" {
  type        = map(string)
  default     = {}
  description = "Repository-wide GitHub Actions variables (e.g. TF_PLAN_ENABLED). Set in one stage only."
}

# --- People: env/<stage>/members.tfvars (gitignored) ---
# Every list is authoritative: a member missing here is removed on apply.

variable "operator_ids" {
  type        = list(string)
  description = "Operators (user object IDs): owners of the Entra objects, Key Vault Crypto Officer, and the data-plane roles for `make ingest_local` and `make deploy-frontend`. Required, so a missing members file fails instead of removing everyone."

  validation {
    condition     = length(var.operator_ids) > 0
    error_message = "operator_ids must list at least one operator."
  }
}

variable "agent_user_group_members" {
  type        = map(list(string))
  default     = {}
  description = "Specialist -> user object IDs: who may use each specialist. Each member is also assigned the User role (chatbot sign-in)."
}

variable "document_group_members" {
  type        = map(list(string))
  default     = {}
  description = "Document group key -> user object IDs: who may read restricted HR documents."
}

variable "env_group_members" {
  type        = map(list(string))
  default     = {}
  description = "Azure AD group key (developers, operators, admins) -> user object IDs: Contributor on the resource group."
}

variable "ingestion_user_ids" {
  type        = list(string)
  default     = []
  description = "Users given the Agent role to call APIM /openai directly (`make ingest_local`)."
}

variable "phoenix_members" {
  type        = map(list(string))
  default     = {}
  description = "Eval platform (Phoenix) role -> user object IDs: admin (users, keys, settings), member (annotate, datasets, experiments), viewer (read only)."

  validation {
    condition     = alltrue([for role in keys(var.phoenix_members) : contains(["admin", "member", "viewer"], role)])
    error_message = "phoenix_members keys must be admin, member or viewer."
  }
}
