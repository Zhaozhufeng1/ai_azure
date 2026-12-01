# Where the staging access state lives: the staging state account, its own key.
resource_group_name  = "rg-stss-tfstate"
storage_account_name = "ststsstfstate"
container_name       = "tfstate"
key                  = "staging-access.tfstate"
use_azuread_auth     = true
