# Where the dev state lives (azurerm backend, Entra auth; no account keys).
# Created by infra/bootstrap/state-storage.sh.
#   terraform -chdir=infra init -backend-config=env/dev/backend.hcl   (make tf-init)
resource_group_name  = "rg-stss-tfstate"
storage_account_name = "ststsstfstate"
container_name       = "tfstate"
key                  = "dev.tfstate"
use_azuread_auth     = true
