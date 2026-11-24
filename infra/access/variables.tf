# --- Settings: env/<stage>/access.tfvars (committed) ---

variable "stage" {
  type        = string
  description = "Stage name (dev, staging, prod): people are read from env/<stage>/people/."

  validation {
    condition     = can(regex("^[a-z0-9-]+$", var.stage))
    error_message = "stage must be a directory name under infra/env/."
  }
}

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
    # The weekly access review (access-review.yml), read-only, main only.
    # Leave out to create no review identity for the stage.
    review = optional(string)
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

# --- People: env/<stage>/people/*.yaml (committed; people.tf) ---
# Not variables: Terraform reads the files of var.stage directly, so every
# change to who may do what is a reviewed commit.
