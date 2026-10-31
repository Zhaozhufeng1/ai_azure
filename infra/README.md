# Infrastructure (Terraform)

Provisions the **IGM Pilot** environment on Azure. Resources are deployed into an **existing resource
group** where the operator is **Owner**, so managed-identity role assignments can be created
in-scope.

---

## Architecture Overview

```
Browser (SPA; MSAL sign-in → Entra token for api://igm-pilot-agents)
   │  HTTPS
   ▼
Azure Front Door (Standard) + WAF (built-in OWASP rules, Prevention)
   ├── /supervisor/* ──► APIM
   └── /*            ──► Storage static website (the SPA)

APIM (Consumption; outside the VNet, uses backends' public endpoints)
   ├── /supervisor/*  token-only (no subscription key)
   │                  validate-jwt → X-User-Id (oid) + X-Gateway-Authorization (APIM MI)
   │                  ──► Supervisor
   ├── /openai/*      subscription key + validate-jwt → APIM MI ──► Azure OpenAI
   ├── /search/*      subscription key → APIM MI ──► AI Search
   ├── /secrets/*     subscription key → APIM MI ──► Key Vault
   └── /storage/*     subscription key → APIM MI ──► Blob Storage (docs)

Container Apps environment (VNet-injected)
   Supervisor (external ingress)
      │  requires APIM's gateway token + a delegated user token on /a2a/tasks
      │  LLM routing/aggregation via APIM /openai/*
      │  delegation policy → OBO: user token → MCP token (federated MI, no secret)
      │  publish one task per specialist: MCP token sealed with that specialist's
      │  Key Vault key + W3C traceparent (the user's own token is never published)
      ▼
   Service Bus topic agent-tasks (Standard, public endpoint, RBAC per identity)
      ├── sub: hr                  (target = 'hr')           ──► HR specialist
      ├── sub: research            (target = 'research')     ──► Research specialist
      └── sub: supervisor-replies  (message_type = 'reply')  ──► Supervisor
      ▼
   HR / Research specialists (internal ingress)
      │  drop tasks older than TASK_MAX_AGE_SECONDS; unseal with own Key Vault key
      │  verify the MCP token (delegated); caller identity and groups come from it
      │  delegation policy checked again; MCP called with that token
      │  LLM via APIM /openai/* with the specialist's own MI token (Agent app role)
      ▼
   MCP server (internal ingress; accepts only MCP-audience tokens)
      ├── ai_search    ──► APIM /search/*  (filtered by the caller's group_ids)
      ├── key_vault    ──► APIM /secrets/*
      ├── storage_docs ──► APIM /storage/* (filtered by the caller's group_ids)
      └── web_search   ──► Web search API (internet)

Content Safety: supervisor, specialists and MCP call it directly with their managed
identities; moderation fails closed if authentication fails.
```

### Module Dependency Graph

```
core ──────┬──► apim ─────────┬──► waf
           ├──► network       ├──► container_apps
           ├──► container_apps│
           ├──► monitoring    │
           └──► cost          │
ai, search ────► apim, network, identity, container_apps
messaging ─────► container_apps, identity
container_apps ◄──► identity   (MI principal IDs ──►; app client IDs, MCP scope ◄──)
apim ◄─────────► identity      (APIM principal ID ──►; agents app client ID ◄──)
waf ───────────► identity      (Front Door URL for SPA redirect URIs)
```

Terraform resolves these cross-references per resource, so the two-way module links do not form cycles.

### Identity & Token Flow

```
 1. SPA signs the user in (MSAL) and gets a delegated token
    aud = agents app (api://igm-pilot-agents / its client ID), scp = agent_access,
    with the user's oid and security-group IDs (groups claim).
 2. SPA → Front Door → APIM /supervisor/a2a/tasks with Authorization: Bearer <user token>.
 3. APIM validate-jwt (issuer, audience, expiry). Sets X-User-Id from oid and adds
    X-Gateway-Authorization: Bearer <APIM managed identity token> (Gateway app role).
 4. Supervisor accepts the request only with both tokens: the gateway token must carry
    the Gateway role; the Authorization token must be a delegated user token.
    Identity comes from the token, never from the request body.
 5. Supervisor checks the delegation policy and exchanges the user token (OBO) for an
    MCP token; its managed identity signs in as the agents app through a federated
    identity credential. A failed exchange is an error. For each specialist it seals
    the MCP token (AES-256-GCM; the AES key wrapped with that specialist's Key Vault
    RSA key) and publishes it with the traceparent (one end-to-end trace in App
    Insights). The user's agents token is never published.
 6. Specialist drops tasks older than TASK_MAX_AGE_SECONDS, unseals the token with its
    own key, verifies it (MCP audience, delegated), replaces caller identity with its
    claims and re-checks the delegation policy. Rejected tasks get an Unauthorized
    reply and are dead-lettered (the token stays sealed there).
 7. Specialist calls MCP with that token, and APIM /openai/* with its own managed
    identity token (Agent app role), not a user token.
 8. MCP validates the MCP-audience token and filters search/storage results by the
    groups claim in that token. Group values in request bodies are ignored.
```

---

## Modules

### `core` — Foundational Services

**Purpose:** Provision shared platform services that all other modules depend on.

| Resource | Purpose | Consumed By |
|---|---|---|
| **Log Analytics Workspace** | Central log aggregation. Destination for all diagnostic settings and Sentinel SIEM. | `monitoring`, `network`, `waf` |
| **Application Insights** | APM for agents and APIM. Tracks requests, traces, metrics. | `apim`, `container_apps`, `monitoring` |
| **Key Vault** | Secrets management with RBAC authorization. Stores API keys, connection strings. | `network` (PE), `identity` (RBAC), `monitoring` |
| **Storage Account (docs)** | Blob storage for HR sample documents. Ingestion source for AI Search indexing. | `network` (PE), `identity` (RBAC), `monitoring` |
| **Storage Account (frontend)** | Static website hosting for the chatbot SPA. | `monitoring` |
| **Container Registry (ACR)** | Stores container images for agents, MCP server, and frontend. Premium SKU enables private endpoints. | `network` (PE), `identity` (RBAC), `monitoring` |
| **Content Safety** | Azure AI Content Safety (F0 free tier) for prompt and response moderation. | `container_apps` (endpoint), `identity` (RBAC for agents + MCP), `apim` (named values) |

