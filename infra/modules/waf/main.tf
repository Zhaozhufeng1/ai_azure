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

# Per client IP, per minute. Corporate users can share one egress IP, so these
# are generous: they stop floods and scripted abuse, not a busy office.
variable "supervisor_rate_limit_per_minute" {
  description = "Requests per minute per client IP to the chatbot API (/supervisor/*). A chat polls about 30/min."
  type        = number
  default     = 600
}
variable "chatbot_rate_limit_per_minute" {
  description = "Requests per minute per client IP to the chatbot endpoint overall (SPA assets + API)."
  type        = number
  default     = 2000
}
variable "phoenix_rate_limit_per_minute" {
  description = "Requests per minute per client IP to the Phoenix endpoint (UI + eval runner; agents export traces internally)."
  type        = number
  default     = 3000
}

locals {
  # The chatbot endpoint's host. The policy also covers Phoenix's endpoint
  # (extra_waf_domain_ids), so "not this host" means Phoenix.
  chatbot_host = azurerm_cdn_frontdoor_endpoint.afd.host_name
}

# WAF policy for Azure Front Door, shared by the chatbot and Phoenix endpoints.
#
# Standard sku has no managed rule sets (the Default Rule Set and Bot Manager
# need Premium_AzureFrontDoor), so protection here is custom rules only:
# lightweight stand-ins for the most common attacks plus per-IP rate limits.
# Rules run in priority order (lowest first); a Block ends evaluation.
resource "azurerm_cdn_frontdoor_firewall_policy" "waf" {
  name                              = "waf${var.name_prefix}"
  resource_group_name               = var.resource_group_name
  sku_name                          = "Standard_AzureFrontDoor"
  enabled                           = true
  mode                              = "Prevention"
  custom_block_response_status_code = 403
  tags                              = var.tags

  # --- Signature rules (both endpoints) ---

  # Probes for files and admin pages these apps don't have.
  custom_rule {
    name     = "BlockScannerPaths"
    enabled  = true
    priority = 100
    type     = "MatchRule"
    action   = "Block"

    match_condition {
      match_variable = "RequestUri"
      operator       = "Contains"
      transforms     = ["Lowercase", "UrlDecode"]
      match_values = [
        "/.env", "/.git/", "/.aws/", "/wp-admin", "/wp-login",
        "/xmlrpc.php", "/phpmyadmin", "/cgi-bin/", "/server-status", "/actuator",
      ]
    }
  }

  # Well-known attack and scanning tools by User-Agent.
  custom_rule {
    name     = "BlockScannerAgents"
    enabled  = true
    priority = 110
    type     = "MatchRule"
    action   = "Block"

    match_condition {
      match_variable = "RequestHeader"
      selector       = "User-Agent"
      operator       = "Contains"
      transforms     = ["Lowercase"]
      match_values = [
        "sqlmap", "nikto", "nmap", "masscan", "zgrab",
        "nuclei", "acunetix", "wpscan", "dirbuster", "gobuster",
      ]
    }
  }

  # Path traversal and local file inclusion.
  custom_rule {
    name     = "BlockPathTraversal"
    enabled  = true
    priority = 120
    type     = "MatchRule"
    action   = "Block"

    match_condition {
      match_variable = "RequestUri"
      operator       = "Contains"
      transforms     = ["Lowercase", "UrlDecode"]
      match_values   = ["../", "..\\", "/etc/passwd", "/etc/shadow", "/proc/self/", "win.ini"]
    }
  }

  # Common SQL injection in the query string (the APIs take JSON bodies;
  # Standard sku can't inspect them, Premium's managed rules can).
  custom_rule {
    name     = "BlockSqlInjection"
    enabled  = true
    priority = 130
    type     = "MatchRule"
    action   = "Block"

    match_condition {
      match_variable = "QueryString"
      operator       = "Contains"
      transforms     = ["Lowercase", "UrlDecode"]
      match_values = [
        "union select", "union+select", "union all select", "' or '1'='1", "' or 1=1",
        "information_schema", "xp_cmdshell", "waitfor delay", "sleep(", "benchmark(",
      ]
    }
  }

  # Common cross-site scripting in the query string.
  custom_rule {
    name     = "BlockXss"
    enabled  = true
    priority = 140
    type     = "MatchRule"
    action   = "Block"

    match_condition {
      match_variable = "QueryString"
      operator       = "Contains"
      transforms     = ["Lowercase", "UrlDecode"]
      match_values = [
        "<script", "javascript:", "vbscript:", "onerror=", "onload=",
        "<iframe", "<svg", "<img", "srcdoc=", "document.cookie",
      ]
    }
  }

  # Only the methods the SPA, the APIs and Phoenix use (TRACE, CONNECT, ... blocked).
  custom_rule {
    name     = "BlockUnusedMethods"
    enabled  = true
    priority = 150
    type     = "MatchRule"
    action   = "Block"

    match_condition {
      match_variable     = "RequestMethod"
      operator           = "Equal"
      negation_condition = true
      match_values       = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    }
  }

  # --- Rate limits (per client IP, 1-minute window) ---

  custom_rule {
    name                           = "RateLimitSupervisorApi"
    enabled                        = true
    priority                       = 200
    type                           = "RateLimitRule"
    action                         = "Block"
    rate_limit_duration_in_minutes = 1
    rate_limit_threshold           = var.supervisor_rate_limit_per_minute

    match_condition {
      match_variable = "RequestHeader"
      selector       = "Host"
      operator       = "Equal"
      transforms     = ["Lowercase"]
      match_values   = [local.chatbot_host]
    }
    match_condition {
      match_variable = "RequestUri"
      operator       = "Contains"
      transforms     = ["Lowercase"]
      match_values   = ["/supervisor/"]
    }
  }

  custom_rule {
    name                           = "RateLimitChatbot"
    enabled                        = true
    priority                       = 210
    type                           = "RateLimitRule"
    action                         = "Block"
    rate_limit_duration_in_minutes = 1
    rate_limit_threshold           = var.chatbot_rate_limit_per_minute

    match_condition {
      match_variable = "RequestHeader"
      selector       = "Host"
      operator       = "Equal"
      transforms     = ["Lowercase"]
      match_values   = [local.chatbot_host]
    }
  }

  custom_rule {
    name                           = "RateLimitPhoenix"
    enabled                        = true
    priority                       = 220
    type                           = "RateLimitRule"
    action                         = "Block"
    rate_limit_duration_in_minutes = 1
    rate_limit_threshold           = var.phoenix_rate_limit_per_minute

    match_condition {
      match_variable     = "RequestHeader"
      selector           = "Host"
      operator           = "Equal"
      negation_condition = true
      transforms         = ["Lowercase"]
      match_values       = [local.chatbot_host]
    }
  }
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
