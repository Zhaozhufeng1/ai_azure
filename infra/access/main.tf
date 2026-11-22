# What the platform configuration created, by ID: groups, the agents app and
# its roles, resource IDs (its access_targets output). Nothing secret.
data "terraform_remote_state" "main" {
  backend = "azurerm"
  config = {
    resource_group_name  = var.main_state.resource_group_name
    storage_account_name = var.main_state.storage_account_name
    container_name       = var.main_state.container_name
    key                  = var.main_state.key
    use_azuread_auth     = true
  }
}

# Microsoft Graph, for the CI identities' application permissions and the
# Phoenix sign-in consent (people.tf).
data "azuread_service_principal" "msgraph" {
  client_id = "00000003-0000-0000-c000-000000000000"
}

locals {
  t = data.terraform_remote_state.main.outputs.access_targets

  # The state container (CI identities take the state lock).
  state_container_id = join("/", [
    "/subscriptions/${var.subscription_id}",
    "resourceGroups/${var.main_state.resource_group_name}",
    "providers/Microsoft.Storage/storageAccounts/${var.main_state.storage_account_name}",
    "blobServices/default/containers/${var.main_state.container_name}",
  ])
}
