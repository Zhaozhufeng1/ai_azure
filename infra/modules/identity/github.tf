# --- GitHub Actions deploy identity (OIDC) ---
# Created only when github_organization and github_repository are set. The
# deploy workflow (.github/workflows/deploy.yml) signs in with OIDC: no secret,
# a federated credential trusts tokens GitHub issues for the repository's
# environments. Terraform itself is applied by an operator (state is local).

variable "github_organization" { type = string }
variable "github_repository" { type = string }
variable "github_federated_identities" {
  type = map(object({
    repository  = string
    environment = string
    description = optional(string)
  }))
}

locals {
  github_enabled = var.github_organization != "" && var.github_repository != ""
  # Default: one credential for the "dev" GitHub environment of the repository.
  github_identities = !local.github_enabled ? {} : (
    length(var.github_federated_identities) > 0 ? var.github_federated_identities : {
      dev = { repository = var.github_repository, environment = "dev", description = null }
    }
  )
  github_rg_scope = "/subscriptions/${data.azurerm_client_config.current.subscription_id}/resourceGroups/${var.resource_group_name}"

  # What the workflow does -> role it needs.
  github_roles = local.github_enabled ? {
    # az acr build (ACR Tasks) and az containerapp update.
    rg_contributor = { scope = local.github_rg_scope, role = "Contributor" }
    # Upload the SPA to the $web container.
    frontend_blob = { scope = var.frontend_storage_id, role = "Storage Blob Data Contributor" }
    # Ingestion: upload documents, create the index, index documents.
    docs_blob      = { scope = var.storage_docs_id, role = "Storage Blob Data Contributor" }
    search_service = { scope = var.search_service_id, role = "Search Service Contributor" }
    search_data    = { scope = var.search_service_id, role = "Search Index Data Contributor" }
  } : {}
}

resource "azuread_application_registration" "github_deploy" {
  count        = local.github_enabled ? 1 : 0
  display_name = "${var.name_prefix}-github-deploy"
  description  = "GitHub Actions deploy workflow for ${var.github_organization}/${var.github_repository} (OIDC)"
}

resource "azuread_service_principal" "github_deploy" {
  count     = local.github_enabled ? 1 : 0
  client_id = azuread_application_registration.github_deploy[0].client_id
}

resource "azuread_application_federated_identity_credential" "github" {
  for_each = local.github_identities

  application_id = azuread_application_registration.github_deploy[0].id
  display_name   = "github-${each.key}"
  description    = coalesce(each.value.description, "GitHub environment ${each.value.environment}")
  audiences      = ["api://AzureADTokenExchange"]
  issuer         = "https://token.actions.githubusercontent.com"
  subject        = "repo:${var.github_organization}/${each.value.repository}:environment:${each.value.environment}"
}

resource "azurerm_role_assignment" "github_deploy" {
  for_each = local.github_roles

  scope                = each.value.scope
  role_definition_name = each.value.role
  principal_id         = azuread_service_principal.github_deploy[0].object_id
}

# Ingestion embeds documents through APIM /openai, which admits app tokens only
# with the Agent role (aoai.xml.tpl caller rule).
resource "azuread_app_role_assignment" "github_deploy_agent" {
  count = local.github_enabled ? 1 : 0

  app_role_id         = azuread_application_app_role.agent.role_id
  principal_object_id = azuread_service_principal.github_deploy[0].object_id
  resource_object_id  = azuread_service_principal.agents.object_id
}

output "github_deploy_client_id" {
  description = "Client ID for the deploy workflow's AZURE_CLIENT_ID (null when GitHub OIDC is not configured)."
  value       = local.github_enabled ? azuread_application_registration.github_deploy[0].client_id : null
}
