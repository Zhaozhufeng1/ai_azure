# --- GitHub Actions identities (OIDC, no secrets) ---
# One app per job kind, each trusting exactly one GitHub environment:
#   deploy  deploy.yml: images, Container Apps rollout, SPA, ingestion
#   plan    ci.yml / cd.yml: terraform plan, read-only
#   apply   cd.yml: terraform apply of the platform (infra/), after approval
#   review  access-review.yml: the weekly access review, read-only (only when
#           github_environments.review is set)
# Managed here, not in infra/: the apply identity must not be able to change
# any CI identity (a federated credential added to one would make it usable
# from anywhere).

# GitHub's OIDC subject names the owner and repository with their numeric IDs:
#   repo:<owner>@<owner id>/<repo>@<repo id>:environment:<env>
# (immutable identifiers: a deleted and recreated repository of the same name
# gets a new ID, so it cannot reuse these identities). Read from the API.
data "github_rest_api" "repository" {
  endpoint = "repos/${var.github_organization}/${var.github_repository}"
}

locals {
  github_repo     = "${var.github_organization}/${var.github_repository}"
  github_repo_api = jsondecode(data.github_rest_api.repository.body)
  github_subject_repo = join("", [
    local.github_repo_api.owner.login, "@", local.github_repo_api.owner.id,
    "/", local.github_repo_api.name, "@", local.github_repo_api.id,
  ])

  github_identities = merge({
    deploy = {
      name        = "${var.name_prefix}-github-deploy"
      environment = var.github_environments.deploy
      description = "GitHub Actions deploy workflow for ${local.github_repo} (OIDC)"
    }
    plan = {
      name        = "${var.name_prefix}-github-plan"
      environment = var.github_environments.plan
      description = "GitHub Actions terraform plan (read-only) for ${local.github_repo} (OIDC)"
    }
    apply = {
      name        = "${var.name_prefix}-github-terraform"
      environment = var.github_environments.apply
      description = "GitHub Actions terraform apply for ${local.github_repo} (OIDC)"
    }
    }, var.github_environments.review == null ? {} : {
    review = {
      name        = "${var.name_prefix}-github-access-review"
      environment = var.github_environments.review
      description = "GitHub Actions access review (read-only) for ${local.github_repo} (OIDC)"
    }
  })
}

resource "azuread_application_registration" "github" {
  for_each = local.github_identities

  display_name = each.value.name
  description  = each.value.description
}

resource "azuread_service_principal" "github" {
  for_each = local.github_identities

  client_id = azuread_application_registration.github[each.key].client_id
  owners    = local.operator_ids
}

resource "azuread_application_federated_identity_credential" "github" {
  for_each = local.github_identities

  application_id = azuread_application_registration.github[each.key].id
  display_name   = "github-${each.value.environment}"
  description    = "GitHub environment ${each.value.environment}"
  audiences      = ["api://AzureADTokenExchange"]
  issuer         = "https://token.actions.githubusercontent.com"
  subject        = "repo:${local.github_subject_repo}:environment:${each.value.environment}"
}

# Operators own the CI apps; the CI identities never own each other.
resource "azuread_application_owner" "github" {
  for_each = {
    for pair in setproduct(keys(local.github_identities), local.operator_ids) :
    "${pair[0]}:${pair[1]}" => { identity = pair[0], owner = pair[1] }
  }

  application_id  = azuread_application_registration.github[each.value.identity].id
  owner_object_id = each.value.owner
}

# --- Custom roles (resource group scope) ---

# terraform plan refreshes resources whose read calls list secrets or keys
# (APIM named values, container app secrets, account keys). Reader alone gets
# 403 there. Read and list only: no writes.
resource "azurerm_role_definition" "terraform_plan_reader" {
  name        = "${var.name_prefix} Terraform plan reader"
  scope       = local.t.resource_group_id
  description = "List actions terraform plan needs on top of Reader (secrets and keys are read, never written)."

  permissions {
    actions = [
      "Microsoft.ApiManagement/service/namedValues/listValue/action",
      "Microsoft.App/containerApps/listSecrets/action",
      "Microsoft.App/jobs/listSecrets/action",
      "Microsoft.CognitiveServices/accounts/listKeys/action",
      "Microsoft.OperationalInsights/workspaces/sharedKeys/action",
      "Microsoft.Search/searchServices/listAdminKeys/action",
      "Microsoft.Search/searchServices/listQueryKeys/action",
      "Microsoft.ContainerRegistry/registries/listCredentials/action",
      # Reading an Event Grid event subscription (doc ingestion) asks for its
      # full destination URL and its delivery attributes.
      "Microsoft.EventGrid/systemTopics/eventSubscriptions/getFullUrl/action",
      "Microsoft.EventGrid/systemTopics/eventSubscriptions/getDeliveryAttributes/action",
    ]
  }

  assignable_scopes = [local.t.resource_group_id]
}

# The platform configuration defines a custom role (web_search: Foundry agent
# runner). Role Based Access Control Administrator cannot write role
# definitions, so the apply identity gets this, at resource group scope only.
resource "azurerm_role_definition" "terraform_role_definitions" {
  name        = "${var.name_prefix} Terraform role definition writer"
  scope       = local.t.resource_group_id
  description = "Create, update and delete custom role definitions in the resource group (terraform apply)."

  permissions {
    actions = [
      "Microsoft.Authorization/roleDefinitions/read",
      "Microsoft.Authorization/roleDefinitions/write",
      "Microsoft.Authorization/roleDefinitions/delete",
    ]
  }

  assignable_scopes = [local.t.resource_group_id]
}

# --- Azure roles ---

