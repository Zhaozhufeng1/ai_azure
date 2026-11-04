# Infrastructure (Terraform)

Provisions the **IGM Pilot** environment on Azure: a multi-agent chatbot (supervisor, HR and research specialists, MCP tool server) behind Front Door, WAF and API Management, with Entra ID identity propagation, Service Bus messaging, and full observability (Application Insights, Log Analytics, Azure Monitor alerts, Microsoft Sentinel). Two governance controls sit on top: a **kill switch** (one APIM-held state that stops the whole system, one agent, one route or one model; `modules/kill_switch`) and the **Unified Audit Envelope** (one stored, queryable record per conversation turn; `modules/audit_envelope`).

Resources are deployed into an **existing resource group** where the operator is **Owner**, so managed-identity role assignments can be created in scope. Entra objects (app registrations, app roles, groups) are created in the tenant.

**Access is secretless:** no APIM subscription keys, no Azure OpenAI API keys (local auth disabled), no client secrets. Every hop is an Entra token: users' delegated tokens, managed-identity tokens, OBO tokens obtained through federated credentials, and GitHub OIDC for CI.

**Deployment state (2026-11-02):** everything in this README is applied: the secretless change, the kill switch and the audit envelope on 2026-11-01, and the MCP `KillSwitch.Read` role fix on 2026-11-02.

---

## Contents

