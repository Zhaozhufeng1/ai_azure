# Stage staging: settings of the access configuration (infra/access). Template:
# replace the <...> placeholders. People: env/staging/people/ (committed).
stage           = "staging"
subscription_id = "<staging-subscription-id>"
tenant_id       = "fedaeb04-6197-41d7-90fd-5a1d62382e51" # DAINAAtos
name_prefix     = "igmstg"

main_state = {
  resource_group_name  = "rg-igm-tfstate"
  storage_account_name = "stigmtfstate"
  container_name       = "tfstate"
  key                  = "staging.tfstate"
}

github_organization = "zach-zhao1"
github_repository   = "IGM_pilot1"
github_environments = {
  deploy = "staging"
  plan   = "staging-plan"
  apply  = "staging-infra"
}
