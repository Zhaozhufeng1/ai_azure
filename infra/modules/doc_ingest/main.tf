# --- Event-driven document ingestion (backend/ingest_docs) ---
#
#   docs storage (hr-docs container)
#     --BlobCreated / BlobDeleted--> Event Grid system topic
#     --storage_queue_endpoint-----> queue doc-events on st<prefix>func
#     <--pulled by------------------ func-<prefix>-doc-ingest (Flex Consumption)
#     --APIM /blob, /openai, /search--> the documents index
#
# Pull, not push: Event Grid writes to a queue with its own identity, and the
# Function's host polls the queue with the Function's identity. The Function
# has no inbound trigger endpoint and no function key (a push subscription,
# azure_function_endpoint, needs the eventgrid_extension system key). The
# queue absorbs bursts; host.json sets the polling, the concurrency per
# instance and the retries. A message that fails maxDequeueCount times moves
# to doc-events-poison. Event Grid dead-letters only events it could not write
# to the queue (container "deadletter" in its own account st<prefix>evdl). The
# handler is idempotent (it
# reads the blob's current state), so redeliveries and out-of-order events are
# safe.
#
# The Function's identity and its roles: here for this module's own resources
# (its runtime storage, the queues); in infra/modules/identity for the docs
# container, the documents index and the Agent app role; in apim_outbound.tf
# for the /blob and /search facades.
#
# events_enabled creates the event subscription. A queue needs no endpoint
# validation, so it can be on from the first apply: events wait in the queue
# until the code is deployed.
#
# Flex Consumption is not in azurerm 3.x: the plan and the site are azapi.

terraform {
  required_providers {
    azurerm = {
      source = "hashicorp/azurerm"
    }
    azapi = {
      source = "Azure/azapi"
    }
  }
}

variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
variable "tags" { type = map(string) }
# The docs storage account and the container whose blobs are ingested.
variable "storage_docs_id" { type = string }
variable "docs_container_name" { type = string }
variable "app_insights_connection_string" {
  type      = string
  sensitive = true
}
variable "apim_base_url" { type = string }
variable "search_index_name" { type = string }
variable "embedding_deployment" { type = string }
variable "aoai_api_version" { type = string }
variable "kill_switch_state_url" { type = string }
# Upper bound on parallel instances: protects the embedding quota (APIM /openai)
# from a burst of uploads. Flex accepts 1-1000.
variable "maximum_instance_count" { type = number }
variable "events_enabled" { type = bool }
# Blob name suffixes that are ingested (text documents only).
variable "blob_suffixes" { type = list(string) }

data "azurerm_resource_group" "rg" {
  name = var.resource_group_name
}

data "azurerm_client_config" "current" {}

locals {
  # QUEUE_NAME in function_app.py; the host moves failed messages to <name>-poison.
  events_queue = "doc-events"
  # As infra/modules/core: Entra auth only, no shared keys.
  runtime_storage_body = {
    kind = "StorageV2"
    sku  = { name = "Standard_LRS" }
    properties = {
      accessTier                   = "Hot"
      allowSharedKeyAccess         = false
      defaultToOAuthAuthentication = true
      allowBlobPublicAccess        = false
      allowCrossTenantReplication  = false
      minimumTlsVersion            = "TLS1_2"
      supportsHttpsTrafficOnly     = true
      publicNetworkAccess          = "Enabled"
    }
  }
}

