# Where the staging access state lives: the staging state account, its own key.
resource_group_name  = "rg-igm-tfstate"
storage_account_name = "stigmtfstate"
container_name       = "tfstate"
key                  = "staging-access.tfstate"
use_azuread_auth     = true
