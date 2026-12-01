# Stage: dev (the pilot environment, rg-stss-architecture-design).
#
# Every platform setting that differs between stages, committed and reviewed
# in PRs. The only input of the platform plan, locally and in CI/CD:
#   make tf-plan                       (STAGE=dev is the default)
#   terraform -chdir=infra plan -var-file=env/dev/stage.tfvars
#
# Not here: who may use what (group members, app role and data-plane
# assignments for people). That is infra/access, applied by operators only,
# with env/dev/access.tfvars and env/dev/people/ (one file per group).

# --- Where ---
subscription_id     = "1129899c-6b1d-4702-8e91-d5aa8b9b91bc" # DAI NA SNDBX RDT
tenant_id           = "fedaeb04-6197-41d7-90fd-5a1d62382e51" # DAINAAtos
location            = "eastus"
resource_group_name = "rg-stss-architecture-design"
name_prefix         = "stsspilot"

tags = {
  costCenter = "stss-pilot1"
  project    = "stss-pilot1"
  env        = "pilot"
  owner      = "zach.zhao"
}

# --- Owners of the Entra groups and service principals ---
# Operators, and the CI apply identity once infra/access has created it
# (terraform output github_object_ids, key "apply"). Object IDs only; who may
# *use* anything is in infra/access (env/dev/people/).
entra_owner_ids = [
  "62f38d47-8715-47fa-8177-ecbf919d32b0", # zach (operator)
  "68e040be-d1f7-4fac-8f70-0326ee620b4b", # stsspilot-github-terraform (CI apply)
]

# --- Images (deploy.yml rolls out the commit tag; Terraform keeps :latest) ---
supervisor_image = "crstsspilot.azurecr.io/agents/supervisor:latest"
research_image   = "crstsspilot.azurecr.io/agents/research:latest"
hr_image         = "crstsspilot.azurecr.io/agents/hr:latest"
mcp_image        = "crstsspilot.azurecr.io/mcp-server:latest"
memory_job_image = "crstsspilot.azurecr.io/jobs/memory-builder:latest"

# --- Models ---
aoai_chat_model           = "gpt-6-luna"
aoai_fallback_model       = "gpt-5-mini"
aoai_embedding_model      = "text-embedding-3-small"
aoai_api_version          = "2024-06-01"
web_search_model          = "gpt-4.1-mini"
web_search_model_version  = "2025-04-14"
web_search_model_capacity = 10

# --- Frontend ---
# Local dev servers; the deployed SPA URLs are added by Terraform.
frontend_redirect_uris = ["http://localhost:5173", "http://localhost:3000"]
# Lets `az account get-access-token --resource api://stss-pilot-agents` work (testing).
preauthorize_azure_cli = true

# --- Cost and limits ---
cost_alert_emails         = ["zach.zhao@atos.net"]
monthly_budget_amount     = 500
llm_token_budget_per_hour = 500000

search_index_name = "hr-docs"
# Blob events of hr-docs -> queue doc-events, pulled by the doc ingestion
# Function. Safe before the code is deployed: events wait in the queue.
doc_ingest_events_enabled = true
# Users' long-term memory (no default). Create it before the apply that
# grants the supervisor's and the memory job's roles: make memory-index MEMORY_INDEX_NAME=<name>.
# New stage: make tf-plan TF_TARGET=module.search && make tf-apply first (the
# search service only), then make doc-index and make memory-index, then the
# full plan (infra/README.md, Access configuration).
memory_index_name = "user-lt-memory"
# Long-term memory job: one build per run (cron, UTC).
memory_job_schedule = "30 2 * * *"

# --- Kill switch: automatic containment ---
# The automation rule (Sentinel runs the playbook for mapped incidents). Only
# after `make access-apply` granted Sentinel the right to run the playbook.
kill_switch_automation_enabled = true
# Individual addresses (not a distribution list): only their answers count.
# The Outlook connection con-stsspilot-office365 must be authorized once in the
# portal, or every approval fails and nothing is engaged.
kill_switch_approvers = ["zach.zhao@atos.net"]

# --- Eval platform (Arize Phoenix; backend/eval/README.md) ---
# 1. make phoenix-image, then phoenix_enabled = true and apply (Phoenix, its
#    PostgreSQL store, the evals workbook, its Front Door endpoint). Its
#    database is never destroyed.
# 2. make access-plan access-apply with phoenix in people/app-roles.yaml.
# 3. make phoenix-ingest-key, then phoenix_export_enabled = true and apply:
#    the agents export their workflow traces, the curator copies ratings.
phoenix_enabled        = true
phoenix_export_enabled = true
# People open the UI through Front Door with the WAF (terraform output
# phoenix_url), from any network; only users with a Phoenix role sign in.
# The subscription may not create PostgreSQL flexible servers in eastus
# ("Provisioning is restricted in this region", 2026-11-18): the trace store
# runs in eastus2, reached through a private endpoint in the eastus VNet.
phoenix_postgres_location = "eastus2"
# Phoenix's playground, assistant and LLM evaluators on aoai_phoenix_deployment
# (gpt-6-luna-eval), falling back in APIM to aoai_eval_deployment
# (gpt-5-mini-eval), through APIM /openai as Phoenix's managed identity: no
# key. Kill switch agent `phoenix`.
phoenix_llm_enabled = true

# --- Agent catalog (Azure API Center, Free; infra/modules/api_center) ---
# The agents of infra/agents.yaml as API Center entries with their metadata.
# Needs the resource provider registered once per subscription (subscription
# scope): az provider register -n Microsoft.ApiCenter
api_center_enabled = true
