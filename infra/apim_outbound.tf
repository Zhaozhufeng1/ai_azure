# --- APIM in front of every outbound HTTP call from the agents and MCP ---
#
# Inbound to the agents: users -> APIM (/supervisor) -> Service Bus -> agents.
# Outbound from the agents: every HTTP call goes through APIM (this file and
# /openai), except Service Bus (AMQP), Entra token requests and telemetry.
#
# Each facade validates the caller's own Entra token and forwards it unchanged
# (policies/passthrough.xml), so every backend still authorizes the agent's or
# MCP's own identity. APIM is the Consumption tier (no VNet integration): it
# reaches these backends on their public endpoints, which must stay enabled.

locals {
  gateway_url = module.apim.gateway_url

  agent_client_ids = module.container_apps.agent_identity_client_ids
  mcp_client_id    = module.container_apps.mcp_identity_client_id
  # The scheduled long-term memory job (backend/memory_job).
  memory_job_client_id = module.container_apps.memory_job_client_id
  # The event-driven doc ingestion Function (backend/ingest_docs).
  doc_ingest_client_id = module.doc_ingest.client_id

  # Foundry project endpoint: https://<account>.services.ai.azure.com/api/projects/<project>
  foundry_host = regex("^https://[^/]+", module.web_search.project_endpoint)

  # Accepted token audiences per Azure backend. A managed identity token's aud
  # is either the resource URL or that resource's first-party app ID: Key Vault
  # tokens carry the app ID (cfa8b339-...), so validate-jwt with the URL alone
  # rejected every wrapkey call (IDX10214, 401). The IDs are Microsoft's
  # well-known first-party app IDs, the same in every tenant.
  azure_audiences = {
    cognitive = ["https://cognitiveservices.azure.com", "https://cognitiveservices.azure.com/", "7d312290-28c8-473c-a0ed-8e53749b6d6d"]
    vault     = ["https://vault.azure.net", "https://vault.azure.net/", "cfa8b339-82a2-471a-a3c9-0fc0be7a4093"]
    storage   = ["https://storage.azure.com", "https://storage.azure.com/", "e406a681-f3d4-42a8-90b6-c2b029497af1"]
    search    = ["https://search.azure.com", "https://search.azure.com/", "880da380-985e-4198-81b9-e05b1cc53158"]
    ai        = ["https://ai.azure.com", "https://ai.azure.com/", "18a66f5f-dbdf-4c17-9dd7-1634712a9cbe"]
  }

  outbound_apis = {
    content-safety = {
      display  = "Content Safety (outbound)"
      backend  = trimsuffix(module.core.content_safety_endpoint, "/")
      audience = local.azure_audiences.cognitive
      # Agents: only those whose calls in agents.yaml list content_safety (the
      # same set that gets Cognitive Services User). MCP: tool inputs. Memory
      # job: moderates the facts it distils.
      callers = concat(
        [for name, id in local.agent_client_ids : id if contains(local.agent_calls[name], "content_safety")],
        [local.mcp_client_id, local.memory_job_client_id],
      )
    }
    keyvault = {
      display  = "Key Vault (outbound)"
      backend  = trimsuffix(module.core.key_vault_url, "/")
      audience = local.azure_audiences.vault
      # Agents: task token keys. MCP: the secrets in KEY_VAULT_SECRET_POLICY.
      callers = concat(values(local.agent_client_ids), [local.mcp_client_id])
    }
    tables = {
      display  = "Task state tables (outbound)"
      backend  = trimsuffix(module.core.state_table_endpoint, "/")
      audience = local.azure_audiences.storage
      # Supervisor: tasks and history. Memory job: history (conversations table only, by RBAC).
      callers = [local.agent_client_ids["supervisor"], local.memory_job_client_id]
    }
    feedback-blob = {
      display  = "Answer rating records blob (outbound)"
      backend  = trimsuffix(module.core.state_blob_endpoint, "/")
      audience = local.azure_audiences.storage
      # Supervisor: the turn record of each rating (feedback container only, by RBAC).
      callers = [local.agent_client_ids["supervisor"]]
    }
    blob = {
      display  = "HR documents blob (outbound)"
      backend  = trimsuffix(module.core.storage_docs_primary_blob_endpoint, "/")
      audience = local.azure_audiences.storage
      # MCP: the storage_docs tool. Doc ingestion: reads each blob it indexes.
      callers = [local.mcp_client_id, local.doc_ingest_client_id]
    }
    search = {
      display  = "AI Search (outbound)"
      backend  = trimsuffix(module.search.search_endpoint, "/")
      audience = local.azure_audiences.search
      # MCP: the documents index. Supervisor (reads, deletes) and memory job
      # (writes): the long-term memory index. Doc ingestion (writes): the
      # documents index. RBAC scopes each to its index.
      callers = [
        local.mcp_client_id,
        local.agent_client_ids["supervisor"],
        local.memory_job_client_id,
        local.doc_ingest_client_id,
      ]
    }
    foundry = {
      display  = "Foundry web search agent (outbound)"
      backend  = local.foundry_host
      audience = local.azure_audiences.ai
      callers  = [local.mcp_client_id]
    }
    mcp = {
      display = "MCP server (specialists -> tools)"
      backend = "https://${module.container_apps.mcp_fqdn}"
      # The user's MCP token, obtained by OBO through the agents app.
      audience = [module.identity.mcp_app_id_uri, module.identity.mcp_app_id]
      callers  = [module.identity.agents_app_id]
    }
  }

  outbound_methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"]
  outbound_operations = {
    for pair in setproduct(keys(local.outbound_apis), local.outbound_methods) :
    "${pair[0]}-${lower(pair[1])}" => { api = pair[0], method = pair[1] }
  }
}

