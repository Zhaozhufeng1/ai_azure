# Where the prod access state lives: the prod state account, its own key.
resource_group_name  = "rg-igm-tfstate-prd"
storage_account_name = "stigmtfstateprd"
container_name       = "tfstate"
key                  = "prod-access.tfstate"
use_azuread_auth     = true
