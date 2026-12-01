# Stage dev: settings of the access configuration (infra/access). People are
# in env/dev/people/ (committed, one file per group). make access-plan STAGE=dev.
stage           = "dev"
subscription_id = "1129899c-6b1d-4702-8e91-d5aa8b9b91bc" # DAI NA SNDBX RDT
tenant_id       = "fedaeb04-6197-41d7-90fd-5a1d62382e51" # DAINAAtos
name_prefix     = "stsspilot"

# The platform state (same values as env/dev/backend.hcl).
main_state = {
  resource_group_name  = "rg-stss-tfstate"
  storage_account_name = "ststsstfstate"
  container_name       = "tfstate"
  key                  = "dev.tfstate"
}

github_organization = "zach-zhao1"
github_repository   = "STSS_pilot1"
github_environments = {
  deploy = "dev"
  plan   = "dev-plan"
  apply  = "dev-infra"
  # Weekly access review (.github/workflows/access-review.yml), main only.
  review = "dev-access-review"
}

# Repository-wide, so in dev only (staging and prod leave it out).
github_repository_variables = {
  TF_PLAN_ENABLED       = "true"
  ACCESS_REVIEW_ENABLED = "true"
}

# Required reviewers for dev-infra need GitHub Enterprise on a private
# repository. Until then, cd.yml applies only in a run started by hand.
github_apply_reviewers = []
