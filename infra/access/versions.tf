# Access configuration: who and what may do what, applied by an operator only.
#
# Separate from the platform configuration (infra/) on purpose: the CI apply
# identity manages the platform with owner-only Entra rights, and must never be
# able to change its own permissions, the other CI identities, or anyone's
# access. Everything here needs a privileged operator (Global Administrator or
# Privileged Role Administrator for the Microsoft Graph grants).
#
# Per stage: env/<stage>/access.tfvars (settings, committed),
# env/<stage>/people/ (who may do what, committed, one file per group) and
# env/<stage>/access-backend.hcl (its own state). make access-plan STAGE=dev.
terraform {
  required_version = ">= 1.7.0"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 3.110"
    }
    azuread = {
      source  = "hashicorp/azuread"
      version = "~> 2.50"
    }
    github = {
      source  = "integrations/github"
      version = "~> 6.6"
    }
  }

  backend "azurerm" {}
}

provider "azurerm" {
  features {}
  subscription_id = var.subscription_id
}

provider "azuread" {
  tenant_id = var.tenant_id
}

# Token from GITHUB_TOKEN (export GITHUB_TOKEN=$(gh auth token)).
provider "github" {
  owner = var.github_organization
}
