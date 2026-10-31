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
  }

  # Configure a remote state backend before running in CI.
  # backend "azurerm" {
  #   resource_group_name  = "rg-igm-tfstate"
  #   storage_account_name = "stigmtfstate"
  #   container_name       = "tfstate"
  #   key                  = "igm-pilot.tfstate"
  # }
}
