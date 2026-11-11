# Where the dev access state lives: the dev state account, its own key.
#   make access-init STAGE=dev
resource_group_name  = "rg-igm-tfstate"
storage_account_name = "stigmtfstate"
container_name       = "tfstate"
key                  = "dev-access.tfstate"
use_azuread_auth     = true
