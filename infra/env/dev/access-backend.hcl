# Where the dev access state lives: the dev state account, its own key.
#   make access-init STAGE=dev
resource_group_name  = "rg-stss-tfstate"
storage_account_name = "ststsstfstate"
container_name       = "tfstate"
key                  = "dev-access.tfstate"
use_azuread_auth     = true
