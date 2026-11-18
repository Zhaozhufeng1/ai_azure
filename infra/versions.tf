terraform {
  required_version = ">= 1.6.0"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 3.110"
    }
    azuread = {
      source  = "hashicorp/azuread"
      version = "~> 2.50"
    }
    # Resources azurerm 3.x does not cover: Foundry projects, Bing grounding.
    azapi = {
      source  = "Azure/azapi"
      version = "~> 2.0"
    }
    # The eval platform's Phoenix secrets (infra/modules/phoenix).
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # Remote state, one blob per stage. Which account and key: the stage's
  # env/<stage>/backend.hcl, passed at init (make tf-init STAGE=<stage>).
  # The storage is created by infra/bootstrap/state-storage.sh, outside this
  # configuration. Entra auth only (the accounts have no shared keys).
  # Before 2026-11-10 the state was local (infra/terraform.tfstate).
  backend "azurerm" {}
}
