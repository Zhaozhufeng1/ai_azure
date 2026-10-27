variable "name_prefix" { type = string }
variable "resource_group_id" { type = string }
variable "subscription_id" { type = string }
variable "contact_emails" { type = list(string) }
variable "monthly_budget_amount" { type = number }

# Monthly budget alert for the resource group.
resource "azurerm_consumption_budget_resource_group" "monthly" {
  name              = "${var.name_prefix}-monthly-budget"
  resource_group_id = var.resource_group_id
  amount            = var.monthly_budget_amount
  time_grain        = "Monthly"

  time_period {
    start_date = "2026-11-01T00:00:00Z"
  }

  notification {
    enabled        = true
    threshold      = 80
    operator       = "GreaterThan"
    contact_emails = var.contact_emails
  }

  notification {
    enabled        = true
    threshold      = 100
    operator       = "GreaterThanOrEqualTo"
    contact_emails = var.contact_emails
  }
}

output "budget_id" { value = azurerm_consumption_budget_resource_group.monthly.id }
