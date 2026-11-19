variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "apim_gateway_url" { type = string }
# Static website host of the frontend storage account (e.g. x.z13.web.core.windows.net).
variable "frontend_web_host" { type = string }
variable "log_analytics_id" { type = string }
# More Front Door endpoints of the profile under the WAF policy (Phoenix's):
# a policy can be attached to a profile only once, so they share this one.
variable "extra_waf_domain_ids" {
  type    = list(string)
  default = []
}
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

# Origin group + origin for the SPA (storage static website).
resource "azurerm_cdn_frontdoor_origin_group" "web" {
  name                     = "afd-${var.name_prefix}-web-origin"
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

resource "azurerm_cdn_frontdoor_origin" "web" {
  name                           = "afd-${var.name_prefix}-web-origin"
  cdn_frontdoor_origin_group_id  = azurerm_cdn_frontdoor_origin_group.web.id
  enabled                        = true
  host_name                      = var.frontend_web_host
  http_port                      = 80
  https_port                     = 443
  origin_host_header             = var.frontend_web_host
  priority                       = 1
  weight                         = 1000
  certificate_name_check_enabled = true
}

# Route: the SPA's API calls (/supervisor/*) go to APIM. The more specific pattern
# wins over the web route's "/*", so the SPA and API share one origin (no CORS).
resource "azurerm_cdn_frontdoor_route" "default" {
  name                          = "afd-${var.name_prefix}-default-route"
  cdn_frontdoor_endpoint_id     = azurerm_cdn_frontdoor_endpoint.afd.id
  cdn_frontdoor_origin_group_id = azurerm_cdn_frontdoor_origin_group.apim.id
  cdn_frontdoor_origin_ids      = [azurerm_cdn_frontdoor_origin.apim.id]
  cdn_frontdoor_rule_set_ids    = []
  enabled                       = true

  forwarding_protocol    = "HttpsOnly"
  https_redirect_enabled = true
  patterns_to_match      = ["/supervisor/*"]
  supported_protocols    = ["Http", "Https"]

  link_to_default_domain = true
}

# Route: everything else is the SPA from the static website.
resource "azurerm_cdn_frontdoor_route" "web" {
  name                          = "afd-${var.name_prefix}-web-route"
  cdn_frontdoor_endpoint_id     = azurerm_cdn_frontdoor_endpoint.afd.id
  cdn_frontdoor_origin_group_id = azurerm_cdn_frontdoor_origin_group.web.id
  cdn_frontdoor_origin_ids      = [azurerm_cdn_frontdoor_origin.web.id]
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
        dynamic "domain" {
          for_each = var.extra_waf_domain_ids
          content {
            cdn_frontdoor_domain_id = domain.value
          }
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

# What Front Door sends in X-Azure-FDID: origins check it to accept only this profile.
output "frontdoor_profile_guid" {
  value = azurerm_cdn_frontdoor_profile.afd.resource_guid
}

output "waf_policy_id" {

  value = azurerm_cdn_frontdoor_firewall_policy.waf.id
}
