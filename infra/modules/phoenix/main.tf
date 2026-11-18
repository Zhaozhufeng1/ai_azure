# Eval platform: Arize Phoenix with its own store of agent workflow traces.
#
#   - Container app ca-<prefix>-phoenix (backend/eval/phoenix): the Phoenix UI,
#     its REST API and OTLP ingestion. One replica (Phoenix is not clustered).
#     Sign-in with Entra ID only (no local passwords), as an app registration
#     with three app roles (Phoenix.Admin / Member / Viewer, assigned to
#     people by infra/access). Secretless: a sidecar writes the app's managed
#     identity token as the OAuth client assertion (federated credential).
#   - PostgreSQL flexible server psql-<prefix>-phoenix: Entra auth only (the
#     app's managed identity is its admin, no password), private endpoint only,
#     storage auto-grow. Traces are kept forever: no Phoenix retention policy
#     (PHOENIX_DEFAULT_RETENTION_POLICY_DAYS=0), prevent_destroy on the server
#     and database, and an alert before the storage fills.
#   - Workbook "IGM agent evals": eval scores over releases, online eval
#     scores and user feedback, for stakeholders (Reader on the workspace).
#
# The agents export to it (igm_shared/eval_tracing.py) with a Phoenix system
# API key held as a Container App secret; Terraform creates that secret as a
# placeholder and `make phoenix-ingest-key` sets the real key (Phoenix mints
# keys itself, so Terraform cannot).
#
# Called from infra/main.tf as module "phoenix" (when var.phoenix_enabled).

terraform {
  required_providers {
    azurerm = { source = "hashicorp/azurerm" }
    azuread = { source = "hashicorp/azuread" }
    random  = { source = "hashicorp/random" }
  }
}

variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "tags" { type = map(string) }
variable "aca_environment_id" { type = string }
variable "aca_env_default_domain" { type = string }
variable "aca_subnet_cidrs" { type = list(string) }
variable "acr_id" { type = string }
variable "acr_login_server" { type = string }
variable "vnet_id" { type = string }
variable "subnet_private_endpoints_id" { type = string }
variable "log_analytics_id" { type = string }
variable "action_group_id" { type = string }
variable "entra_owner_ids" { type = list(string) }

variable "image" {
  description = "Phoenix image (backend/eval/phoenix; build and push before the first apply)."
  type        = string
  default     = "crigmpilot.azurecr.io/eval/phoenix:latest"
}

variable "allowed_ip_ranges" {
  description = "CIDRs that may open the Phoenix UI. Empty: internal ingress only (reachable from the VNet)."
  type        = list(string)
  default     = []
}

variable "postgres_sku" {
  type    = string
  default = "B_Standard_B2ms"
}

variable "postgres_storage_mb" {
  description = "Initial storage; auto-grow raises it (Terraform then ignores it)."
  type        = number
  default     = 65536
}

variable "postgres_backup_retention_days" {
  description = "Point-in-time restore window (7-35 days): the backstop if traces are deleted."
  type        = number
  default     = 35
}

variable "postgres_geo_redundant_backup" {
  type    = bool
  default = false
}

variable "playground_providers" {
  description = "PHOENIX_ALLOWED_PROVIDERS: model providers the prompt playground offers. NONE turns it off."
  type        = string
  default     = "NONE"
}

variable "storage_alert_percent" {
  description = "Alert when PostgreSQL storage use passes this share (auto-grow still runs)."
  type        = number
  default     = 80
}

data "azurerm_client_config" "current" {}

