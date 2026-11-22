# --- One-off: retire APIM's key-based App Insights logger (delete after the dev apply) ---
#
# modules/apim moved the diagnostic "applicationinsights" from the key-based
# logger appi-<prefix> (azurerm_api_management_logger) to the managed-identity
# logger appi-mi-<prefix> (azapi). Letting Terraform destroy the old logger
# fails: a resource removed from the configuration is destroyed without
# waiting for updates of what used it, so the delete races the diagnostic's
# move and APIM refuses it ("attached to the following diagnostics").
#
# So the old logger is forgotten (not destroyed), and deleted here once
# module.apim is done, the diagnostic's move included.
#
# Dev only: no other stage has the old logger. Delete this file after the dev
# apply; dropping the action from the configuration does nothing in Azure.

removed {
  from = module.apim.azurerm_api_management_logger.appi

  lifecycle {
    destroy = false
  }
}

resource "azapi_resource_action" "delete_key_based_apim_logger" {
  type        = "Microsoft.ApiManagement/service/loggers@2022-08-01"
  resource_id = "${module.apim.apim_id}/loggers/appi-${local.name_prefix}"
  method      = "DELETE"

  depends_on = [module.apim]
}