resource "azurerm_user_assigned_identity" "doc_ingest" {
  name                = "id-${var.name_prefix}-doc-ingest"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

# --- Runtime storage: the host's state, the deployment package, the event queue ---

resource "azapi_resource" "runtime" {
  type      = "Microsoft.Storage/storageAccounts@2023-01-01"
  name      = "st${var.name_prefix}func"
  location  = var.location
  parent_id = data.azurerm_resource_group.rg.id
  tags      = var.tags
  body      = local.runtime_storage_body

  response_export_values = ["properties.primaryEndpoints.blob"]
}

resource "azapi_resource" "package" {
  type      = "Microsoft.Storage/storageAccounts/blobServices/containers@2023-01-01"
  name      = "app-package"
  parent_id = "${azapi_resource.runtime.id}/blobServices/default"
  body      = { properties = { publicAccess = "None" } }
}

# Events Event Grid could not deliver within its retry window (24 hours), in
# an account of their own. Event Grid checks the dead-letter identity when it
# creates the subscription and refuses a container-scoped role ("Managed
# Identity Authorization Error ... deadletter endpoint", 2026-11-18), and
# Blob Data Contributor on st<prefix>func would let it replace the Function's
# code package. This account holds nothing else, so its account-scoped role
# reaches only dead-lettered events.
resource "azapi_resource" "deadletter_account" {
  type      = "Microsoft.Storage/storageAccounts@2023-01-01"
  name      = "st${var.name_prefix}evdl"
  location  = var.location
  parent_id = data.azurerm_resource_group.rg.id
  tags      = var.tags
  body      = local.runtime_storage_body

  response_export_values = ["properties.primaryEndpoints.blob"]
}

resource "azapi_resource" "deadletter" {
  type      = "Microsoft.Storage/storageAccounts/blobServices/containers@2023-01-01"
  name      = "deadletter"
  parent_id = "${azapi_resource.deadletter_account.id}/blobServices/default"
  body      = { properties = { publicAccess = "None" } }
}

# Blob events, one per message (Event Grid writes, the Function pulls).
resource "azapi_resource" "queue" {
  for_each  = toset([local.events_queue, "${local.events_queue}-poison"])
  type      = "Microsoft.Storage/storageAccounts/queueServices/queues@2023-01-01"
  name      = each.key
  parent_id = "${azapi_resource.runtime.id}/queueServices/default"
  body      = { properties = {} }
}

# The host (AzureWebJobsStorage, identity-based) and the package download.
resource "azurerm_role_assignment" "runtime_blob_owner" {
  scope                = azapi_resource.runtime.id
  role_definition_name = "Storage Blob Data Owner"
  principal_id         = azurerm_user_assigned_identity.doc_ingest.principal_id
}

# The queue trigger: read, process and delete messages, move failed ones to
# the poison queue (which the host may also create). Its own account only.
resource "azurerm_role_assignment" "runtime_queue_contributor" {
  scope                = azapi_resource.runtime.id
  role_definition_name = "Storage Queue Data Contributor"
  principal_id         = azurerm_user_assigned_identity.doc_ingest.principal_id
}

# --- Function App (Flex Consumption, Python 3.11) ---

resource "azapi_resource" "plan" {
  type      = "Microsoft.Web/serverfarms@2024-04-01"
  name      = "asp-${var.name_prefix}-doc-ingest"
  location  = var.location
  parent_id = data.azurerm_resource_group.rg.id
  tags      = var.tags
  body = {
    kind       = "functionapp"
    sku        = { name = "FC1", tier = "FlexConsumption" }
    properties = { reserved = true } # Linux
  }
}

resource "azapi_resource" "function_app" {
  type      = "Microsoft.Web/sites@2024-04-01"
  name      = "func-${var.name_prefix}-doc-ingest"
  location  = var.location
  parent_id = data.azurerm_resource_group.rg.id
  tags      = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.doc_ingest.id]
  }

  body = {
    kind = "functionapp,linux"
    properties = {
      serverFarmId = azapi_resource.plan.id
      httpsOnly    = true
      # Deployment (deploy.yml) only: the trigger pulls from the queue, nothing
      # calls the function.
      publicNetworkAccess = "Enabled"
      functionAppConfig = {
        deployment = {
          storage = {
            type  = "blobContainer"
            value = "${azapi_resource.runtime.output.properties.primaryEndpoints.blob}${azapi_resource.package.name}"
            authentication = {
              type                           = "UserAssignedIdentity"
              userAssignedIdentityResourceId = azurerm_user_assigned_identity.doc_ingest.id
            }
          }
        }
        scaleAndConcurrency = {
          maximumInstanceCount = var.maximum_instance_count
          instanceMemoryMB     = 2048
        }
        runtime = { name = "python", version = "3.11" }
      }
      siteConfig = {
        minTlsVersion = "1.2"
        ftpsState     = "Disabled"
        # FUNCTIONS_WORKER_RUNTIME and FUNCTIONS_EXTENSION_VERSION are not
        # allowed on Flex: the runtime is functionAppConfig.runtime.
        appSettings = [
          { name = "AzureWebJobsStorage__accountName", value = azapi_resource.runtime.name },
          { name = "AzureWebJobsStorage__credential", value = "managedidentity" },
          { name = "AzureWebJobsStorage__clientId", value = azurerm_user_assigned_identity.doc_ingest.client_id },
          { name = "APPLICATIONINSIGHTS_CONNECTION_STRING", value = var.app_insights_connection_string },
          # App Insights has local auth disabled: the host signs its telemetry
          # in with the user-assigned identity (Monitoring Metrics Publisher,
          # modules/identity).
          {
            name  = "APPLICATIONINSIGHTS_AUTHENTICATION_STRING"
            value = "Authorization=AAD;ClientId=${azurerm_user_assigned_identity.doc_ingest.client_id}"
          },
          # DefaultAzureCredential: the user-assigned identity.
          { name = "AZURE_CLIENT_ID", value = azurerm_user_assigned_identity.doc_ingest.client_id },
          { name = "AZURE_TENANT_ID", value = data.azurerm_client_config.current.tenant_id },
          # Every call through the APIM facades (apim_outbound.tf).
          { name = "STORAGE_DOCS_ENDPOINT", value = "${var.apim_base_url}/blob" },
          { name = "DOCS_CONTAINER", value = var.docs_container_name },
          { name = "SEARCH_ENDPOINT", value = "${var.apim_base_url}/search" },
          { name = "SEARCH_INDEX_NAME", value = var.search_index_name },
          # Embeddings: /openai with the Agent app role, and the kill switch.
          { name = "APIM_BASE_URL", value = var.apim_base_url },
          { name = "API_AUDIENCE", value = "api://stss-pilot-agents" },
          { name = "AOAI_EMBEDDING_DEPLOYMENT", value = var.embedding_deployment },
          { name = "AOAI_API_VERSION", value = var.aoai_api_version },
          { name = "KILL_SWITCH_STATE_URL", value = var.kill_switch_state_url },
          { name = "KILL_SWITCH_TOKEN_SCOPE", value = "api://stss-pilot-agents/.default" },
        ]
      }
    }
  }

  # The host must reach its storage (blobs and the queue) before it starts.
  depends_on = [
    azurerm_role_assignment.runtime_blob_owner,
    azurerm_role_assignment.runtime_queue_contributor,
  ]
}