**How it works with other modules:** This is the foundation module. Every other module consumes at least one output from `core`. The module outputs IDs, endpoints, and connection strings that are passed as inputs to `apim`, `network`, `container_apps`, `identity`, `monitoring`, and `cost`.

---

### `search` — AI Search

**Purpose:** Provide a managed search service for document retrieval by the MCP server.

| Resource | Purpose | Consumed By |
|---|---|---|
| **Search Service** | Basic SKU with RBAC data plane auth. Hosts HR document index. | `network` (PE), `identity` (RBAC), `container_apps` (endpoint), `monitoring` |

**How it works with other modules:**
- `network` creates a private endpoint for the search service so all traffic stays within the VNet.
- `identity` assigns APIM's managed identity the `Search Index Data Reader` role; the MCP server queries through APIM `/search/*`.
- `container_apps` passes the search endpoint and index name to the MCP server as environment variables.
- `monitoring` sends search operation logs to Log Analytics.

**Data flow:** MCP Server → APIM (`/search/*`, APIM managed identity) → AI Search. Queries filter on `group_ids` using the groups in the caller's token. APIM Consumption is outside the VNet, so this hop uses the search service's public endpoint; the private endpoint serves callers inside the VNet.

---

### `ai` — Azure OpenAI (AI Foundry)

**Purpose:** Provision and deploy Azure OpenAI models for agent LLM calls and embeddings.

| Resource | Purpose | Consumed By |
|---|---|---|
| **Cognitive Account (OpenAI)** | S0 SKU with custom subdomain. Hosts all model deployments. | `apim` (backend), `network` (PE), `identity` (RBAC), `monitoring` |
| **Chat Deployment** | GPT model (e.g. `gpt-5-mini`). GlobalStandard scale for multi-region routing. | `container_apps` (deployment name env var) |
| **Embedding Deployment** | Text embedding model (e.g. `text-embedding-3-small`). Standard scale. | `container_apps` (deployment name env var) |

**How it works with other modules:**
- `apim` creates the `/openai/*` API facade that proxies all requests to AOAI. Agents never call AOAI directly.
- `network` creates a private endpoint so AOAI is accessed over the Microsoft backbone.
- `identity` assigns the `Cognitive Services OpenAI User` role to APIM's system MI (used by the `/openai/*` policy) and to the agent and MCP MIs.
- `container_apps` passes deployment names as env vars so agents know which model to request.
- `monitoring` sends AOAI audit logs to Log Analytics.

**Data flow:** Agent → APIM (`/openai/*`) → subscription key + JWT validation → APIM managed identity → Azure OpenAI. Agents never call AOAI directly. APIM Consumption reaches AOAI over its public endpoint, not the private endpoint.

---

### `apim` — API Management (Governance Gateway)

**Purpose:** Act as the single security boundary and routing layer for all external and internal API traffic.

| Resource | Purpose | Consumed By |
|---|---|---|
| **APIM Instance** | Consumption SKU (serverless, pay-per-call). System-assigned managed identity. | `waf` (origin), `monitoring` |
| **Supervisor API** | `/supervisor/*` → supervisor container app. Token-only (`subscription_required = false`): browsers cannot keep a subscription key secret. | Frontend (via Front Door) |
| **AOAI API** | `/openai/*` → Azure OpenAI. | Supervisor, specialists, ingestion |
| **Search API** | `/search/*` → AI Search. | MCP server |
| **Key Vault API** | `/secrets/*` → Key Vault. | MCP server |
| **Storage API** | `/storage/*` → Blob Storage (docs). | MCP server |
| **Operations** | One `/*` wildcard operation per HTTP verb on every API. The gateway does not match `method = "*"`, and an API without operations returns 404 for every request. | All APIs |
| **Subscriptions** | `Shared agents subscription` (all APIs) injected into the agents and MCP as `APIM_SUBSCRIPTION_KEY`; one per tool API. All created `active` (the provider default `submitted` is rejected by the gateway). | Agents, MCP server |
| **Named Values** | `tenant-id`, `agents-app-client-id` (v2 token audience), `content-safety-endpoint`, `content-safety-key`, backend URLs. | APIM policies |
| **Logger + Diagnostic** | Sends APIM gateway logs to Application Insights. | `monitoring` |

**Policies:**