resource "azurerm_api_management_api" "outbound" {
  for_each = local.outbound_apis

  name                  = "out-${each.key}"
  resource_group_name   = data.azurerm_resource_group.rg.name
  api_management_name   = module.apim.apim_name
  revision              = "1"
  display_name          = each.value.display
  path                  = each.key
  protocols             = ["https"]
  subscription_required = false
  service_url           = each.value.backend
}

resource "azurerm_api_management_api_operation" "outbound_catch_all" {
  for_each = local.outbound_operations

  api_name            = azurerm_api_management_api.outbound[each.value.api].name
  api_management_name = module.apim.apim_name
  resource_group_name = data.azurerm_resource_group.rg.name
  operation_id        = "catch-all-${lower(each.value.method)}"
  display_name        = "Catch All ${each.value.method}"
  method              = each.value.method
  url_template        = "/*"
  description         = "Forwards all ${each.value.method} requests to ${each.value.api}."
}

resource "azurerm_api_management_api_policy" "outbound" {
  for_each = local.outbound_apis

  api_name            = azurerm_api_management_api.outbound[each.key].name
  api_management_name = module.apim.apim_name
  resource_group_name = data.azurerm_resource_group.rg.name
  xml_content = templatefile("${path.module}/modules/apim/policies/passthrough.xml", {
    route                = each.key
    audiences            = each.value.audience
    allowed_client_ids   = each.value.callers
    kill_switch_fragment = module.kill_switch.fragment_name
  })

  # The policy references the {{tenant-id}} named value.
  depends_on = [module.apim]
}

resource "azurerm_api_management_api_release" "outbound" {
  for_each = local.outbound_apis

  name   = "release-out-${each.key}-${var.name_prefix}"
  api_id = azurerm_api_management_api.outbound[each.key].id
}

output "outbound_api_urls" {
  description = "APIM facades the agents and MCP call instead of the services."
  value       = { for k, _ in local.outbound_apis : k => "${local.gateway_url}/${k}" }
}