locals {
  app_name = "ca-${var.name_prefix}-phoenix"
  external = length(var.allowed_ip_ranges) > 0
  # Container Apps FQDNs: <app>.<env domain>, or <app>.internal.<env domain>.
  fqdn     = local.external ? "${local.app_name}.${var.aca_env_default_domain}" : "${local.app_name}.internal.${var.aca_env_default_domain}"
  url      = "https://${local.fqdn}"
  tenant   = data.azurerm_client_config.current.tenant_id
  db_name  = "phoenix"
  idp      = "ENTRA" # PHOENIX_OAUTH2_<IDP>_*; the callback is /oauth2/entra/tokens
  callback = "${local.url}/oauth2/entra/tokens"
  # Phoenix role from the Entra app roles in the ID token; nobody else signs in
  # (ROLE_ATTRIBUTE_STRICT, and the service principal requires an assignment).
  role_expression = join(" || ", [
    "contains(roles || `[]`, 'Phoenix.Admin') && 'ADMIN'",
    "contains(roles || `[]`, 'Phoenix.Member') && 'MEMBER'",
    "contains(roles || `[]`, 'Phoenix.Viewer') && 'VIEWER'",
    "`null`",
  ])
  app_roles = {
    admin  = { value = "Phoenix.Admin", name = "Phoenix admin", description = "Manages Phoenix users, settings and API keys. Can delete traces." }
    member = { value = "Phoenix.Member", name = "Phoenix member", description = "Annotates traces, builds datasets and runs experiments. Can delete traces." }
    viewer = { value = "Phoenix.Viewer", name = "Phoenix viewer", description = "Reads traces, annotations, datasets and experiments." }
  }
  assertion_dir  = "/var/run/entra"
  assertion_file = "/var/run/entra/assertion"
}

# --- Identity ---

