# One-off migration (delete after a successful apply):
# the storage accounts moved from azurerm_storage_account to azapi_resource
# so they can disable shared keys (see modules/core/main.tf). Forget the old
# resources without destroying or refreshing them (a refresh would use the
# account key), and adopt the existing accounts and container into azapi.
# Nothing is deleted or recreated; the HR documents and the website stay.

locals {
  storage_rg_id = "/subscriptions/${var.subscription_id}/resourceGroups/${var.resource_group_name}"
  storage_ids = {
    docs     = "${local.storage_rg_id}/providers/Microsoft.Storage/storageAccounts/st${var.name_prefix}docs"
    frontend = "${local.storage_rg_id}/providers/Microsoft.Storage/storageAccounts/st${var.name_prefix}web"
    state    = "${local.storage_rg_id}/providers/Microsoft.Storage/storageAccounts/st${var.name_prefix}state"
  }
}

removed {
  from = module.core.azurerm_storage_account.docs
  lifecycle {
    destroy = false
  }
}

removed {
  from = module.core.azurerm_storage_container.hrdocs
  lifecycle {
    destroy = false
  }
}

removed {
  from = module.core.azurerm_storage_account.frontend
  lifecycle {
    destroy = false
  }
}

removed {
  from = module.core.azurerm_storage_account.state
  lifecycle {
    destroy = false
  }
}

import {
  to = module.core.azapi_resource.docs
  id = local.storage_ids.docs
}

import {
  to = module.core.azapi_resource.hrdocs
  id = "${local.storage_ids.docs}/blobServices/default/containers/hr-docs"
}

import {
  to = module.core.azapi_resource.frontend
  id = local.storage_ids.frontend
}

import {
  to = module.core.azapi_resource.state
  id = local.storage_ids.state
}
