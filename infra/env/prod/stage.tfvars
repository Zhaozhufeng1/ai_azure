# Stage: prod. Same settings as env/dev/stage.tfvars; only the values differ.
#
# NOT READY TO APPLY:
#   - Replace the <...> placeholders (subscription, resource group).
#   - The Entra identifier URIs (api://stss-pilot-agents, api://stss-pilot-mcp)
#     and the group names are still fixed in the modules. They are unique per
#     tenant, so a second stage in the same tenant fails until they are derived
#     from name_prefix.
#   - Its own state: fill in env/prod/backend.hcl (its own storage account).
#
# Membership is not here: infra/access with env/prod/access.tfvars and
# env/prod/people/ (applied by operators). Never dev's people.

# --- Where ---
subscription_id     = "<prod-subscription-id>"
tenant_id           = "fedaeb04-6197-41d7-90fd-5a1d62382e51" # DAINAAtos
location            = "eastus"
resource_group_name = "<rg-stss-prod>"
name_prefix         = "stssprd" # Globally unique names: st<prefix>docs, cr<prefix>, kv-<prefix>, apim-<prefix>

tags = {
  costCenter = "stss-pilot1"
  project    = "stss-pilot1"
  env        = "prod"
  owner      = "zach.zhao"
}

# --- Owners of the Entra groups and service principals ---
# Operators, and the stage's CI apply identity (infra/access output
# github_object_ids, key "apply").
entra_owner_ids = ["<operator-object-id>", "<ci-apply-identity-object-id>"]

# --- Images ---
supervisor_image = "crstssprd.azurecr.io/agents/supervisor:latest"
research_image   = "crstssprd.azurecr.io/agents/research:latest"
hr_image         = "crstssprd.azurecr.io/agents/hr:latest"
mcp_image        = "crstssprd.azurecr.io/mcp-server:latest"
memory_job_image = "crstssprd.azurecr.io/jobs/memory-builder:latest"

# --- Models ---
aoai_chat_model           = "gpt-6-luna"
aoai_fallback_model       = "gpt-5-mini"
aoai_embedding_model      = "text-embedding-3-small"
aoai_api_version          = "2024-06-01"
web_search_model          = "gpt-4.1-mini"
web_search_model_version  = "2025-04-14"
web_search_model_capacity = 10

# --- Frontend ---
# No localhost redirect URIs and no Azure CLI pre-authorization in prod.
frontend_redirect_uris = []
preauthorize_azure_cli = false

# --- Cost and limits ---
cost_alert_emails         = ["zach.zhao@atos.net"]
monthly_budget_amount     = 500
llm_token_budget_per_hour = 500000

search_index_name = "hr-docs"
# Users' long-term memory (no default). Create it before the apply that
# grants the supervisor's and the memory job's roles: make memory-index MEMORY_INDEX_NAME=<name>.
# New stage: make tf-plan TF_TARGET=module.search && make tf-apply first (the
# search service only), then make doc-index and make memory-index, then the
# full plan (infra/README.md, Access configuration).
memory_index_name = "user-lt-memory"
# Long-term memory job: one build per run (cron, UTC).
memory_job_schedule = "30 2 * * *"
