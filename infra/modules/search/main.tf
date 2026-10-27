variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "tags" { type = map(string) }

resource "azurerm_search_service" "search" {
  name                = "srch-${var.name_prefix}"
  location            = var.location
  resource_group_name = var.resource_group_name
  sku                 = "basic"
  tags                = var.tags

  # Enable RBAC for data plane auth (required for managed identity access).
  local_authentication_enabled = true
  authentication_failure_mode  = "http403"
}

output "search_endpoint" {
  value = "https://${azurerm_search_service.search.name}.search.windows.net"
}

output "search_service_id" {
  value = azurerm_search_service.search.id
}

output "search_service_name" {
  value = azurerm_search_service.search.name
}