resource "azurerm_user_assigned_identity" "phoenix" {
  name                = "id-${var.name_prefix}-phoenix"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

resource "azurerm_role_assignment" "phoenix_pull" {
  scope                = var.acr_id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.phoenix.principal_id
}

# --- Entra sign-in (OIDC, secretless) ---

resource "azuread_application_registration" "phoenix" {
  display_name     = "${var.name_prefix}-phoenix"
  description      = "IGM agent eval platform (Arize Phoenix) sign-in"
  sign_in_audience = "AzureADMyOrg"
}

resource "azuread_application_redirect_uris" "phoenix" {
  application_id = azuread_application_registration.phoenix.id
  type           = "Web"
  redirect_uris  = [local.callback]
}

# openid, profile and email on Microsoft Graph (OIDC sign-in).
resource "azuread_application_api_access" "graph" {
  application_id = azuread_application_registration.phoenix.id
  api_client_id  = "00000003-0000-0000-c000-000000000000"
  scope_ids = [
    "37f7f235-527c-4136-accd-4a02d197296e", # openid
    "14dad69e-099b-42c9-810b-d002981feec1", # profile
    "64a6cdd6-aab1-4aaf-94b8-3cc8405e90d0", # email
  ]
}

resource "azuread_application_app_role" "phoenix" {
  for_each             = local.app_roles
  application_id       = azuread_application_registration.phoenix.id
  role_id              = uuid()
  allowed_member_types = ["User"]
  value                = each.value.value
  display_name         = each.value.name
  description          = each.value.description

  lifecycle {
    ignore_changes = [role_id]
  }
}

resource "azuread_service_principal" "phoenix" {
  client_id = azuread_application_registration.phoenix.client_id
  # Only people infra/access assigned a Phoenix role get a token (AADSTS50105 otherwise).
  app_role_assignment_required = true
  owners                       = var.entra_owner_ids
}

# Phoenix authenticates as the app with its managed identity's token.
resource "azuread_application_federated_identity_credential" "phoenix" {
  application_id = azuread_application_registration.phoenix.id
  display_name   = "${var.name_prefix}-phoenix-mi"
  description    = "Managed identity of the Phoenix container app (OAuth client assertion)"
  audiences      = ["api://AzureADTokenExchange"]
  issuer         = "https://login.microsoftonline.com/${local.tenant}/v2.0"
  subject        = azurerm_user_assigned_identity.phoenix.principal_id
}

# JWT signing and the admin secret (bootstraps the system API keys:
# make phoenix-ingest-key). Container App secrets, never logged.
resource "random_password" "phoenix_secret" {
  length      = 48
  special     = false
  min_lower   = 4
  min_upper   = 4
  min_numeric = 4
}

resource "random_password" "admin_secret" {
  length      = 48
  special     = false
  min_lower   = 4
  min_upper   = 4
  min_numeric = 4
}

# --- PostgreSQL ---

resource "azurerm_postgresql_flexible_server" "phoenix" {
  name                          = "psql-${var.name_prefix}-phoenix"
  location                      = var.location
  resource_group_name           = var.resource_group_name
  version                       = "16"
  sku_name                      = var.postgres_sku
  storage_mb                    = var.postgres_storage_mb
  auto_grow_enabled             = true
  backup_retention_days         = var.postgres_backup_retention_days
  geo_redundant_backup_enabled  = var.postgres_geo_redundant_backup
  public_network_access_enabled = false
  tags                          = var.tags

  authentication {
    active_directory_auth_enabled = true
    password_auth_enabled         = false
    tenant_id                     = local.tenant
  }

  lifecycle {
    # No deletion: the traces are kept forever.
    prevent_destroy = true
    # Auto-grow raises the storage (it cannot shrink); Azure picks the zone.
    ignore_changes = [storage_mb, zone]
  }
}

resource "azurerm_postgresql_flexible_server_database" "phoenix" {
  name      = local.db_name
  server_id = azurerm_postgresql_flexible_server.phoenix.id
  charset   = "UTF8"
  collation = "en_US.utf8"

  lifecycle {
    prevent_destroy = true
  }
}

# Phoenix's managed identity is the server's Entra admin: it creates and
# migrates its own schema. Its PostgreSQL user name is the identity's name.
resource "azurerm_postgresql_flexible_server_active_directory_administrator" "phoenix" {
  server_name         = azurerm_postgresql_flexible_server.phoenix.name
  resource_group_name = var.resource_group_name
  tenant_id           = local.tenant
  object_id           = azurerm_user_assigned_identity.phoenix.principal_id
  principal_name      = azurerm_user_assigned_identity.phoenix.name
  principal_type      = "ServicePrincipal"
}

resource "azurerm_private_dns_zone" "postgres" {
  name                = "privatelink.postgres.database.azure.com"
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

resource "azurerm_private_dns_zone_virtual_network_link" "postgres" {
  name                  = "${var.name_prefix}-postgres-dns-link"
  resource_group_name   = var.resource_group_name
  private_dns_zone_name = azurerm_private_dns_zone.postgres.name
  virtual_network_id    = var.vnet_id
  registration_enabled  = false
}

resource "azurerm_private_endpoint" "postgres" {
  name                = "pe-${var.name_prefix}-psql-phoenix"
  location            = var.location
  resource_group_name = var.resource_group_name
  subnet_id           = var.subnet_private_endpoints_id

  private_service_connection {
    name                           = "psc-psql-phoenix"
    private_connection_resource_id = azurerm_postgresql_flexible_server.phoenix.id
    subresource_names              = ["postgresqlServer"]
    is_manual_connection           = false
  }

  private_dns_zone_group {
    name                 = "dns-psql-phoenix"
    private_dns_zone_ids = [azurerm_private_dns_zone.postgres.id]
  }

  tags = var.tags
}

# --- Phoenix ---

resource "azurerm_container_app" "phoenix" {
  name                         = local.app_name
  container_app_environment_id = var.aca_environment_id
  resource_group_name          = var.resource_group_name
  revision_mode                = "Single"
  workload_profile_name        = "Consumption" # as Azure reports it
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.phoenix.id]
  }

  registry {
    server   = var.acr_login_server
    identity = azurerm_user_assigned_identity.phoenix.id
  }

  secret {
    name  = "phoenix-secret"
    value = random_password.phoenix_secret.result
  }
  secret {
    name  = "phoenix-admin-secret"
    value = random_password.admin_secret.result
  }

  template {
    # Phoenix is not clustered: exactly one replica (its queue and caches are in-process).
    min_replicas = 1
    max_replicas = 1

    volume {
      name         = "entra"
      storage_type = "EmptyDir"
    }

    container {
      name   = "phoenix"
      image  = var.image
      cpu    = 1
      memory = "2Gi"

      volume_mounts {
        name = "entra"
        path = local.assertion_dir
      }

      # --- Storage: PostgreSQL with the managed identity (no password) ---
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.phoenix.client_id
      }
      env {
        name  = "PHOENIX_POSTGRES_HOST"
        value = azurerm_postgresql_flexible_server.phoenix.fqdn
      }
      env {
        name  = "PHOENIX_POSTGRES_PORT"
        value = "5432"
      }
      env {
        name  = "PHOENIX_POSTGRES_DB"
        value = local.db_name
      }
      env {
        name  = "PHOENIX_POSTGRES_USER"
        value = azurerm_user_assigned_identity.phoenix.name
      }
      env {
        name  = "PHOENIX_POSTGRES_USE_AZURE_MANAGED_IDENTITY"
        value = "true"
      }
      env {
        # Traces are never expired (the platform's retention decision).
        name  = "PHOENIX_DEFAULT_RETENTION_POLICY_DAYS"
        value = "0"
      }

      # --- Sign-in: Entra ID only ---
      env {
        name  = "PHOENIX_ENABLE_AUTH"
        value = "true"
      }
      env {
        name  = "PHOENIX_DISABLE_BASIC_AUTH"
        value = "true"
      }
      env {
        name        = "PHOENIX_SECRET"
        secret_name = "phoenix-secret"
      }
      env {
        name        = "PHOENIX_ADMIN_SECRET"
        secret_name = "phoenix-admin-secret"
      }
      env {
        name  = "PHOENIX_ROOT_URL"
        value = local.url
      }
      env {
        name  = "PHOENIX_USE_SECURE_COOKIES"
        value = "true"
      }
      env {
        name  = "PHOENIX_OAUTH2_${local.idp}_DISPLAY_NAME"
        value = "Microsoft Entra ID"
      }
      env {
        name  = "PHOENIX_OAUTH2_${local.idp}_CLIENT_ID"
        value = azuread_application_registration.phoenix.client_id
      }
      env {
        name  = "PHOENIX_OAUTH2_${local.idp}_OIDC_CONFIG_URL"
        value = "https://login.microsoftonline.com/${local.tenant}/v2.0/.well-known/openid-configuration"
      }
      env {
        name  = "PHOENIX_OAUTH2_${local.idp}_TOKEN_ENDPOINT_AUTH_METHOD"
        value = "client_assertion_jwt"
      }
      env {
        name  = "PHOENIX_OAUTH2_${local.idp}_CLIENT_ASSERTION_FILE"
        value = local.assertion_file
      }
      env {
        name  = "PHOENIX_OAUTH2_${local.idp}_USE_PKCE"
        value = "true"
      }
      env {
        name  = "PHOENIX_OAUTH2_${local.idp}_AUTO_LOGIN"
        value = "true"
      }
      env {
        name  = "PHOENIX_OAUTH2_${local.idp}_ALLOW_SIGN_UP"
        value = "true"
      }
      env {
        name  = "PHOENIX_OAUTH2_${local.idp}_EMAIL_ATTRIBUTE_PATH"
        value = "preferred_username"
      }
      env {
        name  = "PHOENIX_OAUTH2_${local.idp}_ROLE_ATTRIBUTE_PATH"
        value = local.role_expression
      }
      env {
        name  = "PHOENIX_OAUTH2_${local.idp}_ROLE_ATTRIBUTE_STRICT"
        value = "true"
      }

      # --- Off: what the platform does not need ---
      env {
        name  = "PHOENIX_TELEMETRY_ENABLED"
        value = "false"
      }
      env {
        # The prompt playground's model providers (NONE: no playground).
        name  = "PHOENIX_ALLOWED_PROVIDERS"
        value = var.playground_providers
      }
      env {
        # Phoenix's built-in assistant (web, shell and GitHub tools).
        name  = "PHOENIX_DISABLE_AGENT_ASSISTANT"
        value = "true"
      }
      env {
        name  = "PHOENIX_ALLOWED_SANDBOX_PROVIDERS"
        value = "NONE"
      }
      env {
        # Phoenix as an OAuth server for MCP clients (dynamic client registration).
        name  = "PHOENIX_ENABLE_OAUTH2_AUTHORIZATION_SERVER"
        value = "false"
      }

      startup_probe {
        # The first start migrates the database schema.
        transport               = "HTTP"
        port                    = 6006
        path                    = "/healthz"
        interval_seconds        = 10
        failure_count_threshold = 30
      }
      liveness_probe {
        transport = "HTTP"
        port      = 6006
        path      = "/healthz"
      }
    }

    # Writes the managed identity's federated token for Phoenix's sign-in.
    container {
      name    = "entra-assertion"
      image   = var.image
      cpu     = 0.25
      memory  = "0.5Gi"
      command = ["python", "/app/entra_assertion.py"]

      volume_mounts {
        name = "entra"
        path = local.assertion_dir
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.phoenix.client_id
      }
      env {
        name  = "ASSERTION_FILE"
        value = local.assertion_file
      }
    }
  }

  ingress {
    # People open the UI from var.allowed_ip_ranges (Entra sign-in still
    # required); the agents and the curator export from the environment's
    # subnet. Without allowed ranges, the ingress is internal only.
    external_enabled = local.external
    target_port      = 6006
    transport        = "auto"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }

    dynamic "ip_security_restriction" {
      for_each = local.external ? concat(var.allowed_ip_ranges, var.aca_subnet_cidrs) : []
      content {
        name             = "allow-${replace(replace(ip_security_restriction.value, ".", "-"), "/", "_")}"
        action           = "Allow"
        ip_address_range = ip_security_restriction.value
      }
    }
  }

  depends_on = [
    azurerm_role_assignment.phoenix_pull,
    azurerm_postgresql_flexible_server_active_directory_administrator.phoenix,
    azurerm_postgresql_flexible_server_database.phoenix,
    azurerm_private_endpoint.postgres,
  ]

  # deploy.yml (phoenix: CD runs it when backend/eval/phoenix changes) or make
  # phoenix-rollout rolls both containers to a new image; Terraform sets
  # :latest only when it creates the app.
  lifecycle {
    ignore_changes = [template[0].container[0].image, template[0].container[1].image]
  }
}