locals {
  github_azure_roles = merge({
    # deploy: az acr build and az containerapp update; SPA upload; ingestion.
    "deploy:rg_contributor" = { identity = "deploy", scope = local.t.resource_group_id, role = "Contributor" }
    "deploy:frontend_blob"  = { identity = "deploy", scope = local.t.frontend_storage_id, role = "Storage Blob Data Contributor" }
    "deploy:docs_blob"      = { identity = "deploy", scope = local.t.storage_docs_id, role = "Storage Blob Data Contributor" }
    "deploy:search_service" = { identity = "deploy", scope = local.t.search_service_id, role = "Search Service Contributor" }
    "deploy:search_data"    = { identity = "deploy", scope = local.t.search_service_id, role = "Search Index Data Contributor" }

    # plan: read everything, take the state lock.
    "plan:rg_reader" = { identity = "plan", scope = local.t.resource_group_id, role = "Reader" }
    "plan:kv_reader" = { identity = "plan", scope = local.t.key_vault_id, role = "Key Vault Reader" }
    "plan:state"     = { identity = "plan", scope = local.state_container_id, role = "Storage Blob Data Contributor" }

    # apply: manage the platform resources and their role assignments (the
    # managed identities'), create the task-token keys, write the state.
    "apply:rg_contributor" = { identity = "apply", scope = local.t.resource_group_id, role = "Contributor" }
    "apply:rg_rbac_admin"  = { identity = "apply", scope = local.t.resource_group_id, role = "Role Based Access Control Administrator" }
    "apply:kv_crypto"      = { identity = "apply", scope = local.t.key_vault_id, role = "Key Vault Crypto Officer" }
    "apply:state"          = { identity = "apply", scope = local.state_container_id, role = "Storage Blob Data Contributor" }
    },
    # review: who used the chatbot when (turn_started records in AppTraces).
    # Log Analytics Reader reads every table of the workspace; the identity is
    # usable only from main (github_settings.tf).
    var.github_environments.review == null || try(local.t.log_analytics_id, null) == null ? {} : {
      "review:law_reader" = { identity = "review", scope = local.t.log_analytics_id, role = "Log Analytics Reader" }
  })
}

resource "azurerm_role_assignment" "github" {
  for_each = local.github_azure_roles

  scope                = each.value.scope
  role_definition_name = each.value.role
  principal_id         = azuread_service_principal.github[each.value.identity].object_id
}

resource "azurerm_role_assignment" "github_custom" {
  for_each = {
    "plan:plan_reader"       = { identity = "plan", role_id = azurerm_role_definition.terraform_plan_reader.role_definition_resource_id }
    "apply:role_definitions" = { identity = "apply", role_id = azurerm_role_definition.terraform_role_definitions.role_definition_resource_id }
  }

  scope              = local.t.resource_group_id
  role_definition_id = each.value.role_id
  principal_id       = azuread_service_principal.github[each.value.identity].object_id
}

# deploy: ingestion embeds documents through APIM /openai (Agent role).
resource "azuread_app_role_assignment" "github_deploy_agent" {
  app_role_id         = local.t.app_role_ids.agent
  principal_object_id = azuread_service_principal.github["deploy"].object_id
  resource_object_id  = local.t.agents_sp_object_id
}

# --- Microsoft Graph application permissions (this is the admin consent) ---
# apply: owner-only. It manages the platform's apps and service principals
# because it owns them (azuread_application_owner below and entra_owner_ids in
# the platform configuration), creates groups (Group.Create), and reads users
# and groups to set owners. It cannot change apps, groups or memberships it
# does not own, and it has no AppRoleAssignment or GroupMember permission.
# plan: read only.
# review: reads the platform's groups, their owners and members (transitive),
# and the users' names and status (scripts/access_review.py).
locals {
  github_graph_permissions = merge({
    "apply:Application.ReadWrite.OwnedBy" = "apply"
    "apply:Group.Create"                  = "apply"
    "apply:Group.Read.All"                = "apply"
    "apply:User.Read.All"                 = "apply"
    "plan:Application.Read.All"           = "plan"
    "plan:Group.Read.All"                 = "plan"
    "plan:User.Read.All"                  = "plan"
    }, var.github_environments.review == null ? {} : {
    "review:Group.Read.All" = "review"
    "review:User.Read.All"  = "review"
  })
}

resource "azuread_app_role_assignment" "github_graph" {
  for_each = local.github_graph_permissions

  app_role_id         = data.azuread_service_principal.msgraph.app_role_ids[split(":", each.key)[1]]
  principal_object_id = azuread_service_principal.github[each.value].object_id
  resource_object_id  = data.azuread_service_principal.msgraph.object_id
}

# --- The apply identity owns the platform's app registrations ---
# (Service principals and groups: entra_owner_ids in env/<stage>/stage.tfvars.)
resource "azuread_application_owner" "platform" {
  for_each = {
    for pair in setproduct(keys(local.t.application_ids), local.operator_ids) :
    "${pair[0]}:${pair[1]}" => { app = pair[0], owner = pair[1] }
  }

  application_id  = local.t.application_ids[each.value.app]
  owner_object_id = each.value.owner
}

# Keyed by app only: the apply identity's object ID is unknown until created.
resource "azuread_application_owner" "platform_apply" {
  for_each = local.t.application_ids

  application_id  = each.value
  owner_object_id = azuread_service_principal.github["apply"].object_id
}

output "github_client_ids" {
  description = "AZURE_CLIENT_ID per GitHub environment: deploy -> dev, plan -> dev-plan, apply -> dev-infra."
  value       = { for k, sp in azuread_service_principal.github : k => sp.client_id }
}

output "github_object_ids" {
  description = "Service principal object IDs. Add the apply one to entra_owner_ids in env/<stage>/stage.tfvars."
  value       = { for k, sp in azuread_service_principal.github : k => sp.object_id }
}
