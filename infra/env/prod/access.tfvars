# Stage prod: settings of the access configuration (infra/access). Template:
# replace the <...> placeholders. People: env/prod/people/ (committed).
stage           = "prod"
subscription_id = "<prod-subscription-id>"
tenant_id       = "fedaeb04-6197-41d7-90fd-5a1d62382e51" # DAINAAtos
name_prefix     = "stssprd"

main_state = {
  resource_group_name  = "rg-stss-tfstate-prd"
  storage_account_name = "ststsstfstateprd"
  container_name       = "tfstate"
  key                  = "prod.tfstate"
}

github_organization = "zach-zhao1"
github_repository   = "STSS_pilot1"
github_environments = {
  deploy = "prod"
  plan   = "prod-plan"
  apply  = "prod-infra"
}
