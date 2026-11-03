# Infrastructure (Terraform)

Provisions the **IGM Pilot** environment on Azure: a multi-agent chatbot (supervisor, HR and research specialists, MCP tool server) behind Front Door, WAF and API Management, with Entra ID identity propagation, Service Bus messaging, and full observability (Application Insights, Log Analytics, Azure Monitor alerts, Microsoft Sentinel).

Resources are deployed into an **existing resource group** where the operator is **Owner**, so managed-identity role assignments can be created in scope. Entra objects (app registrations, app roles, groups) are created in the tenant.

---

## Contents

- [Layout](#layout)
- [Providers and state](#providers-and-state)
- [Architecture overview](#architecture-overview)
- [Identity and token flow](#identity-and-token-flow)
- [Modules](#modules): [core](#core--foundational-services), [search](#search--ai-search), [ai](#ai--azure-openai-ai-foundry), [apim](#apim--api-management-governance-gateway), [messaging](#messaging--service-bus), [network](#network--virtual-network-and-private-connectivity), [container_apps](#container_apps--agent-runtime), [identity](#identity--entra-id-and-rbac), [web_search](#web_search--grounding-with-bing-search-foundry-agent), [waf](#waf--front-door-and-web-application-firewall), [monitoring](#monitoring--observability-alerting-and-siem), [cost](#cost--budget)
- [Root resources (supervisor API facade)](#root-resources-supervisor-api-facade)
- [Variables](#variables) and [Outputs](#outputs)
- [Deploying](#deploying), [After apply](#after-apply), [Troubleshooting](#troubleshooting)
- [Object-level access control in AI Search](#object-level-access-control-in-ai-search)
- [Limitations and tradeoffs](#limitations-and-tradeoffs)

---

## Layout

| Path | Content |
|---|---|
| `versions.tf` | Terraform and provider version constraints; remote backend (commented out) |
| `providers.tf` | `azurerm` (subscription from `subscription_id`), `azuread` (tenant from `tenant_id`) and `azapi` (both) providers |
| `variables.tf` | Root variables (see [Variables](#variables)) |
| `main.tf` | Module composition, plus the supervisor API facade in APIM (created after `container_apps` to know the ACA domain) |
| `outputs.tf` | Root outputs (see [Outputs](#outputs)) |
| `tf-script.sh` | Convenience wrapper: `terraform apply -auto-approve` in the background with this environment's IDs (subscription, tenant, GitHub org/repo), logging to `tf-apply.log` |
| `terraform.tfvars.example` | Template for `terraform.tfvars` (gitignored): `document_group_members`, `agent_user_group_members`, `ingestion_user_ids` |
| `modules/core` | Log Analytics, App Insights, Key Vault, Storage (docs + frontend), ACR, Content Safety |
| `modules/search` | Azure AI Search |
| `modules/ai` | Azure OpenAI account and model deployments |
| `modules/web_search` | Web search for the MCP `web_search` tool: Foundry account + project, agent model deployment, Grounding with Bing Search resource and project connection, custom least-privilege role for the MCP identity (`azapi`) |
| `modules/apim` | API Management, the `/openai` API, policies (`policies/*.xml`). No subscriptions |
| `modules/messaging` | Service Bus namespace, topic, subscriptions, SQL filters |
| `modules/network` | VNet, subnets, NSGs, private DNS zones, private endpoints |
| `modules/container_apps` | Container Apps environment, agent and MCP apps, user-assigned identities |
| `modules/identity` | Entra app registrations, scopes, app roles, federated credentials, task-token keys, RBAC (`main.tf`); document ACL groups (`document_groups.tf`); specialist user groups (`agent_user_groups.tf`); GitHub OIDC deploy identity (`github.tf`) |
| `modules/waf` | Front Door Standard, WAF policy, routes, Front Door diagnostics |
| `modules/monitoring` | Action group, metric/activity/log alerts, diagnostic settings, Sentinel and rules, saved searches, workbook, dashboard, query pack, availability tests |
| `modules/cost` | Resource-group monthly budget |

## Providers and state

| Item | Value |
|---|---|
| Terraform | `>= 1.6.0` |
| `hashicorp/azurerm` | `~> 3.110` (lock file: 3.117.1) |
| `hashicorp/azuread` | `~> 2.50` (lock file: 2.53.1) |
| `Azure/azapi` | `~> 2.0` (lock file: 2.13.0). Foundry projects and Bing grounding, which azurerm 3.x does not cover |
| State | Local (`terraform.tfstate`, git-ignored). A `backend "azurerm"` block is commented out in `versions.tf`; enable it before running in CI or with more than one operator |

---

## Architecture overview

```
Browser (SPA; MSAL sign-in → Entra token for api://igm-pilot-agents, scope agent_access)
   │  HTTPS
   ▼
Azure Front Door (Standard) + WAF policy (Prevention)
   ├── /supervisor/* ──► APIM
   └── /*            ──► Storage static website (the SPA)

APIM (Consumption; outside the VNet, reaches backends on their public endpoints)
   │  token only everywhere: no subscription keys exist
   ├── /supervisor/*  validate-jwt → X-User-Id (oid) + X-Gateway-Authorization (APIM MI token)
   │                  ──► Supervisor container app
   └── /openai/*      validate-jwt + Agent app role (else 403) → APIM MI ──► Azure OpenAI
                      (local auth disabled; APIM's MI is the only OpenAI role holder)

Container Apps environment (VNet-injected)
   Supervisor (external ingress)
      │  requires APIM's gateway token + a delegated user token on /a2a/tasks
      │  LLM routing/aggregation via APIM /openai/* with its own MI token (Agent app role)
      │  delegation policy → OBO: user token → MCP token (federated MI, no secret)
      │  one task per specialist: MCP token sealed with that specialist's Key Vault key
      │  + W3C traceparent (the user's own token is never published)
      ▼
   Service Bus topic agent-tasks (Standard, public endpoint, RBAC per identity)
      ├── sub: hr                  (target = 'hr')           ──► HR specialist
      ├── sub: research            (target = 'research')     ──► Research specialist
      └── sub: supervisor-replies  (message_type = 'reply')  ──► Supervisor
      ▼
   HR / Research specialists (internal ingress; pull tasks from their subscription)
      │  drop tasks older than TASK_MAX_AGE_SECONDS; unseal with own Key Vault key
      │  verify the MCP token (delegated); caller identity and groups come from it
      │  delegation policy checked again; MCP called with that token
      │  LLM via APIM /openai/* with the specialist's own MI token (Agent app role)
      ▼
   MCP server (internal ingress; accepts only MCP-audience tokens)
      │  tools call each service directly with the MCP MI (no APIM, no key; private endpoints)
      ├── ai_search    ──► AI Search, index hr-docs only    (filtered by the caller's group_ids)
      ├── key_vault    ──► Key Vault, policy secrets only  (filtered by KEY_VAULT_SECRET_POLICY)
      ├── storage_docs ──► Blob Storage, hr-docs container (filtered by the caller's group_ids)
      └── web_search   ──► Foundry project web-search (aif-<prefix>; MCP MI, custom agent-runner role)
                           agent igm-pilot-web-search ──► Grounding with Bing Search (bing-<prefix>) ──► internet

Content Safety: supervisor, specialists and MCP call it directly with their managed
identities (custom subdomain cs-<prefix>); moderation fails closed if auth fails.

Telemetry: every app exports traces, logs and metrics to Application Insights
(workspace-based → Log Analytics), where Azure Monitor alerts, the workbook and
Sentinel analytics rules read them.
```

### Module dependency graph

```
core ──┬──► apim (App Insights, Content Safety)
       ├──► network (Key Vault, docs storage, ACR IDs for private endpoints; Log Analytics)
       ├──► container_apps (Log Analytics, App Insights, Content Safety endpoint, KV URL, docs endpoint)
       ├──► identity (Key Vault, docs/frontend storage, ACR, Content Safety IDs for RBAC; site URL)
       ├──► waf (Log Analytics, static website host as SPA origin)
       ├──► monitoring (resource IDs for diagnostics and alerts)
       └──► cost (via the resource group ID)
search ────► network (PE), identity (RBAC), container_apps, monitoring
ai ────────► apim (AOAI endpoint), network (PE), identity (RBAC), container_apps (deployment names), monitoring
messaging ─► container_apps (namespace, topic), identity (topic/subscription IDs), monitoring (namespace ID)
apim ──────► waf (gateway URL), container_apps (gateway URL), identity (APIM principal ID), monitoring
network ───► container_apps (ACA subnet)
container_apps ◄──► identity   (MI principal IDs ──►; app client IDs, MCP scope, Gateway role, task-token keys,
                                agent user group IDs via the root DELEGATION_POLICY ◄──)
container_apps ◄──► web_search (MCP principal ID ──►; project endpoint, Bing connection ID, model deployment ◄──)
apim ◄─────────► identity      (APIM principal ID ──►; agents app client ID ◄──)
waf ───────────► identity      (Front Door URL for SPA redirect URIs), monitoring (profile ID)
```

Terraform resolves cross-references per resource, so the two-way module links do not form cycles.

---

## Identity and token flow

```
 1. SPA signs the user in (MSAL) and gets a delegated token:
    aud = agents app (api://igm-pilot-agents or its client ID; v2 tokens carry the client ID),
    scp = agent_access, with the user's oid and security-group IDs (groups claim).
    The agents app requires assignment: only assigned users (agent_user_group_members,
    ingestion_user_ids) get this token; others get AADSTS50105.
 2. SPA → Front Door → APIM /supervisor/a2a/tasks with Authorization: Bearer <user token>.
 3. APIM (agent.xml) validate-jwt (issuer, audience, expiry). Sets X-User-Id from oid and
    X-Gateway-Authorization: Bearer <APIM managed identity token for the agents app>.
 4. Supervisor accepts /a2a/tasks only with both tokens: the gateway token must carry the
    Gateway app role; the Authorization token must be a delegated user token (scp).
    Identity comes from the token, never from the request body. Its own LLM calls go to
    APIM /openai/* with its managed identity token (Agent app role), not the user's token.
 5. Supervisor checks the delegation policy and exchanges the user token (OBO) for an MCP
    token; its managed identity signs in as the agents app through a federated identity
    credential (no secret). A failed exchange is an error. For each specialist it seals the
    MCP token (AES-256-GCM; the AES key wrapped with that specialist's Key Vault RSA key,
    task-token-<name>) and publishes it with the traceparent. The user's agents token is
    never published.
 6. Specialist drops tasks older than TASK_MAX_AGE_SECONDS, unseals the token with its own
    key, verifies it (MCP audience, delegated), takes caller identity and groups from its
    claims and re-checks the delegation policy. Rejected tasks get an "Unauthorized" reply
    and are dead-lettered (the token stays sealed there).
 7. Specialist calls MCP with that token, and APIM /openai/* with its own managed identity
    token (Agent app role), not a user token.
 8. MCP validates the MCP-audience token and filters search/storage results (and key_vault
    secrets, via KEY_VAULT_SECRET_POLICY) by the groups claim in that token. Group values in
    request bodies are ignored. Every tool calls its service (AI Search, Key Vault, Blob
    Storage, the web search Foundry project) directly with MCP's own managed identity (no user
    token, no key, no APIM hop).
 9. APIM /openai/* admits only tokens carrying the Agent app role (agent MIs, the GitHub
    deploy identity, ingestion_user_ids). A plain user token gets 403: users reach the LLM
    only through the agents.
```

---

## Modules

### `core` — Foundational services

| Resource | Terraform address | Name | Notes | Consumed by |
|---|---|---|---|---|
| Log Analytics workspace | `azurerm_log_analytics_workspace.law` | `log-<prefix>` | `PerGB2018`, 30-day retention. Destination for all diagnostics, App Insights data and Sentinel | `monitoring`, `network`, `waf`, `container_apps` |
| Application Insights | `azurerm_application_insights.appi` | `appi-<prefix>` | Workspace-based (`workspace_id` = the workspace above), `web` type | `apim` (logger), `container_apps` (connection string), `monitoring` |
| Key Vault | `azurerm_key_vault.kv` | `kv-<prefix>` | Standard, **RBAC authorization** (no access policies). Holds the task-token keys and any secrets for the MCP `key_vault` tool | `network` (PE), `identity` (RBAC, keys), `container_apps`, `monitoring` |
| Storage (docs) | `azurerm_storage_account.docs` + container `hr-docs` (private) | `st<prefix>docs` | Standard LRS. HR documents for ingestion and the `storage_docs` tool | `network` (PE), `identity` (RBAC), `container_apps`, `monitoring` |
| Storage (frontend) | `azurerm_storage_account.frontend` | `st<prefix>web` | Standard LRS, **static website** (`index.html` for index and 404, so SPA routes work) | `waf` (origin), `identity` (deploy role, redirect URI), `monitoring` |
| Container Registry | `azurerm_container_registry.acr` | `cr<prefix>` | **Premium** (private endpoint support), admin user disabled | `network` (PE), `identity` (AcrPull), `monitoring` |
| Content Safety | `azurerm_cognitive_account.content_safety` | `cs-<prefix>` | `ContentSafety`, **F0** (one free account per subscription). `custom_subdomain_name = cs-<prefix>`: required for Entra (managed identity) auth and gives endpoint `https://cs-<prefix>.cognitiveservices.azure.com/` | `container_apps` (endpoint), `identity` (RBAC), `monitoring` |

**Outputs:** `log_analytics_id`, `log_analytics_workspace_guid`, `app_insights_id`, `app_insights_instrumentation_key`, `app_insights_connection_string`, `key_vault_id`, `key_vault_url`, `storage_docs_id`, `storage_docs_primary_blob_endpoint`, `acr_id`, `acr_login_server`, `frontend_storage_id`, `frontend_storage_primary_web_endpoint`, `content_safety_endpoint` (the account's real `endpoint` attribute), `content_safety_id`, `content_safety_key`.

> Adding `custom_subdomain_name` to an existing Content Safety account **forces replacement** (new keys; its role assignments and diagnostic setting are recreated). Before it was set, the endpoint was a generated name (`cs-<prefix>-xxxxx`) and the hard-coded URL did not resolve.

---

### `search` — AI Search

| Resource | Name | Notes |
|---|---|---|
| `azurerm_search_service.search` | `srch-<prefix>` | Basic SKU. `local_authentication_enabled = true` with `authentication_failure_mode = "http403"`: both API keys and Entra RBAC are accepted on the data plane |

**Outputs:** `search_endpoint`, `search_service_id`, `search_service_name`.

**Connections:** `network` adds a private endpoint; `identity` grants the MCP MI `Search Index Data Reader` on the `search_index_name` index only; `container_apps` passes `SEARCH_ENDPOINT` and `SEARCH_INDEX_NAME` (`search_index_name`, default `hr-docs`) to MCP; `monitoring` sends `OperationLogs`.

**Data flow:** MCP → AI Search directly (MCP managed identity, no key), filtered on `group_ids` from the caller's token; from the VNet this resolves to the private endpoint. Not exposed through APIM. The index itself is created by `make ingest` (`backend/ingestion/ingest.py`), not Terraform.

---

### `ai` — Azure OpenAI (AI Foundry)

| Resource | Name | Notes |
|---|---|---|
| `azurerm_cognitive_account.openai` | `aoai-<prefix>` | `OpenAI`, S0, `custom_subdomain_name = aoai-<prefix>`, **`local_auth_enabled = false`** (Entra only, no API keys) |
| `azurerm_cognitive_deployment.chat` | `aoai_chat_model` (default `gpt-5-mini`) | Model version `2025-08-07`, **GlobalStandard**, capacity 10 |
| `azurerm_cognitive_deployment.embedding` | `aoai_embedding_model` (default `text-embedding-3-small`) | Version `1`, Standard, capacity 1 |

**Outputs:** `openai_endpoint`, `openai_account_id`.

**Connections:** `apim` proxies `/openai/*` to it; `network` adds a private endpoint; `identity` grants `Cognitive Services OpenAI User` to APIM's MI **only**, so with API keys disabled APIM is the only way in (agents, MCP and people have no OpenAI role); `container_apps` passes `AOAI_CHAT_DEPLOYMENT`, `AOAI_EMBEDDING_DEPLOYMENT`, `AOAI_API_VERSION`; `monitoring` sends `Audit` logs.

> `gpt-5-mini` is a reasoning model: it rejects `max_tokens` and non-default `temperature` with HTTP 400, and `max_completion_tokens` also counts hidden reasoning tokens. The app code must not send those parameters.

---

### `apim` — API Management (governance gateway)

**Purpose:** security boundary and routing layer for user traffic (`/supervisor`) and for LLM calls to Azure OpenAI (`/openai`). Both are token-only: no subscription keys exist. The MCP tool backends (AI Search, Key Vault, Storage) are not behind APIM; MCP calls them directly with its managed identity.

| Resource | Terraform address | Notes |
|---|---|---|
| APIM instance | `azurerm_api_management.apim` (`apim-<prefix>`) | **Consumption_0**, system-assigned identity, publisher "IGM Pilot". `security` block disables SSL 3.0, TLS 1.0 and TLS 1.1 on frontend and backend (TLS 1.2+ only) |
| Named values | `tenant_id`, `agents_app_client_id` | Used by policies (`{{tenant-id}}`, `{{agents-app-client-id}}`). No secret named values: the Content Safety endpoint/key ones were unused and are removed |
| Logger + diagnostic | `azurerm_api_management_logger.appi`, `azurerm_api_management_diagnostic.appi` | Gateway requests to Application Insights: `verbosity = information`, `always_log_errors`, `log_client_ip`, W3C correlation, operation name = URL. App Insights masks IPs, so `ClientIP` shows `0.0.0.0` |
| Global policy | `azurerm_api_management_policy.global` (`policies/global.xml`) | Applies to all APIs through `<base />` |
| AOAI API | `azurerm_api_management_api.aoai` + policy + release | Path `openai`, HTTPS only, **`subscription_required = false`** (the Entra token is the only credential), `service_url = <aoai endpoint>/openai`. Policy `policies/aoai.xml` (plain `file()`, no template variables) |
| Pass-through operations | `azurerm_api_management_api_operation.passthrough` | One `/*` operation per verb for `aoai` × `GET POST PUT PATCH DELETE HEAD` = 6. The gateway does not match `method = "*"`, and an API without operations returns 404 |

No subscriptions, tool APIs (`/search`, `/secrets`, `/storage`) or `mi_auth` policy: they were removed with the subscription key, so those paths return 404 (Phase 6 checks 6.6–6.8).

The **supervisor API** is created in the root `main.tf` (see [Root resources](#root-resources-supervisor-api-facade)).

**Policies (`modules/apim/policies/`):**

| File | Applies to | Behaviour |
|---|---|---|
| `global.xml` | All APIs | Outbound: deletes `Server`, `X-Powered-By`, `X-AspNet-Version`, `X-AspNetMvc-Version`, `x-ms-region`, `x-ms-client-request-id`, `apim-request-id`, `azureml-model-session`. On error: keeps the status code, replaces the body with `{"error": "Unauthorized|Forbidden|Not found|...", "requestId": ...}` and reduces `WWW-Authenticate` to `Bearer` (no `error_description`). Details stay in Application Insights |
| `aoai.xml` | `/openai` | `validate-jwt` (audiences `api://igm-pilot-agents` and `{{agents-app-client-id}}`); **caller rule**: the token's `roles` must contain `Agent` (agent MIs, GitHub deploy identity, `ingestion_user_ids`), else 403, so plain user tokens (`scp` only) are refused; then `authentication-managed-identity` to `https://cognitiveservices.azure.com`. No gateway rate limit: on Consumption `rate-limit` counts per subscription key and `rate-limit-by-key` is unavailable. Limits are the per-user app rate limit (supervisor, MCP), the Azure OpenAI deployment quota and the `llm-token-budget` alert |
| `agent.xml` | `/supervisor` | `validate-jwt` (same audiences); `authentication-managed-identity` for `api://igm-pilot-agents` → `X-Gateway-Authorization: Bearer <token>`; `X-User-Id` = token `oid`. Both headers use `exists-action="override"`, so client-supplied values are replaced. No per-user limit in APIM (not available in Consumption); the supervisor rate-limits on `X-User-Id` |

**Outputs:** `gateway_url`, `apim_name`, `apim_id`, `apim_principal_id`, `agents_app_client_id_named_value`.

**Authentication summary:** no API takes a subscription key. `/supervisor` needs the user's agents-app JWT; `/openai` needs an agents-app JWT carrying the `Agent` app role. Getting either token at all requires an assignment on the agents app (`app_role_assignment_required = true`).

---

### `messaging` — Service Bus

| Resource | Name | Settings |
|---|---|---|
| `azurerm_servicebus_namespace.main` | `sb-<prefix>` | Standard SKU. No SAS authorization rule or connection string: managed identities only |
| `azurerm_servicebus_topic.agent_tasks` | `agent-tasks` | `default_message_ttl = PT5M`, `support_ordering = true`, 1024 MB, no duplicate detection |
| `azurerm_servicebus_subscription.hr` + rule `hr-filter` | `hr` | SQL filter `target = 'hr'`, `requires_session = true`, `max_delivery_count = 3`, TTL `PT5M` |
| `azurerm_servicebus_subscription.research` + rule `research-filter` | `research` | SQL filter `target = 'research'`, same settings |
| `azurerm_servicebus_subscription.supervisor_replies` + rule `supervisor-replies-filter` | `supervisor-replies` | SQL filter `message_type = 'reply'`, same settings |

No `auto_delete_on_idle`: it deletes the subscription itself while the agents are idle. Expired or rejected messages end up in each subscription's dead-letter queue (sealed tokens stay encrypted there).

**Outputs:** `servicebus_namespace_id`, `servicebus_namespace_endpoint`, `servicebus_topic_name`, `servicebus_topic_id`, `servicebus_subscription_ids` (map: `supervisor`→`supervisor-replies`, `hr`, `research`), `servicebus_fully_qualified_namespace`.

**Connections:** `container_apps` gets `SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE` and `SERVICE_BUS_TOPIC_NAME`; `identity` grants each agent `Azure Service Bus Data Sender` on the topic and `Azure Service Bus Data Receiver` on its own subscription only (MCP has no Service Bus access); `monitoring` adds a diagnostic setting and dead-letter/backlog alerts.

**Session handling (app side):** sessions correlate request and reply. The supervisor locks its reply session for up to ~2 minutes and the specialists hold sessions while calling the LLM, both longer than the default 1-minute lock, so the app renews locks (`AutoLockRenewer`). Specialists **pull** from their subscription: with 0 replicas nothing receives (see [Limitations](#limitations-and-tradeoffs)).

> Standard SKU does not support private endpoints (Premium required). Agents connect over the public endpoint with Entra (RBAC) auth.

---

### `network` — Virtual network and private connectivity

| Resource | Name | Notes |
|---|---|---|
| `azurerm_virtual_network.main` | `vnet-<prefix>` | `10.0.0.0/16` |
| `azurerm_subnet.private_endpoints` | `snet-<prefix>-pe` | `10.0.1.0/24`, all private endpoints |
| `azurerm_subnet.container_apps` | `snet-<prefix>-aca` | `10.0.2.0/23`, delegated to `Microsoft.App/environments` |
| NSGs + associations | `nsg-<prefix>-pe`, `nsg-<prefix>-aca` | No custom rules (Azure defaults). Flow logs are not configured: NSG flow logs were retired (June 2025) and VNet flow logs need azurerm >= 4.0 |
| Private DNS zones (5) + VNet links | `privatelink.blob.core.windows.net`, `privatelink.cognitiveservices.azure.com`, `privatelink.search.windows.net`, `privatelink.vaultcore.azure.net`, `privatelink.azurecr.io` | Linked to the VNet |
| Private endpoints (5) | `pe-<prefix>-openai`, `-search`, `-kv`, `-stdocs`, `-acr` | With DNS zone groups |

**Outputs:** `vnet_id`, `subnet_private_endpoints_id`, `subnet_container_apps_id`.

**Data flow:** the container apps resolve PaaS services to their private endpoints through the linked zones (MCP's direct calls to Search, Key Vault and docs Storage included). APIM Consumption is outside the VNet, so the traffic it proxies (AOAI) uses the public endpoint; public network access stays enabled on these services (APIM, and `make ingest` from an operator's machine). Content Safety, Service Bus and the web search Foundry account (`aif-<prefix>`) have no private endpoint and are reached publicly. Moving APIM to Standard v2 with VNet integration would route its traffic through the private endpoints.

---

### `container_apps` — Agent runtime

| Resource | Name | Notes |
|---|---|---|
| `azurerm_container_app_environment.env` | `cae-<prefix>` | VNet-injected (`infrastructure_subnet_id` = ACA subnet), logs to Log Analytics (`ContainerAppConsoleLogs_CL`). `infrastructure_resource_group_name` ignored after creation |
| `azurerm_user_assigned_identity.agent` (for_each `supervisor`, `research`, `hr`) | `id-<prefix>-<agent>` | One identity per agent; used for ACR pull, Entra tokens, RBAC |
| `azurerm_user_assigned_identity.mcp` | `id-<prefix>-mcp` | MCP's identity |
| `azurerm_container_app.agent` (for_each) | `ca-<prefix>-supervisor`, `-research`, `-hr` | Single revision mode, 0.5 vCPU / 1 GiB, **`min_replicas = 0`, `max_replicas = 3`**, HTTP scale rule (50 concurrent requests), ingress port 8080. **External ingress only for the supervisor**; specialists internal |
| `azurerm_container_app.mcp` | `ca-<prefix>-mcp` | Single revision mode, 0.5 vCPU / 1 GiB, 0–3 replicas (default scaling), internal ingress on 8080 |

Images come from `supervisor_image`, `research_image`, `hr_image`, `mcp_image` (default `crigmpilot.azurecr.io/...:latest`), pulled with each app's own identity (AcrPull).

**Environment variables — agents (supervisor, research, hr):**

| Variable | Value | Purpose |
|---|---|---|
| `AGENT_ROLE` | `supervisor` / `research` / `hr` | Agent type |
| `APIM_BASE_URL` | APIM gateway URL | AOAI calls through APIM (MI token with the `Agent` role; no subscription key) |
| `MCP_SERVER_URL` | `https://ca-<prefix>-mcp.internal.<env domain>` | MCP over internal ingress (not APIM) |
| `AZURE_CLIENT_ID` / `AZURE_TENANT_ID` | Agent MI client ID / tenant | Managed identity auth |
| `API_AUDIENCE` / `API_CLIENT_ID` | `api://igm-pilot-agents` / agents app client ID | Accepted JWT audiences (v1 / v2 form) |
| `AGENTS_APP_CLIENT_ID` | Agents app client ID | OBO client (MI signs in via federated credential) |
| `MCP_API_SCOPE` | `api://igm-pilot-mcp/tool_access` | OBO target scope |
| `MCP_API_AUDIENCE` / `MCP_API_CLIENT_ID` | MCP app ID URI / client ID | Specialists verify the MCP token in each bus task |
| `TASK_TOKEN_KEYS` | JSON `{specialist: Key Vault key ID}` from `identity` | Sealing (supervisor) / unsealing (specialists) task tokens |
| `DELEGATION_POLICY` | `local.delegation_policy` (from `agent_user_groups`, or `delegation_policy` override) | Which groups may use which specialist |
| `REQUIRE_GATEWAY_TOKEN` | `true` for supervisor, else `false` | Require APIM's gateway token on `/a2a/tasks` |
| `GATEWAY_APP_ROLE` | `Gateway` | App role the gateway token must carry |
| `AOAI_CHAT_DEPLOYMENT` / `AOAI_EMBEDDING_DEPLOYMENT` / `AOAI_API_VERSION` | Model deployment names, API version | LLM calls |
| `SPECIALIST_RESEARCH_URL` / `SPECIALIST_HR_URL` | Internal ACA URLs | Legacy HTTP A2A endpoints (delegation uses Service Bus) |
| `SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE` / `SERVICE_BUS_TOPIC_NAME` | From `messaging` | Async messaging |
| `APP_INSIGHTS_CONNECTION_STRING` | From `core` | Traces, logs, metrics export |
| `KEY_VAULT_URL` | From `core` | Key Vault (the agents read no secrets; task-token keys come from `TASK_TOKEN_KEYS`) |
| `CONTENT_SAFETY_ENDPOINT` | From `core` (`https://cs-<prefix>.cognitiveservices.azure.com/`) | Moderation with managed identity |

**Environment variables — MCP** (no `APIM_BASE_URL`: the tools do not go through APIM): `SEARCH_ENDPOINT`, `SEARCH_INDEX_NAME`, `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `API_AUDIENCE` (`api://igm-pilot-mcp`), `API_CLIENT_ID` (MCP app client ID), `FOUNDRY_PROJECT_ENDPOINT`, `BING_CONNECTION_ID`, `WEB_SEARCH_AGENT_MODEL` (from `modules/web_search`), `APP_INSIGHTS_CONNECTION_STRING`, `KEY_VAULT_URL`, `CONTENT_SAFETY_ENDPOINT`, `STORAGE_DOCS_ENDPOINT`, `KEY_VAULT_SECRET_POLICY` (from `key_vault_secret_policy`: secret name → allowed Entra group object IDs for the MCP `key_vault` tool; default `{}` denies all).

**Outputs:** `aca_environment_id`, `agent_fqdns`, `mcp_fqdn`, `agent_identity_ids` (principal IDs), `agent_identity_client_ids`, `mcp_identity_principal_id`, `mcp_identity_client_id`, `aca_env_default_domain`.

> **Replicas:** Terraform sets `min_replicas = 0`. Every `terraform apply` resets replicas changed by hand (`az containerapp update --min-replicas 1`). Specialists need at least 1 replica to receive Service Bus tasks.

---

### `identity` — Entra ID and RBAC

**Entra objects:**

| Resource | Notes |
|---|---|
| `azuread_application_registration.agents` (`<prefix>-agents`) + service principal + identifier URI `api://igm-pilot-agents` | Shared API registration for supervisor, research and hr. v2 tokens, `groups` claim (security groups). Service principal has **`app_role_assignment_required = true`**: only assigned principals get a token for the chatbot, `/supervisor` and `/openai`; other tenant users get `AADSTS50105` |
| `azuread_application_permission_scope.agent_access` | Delegated scope `agent_access` (admin consent type) |
| `azuread_application_app_role.gateway` (`Gateway`, Application) + `azuread_app_role_assignment.apim_gateway` | Assigned only to APIM's MI; the supervisor requires it on the gateway token |
| `azuread_application_app_role.kill_switch_reader` (`KillSwitch.Read`, Application) + `azuread_app_role_assignment.mcp_kill_switch_reader` | Assigned only to the MCP MI, which needs a token for the agents app to poll the kill switch. Entra refuses default access for a service principal on an app that declares roles |
| `azuread_application_app_role.agent` (`Agent`, Application and User) + `azuread_app_role_assignment.agent_role` (for_each all 3 agents; `moved` from `specialist_agent`) + `azuread_app_role_assignment.ingestion_user_agent` (for_each `ingestion_user_ids`) | APIM `/openai` admits only tokens with this role. Users in `ingestion_user_ids` get it to run `make ingest` (sign in again after the assignment) |
| `azuread_application_registration.frontend` (`<prefix>-frontend`) + service principal + `azuread_application_redirect_uris.frontend_spa` | SPA redirect URIs = `frontend_redirect_uris` + Front Door URL + static website URL |
| `azuread_application_pre_authorized.frontend_obo` | Frontend pre-authorized for `agent_access` (no consent prompt) |
| `azuread_application_pre_authorized.azure_cli` (count: `preauthorize_azure_cli`) | Azure CLI (`04b07795-8ddb-461a-bbee-02f9e1bf7b46`) pre-authorized for `agent_access`, so `az account get-access-token --resource api://igm-pilot-agents` works (operators, Phase 6 `AGENT_TOKEN`). Without it the CLI gets `AADSTS65001`/`AADSTS650057` |
| `azuread_application_registration.mcp` (`<prefix>-mcp`) + identifier URI `api://igm-pilot-mcp` + service principal + scope `tool_access` | MCP API; v2 tokens, `groups` claim |
| `azuread_application_pre_authorized.agents_mcp` | Agents app pre-authorized for `tool_access` (OBO without consent) |
| `azuread_application_federated_identity_credential.agent_obo` (for_each all 3 agents) | Issuer `https://login.microsoftonline.com/<tenant>/v2.0`, subject = agent MI principal ID, audience `api://AzureADTokenExchange`: each agent MI signs in as the agents app with no secret (supervisor: OBO before publishing; specialists: legacy HTTP endpoints) |
| `azuread_application_registration.github_deploy` + service principal + `azuread_application_federated_identity_credential.github` (for_each environment) + `azuread_app_role_assignment.github_deploy_agent` — `github.tf`, only when `github_organization` and `github_repository` are set | GitHub Actions deploy identity (`<prefix>-github-deploy`), OIDC: issuer `https://token.actions.githubusercontent.com`, subject `repo:<org>/<repo>:environment:<env>` (default environment `dev`, or `github_federated_identities`). Has the `Agent` app role so ingestion can embed through `/openai` |
| `azuread_group.env` (for_each `azure_ad_groups`: developers, operators, admins) | Security groups `igm-pilot-developers/operators/admins`, owner = deployer, optional members |
| `azuread_group.agent_users` (for_each `agent_user_groups`) + `azuread_app_role_assignment.agent_app_user` (for_each user in any group) — `agent_user_groups.tf` | Specialist user groups `igm-pilot-hr-agent-users` / `igm-pilot-research-agent-users`: same settings as the document groups, members from `agent_user_group_members` (authoritative). Output `agent_user_group_ids`; the root builds `DELEGATION_POLICY` from them (output `delegation_policy`). People only: agents use their managed identities, never group membership. Each member is also assigned to the agents app (default access), **per user** because group assignment needs Entra ID P1; a user removed from every group loses the assignment on the next apply |
| `azuread_group.documents` (for_each `document_groups`) — `document_groups.tf` | HR document ACL groups `igm-pilot-hr-admins` / `igm-pilot-people-managers`: security-enabled, not mail-enabled, not role-assignable, owner = deployer, members from `document_group_members` (authoritative). No Azure RBAC. Output `document_group_ids` (name → object ID JSON) feeds `make ingest` |

**Task-token keys:** `azurerm_key_vault_key.task_token` (for_each `hr`, `research`): `task-token-<name>`, RSA 3072, `key_opts = [wrapKey, unwrapKey]`, created after the deployer's Crypto Officer role. Output `task_token_keys` (JSON map of versionless key IDs) becomes `TASK_TOKEN_KEYS`.

**RBAC assignments:**

| Identity | Role | Scope | Terraform address |
|---|---|---|---|
| Agent MIs (×3) | Azure Service Bus Data Sender | `agent-tasks` topic | `agent_servicebus_send` |
| Agent MIs (×3) | Azure Service Bus Data Receiver | Own subscription only | `agent_servicebus_receive` |
| Agent MIs (×3) | Cognitive Services User | Content Safety | `agent_content_safety` |
| Agent MIs (×3) | AcrPull | ACR | `agent_acr` |
| Agent MIs (×3) | `Agent` app role (Entra) | Agents app (APIM `/openai`) | `agent_role` |
| Supervisor MI | Key Vault Crypto Service Encryption User | Each `task-token-*` key (wrap) | `supervisor_task_token` |
| hr / research MI | Key Vault Crypto Service Encryption User | Own `task-token-*` key only (unwrap) | `specialist_task_token` |
| MCP MI | Search Index Data Reader | Index `search_index_name` (`<search>/indexes/hr-docs`) only | `mcp_search_index` |
| MCP MI | Storage Blob Data Reader | Container `hr-docs` (docs account) only | `mcp_storage_docs` |
| MCP MI | Key Vault Secrets User | Each secret named in `key_vault_secret_policy` (none by default); no vault-wide access | `mcp_kv_secret` |
| MCP MI | Cognitive Services User | Content Safety | `mcp_content_safety` |
| MCP MI | AcrPull | ACR | `mcp_acr` |
| MCP MI | `<prefix> Foundry agent runner` (custom) | Foundry project `web-search` | `mcp_agent_runner` (in `web_search`) |
| MCP MI | `KillSwitch.Read` app role (Entra) | Agents app (token for the kill switch state; not `Agent`, so `/openai` answers 403) | `mcp_kill_switch_reader` |
| APIM MI | Cognitive Services OpenAI User | AOAI account (`/openai` policy); the **only** OpenAI role assignment | `apim_aoai` |
| APIM MI | `Gateway` app role (Entra) | Agents app | `apim_gateway` |
| Users in `ingestion_user_ids` | `Agent` app role (Entra) | Agents app (`make ingest` embeddings via `/openai`) | `ingestion_user_agent` |
| Users in `agent_user_group_members` | Default access (Entra app assignment) | Agents app (sign-in to the chatbot) | `agent_app_user` (`agent_user_groups.tf`) |
| Deployer (current identity) | Key Vault Crypto Officer | Key Vault (creates task-token keys) | `deployer_kv_crypto` |
| Deployer (ingestion) | Storage Blob Data Contributor | Storage (docs): blob upload by `make ingest` | `ingestion_storage` |
| Deployer (ingestion) | Search Service Contributor | Search service: create/update the index | `ingestion_search_service` |
| Deployer (ingestion) | Search Index Data Contributor | Search service: upload documents | `ingestion_search_data` |
| Deployer (frontend deploy) | Storage Blob Data Contributor | Storage (frontend, `$web`) for `make deploy-frontend` | `deployer_frontend_storage` |
| Entra groups (`azure_ad_groups`) | Contributor | Resource group | `env_group` |
| GitHub deploy SP (only if configured) | Contributor | Resource group (`az acr build`, `az containerapp update`) | `github_deploy["rg_contributor"]` |
| GitHub deploy SP | Storage Blob Data Contributor | Storage (frontend `$web`) | `github_deploy["frontend_blob"]` |
| GitHub deploy SP | Storage Blob Data Contributor | Storage (docs) | `github_deploy["docs_blob"]` |
| GitHub deploy SP | Search Service Contributor | Search service | `github_deploy["search_service"]` |
| GitHub deploy SP | Search Index Data Contributor | Search service | `github_deploy["search_data"]` |
| GitHub deploy SP | `Agent` app role (Entra) | Agents app | `github_deploy_agent` |

**Outputs:** `agents_app_id`, `agents_app_id_uri` (`api://igm-pilot-agents`), `frontend_app_id`, `agent_access_scope` (`api://igm-pilot-agents/agent_access`), `gateway_app_role`, `task_token_keys`, `mcp_app_id`, `mcp_app_id_uri`, `mcp_api_scope` (`api://igm-pilot-mcp/tool_access`), `github_deploy_client_id` (null unless GitHub OIDC is configured), `document_group_ids` (JSON), `agent_user_group_ids` (map).

No agent, MCP or human identity has an Azure OpenAI role, and the agents have no Key Vault secret access (only their task-token keys). APIM's MI no longer holds Search, Key Vault or Storage roles.

**Identity model:** the three agents share one API registration; MCP has its own so it only accepts tokens minted for it (OBO). Authorization is layered: app assignment (who can get a token at all), delegation policy (groups → specialists), document ACLs (`group_ids` filters in Search and Storage using the token's groups), `KEY_VAULT_SECRET_POLICY`, and per-identity Azure RBAC scoped to the index, container or secret each tool reads.

**Limitations:**
- App assignment is per user (`agent_app_user`), not per group: assigning a group needs Entra ID P1.
- Users in more than 200 groups receive a groups-overage claim instead of a list; they are treated as having no groups (checks fail closed).
- Creating app registrations, service principals, app roles, groups and app role assignments needs Entra rights beyond resource-group Owner (e.g. Application Administrator / Cloud Application Administrator, and Groups Administrator for `azuread_group`).
- The built-in "Crypto Service Encryption User" role allows unwrap as well as wrap, so the supervisor could unwrap task tokens; it already holds the user's token, so this grants nothing new.

---

### `web_search` — Grounding with Bing Search (Foundry agent)

The Bing Search v7 API was retired in August 2025; Grounding with Bing Search replaces it, as a
tool of an Azure AI Foundry agent (no direct REST search API). Uses `azapi`: azurerm 3.x has no
Foundry project or Bing resources.

| Resource | Notes |
|---|---|
| `azapi_resource_action.register_bing` | Registers `Microsoft.Bing` on the subscription (an action, so destroy never unregisters it) |
| `azapi_resource.foundry` | `aif-<prefix>`: `AIServices` account, `allowProjectManagement`, **local auth disabled** (Entra only), system identity. Separate from any portal-created Foundry resource |
| `azapi_resource.project` | Project `web-search`; endpoint `https://aif-<prefix>.services.ai.azure.com/api/projects/web-search` |
| `azapi_resource.model` | `web_search_model` deployment (GlobalStandard) the agent runs on |
| `azapi_resource.bing` | `bing-<prefix>`: `Microsoft.Bing/accounts`, kind `Bing.Grounding`, SKU G1, global. Schema validation off (azapi has no embedded schema for this type); retries while the provider registration completes |
| `azapi_resource_action.bing_keys` + `azapi_resource.bing_connection` | Project connection `bing-grounding` (category `GroundingWithBingSearch`) holding the Bing key. The key is in Terraform **state** |
| `azurerm_role_definition.agent_runner` + `azurerm_role_assignment.mcp_agent_runner` | Custom role `<prefix> Foundry agent runner` (agents read/write/delete, connections read, deployments read; no keys or connection secrets), assigned to the MCP identity on the project. Narrower than the built-in Foundry User |

The agent itself (`igm-pilot-web-search`) is a data-plane object, created by the MCP tool on first
use. Outputs `project_endpoint`, `bing_connection_id`, `model_deployment` feed the MCP container's
environment. Queries leave Azure for Bing under the Grounding with Bing Search terms; it is billed
per query.

---

### `waf` — Front Door and Web Application Firewall

| Resource | Name | Notes |
|---|---|---|
| `azurerm_cdn_frontdoor_firewall_policy.waf` | `waf<prefix>` | `Standard_AzureFrontDoor`, enabled, **Prevention** mode. No `managed_rule` blocks (they require Premium) |
| `azurerm_cdn_frontdoor_profile.afd` | `afd-<prefix>` | Standard |
| `azurerm_cdn_frontdoor_endpoint.afd` | `afd-<prefix>` | `https://afd-<prefix>-<hash>.<zone>.azurefd.net` |
| Origin group + origin `apim` | `afd-<prefix>-apim-origin` | APIM gateway host; HEAD `/` probe every 120 s over HTTPS; certificate name check |
| Origin group + origin `web` | `afd-<prefix>-web-origin` | Static website host |
| Route `default` | `afd-<prefix>-default-route` | `/supervisor/*` → APIM, HTTPS only to origin, HTTP→HTTPS redirect |
| Route `web` | `afd-<prefix>-web-route` | `/*` → static website. The more specific `/supervisor/*` wins, so SPA and API share one origin (no CORS) |
| `azurerm_cdn_frontdoor_security_policy.waf` | `waf-<prefix>-security-policy` | WAF policy on the endpoint for `/*` |
| `azurerm_monitor_diagnostic_setting.frontdoor` | `ds-<prefix>-frontdoor` | `FrontDoorAccessLog`, `FrontDoorWebApplicationFirewallLog`, `AllMetrics` → Log Analytics |

**Outputs:** `frontdoor_endpoint`, `frontdoor_profile_id`, `waf_policy_id`.

**Data flow:** Internet → Front Door → WAF → `/supervisor/*` to APIM, everything else to the static website. The APIM and static-website hostnames are also publicly reachable; the supervisor still only accepts requests with APIM's gateway token.

**Limitations:** Standard SKU — no custom managed rule sets, bot manager, private link origins or WAF rate limiting. As of 2026-10-31 no Front Door access/WAF log rows had arrived in Log Analytics despite traffic; check the diagnostic setting in the portal.

---

### `monitoring` — Observability, alerting and SIEM

**Inputs:** Log Analytics and App Insights IDs and connection string, APIM, ACA environment, AOAI, Search, Content Safety, ACR, Key Vault, both storage accounts, Front Door profile, **Service Bus namespace** (`servicebus_namespace_id`), frontend URL and APIM health URL for web tests, `contact_emails`, **`llm_token_budget_per_hour`**.

| Resource type | Count | Details |
|---|---|---|
| Action group `<prefix>-monitoring-ag` | 1 | Email to `cost_alert_emails[0]`; target of all Azure Monitor alerts |
| Metric alerts | 11 | See table below |
| Activity log alerts | 3 | APIM delete, Key Vault write (access/RBAC change), Front Door profile write (security policy change) |
| App Insights smart detection rules | 5 | Exception volume, server response time, dependency duration, trace severity ratio, memory leak (all enabled) |
| Log search alerts (`azurerm_monitor_scheduled_query_rules_alert_v2.app`, for_each) | 6 | On app telemetry; see table below |
| Diagnostic settings | 10 | Plus Front Door's in `waf` (11 total); see table below |
| Sentinel onboarding | 1 | `azurerm_sentinel_log_analytics_workspace_onboarding.sentinel` |
| Sentinel scheduled analytics rules | 10 | 2 infra rules + 8 app rules (`azurerm_sentinel_alert_rule_scheduled.app`, for_each) |
| Saved searches (category "IGM Pilot") | 10 | See below |
| Workbook "IGM Pilot Operations Dashboard" | 1 | 9 KQL panels on the workspace |
| Portal dashboard `<prefix>-operations-dashboard` | 1 | Markdown overview tile, 24 h time range |
| Query pack `<prefix>-query-pack` + queries (for_each) | 1 + 7 | See below |
| Availability (standard web) tests | 2 | Frontend static website URL and the APIM gateway status endpoint `<gateway>/internal-status-0123456789abcdef`, every 300 s from 4 locations with retry |

**Metric alerts:**

| Name | Scope / metric | Condition (15 min window, every 5 min) | Severity |
|---|---|---|---|
| `<prefix>-apim-5xx-alert` | APIM `Requests`, `GatewayResponseCodeCategory = 5xx` | Total > 10 | 2 |
| `<prefix>-apim-4xx-alert` | APIM `Requests`, `GatewayResponseCodeCategory = 4xx` | Total > 50 | 3 |
| `<prefix>-apim-latency-alert` | APIM `BackendDuration` | Average > 5000 ms | 2 |
| `<prefix>-aca-cpu-alert` | ACA environment `IngressCpuPercentage` | Average > 80 | 3 |
| `<prefix>-kv-throttling-alert` | Key Vault `ServiceApiResult`, `Throttling` | Total > 0 | 2 |
| `<prefix>-storage-docs-availability-alert` | Docs storage `Availability` | Average < 99.9 | default (3) |
| `<prefix>-storage-frontend-availability-alert` | Frontend storage `Availability` | Average < 99.9 | default (3) |
| `<prefix>-waf-blocked-alert` | Front Door `RequestCount` (no WAF dimension: total request volume) | Total > 10000 | 2 |
| `<prefix>-waf-rate-limited-alert` | Front Door `RequestCount` (no dimension) | Total > 5000 | 3 |
| `<prefix>-servicebus-dead-letters` | Service Bus `DeadletteredMessages` | Maximum > 0 | 3 |
| `<prefix>-servicebus-backlog` | Service Bus `ActiveMessages` | Maximum > 20 | 2 |

**Log search alerts** (scope: Log Analytics workspace; `time_aggregation_method = Total` on a measure column; auto-mitigation on; action group):

| Name | Query source | Threshold | Window / frequency | Severity |
|---|---|---|---|---|
| `<prefix>-specialist-failures` | `AppMetrics` `agent.tasks`, `outcome != success` | > 5 | 15 min / 5 min | 2 |
| `<prefix>-specialist-timeouts` | `AppMetrics` `agent.fanout.results`, `outcome == timeout` | > 3 | 15 min / 5 min | 2 |
| `<prefix>-llm-failures` | `AppMetrics` `llm.request.duration`, `success == false` (ItemCount) | > 5 | 15 min / 5 min | 2 |
| `<prefix>-llm-token-budget` | `AppMetrics` `llm.tokens.total` | > `llm_token_budget_per_hour` (500,000) | 1 h / 15 min | 3 |
| `<prefix>-app-exceptions` | `AppExceptions` from `igm-pilot.*` | > 10 | 15 min / 5 min | 3 |
| `<prefix>-security-event-spike` | `AppTraces` security events | > 50 | 15 min / 5 min | 3 |

**Diagnostic settings:**

| Resource | Logs | Metrics |
|---|---|---|
| Key Vault | `AuditEvent` | `AllMetrics` |
| Storage (docs), Storage (frontend) | — | `Transaction` |
| ACR | `ContainerRegistryRepositoryEvents`, `ContainerRegistryLoginEvents` | `AllMetrics` |
| APIM | `GatewayLogs` | `AllMetrics` |
| AOAI | `Audit` | `AllMetrics` |
| Search | `OperationLogs` | `AllMetrics` |
| Content Safety | `Audit` | `AllMetrics` |
| ACA environment | `ContainerAppConsoleLogs` | `AllMetrics` |
| Service Bus | `OperationalLogs` (no message bodies) | `AllMetrics` |
| Front Door (`waf` module) | `FrontDoorAccessLog`, `FrontDoorWebApplicationFirewallLog` | `AllMetrics` |

**Sentinel analytics rules** (all enabled, trigger when the query returns rows):

| Rule (`<prefix>-...`) | Display name | Severity | Frequency / period | Source and logic | Tactics |
|---|---|---|---|---|---|
| `apim-brute-force` | APIM Brute Force Detection | High | 5 min / 5 min | `AppRequests` APIM `401` > 20 per 5 min | — |
| `waf-blocked-spike` | WAF Blocked Requests Spike | Medium | 5 min / 5 min | `AzureDiagnostics` WAF log > 50 per 5 min | — |
| `task-token-tampering` | IGM: Task token tampering | High | 5 min / 5 min | Any `task_token_invalid` event | CredentialAccess, DefenseEvasion |
| `gateway-bypass` | IGM: Supervisor called around APIM | Medium | 5 min / 15 min | `gateway_bypass` ≥ 3 per IP | DefenseEvasion, InitialAccess |
| `token-rejections` | IGM: Burst of rejected tokens | Medium | 5 min / 15 min | `token_rejected`/`app_token_as_user`/`task_token_rejected` > 10 per IP | CredentialAccess |
| `delegation-denials` | IGM: Repeated delegation denials | Medium | 15 min / 1 h | `delegation_denied` ≥ 5 per caller | PrivilegeEscalation, Discovery |
| `harmful-content` | IGM: Repeated harmful content from a user | Medium | 15 min / 1 h | `content_blocked` (input/tool input) ≥ 3 per caller | Execution |
| `rate-limit-abuse` | IGM: Sustained rate limiting of a user | Low | 15 min / 1 h | `rate_limited` > 20 per caller | Impact |
| `secret-access-denied` | IGM: Repeated Key Vault secret access denials | Medium | 15 min / 1 h | `secret_access_denied` ≥ 3 per caller | CredentialAccess, Discovery |
| `openai-unauthorized` | IGM: Unauthorized Azure OpenAI callers | Medium | 5 min / 15 min | APIM `/openai/` `403` > 10 per 5 min | Impact, CredentialAccess |

The 8 app rules map entities: **Account** (`AadUserId` ← `CallerOid`) and **IP** (`Address` ← `ClientIp`).

**Saved searches:** Agent Logs, Agent Conversations (redacted), Application Security Events, Token Consumption by Agent, WAF Blocked & Rate Limited Requests, Front Door Traffic Overview, APIM Errors (4xx & 5xx), APIM Slow Requests (>3s), APIM Traffic by API, APIM Auth Failures (401/403).

**Workbook panels:** requests by app, failed requests by app, LLM tokens by agent, LLM average latency by agent, specialist task outcomes, supervisor results per specialist, security events by type, latest security events, Sentinel incidents.

**Query pack queries:** Agent Performance Summary, Token Consumption by Agent, LLM Latency and Failures, Specialist Task Outcomes, Security Events Summary (app + APIM + WAF), Content Safety Moderation Events, Rate Limiting Events.

The workbook and query-pack queries have stable GUID names (`uuidv5`); previously they used `uuid()` and were recreated on every apply. The first apply after that change replaced them once. Front Door/WAF queries use `column_ifexists()` so they run before the first Front Door row arrives (Log Analytics creates `AzureDiagnostics` columns on first data).

**Application telemetry contract** (`backend/shared/igm_shared/telemetry.py`; keep names in sync with this module):

| Signal | Table | Content |
|---|---|---|
| Traces | `AppRequests`, `AppDependencies` | FastAPI and HTTPX calls, custom spans; one trace across supervisor → Service Bus → specialist → MCP |
| Logs | `AppTraces` | App logs (INFO+; Azure SDK and httpx at WARNING). `Properties.event_category` = `conversation` (redacted prompt/answer) or `security` |
| Metrics | `AppMetrics` | `llm.tokens.total`, `llm.tokens.prompt`, `llm.tokens.completion`, `llm.request.duration`, `agent.tasks`, `agent.task.duration`, `agent.fanout.results`, `security.events` |

- `AppRoleName` is `igm-pilot.<service>` (e.g. `igm-pilot.supervisor`, `igm-pilot.specialist-hr`, `igm-pilot.mcp-server`); APIM is `apim-<prefix> <region>`.
- Security events (`Properties.event_type`): `token_rejected`, `gateway_bypass`, `app_token_as_user`, `delegation_denied`, `task_token_invalid`, `task_token_rejected`, `content_blocked`, `rate_limited`, `secret_access_denied`, with `reason`, `caller_oid`, `client_ip`, `agent` and event details.
- Prompts and answers are logged only after `igm_shared.redaction.redact()` (tokens/JWTs, emails, SSNs, card and phone numbers masked; truncated to 1000 characters). Names and free-text personal details are not detected, so anyone with Log Analytics or Sentinel read access may still see them.

**Outputs:** `action_group_id`, `workbook_id`, `dashboard_id`, `query_pack_id`.

---

### `cost` — Budget

| Resource | Notes |
|---|---|
| `azurerm_consumption_budget_resource_group.monthly` (`<prefix>-monthly-budget`) | Resource-group budget of `monthly_budget_amount` USD (default 500), monthly grain, `start_date = 2026-12-01T00:00:00Z`. Emails `cost_alert_emails` when actual cost is > 80% and ≥ 100% |

**Output:** `budget_id`. No separate action group (emails are set on the notifications). The start date is hard-coded; it must be the first of a month and not in the past when the budget is created.

---

## Root resources (supervisor API facade)

Created in `main.tf` after `container_apps`, because the backend URL needs the ACA environment's default domain:

| Resource | Notes |
|---|---|
| `azurerm_api_management_api.agent_facade` (for_each `supervisor`) | Display name "IGM Supervisor", path `supervisor`, HTTPS, **`subscription_required = false`**, `service_url = https://ca-<prefix>-supervisor.<aca domain>` |
| `azurerm_api_management_api_operation.agent_facade_catch_all` | `/*` per verb: `GET POST PUT PATCH DELETE` |
| `azurerm_api_management_api_policy.agent_facade` | `modules/apim/policies/agent.xml` (depends on the APIM module for its named values) |
| `azurerm_api_management_api_release.agent_facade` | Makes the API online |

---

## Variables

| Variable | Type | Default | Description |
|---|---|---|---|
| `subscription_id` | string | — (required) | Target Azure subscription ID |
| `tenant_id` | string | — (required) | Entra ID tenant ID |
| `location` | string | `eastus` | Azure region for all resources |
| `resource_group_name` | string | `rg-igm-architecture-design` | Existing resource group (deployer is Owner) |
| `name_prefix` | string | `igmpilot` | Prefix for resource names (storage names must be globally unique) |
| `tags` | map(string) | `costCenter`, `project` = `igm-pilot1`, `env = pilot`, `owner = zach.zhao` | Tags on all resources |
| `aoai_chat_model` | string | `gpt-5-mini` | Chat model (and deployment name) |
| `aoai_embedding_model` | string | `text-embedding-3-small` | Embedding model (and deployment name) |
| `aoai_api_version` | string | `2024-06-01` | Azure OpenAI API version used by the agents |
| `supervisor_image` | string | `crigmpilot.azurecr.io/agents/supervisor:latest` | Supervisor image |
| `research_image` | string | `crigmpilot.azurecr.io/agents/research:latest` | Research specialist image |
| `hr_image` | string | `crigmpilot.azurecr.io/agents/hr:latest` | HR specialist image |
| `mcp_image` | string | `crigmpilot.azurecr.io/mcp-server:latest` | MCP server image |
| `agent_user_groups` | map(object) | `hr`, `research` (`igm-pilot-<agent>-agent-users`) | One Entra user group per specialist; `DELEGATION_POLICY` is built from their IDs |
| `agent_user_group_members` | map(list(string)) | `{}` | Specialist → user object IDs. Set in `terraform.tfvars`. Authoritative. Each member is also assigned to the agents app; users in no group cannot sign in to the chatbot (`AADSTS50105`) |
| `ingestion_user_ids` | list(string) | `[]` | User object IDs given the `Agent` app role so they can call APIM `/openai` directly (`make ingest`). Everyone else reaches the LLM only through the agents. Sign in again after a change |
| `delegation_policy` | string (JSON object or empty, validated) | `""` | Override for `DELEGATION_POLICY` (specialist → allowed group IDs; `[]` = any authenticated caller; unlisted specialists denied). Empty = built from `agent_user_groups` |
| `frontend_redirect_uris` | list(string) | `["http://localhost:5173", "http://localhost:3000"]` | Local-dev SPA redirect URIs (Front Door and static-site URLs are added automatically) |
| `preauthorize_azure_cli` | bool | `true` | Pre-authorize the Azure CLI for `agent_access` (operators, Phase 6). Set `false` in production if not needed |
| `search_index_name` | string | `hr-docs` | AI Search index name (also the scope of MCP's Search Index Data Reader role) |
| `web_search_model` | string | `gpt-4.1-mini` | Model the web search agent runs on (deployed in `aif-<prefix>`) |
| `web_search_model_version` | string | `2025-04-14` | Version of `web_search_model` |
| `web_search_model_capacity` | number | `10` | GlobalStandard capacity (K tokens/min) of that deployment |
| `llm_token_budget_per_hour` | number | `500000` | Hourly LLM token budget; the `llm-token-budget` alert fires above it |
| `cost_alert_emails` | list(string) | `["zach.zhao@atos.net"]` | Budget alert emails; the first is also the monitoring action group's email |
| `monthly_budget_amount` | number | `500` | Monthly budget in USD |
| `azure_ad_groups` | map(object) | developers / operators / admins (`igm-pilot-*`) | Entra security groups created and granted Contributor on the resource group |
| `document_groups` | map(object) | `hr-admins`, `people-managers` (`igm-pilot-*`) | Entra groups for HR document ACLs; keys are the group names in the ingestion manifest. Document access only |
| `document_group_members` | map(list(string)) | `{}` | Group key → user object IDs. Set in `terraform.tfvars` (gitignored; see `terraform.tfvars.example`). Authoritative |
| `content_safety_endpoint` | string | `""` | **Unused** (Content Safety comes from `core`) |
| `content_safety_key` | string, sensitive | `""` | **Unused** |
| `github_organization` | string | `""` | With `github_repository`, creates the GitHub Actions OIDC deploy identity (`modules/identity/github.tf`) |
| `github_repository` | string | `""` | Repository name for the deploy identity's federated credentials |
| `github_federated_identities` | map(object) | `{}` | Federated credentials by name (`repository`, `environment`, optional `description`); empty = one for environment `dev` |
| `key_vault_secret_policy` | string (JSON object, validated) | `"{}"` | MCP `key_vault` tool: secret name → Entra group object IDs allowed to read it (`[]` = any authenticated user); unlisted secrets denied; `{}` denies all. MCP gets Key Vault Secrets User on each listed secret, so a secret must exist before it is listed |

## Outputs

| Output | Source | Notes |
|---|---|---|
| `resource_group` | data source | Resource group name |
| `search_endpoint` | `search` | AI Search URL |
| `openai_endpoint` | `ai` | AOAI endpoint |
| `apim_gateway_url` | `apim` | `https://apim-<prefix>.azure-api.net` |
| `agent_urls` | `container_apps` | Map agent → ingress FQDN |
| `mcp_server_url` | `container_apps` | MCP internal FQDN |
| `acr_login_server` | `core` | `cr<prefix>.azurecr.io` |
| `frontend_storage_primary_web_endpoint` | `core` | Static website URL |
| `storage_docs_primary_blob_endpoint` | `core` | Docs blob endpoint |
| `agent_identity_client_ids` | `container_apps` | Map agent → MI client ID |
| `mcp_identity_client_id` | `container_apps` | MCP MI client ID |
| `agents_app_id` | `identity` | Agents app client ID (`VITE_*`, JWT audience) |
| `agents_app_id_uri` | `identity` | `api://igm-pilot-agents` |
| `frontend_app_id` | `identity` | `VITE_AAD_CLIENT_ID` |
| `agent_access_scope` | `identity` | `VITE_API_SCOPE` (`api://igm-pilot-agents/agent_access`) |
| `mcp_app_id` | `identity` | MCP app client ID |
| `mcp_api_scope` | `identity` | `api://igm-pilot-mcp/tool_access` |
| `budget_id` | `cost` | Budget resource ID |
| `frontdoor_url` | `waf` | Front Door endpoint URL (use this for the SPA) |
| `servicebus_namespace` | `messaging` | Fully qualified namespace |
| `servicebus_topic_name` | `messaging` | `agent-tasks` |
| `github_deploy_client_id` | `identity` | `AZURE_CLIENT_ID` for `.github/workflows/deploy.yml`; null unless `github_organization`/`github_repository` are set |
| `agent_user_group_ids` | `identity` | Specialist → user group object ID |
| `delegation_policy` | root | `DELEGATION_POLICY` as deployed |
| `web_search_project_endpoint` | `web_search` | Foundry project of the web search agent |
| `document_group_ids` | `identity` | JSON map of manifest group name → Entra group object ID; `make ingest` passes it as `DOCUMENT_GROUP_IDS` (GitHub variable of the same name for CI) |

---

## Deploying

### Prerequisites

- Terraform ≥ 1.6, Azure CLI, `az login` to the target tenant and subscription.
- **Azure:** Owner on the resource group (role assignments, Key Vault keys).
- **Entra:** rights to create app registrations, service principals, app roles, app role assignments (including the `Gateway` and `Agent` roles to managed identities) and security groups.
- One free (F0) Content Safety account per subscription: delete any other F0 Content Safety account first.
- `web_search` registers the `Microsoft.Bing` resource provider on the subscription, which needs subscription-level register rights unless it is already registered.
- `infra/terraform.tfvars` (from `terraform.tfvars.example`) with `agent_user_group_members` and `document_group_members` (and `ingestion_user_ids` for whoever runs `make ingest`); without them the groups are empty and nobody can sign in to the chatbot (the agents app requires assignment).

### Apply

```bash
cd infra
terraform init

terraform plan \
  -var="subscription_id=<subscription-id>" \
  -var="tenant_id=<tenant-id>"

terraform apply \
  -var="subscription_id=<subscription-id>" \
  -var="tenant_id=<tenant-id>"
```

`tf-script.sh` (run from the repo root) does the same apply with `-auto-approve` in the background and writes `infra/tf-apply.log`.

### Things to know on apply

| Situation | What happens / what to do |
|---|---|
| First apply creating the task-token keys | The deployer's `Key Vault Crypto Officer` assignment can take minutes to propagate; key creation may fail with 403. Re-run `terraform apply` |
| Content Safety gains `custom_subdomain_name` | Account is **replaced** (new keys, endpoint `https://cs-<prefix>.cognitiveservices.azure.com/`); moderation is unavailable for a few minutes |
| Workbook / query-pack queries | Stable `uuidv5` names; one-time replacement when moving from `uuid()` |
| Container apps | Any env change creates a new revision that pulls the current `:latest`; `min_replicas` is reset to 0 |
| Images | Terraform does not build images; `*_image` must exist in ACR before the apps can start |
| `ingestion_storage` role change | Reader → Contributor replaces the role assignment; new data-plane roles (`ingestion_*`, `github_deploy`) take a few minutes before `make ingest` / the workflow can use them |
| GitHub OIDC identity | Created only when `github_organization` and `github_repository` are set; needs the same Entra rights as the other app registrations |
| MCP Key Vault secrets | `key_vault_secret_policy` drives one `mcp_kv_secret` role assignment per listed secret; create the secret in Key Vault first, or the assignment fails |
| MCP `KEY_VAULT_SECRET_POLICY` | New env var on the MCP app (new revision); the default `{}` denies every `key_vault` secret until you set `key_vault_secret_policy` |
| `web_search` module (`azapi`) | Run `terraform init` first (new provider). Writes to the Foundry account are serialized and retried on `RequestConflict`; the Bing resource retries until the `Microsoft.Bing` registration completes. The Bing key is stored in state |
| Entra group members | `document_group_members` / `agent_user_group_members` are authoritative (portal-added members are removed). Users need a new token (sign in again) before new groups appear in their claims; re-run `make ingest` if the document groups were just created |
| Secretless change (no APIM subscription key; pending apply) | The plan shows **14 to add, 14 to change, 46 to destroy**. The 46 destroys are expected: the three tool APIs (`search`, `key_vault`, `storage`) with their policies, releases and 18 pass-through operations, the four subscriptions (3 tool + shared), five named values (`search-endpoint`, `key-vault-url`, `storage-docs-endpoint`, and the unused `content-safety-endpoint` / `content-safety-key`) and ten role assignments (`agent_aoai` ×3, `mcp_aoai`, `agent_kv` ×3, `apim_search`, `apim_kv`, `apim_storage_docs`). `specialist_agent` is moved to `agent_role`, not recreated. Roll out new images right after (old images call the removed APIs and use the user's token for `/openai`) |
| Agents app assignment / `Agent` role for users | `app_role_assignment_required` turns on and agent users and `ingestion_user_ids` get new assignments: **everyone must sign in again** (chatbot, `az login` for `make ingest` and `AGENT_TOKEN`). Users not assigned get `AADSTS50105` |
| GitHub deploy identity | **Not created yet** in the current deployment: the pending plan creates it (`github.tf`). `deploy.yml` cannot sign in until an apply with `github_organization` / `github_repository` set has run; the workflow needs no secrets |

---

## After apply

1. **Build and push images** (no local Docker needed): `make acr-build` builds all four in ACR,
   tagged `latest` and the git short SHA. One by hand (quote `"${1}:latest"` in zsh: `"$1:latest"`
   applies zsh's `:l` modifier and pushes to the wrong repository):

   ```bash
   az acr build \
     --registry crigmpilot \
     --image "agents/supervisor:latest" \
     --file backend/agents/supervisor/Dockerfile \
     backend/
   # repeat for agents/hr (specialist_hr), agents/research (specialist_research),
   # mcp-server (backend/mcp_server/Dockerfile)
   ```

   Check `az acr repository show --name crigmpilot --image agents/supervisor:latest --query lastUpdateTime -o tsv` before rolling out.

2. **Roll out:** `make rollout` updates all four apps to `:latest` with a fresh revision suffix
   (the suffix forces a pull of the new `:latest`). One by hand:

   ```bash
   az containerapp update \
     -n ca-igmpilot-supervisor \
     -g rg-igm-architecture-design \
     --image "crigmpilot.azurecr.io/agents/supervisor:latest" \
     --revision-suffix "rel$(date +%m%d%H%M)"
   ```

3. **Keep specialists running** (they pull from Service Bus; redo after every apply):
   `make min-replicas`, or:

   ```bash
   az containerapp update \
     -n ca-igmpilot-hr \
     -g rg-igm-architecture-design \
     --min-replicas 1
   ```

   Same for `ca-igmpilot-research`.

4. **Create the search index and load documents:** `make ingest` (settings from the Terraform outputs; runs as you, with the `ingestion_*` roles above; embeddings through `/openai` need you in `ingestion_user_ids` and a fresh `az login`; fails if any document cannot be embedded).
5. **Deploy the SPA:** create `frontend/.env.local` with `VITE_AAD_TENANT_ID`, `VITE_AAD_CLIENT_ID` (`frontend_app_id`), `VITE_API_SCOPE` (`agent_access_scope`), `VITE_API_BASE_URL=/supervisor`, then `make deploy-frontend`. Use the app through `frontdoor_url` (on the raw static-site URL, `/supervisor` calls 404).
6. **Access:** in `infra/terraform.tfvars` (see `terraform.tfvars.example`), add user object IDs to `agent_user_group_members` (who may use each specialist; also assigns them to the agents app so they can sign in), `document_group_members` (who may read restricted HR documents) and `ingestion_user_ids` (who may run `make ingest`), then `terraform apply`. Users get the new groups, assignment and roles at their next sign-in.
7. **Smoke test:** `AGENT_TOKEN=$(az account get-access-token --resource api://igm-pilot-agents --query accessToken -o tsv) ./scripts/test.sh phase6`. Checks 6.15–6.25 query Log Analytics and Sentinel (need Log Analytics Reader and the `log-analytics` CLI extension); 6.12 expects 200 or 403 depending on whether `AGENT_TOKEN` carries the `Agent` role; 6.32–6.34 check app assignment, that only APIM can reach Azure OpenAI, and MCP's scoped roles with `az`; `APP_ONLY_TOKEN` enables 6.13 (normally Entra will not even issue one, `AADSTS501051`); `SENTINEL_DRILL=1` runs the 6.21 brute-force drill (creates a real Sentinel alert).

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `az account get-access-token --resource api://igm-pilot-agents` → `AADSTS65001` / `AADSTS650057` | Azure CLI not pre-authorized for the agents API | `preauthorize_azure_cli = true` and apply |
| Key Vault key creation 403 on first apply | RBAC propagation of `Key Vault Crypto Officer` | Re-run apply |
| Supervisor 500 `Name or service not known` (Content Safety) | Endpoint without custom subdomain | Content Safety needs `custom_subdomain_name` (present) |
| Supervisor answers "I encountered an issue…" and logs `Timed out waiting for specialist response` | Specialist at 0 replicas, or not receiving from Service Bus | `--min-replicas 1`; check specialist logs (`hr: received task …`) and the subscription's active/dead-letter counts |
| `/openai` 403 from APIM for an agent | Its MI lacks the `Agent` role | `agent_role` assignment (all 3 agents); apply |
| `/openai` 403 from APIM with a user token | Expected: only the `Agent` role is admitted, users reach the LLM through the agents | For `make ingest`: add yourself to `ingestion_user_ids`, apply, `az login` again |
| `AADSTS50105` at sign-in or `az account get-access-token --resource api://igm-pilot-agents` | Agents app requires assignment; user not assigned | Add to `agent_user_group_members` (or `ingestion_user_ids`) and apply |
| MCP tool 403 from Search / Storage / Key Vault | Role missing or still propagating; Key Vault secret not in `key_vault_secret_policy` | Check `mcp_search_index` / `mcp_storage_docs` / `mcp_kv_secret`; wait a few minutes after apply |
| `/openai` 400 `Unsupported parameter: 'max_tokens'` | Reasoning model parameters | Don't send `max_tokens` / non-default `temperature` |
| Apps run old code after a rollout | `:latest` not rebuilt, or pushed to a wrong repository | Check `lastUpdateTime`; rebuild; new revision suffix |
| `make deploy-frontend` permission error | Missing data-plane role | `deployer_frontend_storage` (Storage Blob Data Contributor) — apply, wait for propagation |
| No `FrontDoor*` rows in `AzureDiagnostics` | Front Door logs not arriving (seen 2026-10-31) | Check `ds-<prefix>-frontdoor` in the portal |
| Fallback answer and a `delegation_denied` event right after adding a user to a group | Token issued before the membership change | Sign in again (`unset AGENT_TOKEN` for `test.sh`) |
| 409 `RequestConflict` on the Foundry project or model deployment | Parallel writes to the `aif-<prefix>` account | Handled by the module's retry; re-run apply if it still fails |
| `web_search` error "web search is not configured" | `FOUNDRY_PROJECT_ENDPOINT` / `BING_CONNECTION_ID` empty on the MCP app | Apply the `web_search` module, then roll out MCP |

---

## Object-level access control in AI Search

### 1. Index schema
Each document carries a security field:
```json
{
  "name": "group_ids",
  "type": "Collection(Edm.String)",
  "filterable": true,
  "retrievable": true
}
```

### 2. Ingestion
The manifest tags documents with group names (`hr-admins`, `people-managers`) or `public`. `make ingest` maps each name to the object ID of the Terraform-managed group (`document_group_ids` output → `DOCUMENT_GROUP_IDS`) and stores the IDs; an unmapped name stops ingestion. `public` documents are visible to everyone.

### 3. MCP query filtering
MCP takes the caller's groups from the `groups` claim of the validated OBO token (never from headers or the body) and filters:
```
$filter=group_ids/any(g: search.in(g, '{group1},{group2},public'))
```
A caller with no groups (or a groups-overage claim) sees only `public` documents.

### 4. Identity propagation
```
Frontend (user token) → APIM (validate-jwt) → Supervisor (user + gateway tokens)
  → Service Bus (sealed MCP token) → Specialist (unseal, verify, delegation policy)
  → MCP (MCP-audience token, groups claim) → AI Search (filtered by group_ids)
```

---

## Limitations and tradeoffs

| Area | Limitation | Impact |
|---|---|---|
| APIM SKU | Consumption | No VNet integration (backends over public endpoints; supervisor needs external ingress), no zone redundancy, no static outbound IP, 60 s timeout, no `rate-limit-by-key`/`quota-by-key` (per-user limits done by the supervisor and MCP); without subscription keys `/openai` has no gateway rate limit (deployment quota and token budget alert instead) |
| Specialist scaling | `min_replicas = 0`, HTTP scale rule only | Specialists pull from Service Bus; nothing wakes them at 0 replicas. Keep `--min-replicas 1` (reset by every apply) or add a KEDA `azure-servicebus` scale rule |
| WAF SKU | Standard | Built-in rules only; no custom managed rule sets, bot manager, or WAF rate limiting. The two "WAF" metric alerts count total Front Door requests |
| Front Door logs | Not arriving as of 2026-10-31 | WAF Sentinel rule and WAF/Front Door saved searches have no data until fixed |
| Service Bus SKU | Standard | No private endpoint; public endpoint with Entra auth |
| Token in Service Bus | Specialists need a user-derived token for MCP | MCP-only token sealed per specialist (AES-GCM + Key Vault RSA wrap); readers and the dead-letter queue see ciphertext; 5-minute TTL; supervisor's role also allows unwrap |
| Identity model | One API registration for three agents, one for MCP | No per-agent audience; document access enforced in code via group filters |
| Search SKU | Basic | Up to 3 replicas, no semantic ranker; local (key) auth still enabled alongside RBAC (no service uses the keys; `SEARCH_API_KEY` is local dev only) |
| Remaining keys | Bing key (Foundry connection) | In Terraform state (as are the account keys of Content Safety, Search and Storage); Content Safety and Storage still have account keys enabled, unused by the services |
| App assignment | Per user, not per group | Group assignment needs Entra ID P1 |
| AOAI | GlobalStandard chat deployment | Data may be processed in any Azure region; reasoning model rejects `max_tokens`/`temperature` |
| Content Safety | F0 | One free account per subscription; rate-limited; replaced when its subdomain changes |
| Web search | Grounding with Bing Search via a Foundry agent | Queries leave Azure for Bing (its terms), billed per query; Bing key in Terraform state; Foundry account on a public endpoint, no diagnostic setting |
| Network | NSGs without custom rules, no flow logs | Flow logs need azurerm ≥ 4.0 (VNet flow logs) |
| Availability tests | APIM test targets the gateway status endpoint `<gateway>/internal-status-0123456789abcdef` | Checks the gateway, not the backends; the end-to-end path is covered by Phase 6 |
| Sentinel / Log Analytics | Pay per GB | App logs (INFO) add volume; noisy SDK loggers are kept at WARNING |
| Telemetry privacy | Regex redaction | Names and free-text personal data in prompts/answers are not masked |
| Storage | LRS | No geo-redundancy |
| State | Local backend | Not suitable for CI or multiple operators until the `azurerm` backend is enabled |
| Budget | Hard-coded `start_date` | Update before it is in the past |
| Unused variables | `content_safety_*` | Can be removed in a cleanup |
