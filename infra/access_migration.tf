# One-off migration (delete after infra/access has imported these): the GitHub
# OIDC identities and everything people may do moved to the access
# configuration (infra/access). Forget them here without destroying anything;
# infra/access adopts the same Entra and Azure objects with import blocks.
# Nothing is deleted or recreated: sign-in, group access and CI keep working.

# GitHub deploy identity (was modules/identity/github.tf).
removed {
  from = module.identity.azuread_application_registration.github_deploy
  lifecycle {
    destroy = false
  }
}

removed {
  from = module.identity.azuread_service_principal.github_deploy
  lifecycle {
    destroy = false
  }
}

removed {
  from = module.identity.azuread_application_federated_identity_credential.github
  lifecycle {
    destroy = false
  }
}

removed {
  from = module.identity.azurerm_role_assignment.github_deploy
  lifecycle {
    destroy = false
  }
}

removed {
  from = module.identity.azuread_app_role_assignment.github_deploy_agent
  lifecycle {
    destroy = false
  }
}

# People: chatbot sign-in (User role) and ingestion users (Agent role).
removed {
  from = module.identity.azuread_app_role_assignment.agent_app_user
  lifecycle {
    destroy = false
  }
}

removed {
  from = module.identity.azuread_app_role_assignment.ingestion_user_agent
  lifecycle {
    destroy = false
  }
}

# Operators' data-plane roles (were granted to "whoever runs Terraform").
removed {
  from = module.identity.azurerm_role_assignment.deployer_kv_crypto
  lifecycle {
    destroy = false
  }
}

removed {
  from = module.identity.azurerm_role_assignment.ingestion_storage
  lifecycle {
    destroy = false
  }
}

removed {
  from = module.identity.azurerm_role_assignment.ingestion_search_service
  lifecycle {
    destroy = false
  }
}

removed {
  from = module.identity.azurerm_role_assignment.ingestion_search_data
  lifecycle {
    destroy = false
  }
}

removed {
  from = module.identity.azurerm_role_assignment.deployer_frontend_storage
  lifecycle {
    destroy = false
  }
}
