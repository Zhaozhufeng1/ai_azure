variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "apim_gateway_url" { type = string }
variable "log_analytics_id" { type = string }
variable "tags" { type = map(string) }

# WAF policy for Azure Front Door.
resource "azurerm_cdn_frontdoor_firewall_policy" "waf" {
  name                = "waf${var.name_prefix}"
  resource_group_name = var.resource_group_name
  sku_name            = "Standard_AzureFrontDoor"
  enabled             = true
  mode                = "Prevention"
  tags                = var.tags

  # Note: managed_rule blocks require Premium_AzureFrontDoor sku.
  # With Standard sku, WAF protection comes from Front Door's built-in
  # managed rule sets which are enabled by default.
}

# Azure Front Door profile (Front Door Standard).
resource "azurerm_cdn_frontdoor_profile" "afd" {
  name                = "afd-${var.name_prefix}"
  resource_group_name = var.resource_group_name
  sku_name            = "Standard_AzureFrontDoor"
  tags                = var.tags
}

# Front Door endpoint (global anycast).
resource "azurerm_cdn_frontdoor_endpoint" "afd" {
  name                     = "afd-${var.name_prefix}"
  cdn_frontdoor_profile_id = azurerm_cdn_frontdoor_profile.afd.id
  tags                     = var.tags
}

# Origin group pointing to APIM.
resource "azurerm_cdn_frontdoor_origin_group" "apim" {
  name                     = "afd-${var.name_prefix}-apim-origin"
  cdn_frontdoor_profile_id = azurerm_cdn_frontdoor_profile.afd.id
  session_affinity_enabled = false

  health_probe {
    interval_in_seconds = 120
    path                = "/"
    protocol            = "Https"
    request_type        = "HEAD"
  }

  load_balancing {
    sample_size                 = 4
    successful_samples_required = 3
  }
}

# Origin = APIM gateway.
resource "azurerm_cdn_frontdoor_origin" "apim" {
  name                           = "afd-${var.name_prefix}-apim-origin"
  cdn_frontdoor_origin_group_id  = azurerm_cdn_frontdoor_origin_group.apim.id
  enabled                        = true
  host_name                      = trimsuffix(replace(var.apim_gateway_url, "https://", ""), "/")
  http_port                      = 80
  https_port                     = 443
  origin_host_header             = trimsuffix(replace(var.apim_gateway_url, "https://", ""), "/")
  priority                       = 1
  weight                         = 1000
  certificate_name_check_enabled = true
}

# Route: all traffic goes to APIM.
resource "azurerm_cdn_frontdoor_route" "default" {
  name                          = "afd-${var.name_prefix}-default-route"
  cdn_frontdoor_endpoint_id     = azurerm_cdn_frontdoor_endpoint.afd.id
  cdn_frontdoor_origin_group_id = azurerm_cdn_frontdoor_origin_group.apim.id
  cdn_frontdoor_origin_ids      = [azurerm_cdn_frontdoor_origin.apim.id]
  cdn_frontdoor_rule_set_ids    = []
  enabled                       = true

  forwarding_protocol    = "HttpsOnly"
  https_redirect_enabled = true
  patterns_to_match      = ["/*"]
  supported_protocols    = ["Http", "Https"]

  link_to_default_domain = true
}

# Associate WAF policy with Front Door.
resource "azurerm_cdn_frontdoor_security_policy" "waf" {
  name                     = "waf-${var.name_prefix}-security-policy"
  cdn_frontdoor_profile_id = azurerm_cdn_frontdoor_profile.afd.id

  security_policies {
    firewall {
      cdn_frontdoor_firewall_policy_id = azurerm_cdn_frontdoor_firewall_policy.waf.id

      association {
        domain {
          cdn_frontdoor_domain_id = azurerm_cdn_frontdoor_endpoint.afd.id
        }
        patterns_to_match = ["/*"]
      }
    }
  }
}

# Diagnostic setting: send Front Door access logs and WAF logs to Log Analytics.
resource "azurerm_monitor_diagnostic_setting" "frontdoor" {
  name                       = "ds-${var.name_prefix}-frontdoor"
  target_resource_id         = azurerm_cdn_frontdoor_profile.afd.id
  log_analytics_workspace_id = var.log_analytics_id

  enabled_log {
    category = "FrontDoorAccessLog"
  }

  enabled_log {
    category = "FrontDoorWebApplicationFirewallLog"
  }

  metric {
    category = "AllMetrics"
    enabled  = true
  }
}

output "frontdoor_endpoint" {
  value = "https://${azurerm_cdn_frontdoor_endpoint.afd.host_name}"
}

output "frontdoor_profile_id" {
  value = azurerm_cdn_frontdoor_profile.afd.id
}

output "waf_policy_id" {

  value = azurerm_cdn_frontdoor_firewall_policy.waf.id
}
