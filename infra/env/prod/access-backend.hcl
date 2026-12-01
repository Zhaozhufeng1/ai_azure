# Where the prod access state lives: the prod state account, its own key.
resource_group_name  = "rg-stss-tfstate-prd"
storage_account_name = "ststsstfstateprd"
container_name       = "tfstate"
key                  = "prod-access.tfstate"
use_azuread_auth     = true
