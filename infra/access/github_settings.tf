# --- GitHub side of CI/CD: environments and their variables ---
# The environments the CI identities trust (github.tf), and the values the
# workflows read as ${{ vars.NAME }}. Every value comes from Terraform: the
# client IDs from github.tf, the deploy settings from the platform state. No
# secrets: Azure sign-in is OIDC.
#
# Needs a GitHub token with admin rights on the repository, on the operator's
# machine only (never in CI):
#   gh auth login
#   export GITHUB_TOKEN=$(gh auth token)
#   make access-plan && make access-apply
#
# A variable edited or deleted on github.com shows up in the next access-plan,
# and access-apply puts it back.

locals {
  # Environment key (as in var.github_environments) -> variables.
  github_azure_vars = {
    AZURE_TENANT_ID       = var.tenant_id
    AZURE_SUBSCRIPTION_ID = var.subscription_id
  }

  main_outputs = data.terraform_remote_state.main.outputs

  github_env_vars = merge({
    plan = merge(local.github_azure_vars, {
      AZURE_CLIENT_ID = azuread_service_principal.github["plan"].client_id
    })
    apply = merge(local.github_azure_vars, {
      AZURE_CLIENT_ID = azuread_service_principal.github["apply"].client_id
    })
    deploy = merge(local.github_azure_vars, {
      AZURE_CLIENT_ID       = azuread_service_principal.github["deploy"].client_id
      VITE_AAD_TENANT_ID    = var.tenant_id
      VITE_AAD_CLIENT_ID    = local.main_outputs.frontend_app_id
      SEARCH_ENDPOINT       = local.main_outputs.search_endpoint
      APIM_BASE_URL         = local.main_outputs.apim_gateway_url
      STORAGE_DOCS_ENDPOINT = local.main_outputs.storage_docs_primary_blob_endpoint
      DOCUMENT_GROUP_IDS    = local.main_outputs.document_group_ids
    })
    }, var.github_environments.review == null ? {} : {
    review = merge(local.github_azure_vars, {
      AZURE_CLIENT_ID   = azuread_service_principal.github["review"].client_id
      GROUP_NAME_PREFIX = local.group_name_prefix
      # "none" until the platform state has the output (GitHub refuses an
      # empty variable): the review then skips the activity check.
      LAW_WORKSPACE_ID = try(local.t.log_analytics_workspace_guid, "none")
    })
  })

  # Only main may use the apply, deploy and review environments: a workflow
  # run from any other branch cannot get their Azure identities. The plan
  # environment is open to every branch and PR (CI plans pushes to any branch
  # but main, and PRs into main).
  github_main_only = toset(concat(["apply", "deploy"], var.github_environments.review == null ? [] : ["review"]))

  github_env_var_list = merge([
    for env_key, vars in local.github_env_vars : {
      for name, value in vars : "${env_key}/${name}" => {
        environment = var.github_environments[env_key]
        name        = name
        value       = value
      }
    }
  ]...)
}

resource "github_repository_environment" "ci" {
  for_each    = local.github_env_vars
  repository  = var.github_repository
  environment = var.github_environments[each.key]

  # Required reviewers (apply only). GitHub offers them on private
  # repositories only with GitHub Enterprise; elsewhere leave the list empty,
  # or the API refuses the environment.
  dynamic "reviewers" {
    for_each = each.key == "apply" && length(var.github_apply_reviewers) > 0 ? [1] : []
    content {
      users = var.github_apply_reviewers
    }
  }

  dynamic "deployment_branch_policy" {
    for_each = contains(local.github_main_only, each.key) ? [1] : []
    content {
      protected_branches     = false
      custom_branch_policies = true
    }
  }
}

resource "github_repository_environment_deployment_policy" "main_only" {
  for_each       = local.github_main_only
  repository     = var.github_repository
  environment    = github_repository_environment.ci[each.key].environment
  branch_pattern = "main"
}

resource "github_actions_environment_variable" "ci" {
  for_each      = local.github_env_var_list
  repository    = var.github_repository
  environment   = github_repository_environment.ci[split("/", each.key)[0]].environment
  variable_name = each.value.name
  value         = each.value.value
}

# Repository-wide variables (not per environment), e.g. TF_PLAN_ENABLED. Set
# them in one stage's access.tfvars only: two stages managing the same name
# would fight over it.
resource "github_actions_variable" "repo" {
  for_each      = var.github_repository_variables
  repository    = var.github_repository
  variable_name = each.key
  value         = each.value
}
