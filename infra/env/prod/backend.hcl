# Where the prod state lives: its own account, so dev and staging identities
# cannot read it. NOT CREATED YET: run, in the prod subscription,
#   STATE_RG=rg-igm-tfstate-prd STATE_ACCOUNT=stigmtfstateprd \
#     bash infra/bootstrap/state-storage.sh
resource_group_name  = "rg-igm-tfstate-prd"
storage_account_name = "stigmtfstateprd"
container_name       = "tfstate"
key                  = "prod.tfstate"
use_azuread_auth     = true