- **`global.xml`** (all APIs, through `<base />`): outbound, removes response headers that reveal the backend (`Server`, `X-Powered-By`, `x-ms-region`, `x-ms-client-request-id`, `apim-request-id`, …). On error, replaces APIM's error text (for example why JWT validation failed) with `{"error": "...", "requestId": "..."}`, keeping the status code; `WWW-Authenticate` is reduced to `Bearer`. Details stay in Application Insights.
- **`aoai.xml.tpl`:** Validates the Entra ID JWT (audience `api://igm-pilot-agents` or the agents app client ID, which v2 tokens carry) and accepts user tokens (`scp`) or app-only tokens with the `Agent` role (specialists' managed identities); other app tokens get 403. It then applies `rate-limit` (`aoai_rate_limit_calls` per `aoai_rate_limit_period` seconds, default 600/60s; returns 429 with `Retry-After`), then authenticates to AOAI with APIM's system-assigned managed identity. The limit counts per subscription key, and all agents share one key, so it is a system-wide ceiling.
- **`agent.xml`** (supervisor API): validates the user's JWT (same audiences), sets `X-User-Id` from the token's `oid` (the supervisor's per-user rate limiter keys on it), and adds `X-Gateway-Authorization` with APIM's managed identity token for the agents API. The supervisor requires that token (`Gateway` app role), so its public ingress cannot be used to bypass APIM. Client-supplied values of both headers are overwritten.
- **`mi_auth.tpl`:** Template for MCP tool backends. Authenticates to the backend service via APIM's system-assigned managed identity. Used by search, key_vault, and storage.

> **TLS:** every API accepts HTTPS only (`protocols = ["https"]`) and every backend URL is `https://`. The APIM `security` block explicitly disables SSL 3.0, TLS 1.0 and TLS 1.1 on both the frontend (client → APIM) and backend (APIM → service) sides, so only TLS 1.2+ is negotiated. Cipher suites are platform-managed in the Consumption SKU.

> **Note:** The backend APIs (`/openai`, `/search`, `/secrets`, `/storage`) require a subscription key (`Ocp-Apim-Subscription-Key`); `/openai` also requires the user's JWT. The user-facing `/supervisor` API requires only the JWT.

**How it works with other modules:**
- `waf` uses the APIM gateway URL as the origin for `/supervisor/*`; everything else goes to the static website.
- `container_apps` receives the APIM gateway URL as `APIM_BASE_URL` (AOAI and tool calls) and the shared subscription key. Specialists call MCP directly over internal ingress (`MCP_SERVER_URL`), not through APIM.
- `identity` provides the agents app client ID (named value for JWT audiences) and assigns APIM's managed identity the `Gateway` app role plus backend data roles.
- `monitoring` monitors APIM metrics (5xx, 4xx, latency) and sends gateway logs to Log Analytics.

**Data flow:** User traffic: Front Door → APIM `/supervisor/*` → supervisor. Outbound traffic: agents → APIM `/openai/*`; MCP → APIM `/search`, `/secrets`, `/storage`. Agent-to-agent traffic (Service Bus) and specialist → MCP (internal ingress, OBO token) do not pass through APIM; they are governed by token checks and the delegation policy in code.

**Limitations:**
- Consumption SKU: no zone redundancy, no VNet integration (backends are reached over public endpoints; the supervisor needs external ingress), no static outbound IP, 60s timeout.
- `rate-limit-by-key` and `quota-by-key` are not supported in Consumption SKU, so APIM cannot limit per user. `/openai` uses `rate-limit` (per subscription key); per-user limits are enforced by the supervisor on `X-User-Id`.

---

### `messaging` — Service Bus (Async Agent Communication)

**Purpose:** Provide asynchronous message brokering for agent task orchestration using topics and subscriptions with SQL filters.

| Resource | Purpose | Consumed By |
|---|---|---|
| **Service Bus Namespace** | Standard SKU. Hosts topic for agent task messages. | `identity` (RBAC), `container_apps` (env vars) |
| **Topic (agent-tasks)** | Central message bus for all agent communication. Supports sessions for request/reply correlation. | Agents (publish/consume) |
| **Subscription (hr)** | Receives messages with `target = 'hr'`. Session-enabled. | HR Specialist agent |
| **Subscription (research)** | Receives messages with `target = 'research'`. Session-enabled. | Research Specialist agent |
| **Subscription (supervisor-replies)** | Receives messages with `message_type = 'reply'`. Session-enabled. | Supervisor agent |

Subscriptions have a 5-minute message TTL and a 3-attempt delivery limit, and no `auto_delete_on_idle` (it would delete the subscription itself while the scale-to-zero agents are idle). There is no SAS authorization rule or connection string: agents authenticate with their managed identities.

**How it works with other modules:**
- `container_apps` receives the fully qualified namespace and topic name as environment variables (`SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE`, `SERVICE_BUS_TOPIC_NAME`).
- `identity` gives each agent least-privilege data roles: `Azure Service Bus Data Sender` on the topic and `Azure Service Bus Data Receiver` on its own subscription only. The MCP server has no Service Bus access.

**Data flow:** Supervisor checks the delegation policy, exchanges the user token for an MCP token and publishes tasks with it sealed per specialist → Service Bus topic → SQL filter routes to the subscription → specialist unseals and verifies the token, re-checks the policy and processes → specialist publishes a reply → supervisor collects it from its session. Each message carries the W3C `traceparent`, so a request appears as one trace in App Insights.

> **Note:** Service Bus uses **Standard SKU**, which does not support private endpoints (Premium SKU required). Agents connect over the public endpoint using managed identity (RBAC) authentication. This is acceptable for the pilot — upgrade to Premium SKU if private connectivity is required.

### `network` — Virtual Network & Private Connectivity

**Purpose:** Isolate all PaaS resources within a private VNet with private endpoints and DNS resolution.

| Resource | Purpose | Consumed By |
|---|---|---|
| **Virtual Network** | `/16` address space (`10.0.0.0/16`). Foundation for all private connectivity. | `container_apps` (VNet injection) |
| **Subnet (Private Endpoints)** | `/24` subnet (`10.0.1.0/24`) hosting all private endpoints. | All PE resources |
| **Subnet (ACA)** | `/23` subnet (`10.0.2.0/23`) delegated to `Microsoft.App/environments`. | `container_apps` |
| **NSGs** | One per subnet with flow logs (VNet flow logs pending provider upgrade). | Security boundary |
| **Private DNS Zones** | 4 zones: `blob.core.windows.net`, `cognitiveservices.azure.com`, `search.windows.net`, `vaultcore.azure.net`, `azurecr.io`. | DNS resolution within VNet |
| **Private Endpoints** | 5 endpoints: AOAI, Search, Key Vault, Storage (docs), ACR. | Resource-specific private access |

**How it works with other modules:**
- `core` provides resource IDs for the private endpoints (AOAI, Search, KV, Storage, ACR).
- `container_apps` receives the ACA subnet ID for VNet injection and the VNet ID.
- `monitoring` receives the VNet ID (not currently used but available for future NSG diagnostics).

**Data flow:** Callers inside the VNet (the container apps) resolve PaaS resources to their private endpoints through the linked private DNS zones. APIM Consumption is outside the VNet, so traffic it proxies (AOAI, Search, Key Vault, Storage) uses the services' public endpoints, which therefore keep public network access enabled. Moving APIM to Standard v2 with VNet integration would route that traffic through the private endpoints.

> **Note:** Service Bus (`sb-igmpilot`) uses **Standard SKU**, which does not support private endpoints (Premium SKU required). Agents connect to Service Bus over the public endpoint using managed identity (RBAC) authentication with sender/receiver roles. This is acceptable for the pilot — upgrade to Premium SKU if private connectivity is required.

**Limitation:** ACA subnet delegation means NSG rules are partially managed by the ACA platform. VNet flow logs are pending provider upgrade to azurerm >= 4.0.

---

### `container_apps` — Agent Runtime

**Purpose:** Host the agent containers (supervisor, specialists, MCP) in a serverless, VNet-injected environment.

| Resource | Purpose | Consumed By |
|---|---|---|
| **ACA Environment** | Serverless container runtime with VNet injection. | `monitoring` |
| **Supervisor Agent** | Orchestrator agent. Routes requests to specialists. External ingress so APIM (Consumption, outside the VNet) can reach it; `/a2a/tasks` also requires APIM's managed identity token (`REQUIRE_GATEWAY_TOKEN=true`), so it cannot be called around APIM. | Supervisor API (via APIM) |
| **Research Specialist** | Domain agent for research tasks. Internal ingress. | Supervisor (via Service Bus) |
| **HR Specialist** | Domain agent for HR tasks. Internal ingress. | Supervisor (via Service Bus) |
| **MCP Server** | Tool execution server. Internal ingress; accepts only MCP-audience (OBO) tokens. | Specialists (direct, `https://ca-{prefix}-mcp.internal.{domain}`) |
| **User-Assigned Identities** | One per agent (supervisor, research, hr) + one for MCP = 4 total. | `identity` (RBAC assignments) |

**Environment Variables per Agent:**

| Variable | Source | Purpose |
|---|---|---|
| `AGENT_ROLE` | Hardcoded per agent | Identifies agent type (supervisor, research, hr) |
| `APIM_BASE_URL` | `module.apim.gateway_url` | Base URL for AOAI calls through APIM |
| `MCP_SERVER_URL` | Internal ACA DNS (`https://ca-{name_prefix}-mcp.internal.{domain}`) | MCP tool server (direct, not via APIM) |
| `AZURE_CLIENT_ID` | Per-agent managed identity | Used by Azure SDK for managed identity auth |
| `AZURE_TENANT_ID` | `data.azurerm_client_config.current.tenant_id` | Tenant for managed identity auth |
| `API_AUDIENCE` | `api://igm-pilot-agents` (MCP: `api://igm-pilot-mcp`) | Accepted JWT audience (v1 form) |
| `API_CLIENT_ID` | Agents app client ID (MCP: MCP app client ID) | Accepted JWT audience (v2 tokens carry the client ID) |
| `AGENTS_APP_CLIENT_ID` | Agents app client ID | OBO client; the MI signs in as this app via a federated credential |
| `MCP_API_SCOPE` | `api://igm-pilot-mcp/tool_access` | OBO target scope for MCP calls |
| `MCP_API_AUDIENCE` / `MCP_API_CLIENT_ID` | MCP app ID URI / client ID | Specialists verify the MCP token in each bus task against these |
| `TASK_TOKEN_KEYS` | `module.identity.task_token_keys` | JSON map specialist → Key Vault key ID for sealing task tokens |
| `DELEGATION_POLICY` | `var.delegation_policy` | Which groups may use which specialist |
| `REQUIRE_GATEWAY_TOKEN` | `true` for the supervisor only | Require APIM's gateway token on `/a2a/tasks` |
| `GATEWAY_APP_ROLE` | `Gateway` | App role the gateway token must carry |
| `APIM_SUBSCRIPTION_KEY` | Shared APIM subscription (all APIs) | Key for APIM backend APIs |
| `CONTENT_SAFETY_ENDPOINT` | `module.core` | Content Safety (managed identity auth) |
| `AOAI_CHAT_DEPLOYMENT` | `var.aoai_chat_model` | Chat model deployment name |
| `AOAI_EMBEDDING_DEPLOYMENT` | `var.aoai_embedding_model` | Embedding model deployment name |
| `AOAI_API_VERSION` | `var.aoai_api_version` | API version for AOAI calls |
| `SPECIALIST_RESEARCH_URL` | Computed from ACA domain | Legacy HTTP A2A URL (delegation uses Service Bus) |
| `SPECIALIST_HR_URL` | Computed from ACA domain | Legacy HTTP A2A URL (delegation uses Service Bus) |
| `SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE` | `module.messaging.servicebus_fully_qualified_namespace` | Service Bus endpoint for async messaging |
| `SERVICE_BUS_TOPIC_NAME` | `module.messaging.servicebus_topic_name` | Topic name for agent task messages |
| `APP_INSIGHTS_CONNECTION_STRING` | `module.core.app_insights_connection_string` | Telemetry export |

**How it works with other modules:**
- `apim` routes `/supervisor/*` traffic to the supervisor agent. Agents call AOAI back through APIM; MCP calls Search, Key Vault and Storage through APIM.
- `network` provides the ACA subnet for VNet injection and the VNet ID.
- `identity` receives the managed identity principal IDs and assigns Azure RBAC roles.
- `monitoring` monitors the ACA environment and receives agent telemetry via App Insights.
- `search` provides the search endpoint for the MCP server.
- `ai` provides deployment names for AOAI model selection.

**Data flow:**
```
APIM /supervisor/* → Supervisor ──► Service Bus (topic: agent-tasks)
                                      ├──► Research Specialist (sub: research) ─┐
                                      ├──► HR Specialist (sub: hr) ─────────────┤
                                      └──► Supervisor (sub: supervisor-replies) │
                                                                                │
        MCP Server (internal, OBO token) ◄──────────────────────────────────────┘
           ├──► APIM /search/*  → AI Search
           ├──► APIM /secrets/* → Key Vault
           ├──► APIM /storage/* → Blob Storage
           └──► Web Search API (external)
```

**Limitations:**
- The supervisor has external ingress (APIM Consumption cannot reach internal apps). It rejects `/a2a/tasks` calls without APIM's gateway token; `/healthz` and the agent card stay open.
- Max 3 replicas per agent (configurable via `max_replicas`).
- No persistent storage — agents are stateless.

---

### `identity` — Entra ID & RBAC

**Purpose:** Manage identity and access control — app registrations, API scopes, federated credentials, and Azure RBAC assignments.

| Resource | Purpose | Consumed By |
|---|---|---|
| **App Registration (agents)** | Shared API registration for supervisor, research and hr (`api://igm-pilot-agents`). v2 tokens, `groups` claim (security groups). | Frontend tokens, APIM + agent JWT validation |
| **App Registration (frontend)** | Chatbot SPA. SPA redirect URIs: `frontend_redirect_uris` plus the Front Door and static-site URLs. | Frontend (MSAL) |
| **App Registration (mcp)** | MCP tool server API (`api://igm-pilot-mcp`). v2 tokens, `groups` claim. | MCP JWT validation (OBO target) |
| **Service Principals** | One per app registration; required for sign-in and token issuance in the tenant. | Entra |
| **API Scopes** | `agent_access` (agents app), `tool_access` (MCP app). | Frontend, specialists (OBO) |
| **Pre-Authorized Apps** | Frontend → `agent_access`; agents app → `tool_access` (no consent prompts). | Frontend, specialists |
| **App Role `Gateway`** | On the agents app, assigned only to APIM's managed identity. The supervisor requires a token with this role on `/a2a/tasks`. | APIM → supervisor |
| **App Role `Agent`** | On the agents app, assigned to the hr and research managed identities. APIM `/openai` accepts app-only tokens only with this role. | Specialists → APIM |
| **Federated Identity Credentials** | All three agent managed identities sign in as the agents app (OBO client) with no secret. The supervisor uses it before publishing bus tasks; specialists on their HTTP A2A endpoints. | Supervisor, specialists (OBO to MCP) |
| **Task token keys** | Key Vault RSA-3072 keys `task-token-hr` / `task-token-research` (wrap/unwrap only), passed to agents as `TASK_TOKEN_KEYS`. | Sealing MCP tokens in bus tasks |
| **RBAC Assignments** | See below. | Resource-level access |

**RBAC Assignments Detail:**

| Identity | Role | Scope |
|---|---|---|
| Agent MIs (×3) | Cognitive Services OpenAI User | AOAI account |
| Agent MIs (×3) | Azure Service Bus Data Sender | `agent-tasks` topic |
| Agent MIs (×3) | Azure Service Bus Data Receiver | Own subscription only (`supervisor-replies`, `hr`, `research`) |
| Agent MIs (×3) | Cognitive Services User | Content Safety |
| Agent MIs (×3) | Key Vault Secrets User | Key Vault |
| Agent MIs (×3) | AcrPull | ACR |
| Supervisor MI | Key Vault Crypto Service Encryption User | Each `task-token-*` key (wrap) |
| hr / research MI | Key Vault Crypto Service Encryption User | Own `task-token-*` key only (unwrap) |
| hr / research MI | `Agent` app role (Entra) | Agents app |
| Deployer (current user) | Key Vault Crypto Officer | Key Vault (creates the task token keys) |
| MCP MI | Cognitive Services OpenAI User | AOAI account |
| MCP MI | Cognitive Services User | Content Safety |
| MCP MI | AcrPull | ACR |
| APIM MI | Cognitive Services OpenAI User | AOAI account (`/openai/*` policy) |
| APIM MI | Search Index Data Reader | Search service |
| APIM MI | Key Vault Secrets User | Key Vault |
| APIM MI | Storage Blob Data Reader | Storage (docs) |
| APIM MI | `Gateway` app role (Entra) | Agents app |
| Current user (ingestion) | Storage Blob Data Reader | Storage (docs) |
| Current user (frontend deploy) | Storage Blob Data Contributor | Storage (frontend `$web`, for `make deploy-frontend`) |

**Identity Model:** The three agents share one API registration; MCP has its own so it only accepts tokens minted for it (OBO). Authorization happens in layers: the delegation policy (which groups may use which specialist), document ACLs (`group_ids` filters in Search and Storage, using the groups claim of the token MCP receives), and per-identity Azure RBAC.

**How it works with other modules:**
- `container_apps` provides the managed identity principal IDs (role assignments, federated credentials) and receives the app client IDs and MCP scope as env vars.
- `apim` receives the agents app client ID (JWT audience named value); APIM's principal ID is granted the `Gateway` role and backend data roles.
- `waf` and `core` provide the Front Door and static-site URLs for the SPA redirect URIs.
- `ai`, `search`, `core`, `messaging` provide resource IDs for RBAC scopes.

**Data flow:** See [Identity & Token Flow](#identity--token-flow).

**Limitations:**
- Users in more than 200 groups receive a groups-overage claim instead of a list; they are treated as having no groups (group checks fail closed).
- Creating service principals, app roles and app role assignments needs Entra permissions beyond resource-group Owner (e.g. Application Administrator, and admin rights for the `Gateway` role assignment).

---

### `waf` — Azure Front Door & Web Application Firewall

**Purpose:** Provide global edge delivery, SSL termination, and WAF protection for all external traffic.

| Resource | Purpose | Consumed By |
|---|---|---|
| **Front Door Profile** | Standard SKU. Global anycast network for low-latency delivery. | `monitoring` |
| **Front Door Endpoint** | Global endpoint (`*.z01.azurefd.net`). Entry point for all traffic. | External DNS |
| **Origin Groups + Origins** | `apim` (APIM gateway) and `web` (storage static website). Health probes HEAD /, 120s interval; HTTPS with certificate name check. | Routing |
| **Route `default`** | `/supervisor/*` → APIM. HTTP→HTTPS redirect. | SPA API calls |
| **Route `web`** | `/*` → static website (the SPA). The more specific `/supervisor/*` wins, so the SPA and its API share one origin (no CORS). | Browser |
| **WAF Policy** | Standard SKU. Prevention mode. Built-in OWASP rules (SQLi, XSS, etc.). | Security |
| **Security Policy** | Associates WAF policy with Front Door endpoint for `/*`. | Security |
| **Diagnostic Setting** | Sends Front Door access logs + WAF logs to Log Analytics. | `monitoring` |

**How it works with other modules:**
- `apim` provides the gateway URL (origin for `/supervisor/*`); `core` provides the static website host (origin for `/*`).
- `identity` adds the Front Door URL to the SPA redirect URIs.
- `monitoring` receives the Front Door profile ID for metric alerts and uses the diagnostic setting for log analysis.

**Data flow:** Internet → Front Door (global edge) → WAF inspection (OWASP rules) → `/supervisor/*` to APIM, everything else to the static website. Front Door is the intended entry point, but the APIM gateway and static website hostnames are also publicly reachable; the supervisor itself only accepts requests carrying APIM's gateway token.

**Limitations:**
- Standard SKU: no custom managed rule sets, no bot manager, no private link origin support.
- Built-in OWASP rules only (Microsoft_DefaultRuleSet_2.1 enabled by default).
- No WAF rate limiting at Standard SKU.

---

### `monitoring` — Observability & Security

**Purpose:** Centralized monitoring, alerting, and SIEM for the entire platform.

| Resource | Purpose | Depends On |
|---|---|---|
| **Action Group** | Email notifications for all metric alerts. | — |
| **Metric Alerts (9)** | APIM 5xx/4xx/latency, ACA CPU, KV throttling, Storage availability (×2), WAF blocked/rate-limited. | `apim`, `container_apps`, `core`, `waf` |
| **Diagnostic Settings (9)** | KV, Storage (×2), ACR, APIM, AOAI, Search, Content Safety, ACA → Log Analytics. | `core`, `ai`, `search`, `apim`, `container_apps` |
| **Sentinel** | SIEM enabled on Log Analytics workspace. | `core` (Log Analytics) |
| **Sentinel Analytics Rules (2)** | APIM brute force detection, WAF blocked spike detection. | Sentinel onboarding |
| **Saved Searches (9)** | Agent traces, token usage, WAF activity, Front Door traffic, APIM errors/latency/traffic/auth failures. | `core` (Log Analytics) |

**Metric Alerts Detail:**

| Alert | Metric | Threshold | Severity |
|---|---|---|---|
| APIM 5xx | `Requests` (dimension: 5xx) | > 10 in 15min | 2 (Error) |
| APIM 4xx | `Requests` (dimension: 4xx) | > 50 in 15min | 3 (Warning) |
| APIM Latency | `BackendDuration` avg | > 5000ms | 2 (Error) |
| ACA CPU | `IngressCpuPercentage` avg | > 80% | 3 (Warning) |
| KV Throttling | `ServiceApiResult` (dimension: Throttling) | > 0 | 2 (Error) |
| Storage Docs Availability | `Availability` avg | < 99.9% | 1 (Critical) |
| Storage Frontend Availability | `Availability` avg | < 99.9% | 1 (Critical) |
| WAF Blocked | `RequestCount` total | > 10000 | 2 (Error) |
| WAF Rate Limited | `RequestCount` total | > 5000 | 3 (Warning) |

**Diagnostic Settings Detail:**

| Resource | Log Categories | Metric Categories |
|---|---|---|
| Key Vault | `AuditEvent` | `AllMetrics` |
| Storage (docs) | — | `Transaction` |
| Storage (frontend) | — | `Transaction` |
| ACR | `ContainerRegistryRepositoryEvents`, `ContainerRegistryLoginEvents` | `AllMetrics` |
| APIM | `GatewayLogs` | `AllMetrics` |
| AOAI | `Audit` | `AllMetrics` |
| Search | `OperationLogs` | `AllMetrics` |
| Content Safety | `Audit` | `AllMetrics` |
| ACA Environment | `ContainerAppConsoleLogs` | `AllMetrics` |

**How it works with other modules:** This is the sink module — it consumes outputs from almost every other module to set up monitoring, diagnostics, and alerting. It does not produce outputs consumed by other modules.

**Limitations:**
- Sentinel is pay-per-GB ingested. At pilot scale ~$0.50/month, but costs scale with log volume.
- No availability web tests (geo-location IDs need verification for the region).
- AOAI token usage metric not available in S0 SKU.

---

### `cost` — Budget Management

**Purpose:** Set monthly spending limits and alert when thresholds are exceeded.

| Resource | Purpose |
|---|---|
| **Budget** | Monthly cost budget (default $500 USD) with email alerts at 50%, 90%, and 100% thresholds. |
| **Action Group** | Email notification group for budget alerts. |

**How it works with other modules:**
- `core` provides the resource group ID for scoping the budget.
- Alerts are sent to the email addresses defined in `cost_alert_emails` variable.

**Limitations:**
- Budget is scoped to the resource group level, not per-resource.
- Hardcoded `start_date` of `2026-11-01` — update to the current month before applying.

## Traffic Routing Summary

```
Internet
   │
   ▼
Azure Front Door (global edge, WAF: OWASP rules, Prevention mode)
   ├── /*            ──► Storage static website (SPA)
   └── /supervisor/* ──► APIM
                           │
                           ▼
APIM Gateway (Consumption; public endpoints of the backends)
   ├── /supervisor/* ──► ACA Supervisor (external ingress, gateway token required)
   │                       │
   │                       ├──► Service Bus (public endpoint, MI auth)
   │                       │      Topic: agent-tasks
   │                       │      ├── Sub: hr ──► HR Specialist
   │                       │      ├── Sub: research ──► Research Specialist
   │                       │      └── Sub: supervisor-replies ──► Supervisor
   │                       │
   │                       └── Specialists ──► MCP Server (internal ingress, OBO token)
   │                                             ├──► APIM /search/*
   │                                             ├──► APIM /secrets/*
   │                                             ├──► APIM /storage/*
   │                                             └──► Web Search API (internet)
   │
   ├── /openai/*  ──► Azure OpenAI   (APIM MI)
   ├── /search/*  ──► AI Search      (APIM MI)
   ├── /secrets/* ──► Key Vault      (APIM MI)
   └── /storage/* ──► Blob Storage   (APIM MI)
```

APIM is the gateway for user traffic (`/supervisor`) and for outbound calls to Azure OpenAI and the tool backends. Internal traffic does not pass through APIM: supervisor → specialists goes over Service Bus, and specialists → MCP goes over internal ingress with an OBO token. Both are governed in code by token verification and the delegation policy. Content Safety is called directly by each service with its managed identity.

---

## Module Dependency Summary

```
core ──┬──► apim (App Insights, Content Safety, backend URLs)
       ├──► network (KV, Storage, ACR IDs for PEs)
       ├──► container_apps (App Insights, Content Safety endpoint, KV URL)
       ├──► identity (Storage, KV, ACR, Content Safety IDs for RBAC)
       ├──► waf (static website host as SPA origin)
       ├──► monitoring (resource IDs for diagnostics/alerts)
       └──► cost (resource group ID)

search ──┬──► network (PE), identity (RBAC), container_apps (endpoint), apim (backend)
ai ──────┬──► apim (AOAI endpoint), network (PE), identity (RBAC), container_apps (deployments)

apim ────┬──► waf (gateway URL as /supervisor/* origin)
         ├──► container_apps (gateway URL, shared subscription key)
         └──► identity (APIM principal ID: Gateway role, backend roles)

network ───► container_apps (subnet ID, VNet ID)

messaging ─┬──► container_apps (namespace, topic name)
           └──► identity (topic + subscription IDs for sender/receiver roles)

container_apps ───► identity (MI principal IDs: RBAC, federated credentials)
identity ─┬──► container_apps (agents/MCP app client IDs, MCP scope, Gateway role name)
          └──► apim (agents app client ID for JWT audiences)
waf ──────┬──► identity (Front Door URL for SPA redirect URIs)
          └──► monitoring (Front Door profile ID for alerts)
```

---

## Usage

```bash
terraform init
terraform plan \
  -var="subscription_id=<subscription-id>" -var="tenant_id=<tenant-id>" \
  -var="github_organization=<org>" -var="github_repository=<repo>"
terraform apply  # same -var flags (see tf-script.sh)
```

The account running `apply` needs Owner on the resource group plus Entra rights to create app registrations, service principals and app role assignments (the `Gateway` role on the agents app is assigned to APIM's managed identity).

### After apply

1. Build and push the agent and MCP images to ACR (`*_image` variables), then restart the container apps so they pull them.
2. Build and deploy the SPA: set `VITE_AAD_TENANT_ID`, `VITE_AAD_CLIENT_ID` (`frontend_app_id` output), `VITE_API_SCOPE` (`agent_access_scope` output) and `VITE_API_BASE_URL=/supervisor` in `frontend/.env`, then `make deploy-frontend`.
3. Create the search index and load documents: `make ingest`.
4. Add users to Entra security groups, and set `delegation_policy` if specialists should be limited to certain groups.
5. Run `./scripts/test.sh phase6` (set `AGENT_TOKEN` for the authenticated and APIM-bypass checks). Checks 6.15–6.20 query Log Analytics and Sentinel and need Log Analytics Reader plus the `log-analytics` CLI extension; set `SENTINEL_DRILL=1` to also run the 6.21 brute-force drill, which creates a real Sentinel alert.

---

## Notes

- **Remote state**: uncomment the `backend "azurerm"` block in `versions.tf` for CI.
- **APIM Consumption SKU** is used for the pilot; it is not zone-redundant, has no VNet integration (so the supervisor needs external ingress, protected by the gateway token), and lacks some policy features (rate-limit-by-key).
- The default `*_image` values point at the ACR (`crigmpilot.azurecr.io/...:latest`); push the images before the container apps can start.
- Storage account names must be globally unique; the `name_prefix` variable may need adjustment if the generated names are taken.
- **Defender for Cloud (Free tier)** is enabled by default at the subscription level for CSPM (security posture recommendations).
- **Sentinel** is enabled on the Log Analytics workspace with basic analytics rules. Cost is ~$0.50/month at pilot scale.

### Key Variables

| Variable | Default | Description |
|---|---|---|
| `subscription_id` | — (required) | Target Azure subscription ID |
| `tenant_id` | — (required) | Entra ID tenant ID |
| `location` | `eastus` | Azure region for all resources |
| `resource_group_name` | `rg-igm-architecture-design` | Existing resource group to deploy into |
| `name_prefix` | `igmpilot` | Short prefix used to name resources |
| `aoai_chat_model` | `gpt-5-mini` | Azure OpenAI chat model name to deploy |
| `aoai_embedding_model` | `text-embedding-3-small` | Azure OpenAI embedding model name to deploy |
| `aoai_api_version` | `2024-06-01` | Azure OpenAI API version used by agents |
| `search_index_name` | `hr-docs` | Azure AI Search index name for HR documents |
| `web_search_endpoint` | `https://api.bing.microsoft.com/v7.0/search` | Web search API endpoint (e.g. Bing Search v7) |
| `web_search_api_key` | `""` (sensitive) | Web search API subscription key |
| `supervisor_image` | `crigmpilot.azurecr.io/agents/supervisor:latest` | Container image for the supervisor agent |
| `research_image` | `crigmpilot.azurecr.io/agents/research:latest` | Container image for the research specialist |
| `hr_image` | `crigmpilot.azurecr.io/agents/hr:latest` | Container image for the HR specialist |
| `mcp_image` | `crigmpilot.azurecr.io/mcp-server:latest` | Container image for the MCP server |
| `frontend_redirect_uris` | `["http://localhost:5173", "http://localhost:3000"]` | Local-dev SPA redirect URIs (the Front Door and static-site URLs are added automatically) |
| `preauthorize_azure_cli` | `true` | Pre-authorizes the Azure CLI for the agents API scope, so `az account get-access-token --resource api://igm-pilot-agents` returns a user token (operators, Phase 6 `AGENT_TOKEN`). Any tenant user can already get this token via the frontend SPA; set `false` in production if not needed |
| `aoai_rate_limit_calls` / `aoai_rate_limit_period` | `600` / `60` | APIM `rate-limit` on `/openai`: max calls per period (seconds), shared by all agents |
| `delegation_policy` | `{"hr": [], "research": []}` | JSON map of specialist → Entra group object IDs allowed to use it (`[]` = any signed-in user; unlisted specialists are denied) |
| `cost_alert_emails` | `["zach.zhao@atos.net"]` | Email addresses for cost budget alerts |
| `monthly_budget_amount` | `500` | Monthly budget cap in USD |
| `github_organization` | `""` | GitHub org for workload identity federation |
| `github_repository` | `""` | GitHub repo for workload identity federation |

> **Note:** The root `content_safety_endpoint` and `content_safety_key` variables are unused: the `core` module provisions Content Safety and passes its endpoint to `container_apps` and `apim`. Agents and MCP authenticate with their managed identities (no key in their environment). The variables can be removed in a future cleanup.

> **Note:** The `cost` module's budget has a hardcoded `start_date` of `2026-11-01`. Update this to the current month before applying.

---

## Object-Level Access Control in AI Search

The infrastructure supports object-level security via **Entra ID identity propagation**. The implementation uses **group-based ACL** via the `group_ids` field:

### 1. Search Index Schema
Each document in the index includes a security field:
```json
{
  "name": "group_ids",
  "type": "Collection(Edm.String)",
  "filterable": true,
  "retrievable": true
}
```

### 2. Ingestion Pipeline
When indexing HR documents, populate `group_ids` with Entra group object IDs (or placeholder names like `hr-admins`, `people-managers`, `public`). Documents marked `public` are accessible to everyone.

### 3. MCP Server Query Filtering
The MCP server takes the caller's groups from the `groups` claim of the validated OBO token it receives (never from headers or the request body) and applies an OData filter:
```
$filter=group_ids/any(g: search.in(g, '{group1},{group2},public'))
```

Documents without a matching group are excluded; a caller with no groups (or a groups-overage claim) sees only `public` documents.

### 4. Identity Propagation Flow
```
Frontend (user token) → APIM (validate-jwt) → Supervisor (verifies user + gateway tokens)
  → Service Bus (sealed MCP token in the task) → Specialist (unseals, verifies, delegation policy)
  → OBO token for api://igm-pilot-mcp → MCP Server (groups claim) → AI Search (filtered by group_ids)
```

---

## Limitations & Tradeoffs

| Area | Limitation | Impact |
|---|---|---|
| **APIM SKU** | Consumption (serverless) | No VNet integration (backends reached over public endpoints; supervisor needs external ingress), no zone redundancy, 60s timeout, no rate-limit-by-key policy |
| **WAF SKU** | Standard | No custom managed rule sets, no bot manager, built-in OWASP rules only |
| **AOAI Scale** | GlobalStandard | Slightly higher latency than DataZone, but multi-region failover |
| **ACA Networking** | Subnet delegation | NSG rules partially managed by ACA platform |
| **Identity Model** | One API registration for the three agents, one for MCP | Bus tasks carry an MCP-audience token, not the user's agents token (no per-agent audience); document access is enforced in code via group filters |
| **Token in Service Bus** | Specialists need a user token to call MCP | Each task carries an MCP-only token sealed with the target specialist's Key Vault key; topic readers and the dead-letter queue see ciphertext. Tasks expire after 5 minutes (TTL) and older ones are dropped. The supervisor's key access also allows unwrap (built-in role) |
| **Search SKU** | Basic | Limited to 2 replicas, no semantic search, no indexer-based vector search |
| **Sentinel** | Pay-per-GB | Cost scales with log volume; at pilot scale ~$0.50/month |
| **No Availability Tests** | Web tests skipped | No synthetic transaction monitoring from external locations |
| **No AOAI Token Alert** | Metric unavailable in S0 SKU | Cannot alert on token consumption thresholds |
| **Service Bus SKU** | Standard | No private endpoint support — agents connect over public endpoint with MI auth |
| **Storage** | LRS only | No geo-redundancy for disaster recovery |
