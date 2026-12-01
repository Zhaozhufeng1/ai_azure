# Where the staging state lives: the same account as dev, its own key.
# Grant the staging plan/apply identities Storage Blob Data Contributor on the
# container (STATE_PRINCIPALS in infra/bootstrap/state-storage.sh).
resource_group_name  = "rg-stss-tfstate"
storage_account_name = "ststsstfstate"
container_name       = "tfstate"
key                  = "staging.tfstate"
use_azuread_auth     = true