# No publishing passwords: deploy.yml deploys with its Entra identity.
# Azure creates both policies with the site, so they are updated in place
# (azapi_update_resource), not created: azapi_resource fails with
# "Resource already exists". Destroying this resource leaves the policy as is.
resource "azapi_update_resource" "no_basic_auth" {
  for_each  = toset(["scm", "ftp"])
  type      = "Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-04-01"
  name      = each.key
  parent_id = azapi_resource.function_app.id
  body      = { properties = { allow = false } }
}

# --- Event Grid: blob events of the docs container -> the queue ---

resource "azurerm_eventgrid_system_topic" "docs" {
  name                   = "egst-${var.name_prefix}-docs"
  location               = var.location
  resource_group_name    = var.resource_group_name
  source_arm_resource_id = var.storage_docs_id
  topic_type             = "Microsoft.Storage.StorageAccounts"
  tags                   = var.tags

  # Writes events to the queue, and undeliverable ones to the dead-letter
  # container.
  identity {
    type = "SystemAssigned"
  }
}

# Write dead-lettered events: the dead-letter account (account scope, see above).
resource "azurerm_role_assignment" "eventgrid_deadletter" {
  scope                = azapi_resource.deadletter_account.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_eventgrid_system_topic.docs.identity[0].principal_id
}

# Send messages (not read or delete them) to the queues of the Function's own
# runtime account. Account scope, not the doc-events queue: Event Grid checks
# the delivery identity when it creates the subscription, and refuses a
# queue-scoped assignment ("Managed Identity Authorization Error", checked
# 2026-11-18 with a test subscription). The account holds only this
# Function's queues and its host state.
resource "azurerm_role_assignment" "eventgrid_queue_sender" {
  scope                = azapi_resource.runtime.id
  role_definition_name = "Storage Queue Data Message Sender"
  principal_id         = azurerm_eventgrid_system_topic.docs.identity[0].principal_id
}

resource "azurerm_eventgrid_system_topic_event_subscription" "docs_to_queue" {
  count               = var.events_enabled ? 1 : 0
  name                = "docs-to-doc-ingest"
  system_topic        = azurerm_eventgrid_system_topic.docs.name
  resource_group_name = var.resource_group_name

  included_event_types = ["Microsoft.Storage.BlobCreated", "Microsoft.Storage.BlobDeleted"]

  subject_filter {
    subject_begins_with = "/blobServices/default/containers/${var.docs_container_name}/blobs/"
  }

  advanced_filter {
    # Event Grid string filters are case-insensitive (.MD matches too).
    string_ends_with {
      key    = "subject"
      values = var.blob_suffixes
    }
  }

  # One event per message, written with the topic's identity (no account
  # key: the runtime account has shared keys off).
  storage_queue_endpoint {
    storage_account_id                    = azapi_resource.runtime.id
    queue_name                            = azapi_resource.queue[local.events_queue].name
    queue_message_time_to_live_in_seconds = 604800 # 7 days
  }

  delivery_identity {
    type = "SystemAssigned"
  }

  retry_policy {
    max_delivery_attempts = 30
    event_time_to_live    = 1440 # minutes: 24 hours
  }

  dead_letter_identity {
    type = "SystemAssigned"
  }

  storage_blob_dead_letter_destination {
    storage_account_id          = azapi_resource.deadletter_account.id
    storage_blob_container_name = azapi_resource.deadletter.name
  }

  depends_on = [
    azurerm_role_assignment.eventgrid_deadletter,
    azurerm_role_assignment.eventgrid_queue_sender,
  ]
}

output "function_app_name" { value = azapi_resource.function_app.name }
output "principal_id" { value = azurerm_user_assigned_identity.doc_ingest.principal_id }
output "client_id" { value = azurerm_user_assigned_identity.doc_ingest.client_id }
output "events_queue" { value = local.events_queue }
output "deadletter_container_url" {
  value = "${azapi_resource.deadletter_account.output.properties.primaryEndpoints.blob}${azapi_resource.deadletter.name}"
}
