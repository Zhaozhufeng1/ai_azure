output "resource_group" {
  value = data.azurerm_resource_group.rg.name
}

output "search_endpoint" {
  value = module.search.search_endpoint
}

output "memory_job_name" {
  description = "The scheduled long-term memory job (Container Apps job)."
  value       = module.container_apps.memory_job_name
}

output "doc_ingest_function_name" {
  description = "The event-driven doc ingestion Function App (backend/ingest_docs)."
  value       = module.doc_ingest.function_app_name
}

output "doc_ingest_deadletter_url" {
  description = "Blob events Event Grid could not deliver to the doc ingestion Function."
  value       = module.doc_ingest.deadletter_container_url
}

output "memory_index_name" {
  description = "The supervisor's long-term memory index (var.memory_index_name)."
  value       = var.memory_index_name
}

output "openai_endpoint" {
  value = module.ai.openai_endpoint
}

output "aoai_eval_deployment" {
  description = "The LLM judge's deployment (make eval-*: JUDGE_DEPLOYMENT)."
  value       = module.ai.eval_deployment
}

output "aoai_phoenix_deployment" {
  description = "Phoenix's default deployment (playground, assistant, LLM evaluators); APIM falls back to aoai_eval_deployment."
  value       = module.ai.phoenix_deployment
}

output "apim_gateway_url" {
  value = module.apim.gateway_url
}

output "agent_urls" {
  value = module.container_apps.agent_fqdns
}

output "mcp_server_url" {
  value = module.container_apps.mcp_fqdn
}

output "acr_login_server" {
  value = module.core.acr_login_server
}

output "frontend_storage_primary_web_endpoint" {
  value = module.core.frontend_storage_primary_web_endpoint
}

output "storage_docs_primary_blob_endpoint" {
  value = module.core.storage_docs_primary_blob_endpoint
}

output "agent_identity_client_ids" {
  value = module.container_apps.agent_identity_client_ids
}

output "mcp_identity_client_id" {
  value = module.container_apps.mcp_identity_client_id
}

output "agents_app_id" {
  value = module.identity.agents_app_id
}

output "agents_app_id_uri" {
  value = module.identity.agents_app_id_uri
}

output "frontend_app_id" {
  value = module.identity.frontend_app_id
}

output "agent_access_scope" {
  value = module.identity.agent_access_scope
}

output "budget_id" {
  value = module.cost.budget_id
}

output "frontdoor_url" {
  value = module.waf.frontdoor_endpoint
}

output "servicebus_namespace" {
  value = module.messaging.servicebus_fully_qualified_namespace
}

output "servicebus_topic_name" {
  value = module.messaging.servicebus_topic_name
}

output "mcp_app_id" {
  value = module.identity.mcp_app_id
}

output "mcp_api_scope" {
  value = module.identity.mcp_api_scope
}

output "document_group_ids" {
  description = "Manifest group name -> Entra group object ID (JSON). make ingest_local passes it as DOCUMENT_GROUP_IDS."
  value       = module.identity.document_group_ids
}

output "agent_user_group_ids" {
  description = "Specialist -> Entra object ID of its user group (DELEGATION_POLICY is built from these)."
  value       = module.identity.agent_user_group_ids
}

output "delegation_policy" {
  description = "DELEGATION_POLICY as deployed to the supervisor and specialists."
  value       = local.delegation_policy
}

output "web_search_project_endpoint" {
  description = "Foundry project endpoint of the web search agent (MCP FOUNDRY_PROJECT_ENDPOINT)."
  value       = module.web_search.project_endpoint
}

# Read by infra/access through the remote state: where to assign people and
# CI identities. No secrets.
output "access_targets" {
  description = "Entra objects and Azure resource IDs that infra/access assigns roles on."
  value = merge(module.identity.access_targets, {
    resource_group_id   = data.azurerm_resource_group.rg.id
    key_vault_id        = module.core.key_vault_id
    storage_docs_id     = module.core.storage_docs_id
    frontend_storage_id = module.core.frontend_storage_id
    search_service_id   = module.search.search_service_id
    # Entra-only ingestion: operators publish the eval report with az login.
    app_insights_id = module.core.app_insights_id
    # The access review reads who used the chatbot when (turn_started records).
    log_analytics_id             = module.core.log_analytics_id
    log_analytics_workspace_guid = module.core.log_analytics_workspace_guid
    # Automatic containment: who may write the kill state and start the job.
    # The eval platform's app roles (null without Phoenix).
    phoenix = var.phoenix_enabled ? module.phoenix[0].access_targets : null
    kill_switch_automation = {
      named_value_id        = module.kill_switch.state_named_value_id
      job_id                = module.kill_switch_automation.job_id
      job_principal_id      = module.kill_switch_automation.job_principal_id
      playbook_principal_id = module.kill_switch_automation.playbook_principal_id
      sentinel_workspace_id = module.monitoring.sentinel_workspace_id
    }
  })
}

output "kill_switch_job_name" {
  description = "The kill-switch job started by the containment playbook."
  value       = module.kill_switch_automation.job_name
}

output "phoenix_url" {
  description = "The eval platform (Phoenix UI and API, through Front Door and the WAF); empty when phoenix_enabled is false."
  value       = local.phoenix_public_url
}

output "phoenix_app_name" {
  description = "Phoenix's container app (make phoenix-ingest-key reads its admin secret)."
  value       = var.phoenix_enabled ? module.phoenix[0].app_name : ""
}

output "phoenix_project_name" {
  value = var.phoenix_project_name
}

output "key_vault_name" {
  description = "Where make phoenix-ingest-key stores the agents' Phoenix key."
  value       = element(split("/", module.core.key_vault_id), length(split("/", module.core.key_vault_id)) - 1)
}

output "app_insights_connection_string" {
  description = "Eval runner summaries for the evals workbook (make eval-*)."
  value       = module.core.app_insights_connection_string
  sensitive   = true
}

output "log_analytics_workspace_guid" {
  description = "Log Analytics workspace ID (GUID), for queries: make access-review."
  value       = module.core.log_analytics_workspace_guid
}