# --- Storage alert (auto-grow raises the disk; this says it is happening) ---

resource "azurerm_monitor_metric_alert" "postgres_storage" {
  name                = "alert-${var.name_prefix}-phoenix-storage"
  resource_group_name = var.resource_group_name
  scopes              = [azurerm_postgresql_flexible_server.phoenix.id]
  description         = "Phoenix trace store above ${var.storage_alert_percent}% of its storage (traces are never deleted)."
  severity            = 2
  frequency           = "PT1H"
  window_size         = "PT6H"
  tags                = var.tags

  criteria {
    metric_namespace = "Microsoft.DBforPostgreSQL/flexibleServers"
    metric_name      = "storage_percent"
    aggregation      = "Maximum"
    operator         = "GreaterThan"
    threshold        = var.storage_alert_percent
  }

  action {
    action_group_id = var.action_group_id
  }
}

# --- Stakeholder workbook ---
# Reads the eval runner's summaries (AppTraces event_category "eval", see
# backend/eval/igm_eval/summary.py) and the chatbot's ratings
# (event_category "feedback"): scores and counts, never prompts or answers.

locals {
  eval_scores = <<-KQL
    AppTraces
    | where tostring(Properties.event_category) == "eval" and tostring(Properties.event_type) == "eval_score"
    | extend Dataset = tostring(Properties.dataset), Evaluator = tostring(Properties.evaluator),
             Experiment = tostring(Properties.experiment_id), Label = tostring(Properties.label),
             MeanScore = todouble(Properties.mean_score), PassRate = todouble(Properties.pass_rate),
             Gate = todouble(Properties.gate), GatePassed = tostring(Properties.gate_passed),
             ExperimentUrl = tostring(Properties.experiment_url)
  KQL
  workbook_panels = [
    { title = "Experiment scores by evaluator (release regressions)", viz = "linechart", query = <<-KQL
        ${local.eval_scores}
        | where isnotnull(MeanScore)
        | summarize MeanScore = avg(MeanScore) by Evaluator, bin(TimeGenerated, 1d)
      KQL
    },
    { title = "Latest experiment per dataset", viz = "table", query = <<-KQL
        let scores = ${local.eval_scores};
        scores
        | summarize arg_max(TimeGenerated, Experiment) by Dataset
        | project Dataset, Experiment
        | join kind=inner scores on Dataset, Experiment
        | project TimeGenerated, Dataset, Label, Evaluator, MeanScore, PassRate, Gate, GatePassed, ExperimentUrl
        | order by Dataset asc, Evaluator asc
      KQL
    },
    { title = "Production turns judged by the online evals (daily mean score)", viz = "linechart", query = <<-KQL
        AppTraces
        | where tostring(Properties.event_category) == "eval" and tostring(Properties.event_type) == "online_eval"
        | extend Evaluator = tostring(Properties.evaluator), Count = toint(Properties.count),
                 MeanScore = todouble(Properties.mean_score)
        | summarize MeanScore = sum(MeanScore * Count) / sum(Count) by Evaluator, bin(TimeGenerated, 1d)
      KQL
    },
    { title = "User ratings per day", viz = "barchart", query = <<-KQL
        AppTraces
        | where tostring(Properties.event_category) == "feedback" and tostring(Properties.event_type) == "turn_feedback"
        | summarize Ratings = count() by Rating = tostring(Properties.rating), bin(TimeGenerated, 1d)
      KQL
    },
  ]
}