- [Layout](#layout)
- [Providers and state](#providers-and-state)
- [Architecture overview](#architecture-overview)
- [Identity and token flow](#identity-and-token-flow)
- [Modules](#modules): [core](#core--foundational-services), [search](#search--ai-search), [ai](#ai--azure-openai-ai-foundry), [apim](#apim--api-management-governance-gateway), [messaging](#messaging--service-bus), [network](#network--virtual-network-and-private-connectivity), [container_apps](#container_apps--agent-runtime), [identity](#identity--entra-id-and-rbac), [web_search](#web_search--grounding-with-bing-search-foundry-agent), [waf](#waf--front-door-and-web-application-firewall), [monitoring](#monitoring--observability-alerting-and-siem), [cost](#cost--budget), [kill_switch](#kill_switch--kill-switch-apim-side-and-detection), [audit_envelope](#audit_envelope--unified-audit-envelope)
- [Root resources (supervisor API facade)](#root-resources-supervisor-api-facade)
- [Variables](#variables) and [Outputs](#outputs)
- [Deploying](#deploying) (including [tf-script.sh](#tf-scriptsh)), [After apply](#after-apply), [Troubleshooting](#troubleshooting)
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
| `tf-script.sh` | Convenience wrapper: `terraform apply -auto-approve` (optionally after `terraform init`) with this environment's IDs (subscription, tenant, GitHub org/repo), in the background, logging to `tf-apply.log`. See [tf-script.sh](#tf-scriptsh) |
| `tf-apply.log` | Output of the last `tf-script.sh` run (overwritten on every run) |
| `terraform.tfvars.example` | Template for `terraform.tfvars` (gitignored): `document_group_members`, `agent_user_group_members`, `ingestion_user_ids` |
| `modules/core` | Log Analytics, App Insights, Key Vault, Storage (docs + frontend), ACR, Content Safety |
| `modules/search` | Azure AI Search |
| `modules/ai` | Azure OpenAI account and model deployments |
| `modules/web_search` | Web search for the MCP `web_search` tool: Foundry account + project, agent model deployment, Grounding with Bing Search resource and project connection, custom least-privilege role for the MCP identity (`azapi`) |
| `modules/apim` | API Management, the `/openai` API, policies (`policies/*.xml`). No subscriptions |
| `modules/messaging` | Service Bus namespace, topic, subscriptions, SQL filters |
| `modules/network` | VNet, subnets, NSGs, private DNS zones, private endpoints |
| `modules/container_apps` | Container Apps environment, agent and MCP apps, user-assigned identities, app settings (including the kill switch's `KILL_SWITCH_STATE_URL`, `KILL_SWITCH_TOKEN_SCOPE`, `AGENT_ROLE`) |
| `modules/identity` | Entra app registrations, scopes, app roles (`Gateway`, `Agent`, `KillSwitch.Read`), federated credentials, task-token keys, RBAC (`main.tf`); document ACL groups (`document_groups.tf`); specialist user groups (`agent_user_groups.tf`); GitHub OIDC deploy identity (`github.tf`) |
| `modules/waf` | Front Door Standard, WAF policy, routes, Front Door diagnostics |
| `modules/monitoring` | Action group, metric/activity/log alerts, diagnostic settings, Sentinel and rules, saved searches, workbook, dashboard, query pack, availability tests |
| `modules/cost` | Resource-group monthly budget |
| `modules/kill_switch` | Kill switch, APIM side: named values `kill-switch-state` / `kill-switch-agent-ids`, policy fragment `igm-kill-switch` (`policies/kill_switch_fragment.xml`, included by `agent.xml` and `aoai.xml`), the governance API `GET /governance/kill-switch` (`policies/governance.xml`), three Sentinel rules and a saved search. The CLI and the in-service enforcement are in [`backend/kill_switch/`](../backend/kill_switch/README.md) |
| `modules/audit_envelope` | Unified Audit Envelope (one stored record per conversation turn): custom table `IgmTurnEnvelope_CL` (`azapi`), data collection endpoint and rule, workspace functions (`kql/`), Sentinel hunting query, scheduled curator job with its identity, per-app metrics and OpenAI request diagnostics. See [`backend/audit_envelope/README.md`](../backend/audit_envelope/README.md) |

## Providers and state

| Item | Value |
|---|---|
| Terraform | `>= 1.6.0` |
| `hashicorp/azurerm` | `~> 3.110` (lock file: 3.117.1) |
| `hashicorp/azuread` | `~> 2.50` (lock file: 2.53.1) |
| `Azure/azapi` | `~> 2.0` (lock file: 2.13.0). Foundry projects and Bing grounding (`web_search`) and the custom Log Analytics table `IgmTurnEnvelope_CL` (`audit_envelope`), which azurerm 3.x does not cover |
| State | Local (`terraform.tfstate`, git-ignored). A `backend "azurerm"` block is commented out in `versions.tf`; enable it before running in CI or with more than one operator |

---

## Architecture overview

```
Browser (SPA; MSAL sign-in → Entra token for api://igm-pilot-agents, scope agent_access)
   │  HTTPS; may send X-Turn-Id / X-Conversation-Id
   ▼
Azure Front Door (Standard) + WAF policy (Prevention)
   ├── /supervisor/* ──► APIM
   └── /*            ──► Storage static website (the SPA)

APIM (Consumption; outside the VNet, reaches backends on their public endpoints)
   │  token only everywhere: no subscription keys exist
   │  global.xml on every API: strips backend headers, generic JSON error bodies
   ├── /supervisor/*  [KS global, agent supervisor] → validate-jwt (else 401)
   │                  → X-Gateway-Authorization (APIM MI token) → X-User-Id (oid)
   │                  → X-Turn-Id (kept if valid, else new GUID) / X-Conversation-Id
   │                  (kept if valid, else blank) → client `baggage` deleted
   │                  ──► Supervisor container app
   ├── /openai/*      [KS global, model in path] → validate-jwt (else 401)
   │                  → Agent app role (else 403) → [KS calling agent: azp → agent_id]
   │                  → APIM MI ──► Azure OpenAI
   │                  (local auth disabled; APIM's MI is the only OpenAI role holder)
   └── /governance/kill-switch (GET)  validate-jwt → 200, JSON decoded from the named
                      value kill-switch-state (no fragment: readable while all is killed)

   [KS] = <include-fragment igm-kill-switch>: killed → 503, X-IGM-Kill-Switch: engaged

Operator: python -m igm_kill_switch engage|release ...  (az login; APIM Service Contributor)
   └── ARM PATCH (If-Match ETag) ──► APIM named value kill-switch-state
       APIM reads it on every request; every service polls /governance/kill-switch
       (default every 5 s, own MI token) and fails closed when it cannot read it

Container Apps environment (VNet-injected)
   Supervisor (external ingress)
      │  requires APIM's gateway token + a delegated user token on /a2a/tasks
      │  kill switch checks: /a2a/tasks, fan-out per target, LLM and MCP clients
      │  LLM routing/aggregation via APIM /openai/* with its own MI token (Agent app role)
      │  delegation policy → OBO: user token → MCP token (federated MI, no secret)
      │  one task per specialist: MCP token sealed with that specialist's Key Vault key
      │  + W3C traceparent + turn baggage (the user's own token is never published)
      ▼
   Service Bus topic agent-tasks (Standard, public endpoint, RBAC per identity)
      ├── sub: hr                  (target = 'hr')           ──► HR specialist
      ├── sub: research            (target = 'research')     ──► Research specialist
      └── sub: supervisor-replies  (message_type = 'reply')  ──► Supervisor
      ▼
   HR / Research specialists (internal ingress; pull tasks from their subscription)
      │  drop tasks older than TASK_MAX_AGE_SECONDS; unseal with own Key Vault key
      │  verify the MCP token (delegated); caller identity and groups come from it
      │  delegation policy checked again; kill switch (agent, route <source>:<this>)
      │  MCP called with that token
      │  LLM via APIM /openai/* with the specialist's own MI token (Agent app role)
      ▼
   MCP server (internal ingress; accepts only MCP-audience tokens)
      │  kill switch: agent mcp, route *:<tool>, web search model (KillSwitch.Read token)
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
Sentinel analytics rules read them. Spans and logs carry the turn ID; console
lines are tagged [turn=<id> trace=<id>]; APIM logs X-Turn-Id / X-Conversation-Id.

Audit envelope (ACA job caj-<prefix>-turn-curator, cron */10, identity id-<prefix>-turn-curator)
   │  runs IgmTurnEnvelopes(start, end) over turns that ended ≥ 15 min ago
   │  (catch-up window 120 min; Log Analytics Reader on the workspace)
   │  Logs Ingestion API (Monitoring Metrics Publisher on the DCR)
   ▼
   dce-<prefix>-audit ──► dcr-<prefix>-turn-envelope ──► table IgmTurnEnvelope_CL
                          (stream Custom-IgmTurnEnvelope_CL)   read by IgmTurnEnvelope,
                                                               the Sentinel hunting query
   IgmTurnTimeline(turn_id) reads the source tables directly (no curator lag)
```

### Module dependency graph

```
core ──┬──► apim (App Insights ID and instrumentation key for the logger)
       ├──► network (Key Vault, docs storage, ACR IDs for private endpoints; Log Analytics)
       ├──► container_apps (Log Analytics, App Insights, Content Safety endpoint, KV URL, docs endpoint)
       ├──► identity (Key Vault, docs/frontend storage, ACR, Content Safety IDs for RBAC; site URL)
       ├──► waf (Log Analytics, static website host as SPA origin)
       ├──► monitoring (resource IDs for diagnostics and alerts)
       └──► cost (via the resource group ID)
search ────► network (PE), identity (RBAC), container_apps, monitoring
ai ────────► apim (AOAI endpoint), network (PE), identity (RBAC), container_apps (deployment names), monitoring
messaging ─► container_apps (namespace, topic), identity (topic/subscription IDs), monitoring (namespace ID)
apim ──────► waf (gateway URL), container_apps (gateway URL; also KILL_SWITCH_STATE_URL), identity (APIM principal ID), monitoring
network ───► container_apps (ACA subnet)
container_apps ◄──► identity   (MI principal IDs ──►; app client IDs, MCP scope, Gateway role, task-token keys,
                                agent user group IDs via the root DELEGATION_POLICY ◄──)
container_apps ◄──► web_search (MCP principal ID ──►; project endpoint, Bing connection ID, model deployment ◄──)
apim ◄─────────► identity      (APIM principal ID ──►; agents app client ID ◄──)
apim ◄─────────► kill_switch   (APIM name, ID, gateway URL ──►; fragment name for aoai.xml ◄──)
container_apps ► kill_switch   (agent + MCP MI client IDs → named value kill-switch-agent-ids)
monitoring ────► kill_switch   (sentinel_workspace_id: rules created after Sentinel onboarding)
kill_switch ───► root          (fragment name for the supervisor facade policy, agent.xml)
core ──────────► audit_envelope (Log Analytics ID and GUID, ACR ID and login server)
ai ────────────► audit_envelope (OpenAI account ID for RequestResponse diagnostics)
container_apps ► audit_envelope (ACA environment ID for the curator job; depends_on, since its
                                 per-app diagnostic settings name ca-<prefix>-<app> directly)
waf ───────────► identity      (Front Door URL for SPA redirect URIs), monitoring (profile ID)
```

Terraform resolves cross-references per resource, so the two-way module links do not form cycles. `KILL_SWITCH_STATE_URL` is built in the root from `module.apim.gateway_url` (`<gateway>/governance/kill-switch`, the same value as the `kill_switch` output `state_url`), so `container_apps` does not wait for the kill switch module.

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
10. Kill switch reads: every service gets a token for KILL_SWITCH_TOKEN_SCOPE
    (api://igm-pilot-agents/.default) with its own MI and calls
    GET <gateway>/governance/kill-switch. Because the agents app requires assignment, each
    MI must hold an app role on it: the agents hold Agent; MCP holds KillSwitch.Read only
    (so the same token gets 403 on /openai). Operators read it with an Azure CLI token.
11. Turn IDs (X-Turn-Id, X-Conversation-Id) are correlation IDs, not credentials: APIM
    validates their format, the supervisor puts them in OpenTelemetry baggage, and they
    travel with the trace context through Service Bus to the specialists and MCP.
```

---

## Modules

### `core` — Foundational services

| Resource | Terraform address | Name | Notes | Consumed by |
|---|---|---|---|---|
| Log Analytics workspace | `azurerm_log_analytics_workspace.law` | `log-<prefix>` | `PerGB2018`, 30-day retention (the custom table `IgmTurnEnvelope_CL` overrides it: 90 days interactive, 365 total). Destination for all diagnostics, App Insights data and Sentinel | `monitoring`, `network`, `waf`, `container_apps`, `audit_envelope` |
| Application Insights | `azurerm_application_insights.appi` | `appi-<prefix>` | Workspace-based (`workspace_id` = the workspace above), `web` type | `apim` (logger), `container_apps` (connection string), `monitoring` |
| Key Vault | `azurerm_key_vault.kv` | `kv-<prefix>` | Standard, **RBAC authorization** (no access policies). Holds the task-token keys and any secrets for the MCP `key_vault` tool | `network` (PE), `identity` (RBAC, keys), `container_apps`, `monitoring` |
| Storage (docs) | `azurerm_storage_account.docs` + container `hr-docs` (private) | `st<prefix>docs` | Standard LRS. HR documents for ingestion and the `storage_docs` tool | `network` (PE), `identity` (RBAC), `container_apps`, `monitoring` |
| Storage (frontend) | `azurerm_storage_account.frontend` | `st<prefix>web` | Standard LRS, **static website** (`index.html` for index and 404, so SPA routes work) | `waf` (origin), `identity` (deploy role, redirect URI), `monitoring` |
| Container Registry | `azurerm_container_registry.acr` | `cr<prefix>` | **Premium** (private endpoint support), admin user disabled. Repositories: `agents/supervisor`, `agents/hr`, `agents/research`, `mcp-server`, `audit/turn-curator` | `network` (PE), `identity` (AcrPull), `audit_envelope` (curator AcrPull, login server), `monitoring` |
| Content Safety | `azurerm_cognitive_account.content_safety` | `cs-<prefix>` | `ContentSafety`, **F0** (one free account per subscription). `custom_subdomain_name = cs-<prefix>`: required for Entra (managed identity) auth and gives endpoint `https://cs-<prefix>.cognitiveservices.azure.com/` | `container_apps` (endpoint), `identity` (RBAC), `monitoring` |

**Outputs:** `log_analytics_id`, `log_analytics_workspace_guid`, `app_insights_id`, `app_insights_instrumentation_key`, `app_insights_connection_string`, `key_vault_id`, `key_vault_url`, `storage_docs_id`, `storage_docs_primary_blob_endpoint`, `acr_id`, `acr_login_server`, `frontend_storage_id`, `frontend_storage_primary_web_endpoint`, `content_safety_endpoint` (the account's real `endpoint` attribute), `content_safety_id`. There is no key output: nothing consumes the Content Safety key (the old `content_safety_key` output is gone).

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

**Connections:** `apim` proxies `/openai/*` to it; `network` adds a private endpoint; `identity` grants `Cognitive Services OpenAI User` to APIM's MI **only**, so with API keys disabled APIM is the only way in (agents, MCP and people have no OpenAI role); `container_apps` passes `AOAI_CHAT_DEPLOYMENT`, `AOAI_EMBEDDING_DEPLOYMENT`, `AOAI_API_VERSION`; `monitoring` sends `Audit` logs and `AllMetrics`; `audit_envelope` adds a second diagnostic setting with the per-request `RequestResponse` log. The deployment name in `/openai/deployments/<name>/...` is what a **model** kill (`engage model gpt-5-mini`) matches in APIM.

> `gpt-5-mini` is a reasoning model: it rejects `max_tokens` and non-default `temperature` with HTTP 400, and `max_completion_tokens` also counts hidden reasoning tokens. The app code must not send those parameters.

---

### `apim` — API Management (governance gateway)

**Purpose:** security boundary and routing layer for user traffic (`/supervisor`) and for LLM calls to Azure OpenAI (`/openai`), and the home of the kill switch (state in a named value, inline check in both APIs, state served on `/governance`, all from `modules/kill_switch`). All three APIs are token-only: no subscription keys exist. The MCP tool backends (AI Search, Key Vault, Storage) are not behind APIM; MCP calls them directly with its managed identity.

| Resource | Terraform address | Notes |
|---|---|---|
| APIM instance | `azurerm_api_management.apim` (`apim-<prefix>`) | **Consumption_0**, system-assigned identity, publisher "IGM Pilot". `security` block disables SSL 3.0, TLS 1.0 and TLS 1.1 on frontend and backend (TLS 1.2+ only) |
| Named values | `tenant_id` (`tenant-id`), `agents_app_client_id` (`agents-app-client-id`) | Used by policies (`{{tenant-id}}`, `{{agents-app-client-id}}`). Both non-secret. The kill switch adds `kill-switch-state` and `kill-switch-agent-ids` (`modules/kill_switch`). No secret named values: the Content Safety endpoint/key ones were unused and are removed |
| Logger + diagnostic | `azurerm_api_management_logger.appi`, `azurerm_api_management_diagnostic.appi` | Gateway requests to Application Insights: `verbosity = information`, `always_log_errors`, `log_client_ip`, W3C correlation, operation name = URL. `backend_request` logs the headers **`X-Turn-Id`** and **`X-Conversation-Id`** (after `agent.xml` validated them), so APIM's own request records join the turn's audit envelope. App Insights masks IPs, so `ClientIP` shows `0.0.0.0` |
| Global policy | `azurerm_api_management_policy.global` (`policies/global.xml`) | Applies to all APIs through `<base />` |
| AOAI API | `azurerm_api_management_api.aoai` + policy + release `release-aoai-<prefix>` | Path `openai`, HTTPS only, **`subscription_required = false`** (the Entra token is the only credential), `service_url = <aoai endpoint>/openai`. Policy `policies/aoai.xml` rendered with `templatefile()` (variable `kill_switch_fragment` = the fragment ID from `modules/kill_switch`); depends on both named values |
| Pass-through operations | `azurerm_api_management_api_operation.passthrough` | One `/*` operation per verb for `aoai` × `GET POST PUT PATCH DELETE HEAD` = 6. The gateway does not match `method = "*"`, and an API without operations returns 404 |

APIs on the gateway: `/supervisor` (root `main.tf`), `/openai` (this module) and `/governance` (`modules/kill_switch`). No subscriptions, tool APIs (`/search`, `/secrets`, `/storage`) or `mi_auth` policy: they were removed with the subscription key, so those paths return 404 (Phase 6 checks 6.6–6.8).

The **supervisor API** is created in the root `main.tf` (see [Root resources](#root-resources-supervisor-api-facade)).

**Inputs:** `aoai_endpoint`, `app_insights_id`, `app_insights_instrumentation_key`, `tenant_id`, `agents_app_client_id` (from `identity`), `kill_switch_fragment` (from `kill_switch`), plus the common `name_prefix` / `location` / `resource_group_name` / `tags`.

**Policies (`modules/apim/policies/`):**

| File | Applies to | Behaviour |
|---|---|---|
| `global.xml` | All APIs | Outbound: deletes `Server`, `X-Powered-By`, `X-AspNet-Version`, `X-AspNetMvc-Version`, `x-ms-region`, `x-ms-client-request-id`, `apim-request-id`, `azureml-model-session`. On error: keeps the status code, replaces the body with `{"error": "Unauthorized|Forbidden|Not found|...", "requestId": ...}` and reduces `WWW-Authenticate` to `Bearer` (no `error_description`). Details stay in Application Insights |
| `aoai.xml` | `/openai` | See the step order below. No gateway rate limit: on Consumption `rate-limit` counts per subscription key and `rate-limit-by-key` is unavailable. Limits are the per-user app rate limit (supervisor, MCP), the Azure OpenAI deployment quota and the `llm-token-budget` alert |
| `agent.xml` (rendered in root `main.tf`) | `/supervisor` | See the step order below. No per-user limit in APIM (not available in Consumption); the supervisor rate-limits on `X-User-Id` |
| `governance.xml` (`modules/kill_switch`) | `/governance` | `validate-jwt`, then `return-response` with the kill switch state. Never forwards to a backend; see [kill_switch](#kill_switch--kill-switch-apim-side-and-detection) |

**`aoai.xml` inbound, in order** (both policy files are templates: `${kill_switch_fragment}` is the fragment ID, `{{...}}` are named values):

1. `<base />`: the global policy (nothing inbound; it only adds outbound/on-error handling).
2. `set-variable ksModel`: the deployment name taken from `/deployments/<name>/` in the path (empty if absent).
3. `include-fragment igm-kill-switch` (**before authentication**): a `global` kill or a `model` kill on `ksModel` → 503. No token is needed to be refused, so a kill also stops callers whose tokens would fail.
4. `validate-jwt` against `https://login.microsoftonline.com/{{tenant-id}}/v2.0` OpenID metadata; audiences `api://igm-pilot-agents` and `{{agents-app-client-id}}` (v2 tokens carry the client ID); token kept in variable `jwt`. Failure → 401.
5. **Caller rule:** the token's `roles` claim must contain `Agent` (agent MIs, GitHub deploy identity, `ingestion_user_ids`), else 403. Plain user tokens (`scp` only) and the MCP's `KillSwitch.Read` token are refused here.
6. `include-fragment igm-kill-switch` (**after authentication**): no `ksAgent` is set, so the fragment reads `azp` (or `appid`) from `jwt` and maps it through `kill-switch-agent-ids` to `supervisor` / `hr` / `research` / `mcp`; an `agent` kill on that agent → 503. Global and model are evaluated again.
7. `authentication-managed-identity` for `https://cognitiveservices.azure.com`: APIM's system MI token replaces the caller's `Authorization` towards Azure OpenAI.

**`agent.xml` inbound, in order:**

1. `<base />`.
2. `set-variable ksAgent = "supervisor"`, then `include-fragment igm-kill-switch` (**before authentication**): a `global` kill or an `agent` kill on `supervisor` → 503.
3. `validate-jwt` (same metadata and audiences as above; token kept in `jwt`). Failure → 401. No role is required: the user token carries `scp = agent_access`; the supervisor checks the rest.
4. `authentication-managed-identity` for `api://igm-pilot-agents` → `X-Gateway-Authorization: Bearer <APIM MI token>` (carries the `Gateway` role; the supervisor requires it, so its public ingress cannot be used to bypass APIM).
5. `X-User-Id` = the token's `oid` (`anonymous` if missing).
6. `X-Turn-Id`: the client's value if it matches `^[A-Za-z0-9._:-]{1,64}$`, else a new GUID. `X-Conversation-Id`: the client's value if it matches the same pattern, else empty. Same rule as `igm_shared.turn_context.valid_id`.
7. The client's `baggage` header is deleted: the supervisor sets the turn's baggage itself, so a client cannot inject IDs into downstream telemetry.

Every `set-header` uses `exists-action="override"`, so client-supplied `X-Gateway-Authorization`, `X-User-Id` and turn headers are always replaced. The user's `Authorization` header is forwarded unchanged.

**Kill switch responses:** a killed request returns `503 Service Unavailable` with `X-IGM-Kill-Switch: engaged`, `Retry-After: 300` and the body `{"error": "Service disabled", "requestId": ...}` (no scope or reason), and writes an `error` trace (`source igm-kill-switch`, message `Kill switch blocked <method> <path>: <scope>`, metadata `kill_switch_scope`) to Application Insights. If the named value cannot be decoded the policy expression throws and APIM returns an error for every request (fail closed); the global `on-error` turns it into a generic JSON body.

**Outputs:** `gateway_url`, `apim_name`, `apim_id`, `apim_principal_id`, `agents_app_client_id_named_value`.

**Authentication summary:** no API takes a subscription key. `/supervisor` needs the user's agents-app JWT; `/openai` needs an agents-app JWT carrying the `Agent` app role; `/governance` needs any valid agents-app JWT. Getting any of these tokens at all requires an assignment on the agents app (`app_role_assignment_required = true`).

| Caller | `/supervisor` | `/openai` | `/governance/kill-switch` |
|---|---|---|---|
| Assigned user (chatbot, `agent_user_group_members`) | yes | 403 | yes |
| User in `ingestion_user_ids` | yes | yes (`Agent`) | yes |
| Agent MIs (supervisor, hr, research) | not used | yes (`Agent`) | yes |
| MCP MI | not used | 403 (`KillSwitch.Read` only) | yes |
| GitHub deploy identity | not used | yes (`Agent`) | yes |
| Unassigned tenant user | no token (`AADSTS50105`) | no token | no token |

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
| `AGENT_ROLE` | `supervisor` / `research` / `hr` | Agent type; also the process's `agent_id` for the kill switch |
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
| `KILL_SWITCH_STATE_URL` | `<APIM gateway>/governance/kill-switch` (built in root `main.tf`) | Kill switch state, polled by the in-process enforcer (`backend/kill_switch`) |
| `KILL_SWITCH_TOKEN_SCOPE` | `api://igm-pilot-agents/.default` | Scope of the MI token for that call (the agents hold `Agent` on this app) |

Kill switch tuning (`KILL_SWITCH_REFRESH_SECONDS`, default 5; `KILL_SWITCH_MAX_STALE_SECONDS`, default 60) is not set by Terraform: the code defaults apply.

**Environment variables — MCP** (no `APIM_BASE_URL`: the tools do not go through APIM): `SEARCH_ENDPOINT`, `SEARCH_INDEX_NAME`, `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `API_AUDIENCE` (`api://igm-pilot-mcp`), `API_CLIENT_ID` (MCP app client ID), `FOUNDRY_PROJECT_ENDPOINT`, `BING_CONNECTION_ID`, `WEB_SEARCH_AGENT_MODEL` (from `modules/web_search`), `APP_INSIGHTS_CONNECTION_STRING`, `KEY_VAULT_URL`, `CONTENT_SAFETY_ENDPOINT`, `STORAGE_DOCS_ENDPOINT`, `KEY_VAULT_SECRET_POLICY` (from `key_vault_secret_policy`: secret name → allowed Entra group object IDs for the MCP `key_vault` tool; default `{}` denies all), `AGENT_ROLE = mcp` (its kill switch `agent_id`), `KILL_SWITCH_STATE_URL` and `KILL_SWITCH_TOKEN_SCOPE` (same values as the agents; the MCP MI holds `KillSwitch.Read` on the agents app for this token).

**Registry:** every app's `registry` block uses `crigmpilot.azurecr.io` (hard-coded, not derived from `name_prefix` or `acr_login_server`) with the app's own identity, which holds AcrPull. A different prefix needs this and the `*_image` defaults changed together.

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
| `azuread_application_app_role.kill_switch_reader` (`KillSwitch.Read`, Application) + `azuread_app_role_assignment.mcp_kill_switch_reader` | Assigned only to the MCP MI, which needs a token for the agents app (`KILL_SWITCH_TOKEN_SCOPE`) to poll the kill switch. Without any assignment Entra refuses the token (the app requires assignment; seen as `invalid_scope`). A default-access assignment (role ID `00000000-…`, the earlier `mcp_default_access` attempt) is refused for a service principal on an app that declares roles (`Request_BadRequest: Permission being assigned was not found on application`). The role grants nothing else: `/openai` still answers 403 because it is not `Agent` |
| `azuread_application_app_role.agent` (`Agent`, Application and User) + `azuread_app_role_assignment.agent_role` (for_each all 3 agents; `moved` from `specialist_agent`) + `azuread_app_role_assignment.ingestion_user_agent` (for_each `ingestion_user_ids`) | APIM `/openai` admits only tokens with this role. The agents' assignment also lets their MIs get the token they use for the kill switch state. Users in `ingestion_user_ids` get it to run `make ingest` (sign in again after the assignment). App role IDs are generated once (`uuid()` with `ignore_changes = [role_id]`), so they stay stable across applies |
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

**Outputs:** `agents_app_id`, `agents_app_id_uri` (`api://igm-pilot-agents`; hard-coded, not from `name_prefix`), `frontend_app_id`, `agent_access_scope` (`api://igm-pilot-agents/agent_access`), `gateway_app_role`, `task_token_keys`, `mcp_app_id`, `mcp_app_id_uri`, `mcp_api_scope` (`api://igm-pilot-mcp/tool_access`), `github_deploy_client_id` (null unless GitHub OIDC is configured), `document_group_ids` (JSON), `agent_user_group_ids` (map).

No agent, MCP or human identity has an Azure OpenAI role, and the agents have no Key Vault secret access (only their task-token keys). APIM's MI no longer holds Search, Key Vault or Storage roles. Two more identities hold roles outside this module: the MCP MI's custom Foundry role (`modules/web_search`) and the turn curator's identity (`modules/audit_envelope`: Log Analytics Reader, Monitoring Metrics Publisher on the DCR, AcrPull). The kill switch module creates no role assignments: the operator writing the state needs API Management Service Contributor (or higher, e.g. resource-group Owner/Contributor) on `apim-<prefix>`, granted outside Terraform.

**Why each managed-identity role exists:**

- **Service Bus Sender / Receiver:** the supervisor publishes tasks and the specialists publish replies to the one topic; each receives only from its own subscription, so the hr identity cannot read research tasks and vice versa.
- **Content Safety Cognitive Services User:** keyless moderation calls from every agent and MCP (fail closed if the token or call fails).
- **AcrPull:** each app pulls its own image with its own identity (no registry admin user).
- **Crypto Service Encryption User on task-token keys:** wrap (supervisor, every specialist key) and unwrap (each specialist, its own key) of the per-task AES key that seals the MCP token in Service Bus.
- **MCP data roles (index, container, per-secret):** the tools call the services directly; the roles bound what even a buggy tool could read, on top of the group filters in code.
- **APIM OpenAI User:** the only path to Azure OpenAI. Removing it stops every LLM call.
- **Entra app roles:** `Gateway` proves a request came through APIM; `Agent` opens `/openai`; `KillSwitch.Read` exists only so MCP can get a token for the governance API.

**Identity model:** the three agents share one API registration; MCP has its own so it only accepts tokens minted for it (OBO). Authorization is layered: app assignment (who can get a token at all), app roles (`Gateway` for APIM → supervisor, `Agent` for `/openai`, `KillSwitch.Read` for MCP's state reads), delegation policy (groups → specialists), document ACLs (`group_ids` filters in Search and Storage using the token's groups), `KEY_VAULT_SECRET_POLICY`, and per-identity Azure RBAC scoped to the index, container or secret each tool reads. The kill switch sits across all of them: it can refuse any of these paths regardless of the caller's rights.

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
| Activity log alerts | 3 | `<prefix>-resource-deletion-alert` (APIM `delete` only, despite the description "deleted or modified"), `<prefix>-kv-access-change-alert` (`Microsoft.KeyVault/vaults/write`), `<prefix>-security-policy-alert` (`Microsoft.Cdn/profiles/write`). Kill switch writes (named value updates) are not alerted here; Sentinel's "Kill switch engaged" rule covers them once a service enforces the new state |
| App Insights smart detection rules | 5 | Exception volume, server response time, dependency duration, trace severity ratio, memory leak (all enabled) |
| Log search alerts (`azurerm_monitor_scheduled_query_rules_alert_v2.app`, for_each) | 6 | On app telemetry; see table below |
| Diagnostic settings | 10 | Plus Front Door's in `waf` and 5 in `audit_envelope` (16 total); see table below |
| Sentinel onboarding | 1 | `azurerm_sentinel_log_analytics_workspace_onboarding.sentinel`; its `workspace_id` is the output `sentinel_workspace_id`, which `kill_switch` uses so its rules are created after onboarding |
| Sentinel scheduled analytics rules | 10 | 2 infra rules + 8 app rules (`azurerm_sentinel_alert_rule_scheduled.app`, for_each). `kill_switch` adds 3 more (13 total) |
| Saved searches (category "IGM Pilot") | 10 | See below. `kill_switch` adds "Kill switch activity" (same category); `audit_envelope` adds 3 functions (category "IGM Audit") and 1 hunting query |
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
| Container apps `ca-<prefix>-supervisor`, `-hr`, `-research`, `-mcp` (`audit_envelope`, `ds-<prefix>-<app>-metrics`) | — | `AllMetrics` (per-app CPU, memory, replicas, restarts → `AzureMetrics`; the environment's setting has environment-level metrics only) |
| AOAI, second setting (`audit_envelope`, `ds-<prefix>-openai-requests`) | `RequestResponse` (per-request log) | — |

All settings send to the Log Analytics workspace (`log-<prefix>`). AOAI therefore has two diagnostic settings (Azure allows up to five per resource).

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
| `kill-switch-engaged` (`kill_switch`) | IGM: Kill switch engaged | High | 5 min / 10 min | `kill_switch_state_changed` with non-empty `kills`, one row per state version (replicas and services that enforce it) | Impact |
| `kill-switch-fail-closed` (`kill_switch`) | IGM: Kill switch failing closed (state unavailable) | Medium | 5 min / 10 min | `kill_switch_blocked` whose `kill_reason` has "unavailable": a service cannot read the state and refuses all work | Impact |
| `kill-switch-blocked-traffic` (`kill_switch`) | IGM: Calls blocked by the kill switch | Low | 15 min / 15 min | `kill_switch_blocked` ≥ 10 per killed scope and agent (with the enforcement points) | Impact |

The 8 app rules map entities: **Account** (`AadUserId` ← `CallerOid`) and **IP** (`Address` ← `ClientIp`). The 2 infra rules and the 3 kill switch rules have no entity mapping (and the infra rules no tactics). The kill switch rules read the service events only (`AppTraces` from `igm-pilot.*`, `event_category = security`); refusals by the APIM fragment appear in the "Kill switch activity" saved search (APIM trace `Kill switch blocked ...`).

**Sentinel hunting query** (`audit_envelope`, saved search in category "Hunting Queries", so it shows under Sentinel > Hunting): "IGM: conversation turns with security events, failures or blocked content". Reads `IgmTurnEnvelope` and returns turns with `SecurityEventCount`, `ExceptionCount` or `FailedSpanCount` > 0, or `Outcome` in `blocked_input`, `censored_output`, `error`, `incomplete`.

**Saved searches:** Agent Logs, Agent Conversations (redacted), Application Security Events, Token Consumption by Agent, WAF Blocked & Rate Limited Requests, Front Door Traffic Overview, APIM Errors (4xx & 5xx), APIM Slow Requests (>3s), APIM Traffic by API, APIM Auth Failures (401/403). Elsewhere: Kill switch activity (`kill_switch`, union of service events and APIM fragment traces) and the audit envelope functions (`audit_envelope`, below).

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
- Security events (`Properties.event_type`): `token_rejected`, `gateway_bypass`, `app_token_as_user`, `delegation_denied`, `task_token_invalid`, `task_token_rejected`, `content_blocked`, `rate_limited`, `secret_access_denied`, and from the kill switch `kill_switch_state_changed` (`version`, `kills`, `incident_ids`) and `kill_switch_blocked` (`scope`, `target`, `enforcement_point`, `kill_reason`), with `reason`, `caller_oid`, `client_ip`, `agent` and event details.
- Turn events (`Properties.event_category = turn`, `event_type` `turn_started` / `turn_completed`, with `turn_id`, `conversation_id`, `outcome`, `duration_ms`): the anchor of the audit envelope and of `IgmTurnTimeline`.
- Prompts and answers are logged only after `igm_shared.redaction.redact()` (tokens/JWTs, emails, SSNs, card and phone numbers masked; truncated to 1000 characters). Names and free-text personal details are not detected, so anyone with Log Analytics or Sentinel read access may still see them.

**Outputs:** `action_group_id`, `sentinel_workspace_id` (the workspace ID, available only after Sentinel onboarding), `workbook_id`, `dashboard_id`, `query_pack_id`.

---

### `cost` — Budget

| Resource | Notes |
|---|---|
| `azurerm_consumption_budget_resource_group.monthly` (`<prefix>-monthly-budget`) | Resource-group budget of `monthly_budget_amount` USD (default 500), monthly grain, `start_date = 2026-12-01T00:00:00Z`. Emails `cost_alert_emails` when actual cost is > 80% and ≥ 100% |

**Output:** `budget_id`. No separate action group (emails are set on the notifications). The start date is hard-coded; it must be the first of a month and not in the past when the budget is created.

---

### `kill_switch` — Kill switch (APIM side and detection)

**Purpose:** one switch, held in APIM, that stops the whole system (`global`), one agent (`agent`: `supervisor`, `hr`, `research`, `mcp`), one path (`route`: `<source>:<target>`, e.g. `supervisor:hr`, `*:web_search`) or one model deployment (`model`). APIM enforces it inline on every request (no propagation delay); the services enforce it in-process from a cached copy. The CLI (`python -m igm_kill_switch`), the in-service enforcer, the agent manifest and the scope rules are in [`backend/kill_switch/README.md`](../backend/kill_switch/README.md).

**Inputs:** `name_prefix`, `resource_group_name`, `apim_name`, `apim_id`, `apim_gateway_url` (from `apim`), `sentinel_workspace_id` (from `monitoring`), `agent_client_ids` (root: `container_apps.agent_identity_client_ids` merged with `{ mcp = mcp_identity_client_id }`).

| Resource | Name | Notes |
|---|---|---|
| `azurerm_api_management_named_value.state` | `kill-switch-state` | Base64 of the state JSON `{version, updated_at, kills[]}`; each kill has `scope`, `target` (plus `reason`, `incident_id`, `engaged_by`, `engaged_at` written by the CLI). Terraform creates it empty (`{"version": 0, "updated_at": "", "kills": []}`) and then **ignores `value`** (`lifecycle.ignore_changes`), so `terraform apply` never releases an engaged kill. Not secret |
| `azurerm_api_management_named_value.agent_ids` | `kill-switch-agent-ids` | `"<MI client ID>=<agent_id>;..."` for supervisor, hr, research and mcp. Managed by Terraform (updated when an identity is recreated). Lets the fragment name the agent behind an `/openai` token |
| `azurerm_api_management_policy_fragment.kill_switch` | `igm-kill-switch` | `policies/kill_switch_fragment.xml`, XML format, depends on both named values. Included by `aoai.xml` (twice) and `agent.xml` (once) |
| `azurerm_api_management_api.governance` + operation `get-kill-switch` + policy + release `release-governance-<prefix>` | API `governance`, display name "IGM Governance", path `governance` | HTTPS only, `subscription_required = false`, no `service_url` (the policy answers itself). One operation: `GET /kill-switch`. Policy `policies/governance.xml` |
| `azurerm_sentinel_alert_rule_scheduled.kill_switch` (for_each `engaged`, `fail_closed`, `blocked_traffic`) | `<prefix>-kill-switch-engaged`, `-fail-closed`, `-blocked-traffic` | See the [Sentinel table](#monitoring--observability-alerting-and-siem) |
| `azurerm_log_analytics_saved_search.kill_switch` | `<prefix>-kill-switch-activity` ("Kill switch activity", category "IGM Pilot") | Union of the services' `kill_switch_*` events and APIM's `Kill switch blocked ...` traces, newest first |

**What the fragment does** (variables set by the including policy: `ksAgent`, `ksModel`, `ksRoute`; all optional):

1. If `ksAgent` is empty and a validated token is in `jwt`, take its `azp` (else `appid`) and look it up in `{{kill-switch-agent-ids}}`.
2. Decode `{{kill-switch-state}}` (base64 → JSON). A decode/parse failure throws: APIM fails the request (fail closed).
3. Walk `kills`: `global` matches at once; `agent` and `model` match by equality; `route` `s:t` matches `S:T` when `s` is `*` or `S`, and `t` is `*` or `T`. Same rules as `KillState.find()` in `backend/kill_switch/igm_kill_switch/state.py`; keep the two identical.
4. On a match: trace to Application Insights and `return-response` 503 (see [apim](#apim--api-management-governance-gateway)).

No current policy sets `ksRoute`: route kills are enforced by the services (fan-out, specialist worker, MCP client, MCP `tools/call`), not by APIM.

**`governance.xml`, in order:** `<base />` → `validate-jwt` (tenant v2 metadata; audiences `api://igm-pilot-agents` and `{{agents-app-client-id}}`; no role check: the state names scopes and incidents, nothing secret) → `return-response` 200 with `Content-Type: application/json`, `Cache-Control: no-store` and the decoded state as the body. It deliberately does **not** include the fragment: the state must stay readable while everything is killed, or the services could never see a release.

**How state changes flow:** the operator runs the CLI (`az login`; needs API Management Service Contributor on `apim-<prefix>`), which PATCHes the named value through ARM with `If-Match` (ETag concurrency). APIM evaluates the new value on the next request. Each service polls `KILL_SWITCH_STATE_URL` every `KILL_SWITCH_REFRESH_SECONDS` (default 5 s) with its MI token; if it cannot read the state for `KILL_SWITCH_MAX_STALE_SECONDS` (default 60 s), or never could, it behaves as if a global kill were engaged. `make kill-switch-status` shows the engaged kills.

**Outputs:** `fragment_name` (`igm-kill-switch`; used by `apim` for `aoai.xml` and by the root for `agent.xml`), `state_url` (`<gateway>/governance/kill-switch`; the root builds the same string for `KILL_SWITCH_STATE_URL` instead of using this output).

> The header comment in `modules/kill_switch/main.tf` still says the fragment is included by "tool API policies": those APIs no longer exist. Only `/supervisor` and `/openai` include it.

---

### `audit_envelope` — Unified Audit Envelope

**Purpose:** one stored record per conversation turn, assembled from every table that saw it (App Insights requests, dependencies, traces, exceptions and metrics; APIM request records; container console lines; platform logs and metrics of Key Vault, Search, OpenAI, Service Bus, the container apps; Front Door access logs). Correlation is **exact** for the turn's trace (`OperationId`) and console lines tagged `[turn=<id> ...]`, and **by time window** (turn start − 1 min to end + 1 min) for platform logs and metrics, which concurrent turns share. The application side and the envelope schema are in [`backend/audit_envelope/README.md`](../backend/audit_envelope/README.md).

**Inputs:** `name_prefix`, `location`, `resource_group_name`, `tags`, `log_analytics_id`, `log_analytics_workspace_guid`, `acr_id`, `acr_login_server` (from `core`), `aca_environment_id` (from `container_apps`), `openai_account_id` (from `ai`). Module variables with defaults, not exposed as root variables:

| Variable | Default | Meaning |
|---|---|---|
| `container_apps` | `["supervisor", "hr", "research", "mcp"]` | Apps (`ca-<prefix>-<name>`) that get a metrics diagnostic setting |
| `curator_image` | `crigmpilot.azurecr.io/audit/turn-curator:latest` | Curator image (`make acr-build` builds it from `backend/audit_envelope/curator`) |
| `curator_schedule` | `*/10 * * * *` | Cron (UTC) of the curator job |
| `curator_lag_minutes` | `15` | A turn is curated only this long after it ended (platform logs and metrics arrive last) → `LAG_MINUTES` |
| `curator_catchup_minutes` | `120` | Window each run covers; turns already stored are skipped, so missed runs inside it are caught up → `CATCHUP_MINUTES` |
| `envelope_retention_days` | `90` | Interactive retention of `IgmTurnEnvelope_CL` |
| `envelope_total_retention_days` | `365` | Total retention, including long-term retention |

| Resource | Name | Notes |
|---|---|---|
| `azapi_resource.envelope_table` | `IgmTurnEnvelope_CL` | Custom table (`Microsoft.OperationalInsights/workspaces/tables@2022-10-01`) with 39 typed columns (`TimeGenerated` = turn end, `TurnId`, `ConversationId`, `TraceId`, `CallerOid`, `Outcome`, token counts, redacted prompt/answer, `Spans`, `GatewayCalls`, `PlatformLogs`, `CuratedAt`, ...); retention from the variables above. In the Sentinel workspace, so Sentinel reads it in place |
| `azurerm_monitor_data_collection_endpoint.envelope` | `dce-<prefix>-audit` | Logs Ingestion API endpoint for the curator |
| `azurerm_monitor_data_collection_rule.envelope` | `dcr-<prefix>-turn-envelope` | Stream `Custom-IgmTurnEnvelope_CL` (same columns), `transform_kql = "source"` (no transformation), destination the workspace, output stream into the table |
| `azurerm_log_analytics_saved_search.turn_envelopes` | function `IgmTurnEnvelopes(start:datetime, end:datetime)` | `kql/turn_envelopes.kql`: assembles one envelope per turn that **ended** in `[start, end)`; a turn that started but never completed is reported once its 10-minute lookback passed, with `Outcome = incomplete`. The curator runs it |
| `azurerm_log_analytics_saved_search.turn_envelope` | function `IgmTurnEnvelope` | `kql/turn_envelope_latest.kql`: the stored rows, latest curation per `TurnId` (`arg_max(CuratedAt, *)`: a turn may be written twice when ingestion lags) |
| `azurerm_log_analytics_saved_search.turn_timeline` | function `IgmTurnTimeline(turn_id:string, lookback:timespan = 1d)` | `kql/turn_timeline.kql`: live drill-down for one turn straight from the source tables (requests, dependencies, logs, exceptions, tagged console lines) in time order; no curator lag, exact correlation only. The turn ID is the `X-Turn-Id` response header |
| `azurerm_log_analytics_saved_search.hunt_flagged_turns` | `<prefix>-hunt-flagged-turns` | Sentinel hunting query (category "Hunting Queries"), see [monitoring](#monitoring--observability-alerting-and-siem) |
| `azurerm_user_assigned_identity.curator` | `id-<prefix>-turn-curator` | The curator's identity |
| `azurerm_container_app_job.curator` | `caj-<prefix>-turn-curator` | Scheduled job in `cae-<prefix>`: parallelism 1, one completion, 0.25 vCPU / 0.5 GiB, 600 s timeout, 1 retry; image pulled from `acr_login_server` with the curator identity. Env: `AZURE_CLIENT_ID`, `LOG_ANALYTICS_WORKSPACE_ID` (workspace GUID), `LOGS_INGESTION_ENDPOINT`, `DCR_IMMUTABLE_ID`, `DCR_STREAM_NAME`, `LAG_MINUTES`, `CATCHUP_MINUTES`. Created after its three role assignments and the `IgmTurnEnvelopes` function, so the first run can pull, query and ingest |
| `azurerm_monitor_diagnostic_setting.container_app` (for_each `container_apps`) | `ds-<prefix>-<app>-metrics` | Per-app `AllMetrics` → `AzureMetrics`. Targets the apps by ID built from their names, hence the root's `depends_on = [module.container_apps]` |
| `azurerm_monitor_diagnostic_setting.openai_requests` | `ds-<prefix>-openai-requests` | AOAI `RequestResponse` log (the `monitoring` setting exports `Audit` only) |

**Curator roles:**

| Identity | Role | Scope | Terraform address | Why |
|---|---|---|---|---|
| Curator MI | Log Analytics Reader | Workspace `log-<prefix>` | `curator_query` | Run `IgmTurnEnvelopes` and read which turns are already stored |
| Curator MI | Monitoring Metrics Publisher | DCR `dcr-<prefix>-turn-envelope` only | `curator_ingest` | Post rows through the Logs Ingestion API (the role name is Azure's; it covers logs ingestion through a DCR) |
| Curator MI | AcrPull | ACR | `curator_pull` | Pull `audit/turn-curator` |

**Data flow:** services log turn events and tag telemetry with the turn ID → App Insights / Log Analytics → every 10 minutes the curator queries `IgmTurnEnvelopes` for turns that ended in `[now − LAG − CATCHUP, now − LAG)` (15 to 135 minutes ago by default), skips turns already stored, trims list columns that would exceed the Log Analytics column size limit (recorded in `TruncatedColumns`), and posts the rest to `dce-<prefix>-audit` with the DCR's immutable ID → `IgmTurnEnvelope_CL`. A turn becomes visible in `IgmTurnEnvelope` about 15–30 minutes after it ends; use `IgmTurnTimeline` for anything newer.

**Outputs:** `table_name`, `logs_ingestion_endpoint`, `dcr_immutable_id`, `curator_job_name`, `curator_identity_client_id` (not exported by the root module; read one with `echo 'module.audit_envelope.dcr_immutable_id' | terraform -chdir=infra console -var=subscription_id=... -var=tenant_id=...`, or in the portal). Backfill beyond the catch-up window (up to 2 days back) is a manual `curator.py --start ... --end ...` run, see the backend README.

---

## Root resources (supervisor API facade)

Created in `main.tf` after `container_apps`, because the backend URL needs the ACA environment's default domain:

| Resource | Notes |
|---|---|
| `azurerm_api_management_api.agent_facade` (for_each `supervisor`) | Display name "IGM Supervisor", path `supervisor`, HTTPS, **`subscription_required = false`**, `service_url = https://ca-<prefix>-supervisor.<aca domain>` |
| `azurerm_api_management_api_operation.agent_facade_catch_all` | `/*` per verb: `GET POST PUT PATCH DELETE` (5 operations, `catch-all-<verb>`; no `HEAD`, unlike `/openai`) |
| `azurerm_api_management_api_policy.agent_facade` | `modules/apim/policies/agent.xml`, rendered with `templatefile()` (`kill_switch_fragment = module.kill_switch.fragment_name`); `depends_on = [module.apim]` for its named values. Step order in [apim](#apim--api-management-governance-gateway) |
| `azurerm_api_management_api_release.agent_facade` | `release-supervisor-<prefix>`: makes the API online |

Only the supervisor is exposed. Specialists and MCP are reached internally (Service Bus, internal ingress) and governed by token checks, the delegation policy and the in-process kill switch, not APIM.

The root also defines `local.delegation_policy` (from `module.identity.agent_user_group_ids`, or `var.delegation_policy` when set), the `kill_switch` module call (with `agent_client_ids` = the three agent MI client IDs plus `mcp`), and the `audit_envelope` module call (`depends_on = [module.container_apps]`).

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

The kill switch and the audit envelope add no root variables: the kill switch state is owned by its CLI, not Terraform, and the curator settings are module defaults (see [audit_envelope](#audit_envelope--unified-audit-envelope)); change them in the `module "audit_envelope"` block of `main.tf`.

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

No root outputs for `kill_switch` or `audit_envelope`. Their fixed names: governance URL `<apim_gateway_url>/governance/kill-switch`, APIM named value `kill-switch-state`, curator job `caj-<prefix>-turn-curator`, DCR `dcr-<prefix>-turn-envelope`, table `IgmTurnEnvelope_CL`.

---

## Deploying

### Prerequisites

- Terraform ≥ 1.6, Azure CLI, `az login` to the target tenant and subscription.
- **Azure:** Owner on the resource group (role assignments, Key Vault keys).
- **Entra:** rights to create app registrations, service principals, app roles, app role assignments (including the `Gateway` and `Agent` roles to managed identities) and security groups.
- One free (F0) Content Safety account per subscription: delete any other F0 Content Safety account first.
- `web_search` registers the `Microsoft.Bing` resource provider on the subscription, which needs subscription-level register rights unless it is already registered.
- `infra/terraform.tfvars` (from `terraform.tfvars.example`) with `agent_user_group_members` and `document_group_members` (and `ingestion_user_ids` for whoever runs `make ingest`); without them the groups are empty and nobody can sign in to the chatbot (the agents app requires assignment).
- `audit/turn-curator:latest` in ACR before the curator job's first scheduled run (`make acr-build`); the job is created regardless, but its runs fail to pull until the image exists.

### Apply

```bash
# terraform init is needed once per new module or provider (kill_switch and
# audit_envelope are local modules: init registers them; without it plan fails
# with "Module not installed").
terraform -chdir=infra init

terraform -chdir=infra plan \
  -var="subscription_id=<subscription-id>" \
  -var="tenant_id=<tenant-id>" \
  -var="github_organization=<org>" \
  -var="github_repository=<repo>"

terraform -chdir=infra apply \
  -var="subscription_id=<subscription-id>" \
  -var="tenant_id=<tenant-id>" \
  -var="github_organization=<org>" \
  -var="github_repository=<repo>"

# then images, rollout, specialist replicas and the SPA (see After apply)
make acr-build rollout min-replicas deploy-frontend
```

Pass `github_organization` / `github_repository` on **every** apply once the GitHub deploy identity exists: leaving them out plans to destroy it (`github.tf` is conditional on both). `terraform.tfvars` is read automatically from `infra/`. `make tf-plan` / `make tf-apply` run plain `terraform -chdir=infra plan|apply` and prompt for the required variables.

### tf-script.sh

`infra/tf-script.sh` is the operator's unattended apply for this environment. Run it with `bash infra/tf-script.sh` (from any directory: it changes into `infra/` itself; the file is not marked executable).

| Step | What it does |
|---|---|
| Strict mode | `set -euo pipefail`; unknown arguments exit 2; `--help` prints the header |
| IDs | Subscription `1129899c-…`, tenant `fedaeb04-…`, GitHub `zach-zhao1/IGM_pilot1` as defaults; override with `TF_SUBSCRIPTION_ID`, `TF_TENANT_ID`, `TF_GITHUB_ORG`, `TF_GITHUB_REPO` |
| PATH | Prepends `~/bin` (where terraform is installed on the operator's machine); exits if `terraform` is not found |
| `--init` | Runs `terraform init -input=false` first (needed after adding a module or provider) |
| Apply | `terraform apply -input=false -auto-approve` with the four `-var`s; other values from `terraform.tfvars` and defaults. **No plan review and no confirmation**: run a plan first |
| Background (default) | `nohup ... > infra/tf-apply.log 2>&1 &`, prints the PID and returns at once; the apply survives closing the terminal |
| `--foreground` | Waits, prints the last 5 log lines and exits with terraform's exit code |

Follow it with `tail -f infra/tf-apply.log`; the run ends with `Apply complete! Resources: …` or an `Error:` block. The log is overwritten on every run. Terraform's state lock (local `terraform.tfstate`) stops a second concurrent run. Before 2026-11-02 the script ended in a dangling `&&` (a bash syntax error when run as a file) and only worked when pasted into a shell.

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
| Agents app assignment / `Agent` role for users | When `app_role_assignment_required` was turned on, agent users and `ingestion_user_ids` got new assignments: after any change to them **the affected users must sign in again** (chatbot, `az login` for `make ingest` and `AGENT_TOKEN`). Users not assigned get `AADSTS50105` |
| GitHub deploy identity | Created (`github.tf`, `<prefix>-github-deploy`) because `tf-script.sh` passes `github_organization` / `github_repository`. An apply without them destroys it. `deploy.yml` signs in with OIDC and needs no secrets; set the GitHub variable `AZURE_CLIENT_ID` to the `github_deploy_client_id` output |
| Kill switch state on apply | `kill-switch-state` has `ignore_changes = [value]`: an apply never resets or releases an engaged kill. The first apply created it empty. Destroying the module (or recreating APIM) does lose the state |
| `kill-switch-agent-ids` | Rebuilt from the MI client IDs on every apply; recreating an identity (`id-<prefix>-<agent>`) updates it automatically |
| Kill switch rules | Created against `sentinel_workspace_id`, so after `azurerm_sentinel_log_analytics_workspace_onboarding.sentinel` |
| MCP kill switch token | Needs `mcp_kill_switch_reader` (`KillSwitch.Read`). The first attempt used a default-access assignment (`mcp_default_access`), which Entra refused with `Request_BadRequest: Permission being assigned was not found on application` (see `tf-apply.log` of that run); replaced by the app role on 2026-11-02. Until MCP has a token it fails closed: every tool call returns 503 |
| Audit envelope table | `IgmTurnEnvelope_CL` is an `azapi` resource; a column change in `envelope_columns` must also change the DCR stream, `kql/turn_envelopes.kql` and `backend/audit_envelope/schema/envelope.schema.json` (Phase 8.3 checks they match) |
| Curator job | Created with `:latest`; `make rollout` runs `az containerapp job update --image` for it too. A run with no image in ACR fails and is retried once |
| New container app settings | `KILL_SWITCH_STATE_URL`, `KILL_SWITCH_TOKEN_SCOPE` (all four apps) and `AGENT_ROLE = mcp` create new revisions; roll out images that contain `igm_kill_switch` (`make acr-build rollout`), since old images ignore the settings |

**History (applied 2026-11-01, kept for reference):** the secretless change planned **14 to add, 14 to change, 46 to destroy**. The 46 destroys were expected: the three tool APIs (`search`, `key_vault`, `storage`) with their policies, releases and 18 pass-through operations, the four subscriptions (3 tool + shared), five named values (`search-endpoint`, `key-vault-url`, `storage-docs-endpoint`, and the unused `content-safety-endpoint` / `content-safety-key`) and ten role assignments (`agent_aoai` ×3, `mcp_aoai`, `agent_kv` ×3, `apim_search`, `apim_kv`, `apim_storage_docs`). `specialist_agent` was moved to `agent_role`, not recreated. New images had to be rolled out right after (old images called the removed APIs and used the user's token for `/openai`).

---

## After apply

1. **Build and push images** (no local Docker needed): `make acr-build` builds all four service
   images (from `backend/`) and the curator (`audit/turn-curator`, from
   `backend/audit_envelope/curator`) in ACR, tagged `latest` and the git short SHA. One by hand (quote `"${1}:latest"` in zsh: `"$1:latest"`
   applies zsh's `:l` modifier and pushes to the wrong repository):

   ```bash
   az acr build \
     --registry crigmpilot \
     --image "agents/supervisor:latest" \
     --file backend/agents/supervisor/Dockerfile \
     backend/
   # repeat for agents/hr (specialist_hr), agents/research (specialist_research),
   # mcp-server (backend/mcp_server/Dockerfile); the curator builds from its own folder:
   az acr build \
     --registry crigmpilot \
     --image "audit/turn-curator:latest" \
     backend/audit_envelope/curator
   ```

   Check `az acr repository show --name crigmpilot --image agents/supervisor:latest --query lastUpdateTime -o tsv` before rolling out.

2. **Roll out:** `make rollout` updates all four apps to `:latest` with a fresh revision suffix
   (`r<MMDDHHMM>`; the suffix forces a pull of the new `:latest`) and points the curator job at
   `audit/turn-curator:latest` (`az containerapp job update`; the next scheduled run uses it).
   One by hand:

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
7. **Smoke test:** `AGENT_TOKEN=$(az account get-access-token --resource api://igm-pilot-agents --query accessToken -o tsv) ./scripts/test.sh phase6`. Checks 6.15–6.25 query Log Analytics and Sentinel (need Log Analytics Reader and the `log-analytics` CLI extension); 6.12 expects 200 or 403 depending on whether `AGENT_TOKEN` carries the `Agent` role; 6.32–6.34 check app assignment, that only APIM can reach Azure OpenAI, and MCP's scoped roles with `az`; `APP_ONLY_TOKEN` enables 6.13 (normally Entra will not even issue one, `AADSTS501051`); `SENTINEL_DRILL=1` runs the 6.21 brute-force drill (creates a real Sentinel alert). `./scripts/test.sh phase7` runs the kill switch suite (state, manifest, enforcement, controller, the APIM policy files, every choke point); `./scripts/test.sh phase8` the audit envelope (KQL on live data, the module and curator deployed; `AUDIT_ENVELOPE_WAIT=1` waits about 30 minutes for a stored envelope, 8.11).
8. **Kill switch check:** `make kill-switch-status` (should list no kills). A live drill (`engage ... --verify`, then `release-all` and `verify --released`) is described in [`backend/kill_switch/README.md`](../backend/kill_switch/README.md); it really stops traffic.
9. **Audit envelope check:** after a chat turn, `IgmTurnTimeline("<X-Turn-Id>")` in Log Analytics shows it at once; `IgmTurnEnvelope | where TurnId == "<id>"` after the curator's next run past the 15-minute lag. Check job runs with `az containerapp job execution list -n caj-igmpilot-turn-curator -g rg-igm-architecture-design -o table`.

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
| 503 with `X-IGM-Kill-Switch: engaged` from APIM | A kill is engaged (global, agent `supervisor`, the model, or the calling agent) | `make kill-switch-status`; release with the CLI if approved. Not fixed by `terraform apply` (the value is ignored) |
| Every request fails (503 from the services, `kill_switch_blocked` with an "unavailable" reason; Sentinel "Kill switch failing closed") | A service cannot read `/governance/kill-switch` for 60 s: token error, APIM down, wrong `KILL_SWITCH_STATE_URL` | Check the app logs for the token/HTTP error; `az account get-access-token --resource api://igm-pilot-agents` and `curl -H "Authorization: Bearer …" <gateway>/governance/kill-switch` should return the JSON |
| MCP token error `invalid_scope` / AADSTS for `api://igm-pilot-agents/.default`; all tools 503 | MCP MI has no app role on the agents app (assignment required) | `mcp_kill_switch_reader` must exist; apply, then restart MCP (`make rollout`) so it gets a fresh token |
| `Request_BadRequest: Permission being assigned was not found on application` on apply | A default-access (`00000000-…`) assignment for a service principal on an app that declares roles | Assign an app role instead (as `mcp_kill_switch_reader` does) |
| APIM 500 / generic `Request failed` on every API call after editing the state by hand | `kill-switch-state` is not valid base64 JSON; the fragment throws (fail closed) | Write the state only with `python -m igm_kill_switch`; `release-all` rewrites a valid state |
| `IgmTurnEnvelope` empty or stale | Curator job failing (image missing, role propagation) or the lag not passed yet | `az containerapp job execution list -n caj-<prefix>-turn-curator …`; job logs in `ContainerAppConsoleLogs_CL`; check `curator_query` / `curator_ingest` / `curator_pull`; use `IgmTurnTimeline` meanwhile |
| Logs Ingestion 403 from the curator | `Monitoring Metrics Publisher` on the DCR still propagating, or the DCR was recreated (new immutable ID) | Wait, or re-apply so `DCR_IMMUTABLE_ID` and the role match the current DCR |
| No `X-Turn-Id` in APIM request records | Header logging is on `backend_request` only, after `agent.xml` set it; only `/supervisor` sets the headers | Look at the backend request part of the `/supervisor` telemetry. `/openai` requests do not carry turn headers (the agents' LLM client does not send them); they join the turn through the W3C trace ID (`OperationId`) |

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
| Kill switch, APIM | Only global, agent `supervisor` (on `/supervisor`), model and calling agent (on `/openai`) are checked in APIM; no policy sets `ksRoute` | Route kills and kills of `hr` / `research` / `mcp` traffic that does not pass APIM are enforced in the services, up to `KILL_SWITCH_REFRESH_SECONDS` (5 s) late |
| Kill switch, services | Fail closed after 60 s without a readable state | An APIM or Entra outage stops the agents as if globally killed (by design) |
| Kill switch, state | Plain (non-secret) named value; any assigned principal can read it through `/governance` | Reveals engaged scopes and incident IDs to anyone with a token for the agents app; writes need ARM rights on APIM, audited in the Activity Log but not alerted by Azure Monitor |
| Kill switch, triggering | Manual (CLI) | Sentinel detects and records kills; nothing engages one automatically |
| Audit envelope | Curated 15+ minutes after a turn; window correlation for platform data | Not real time (use `IgmTurnTimeline`); concurrent turns share window-correlated platform logs and metrics; the Logs Ingestion API accepts `TimeGenerated` only up to 2 days back |
| Audit envelope, cost | Extra ingestion: per-app metrics, OpenAI `RequestResponse`, the envelope table (90 days interactive, 365 total) | More Log Analytics / Sentinel GB; the envelope repeats data already in the source tables |
