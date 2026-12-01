# Where the prod state lives: its own account, so dev and staging identities
# cannot read it. NOT CREATED YET: run, in the prod subscription,
#   STATE_RG=rg-stss-tfstate-prd STATE_ACCOUNT=ststsstfstateprd \
#     bash infra/bootstrap/state-storage.sh
resource_group_name  = "rg-stss-tfstate-prd"
storage_account_name = "ststsstfstateprd"
container_name       = "tfstate"
key                  = "prod.tfstate"
use_azuread_auth     = true