resource "azurerm_application_insights_workbook" "evals" {
  # Stable GUID: uuid() would replace the workbook on every apply.
  name                = uuidv5("url", "https://igm-pilot/${var.name_prefix}/workbook/evals")
  resource_group_name = var.resource_group_name
  location            = var.location
  display_name        = "IGM agent evals"
  source_id           = lower(var.log_analytics_id)
  data_json = jsonencode({
    version = "Notebook/1.0"
    items = concat(
      [{
        type    = 1
        name    = "header"
        content = { json = "## IGM agent evals\nRelease experiment scores, online eval scores on production turns, and user ratings. Traces, examples and explanations: [Phoenix](${local.url})." }
      }],
      [for i, p in local.workbook_panels : {
        type = 3
        name = "panel-${i}"
        content = {
          version                 = "KqlItem/1.0"
          title                   = p.title
          query                   = p.query
          size                    = 0
          visualization           = p.viz
          timeContext             = { durationMs = 7776000000 } # 90 days
          queryType               = 0
          resourceType            = "microsoft.operationalinsights/workspaces"
          crossComponentResources = [var.log_analytics_id]
        }
      }]
    )
    fallbackResourceIds = [var.log_analytics_id]
    "$schema"           = "https://github.com/Microsoft/Application-Insights-Workbooks/blob/master/schema/workbook.json"
  })
  tags = var.tags
}

output "url" { value = local.url }
output "app_name" { value = local.app_name }
output "principal_id" { value = azurerm_user_assigned_identity.phoenix.principal_id }
output "postgres_server_name" { value = azurerm_postgresql_flexible_server.phoenix.name }
output "workbook_id" { value = azurerm_application_insights_workbook.evals.id }
output "access_targets" {
  description = "The Phoenix app's service principal and app roles (infra/access assigns people)."
  value = {
    sp_object_id   = azuread_service_principal.phoenix.object_id
    app_role_ids   = { for k, r in azuread_application_app_role.phoenix : k => r.role_id }
    application_id = azuread_application_registration.phoenix.id
  }
}
