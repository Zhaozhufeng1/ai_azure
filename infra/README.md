# Infrastructure (Terraform)

Provisions the **IGM Pilot** environment on Azure. Resources are deployed into an **existing resource
group** where the operator is **Owner**, so managed-identity role assignments can be created
in-scope.

---

## Architecture Overview

```
Internet
   │
   ▼
┌──────────────────────────────────────────────────────┐
│  Azure Front Door (Standard)                         │
│  ┌───────────────────────────────────────────────┐   │
│  │  WAF Policy (Standard, built-in OWASP rules)  │   │
│  │  Route: /* → APIM (HTTPS only)                │   │
│  │  Diagnostic: access + WAF logs → Log Analytics│   │
│  └───────────────────────────────────────────────┘   │
└──────────────────────┬───────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────┐
│  API Management (Consumption SKU)                    │
│  ┌───────────────────────────────────────────────┐   │
│  │  /openai/*  → Azure OpenAI (JWT + MI auth)    │   │
│  │  /agents/*  → ACA Agents (JWT + X-User-Id)   │   │
│  │  Logger: App Insights + Log Analytics         │   │
│  └───────────────────────────────────────────────┘   │
└──────────┬──────────────────────────┬────────────────┘
           │                          │
           ▼                          ▼
┌──────────────────┐    ┌──────────────────────────────────┐
│  Azure OpenAI    │    │  Container Apps Environment      │
│  (S0, GlobalStd) │    │  (VNet-injected, internal-only)  │
│  ┌────────────┐  │    │  ┌────────────┐ ┌─────────────┐  │
│  │ Chat (GPT) │  │    │  │ Supervisor │ │ MCP Server  │  │
│  │ Embedding  │  │    │  │ Agent      │ │ (tool exec) │  │
│  └────────────┘  │    │  ├────────────┤ ├─────────────┤  │
└──────────────────┘    │  │ Research   │ │ → AI Search │  │
                        │  │ Specialist │ │ → Key Vault │  │
                        │  ├────────────┤ │ → Web Search│  │
                        │  │ HR         │ │ → AOAI      │  │
                        │  │ Specialist │ └─────────────┘  │
                        │  └────────────┘                  │
                        └──────────────────────────────────┘
```

### Module Dependency Graph

```
core ──┬──► apim ──┬──► waf
       │            │
       ├──► network │
       │            │
       ├──► container_apps ──┬──► identity
       │                     │
       ├──► monitoring ◄────┤
       │                     │
       ├──► cost             │
       │                     │
       search ───────────────┘
       ai ────┬──► apim
              ├──► network
              └──► identity
```

### Data Flow (Request Path)

```
User (browser/SPA)
  │  HTTPS
  ▼
Azure Front Door (global edge, WAF inspection, SSL termination)
  │  HTTPS (forwarded to origin)
  ▼
APIM Gateway (JWT validation, governance, routing)
  │
  ├── /openai/* ──► validate-jwt ──► managed identity auth ──► Azure OpenAI
  │                    (Entra ID token)   (APIM's system MI)
  │
  └── /agents/* ──► validate-jwt ──► inject X-User-Id header ──► ACA Supervisor
                       (Entra ID token)   (user identity)           │
                                                                     │
                          ┌──────────────────────────────────────────┘
                          ▼
              ┌───────────────────────┐
              │  Supervisor Agent     │
              │  (orchestrator)       │
              └───────┬───────┬───────┘
                      │       │
              ┌───────▼┐ ┌───▼────────┐
              │Research │ │  HR        │
              │Specialst│ │  Specialist│
              └────┬────┘ └─────┬──────┘
                   │            │
                   └─────┬──────┘
                         ▼
              ┌───────────────────────┐
              │  MCP Server           │
              │  (tool execution)     │
              └───────┬───────┬───────┘
                      │       │
              ┌───────▼┐ ┌───▼────────┐
              │AI      │ │  Key       │
              │Search  │ │  Vault     │
              │(filter │ │  (secrets) │
              │ by user)│ │            │
              └────────┘ └────────────┘
```

### Identity Propagation Flow

```
┌──────────┐     ┌──────────┐     ┌──────────┐     ┌──────────┐
│ Frontend │     │   APIM   │     │  Agent   │     │ MCP/Tool │
│   SPA    │     │ Gateway  │     │(Superv.) │     │  Server  │
└────┬─────┘     └────┬─────┘     └────┬─────┘     └────┬─────┘
     │                │                │                │
     │ 1. MSAL auth   │                │                │
     │────► Entra ID  │                │                │
     │    token       │                │                │
     │                │                │                │
     │ 2. Request +   │                │                │
     │────► Bearer    │                │                │
     │     token      │                │                │
     │                │                │                │
     │          3. validate-jwt        │                │
     │          (checks audience,      │                │
     │           issuer, expiry)       │                │
     │                │                │                │
     │          4. Extract user OID    │                │
     │          Set X-User-Id header   │                │
     │                │                │                │
     │                │ 5. Forward ────►                │
     │                │    + X-User-Id │                │
     │                │                │                │
     │                │          6. Use managed         │
     │                │          identity for Azure     │
     │                │          resource access        │
     │                │                │                │
     │                │                │ 7. Request ────►
     │                │                │    + X-User-Id │
     │                │                │                │
     │                │                │          8. Filter AI Search
     │                │                │          by user identity
     │                │                │          $filter=allowed_users
     │                │                │          /any(u: u eq '{oid}')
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
| **Content Safety** | Azure AI Content Safety (F0 free tier) for prompt moderation. | `apim` (named values for policy) |

**How it works with other modules:** This is the foundation module. Every other module consumes at least one output from `core`. The module outputs IDs, endpoints, and connection strings that are passed as inputs to `apim`, `network`, `container_apps`, `identity`, `monitoring`, and `cost`.

---

### `search` — AI Search

**Purpose:** Provide a managed search service for document retrieval by the MCP server.

| Resource | Purpose | Consumed By |
|---|---|---|
| **Search Service** | Basic SKU with RBAC data plane auth. Hosts HR document index. | `network` (PE), `identity` (RBAC), `container_apps` (endpoint), `monitoring` |

**How it works with other modules:**
- `network` creates a private endpoint for the search service so all traffic stays within the VNet.
- `identity` assigns the MCP server's managed identity the `Search Index Data Reader` role.
- `container_apps` passes the search endpoint to the MCP server as an environment variable.
- `monitoring` sends search operation logs to Log Analytics.

**Data flow:** MCP Server → (private endpoint) → AI Search. Queries include user identity filters for object-level access control.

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
- `identity` assigns the APIM system MI and agent MIs the `Cognitive Services OpenAI User` role.
- `container_apps` passes deployment names as env vars so agents know which model to request.
- `monitoring` sends AOAI audit logs to Log Analytics.

**Data flow:** Agent → APIM (`/openai/*`) → JWT validation → managed identity auth → Azure OpenAI. All traffic goes through APIM for governance — no direct AOAI access.

---

### `apim` — API Management (Governance Gateway)

**Purpose:** Act as the single security boundary and routing layer for all external and internal API traffic.

| Resource | Purpose | Consumed By |
|---|---|---|
| **APIM Instance** | Consumption SKU (serverless, pay-per-call). System-assigned managed identity. | `waf` (origin), `monitoring` |
| **AOAI API** | Facade at `/openai/*` proxying to Azure OpenAI. | Agents (via gateway URL) |
| **Agents API** | Facade at `/agents/*` proxying to ACA agents. | Frontend (via gateway URL) |
| **Named Values** | `tenant-id`, `content-safety-endpoint`, `content-safety-key` for policy use. | APIM policies |
| **Logger + Diagnostic** | Sends APIM gateway logs to Application Insights. | `monitoring` |

**Policies:**

- **`aoai.xml`:** Validates Entra ID JWT (audience: `api://igm-pilot-agents`), authenticates to AOAI via APIM's system-assigned managed identity.
- **`agent.xml`:** Validates Entra ID JWT, extracts the user's Object ID (`oid`) from the validated JWT claims and injects it as the `X-User-Id` header for downstream identity propagation.

> **Note:** Both APIs have `subscription_required = true`, meaning callers must include a valid subscription key (`Ocp-Apim-Subscription-Key` header) in addition to the Bearer JWT token. This provides a secondary authentication layer.

**How it works with other modules:**
- `waf` uses the APIM gateway URL as its origin. All external traffic flows Front Door → APIM.
- `container_apps` receives the APIM gateway URL as `APIM_BASE_URL` env var so agents can route AOAI calls through APIM.
- `identity` creates the app registration and API scope that APIM validates in its JWT policy.
- `monitoring` monitors APIM metrics (5xx, 4xx, latency) and sends gateway logs to Log Analytics.

**Data flow:** Front Door → APIM → JWT validation → route to AOAI or ACA agents. APIM is the only entry point — no backend is directly exposed.

**Limitations:**
- Consumption SKU: no zone redundancy, no VNet integration, no custom domains, 60s timeout.
- `rate-limit-by-key` policy not supported in Consumption SKU.

---

### `network` — Virtual Network & Private Connectivity

**Purpose:** Isolate all PaaS resources within a private VNet with private endpoints and DNS resolution.

| Resource | Purpose | Consumed By |
|---|---|---|
| **Virtual Network** | `/16` address space (`10.0.0.0/16`). Foundation for all private connectivity. | `container_apps` (VNet injection) |
| **Subnet (Private Endpoints)** | `/24` subnet (`10.0.1.0/24`) hosting all private endpoints. | All PE resources |
| **Subnet (ACA)** | `/23` subnet (`10.0.2.0/23`) delegated to `Microsoft.App/environments`. | `container_apps` |
| **NSGs** | One per subnet with flow logs (VNet flow logs pending provider upgrade). | Security boundary |
| **Private DNS Zones** | 5 zones: `blob.core.windows.net`, `cognitiveservices.azure.com`, `search.windows.net`, `vaultcore.azure.net`, `azurecr.io`. | DNS resolution within VNet |
| **Private Endpoints** | 5 endpoints: AOAI, Search, Key Vault, Storage (docs), ACR. | Resource-specific private access |

**How it works with other modules:**
- `core` provides resource IDs for the private endpoints (AOAI, Search, KV, Storage, ACR).
- `container_apps` receives the ACA subnet ID for VNet injection and the VNet ID.
- `monitoring` receives the VNet ID (not currently used but available for future NSG diagnostics).

**Data flow:** All PaaS resources are accessed via private endpoints over the Microsoft backbone. No traffic traverses the public internet. DNS resolution within the VNet uses the private DNS zones linked to the VNet.

**Limitation:** ACA subnet delegation means NSG rules are partially managed by the ACA platform. VNet flow logs are pending provider upgrade to azurerm >= 4.0.

---

### `container_apps` — Agent Runtime

**Purpose:** Host the agent containers (supervisor, specialists, MCP) in a serverless, VNet-injected environment.

| Resource | Purpose | Consumed By |
|---|---|---|
| **ACA Environment** | Serverless container runtime with VNet injection. Internal-only ingress. | `monitoring` |
| **Supervisor Agent** | Orchestrator agent. Routes requests to specialists. Internal-only (`external_enabled = false`). | Agents API (via APIM) |
| **Research Specialist** | Domain agent for research tasks. Internal-only. | Supervisor (internal HTTP) |
| **HR Specialist** | Domain agent for HR tasks. Internal-only. | Supervisor (internal HTTP) |
| **MCP Server** | Tool execution server. Internal-only. | All agents (internal HTTP) |
| **User-Assigned Identities** | One per agent (supervisor, research, hr) + one for MCP = 4 total. | `identity` (RBAC assignments) |

**Environment Variables per Agent:**

| Variable | Source | Purpose |
|---|---|---|
| `AGENT_ROLE` | Hardcoded per agent | Identifies agent type (supervisor, research, hr) |
| `APIM_BASE_URL` | `module.apim.gateway_url` | Base URL for AOAI calls through APIM |
| `MCP_SERVER_URL` | Computed from ACA domain | Internal URL for MCP tool server |
| `AZURE_CLIENT_ID` | Per-agent managed identity | Used by Azure SDK for managed identity auth |
| `AZURE_TENANT_ID` | `data.azurerm_client_config.current.tenant_id` | Tenant for managed identity auth |
| `API_AUDIENCE` | Hardcoded (`api://igm-pilot-agents`) | Expected audience for JWT validation |
| `AOAI_CHAT_DEPLOYMENT` | `var.aoai_chat_model` | Chat model deployment name |
| `AOAI_EMBEDDING_DEPLOYMENT` | `var.aoai_embedding_model` | Embedding model deployment name |
| `AOAI_API_VERSION` | `var.aoai_api_version` | API version for AOAI calls |
| `SPECIALIST_RESEARCH_URL` | Computed from ACA domain | Internal URL for research specialist |
| `SPECIALIST_HR_URL` | Computed from ACA domain | Internal URL for HR specialist |
| `APP_INSIGHTS_CONNECTION_STRING` | `module.core.app_insights_connection_string` | Telemetry export |

**How it works with other modules:**
- `apim` routes `/agents/*` traffic to the supervisor agent. Agents call AOAI back through APIM.
- `network` provides the ACA subnet for VNet injection and the VNet ID.
- `identity` receives the managed identity principal IDs and assigns Azure RBAC roles.
- `monitoring` monitors the ACA environment and receives agent telemetry via App Insights.
- `search` provides the search endpoint for the MCP server.
- `ai` provides deployment names for AOAI model selection.

**Data flow:**
```
APIM → Supervisor → Research Specialist → MCP → AI Search
                 → HR Specialist       → MCP → Key Vault
                 → MCP Server          → MCP → Web Search
                                         → MCP → AOAI (via APIM)
```

**Limitations:**
- Internal-only ingress (no public endpoints on agents).
- Max 3 replicas per agent (configurable via `max_replicas`).
- No persistent storage — agents are stateless.

---

### `identity` — Entra ID & RBAC

**Purpose:** Manage identity and access control — app registrations, API scopes, federated credentials, and Azure RBAC assignments.

| Resource | Purpose | Consumed By |
|---|---|---|
| **App Registration (agents)** | Shared registration for all agents (ABAC model). | APIM (JWT validation audience) |
| **App Registration (frontend)** | Registration for the chatbot SPA. | Frontend (MSAL auth) |
| **API Scope** | `agent_access` scope for OBO (on-behalf-of) flow. | Frontend (token acquisition) |
| **Pre-Authorized App** | Frontend pre-authorized for the agents' scope. | Frontend (no admin consent needed) |
| **Federated Credential** | GitHub Actions workload identity federation for frontend deployments. | CI/CD pipeline |
| **RBAC Assignments** | Managed identities → AOAI, Search, KV, Storage. | Resource-level access |

**RBAC Assignments Detail:**

| Identity | Role | Scope |
|---|---|---|
| Agent MIs (×3) | Cognitive Services OpenAI User | AOAI account |
| Agent MIs (×3) | Key Vault Secrets User | Key Vault |
| MCP MI | Cognitive Services OpenAI User | AOAI account |
| MCP MI | Search Index Data Reader | Search service |
| MCP MI | Key Vault Secrets User | Key Vault |
| Current user (ingestion) | Storage Blob Data Reader | Storage (docs) |

**Identity Model:** All agents share one app registration. Fine-grained access control is delegated to the data layer (AI Search filtering by user identity). This is an **ABAC (Attribute-Based Access Control)** approach rather than creating separate app registrations per agent.

**How it works with other modules:**
- `container_apps` provides the managed identity principal IDs and client IDs.
- `apim` uses the app registration's client ID as the JWT audience for token validation.
- `ai`, `search`, `core` provide resource IDs for RBAC role assignment scopes.

**Data flow:**
1. User authenticates via frontend SPA → gets Entra ID token.
2. Frontend calls APIM with token → APIM validates JWT against the agents app registration.
3. APIM forwards to agents with `X-User-Id` header.
4. Agents/MCP use their own managed identity for Azure resource access.
5. AI Search applies user-level filters based on `X-User-Id`.

**Limitation:** The ABAC model means all agents share the same Azure RBAC permissions. Data-level access control must be implemented in application code (AI Search index filters).

---

### `waf` — Azure Front Door & Web Application Firewall

**Purpose:** Provide global edge delivery, SSL termination, and WAF protection for all external traffic.

| Resource | Purpose | Consumed By |
|---|---|---|
| **Front Door Profile** | Standard SKU. Global anycast network for low-latency delivery. | `monitoring` |
| **Front Door Endpoint** | Global endpoint (`*.z01.azurefd.net`). Entry point for all traffic. | External DNS |
| **Origin Group** | Points to APIM gateway with health probes (HEAD /, 120s interval). | Routing |
| **Origin** | APIM gateway URL. HTTPS-only with certificate name check. | Routing |
| **Route** | `/*` → APIM. HTTPS redirect enabled. HTTP→HTTPS enforced. | Routing |
| **WAF Policy** | Standard SKU. Prevention mode. Built-in OWASP rules (SQLi, XSS, etc.). | Security |
| **Security Policy** | Associates WAF policy with Front Door endpoint for `/*`. | Security |
| **Diagnostic Setting** | Sends Front Door access logs + WAF logs to Log Analytics. | `monitoring` |

**How it works with other modules:**
- `apim` provides the gateway URL as the origin. Front Door routes all traffic to APIM.
- `monitoring` receives the Front Door profile ID for metric alerts and uses the diagnostic setting for log analysis.

**Data flow:** Internet → Front Door (global edge) → WAF inspection (OWASP rules) → HTTPS → APIM. Front Door is the only public endpoint — APIM and all backends are only reachable through it.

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
| **Monthly Budget** | Monthly spending limit with 80% and 100% threshold email alerts. |

**How it works with other modules:** Standalone module. Consumes only the resource group ID and subscription ID. Sends alerts to the configured contact emails.

---

## Traffic Routing Summary

```
Internet
   │
   ▼
Azure Front Door (global edge, WAF: OWASP rules, Prevention mode)
   │  HTTPS (origin: APIM gateway URL)
   ▼
APIM Gateway (JWT validation, governance, routing)
   │
   ├── /openai/* ──► Azure OpenAI
   │                   │
   │                   └── Private Endpoint (Microsoft backbone)
   │
   └── /agents/* ──► ACA Supervisor Agent
                       │
                       ├──► Research Specialist (internal HTTP, ACA DNS)
                       ├──► HR Specialist (internal HTTP, ACA DNS)
                       └──► MCP Server (internal HTTP, ACA DNS)
                              │
                              ├──► AI Search ── Private Endpoint
                              ├──► Key Vault ── Private Endpoint
                              ├──► Azure OpenAI ── via APIM (/openai/*)
                              └──► Web Search API ── external (internet)
```

All inter-service traffic within the VNet uses private endpoints over the Microsoft backbone network. External traffic is HTTPS-only through Front Door.

---

## Module Dependency Summary

```
core ─────────────────────────────────────────────────────────┐
  ├──► apim (App Insights, Content Safety)                    │
  ├──► network (KV, Storage, ACR IDs for PEs)                │
  ├──► container_apps (App Insights connection string)        │
  ├──► identity (Storage docs ID for RBAC)                   │
  ├──► monitoring (all resource IDs for diagnostics/alerts)  │
  └──► cost (resource group ID)                               │
                                                              │
search ──┬──► network (search ID for PE)                      │
         ├──► identity (search ID for RBAC)                   │
         └──► container_apps (search endpoint)                │
                                                              │
ai ──────┬──► apim (AOAI endpoint)                            │
         ├──► network (AOAI ID for PE)                        │
         ├──► identity (AOAI ID for RBAC)                     │
         └──► container_apps (deployment names)               │
                                                              │
apim ────┬──► waf (gateway URL as origin)                     │
         └──► container_apps (gateway URL for agent env)      │
                                                              │
network ───► container_apps (subnet ID, VNet ID)              │
                                                              │
container_apps ───► identity (MI principal IDs for RBAC)      │
                                                              │
waf ───────► monitoring (Front Door profile ID for alerts)    │
```

---

## Usage

```bash
cp terraform.tfvars.example terraform.tfvars   # review subscription, RG, region
terraform init
terraform plan
terraform apply
```

### After apply

1. Build & push images (agents + MCP + frontend) to the created ACR.
2. Set `agent_image` / `mcp_image` to the pushed tags and re-apply (or wire CI).
3. Deploy the frontend SPA build to the static website storage account.
4. Register agents in **Agent 365 / AI Foundry** and configure **federated credentials**
   (requires the appropriate admin — see `docs/build-scope.md`).

---

## Notes

- **Remote state**: uncomment the `backend "azurerm"` block in `versions.tf` for CI.
- **APIM Consumption SKU** is used for the pilot; it is not zone-redundant, has no VNet integration, and lacks some policy features (rate-limit-by-key).
- The default `*_image` values point at a placeholder quickstart image so `apply` succeeds before the real images exist.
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
| `agent_image` | `mcr.microsoft.com/k8se/quickstart:latest` | Container image for agent apps (set after first build) |
| `mcp_image` | `mcr.microsoft.com/k8se/quickstart:latest` | Container image for the MCP server |
| `frontend_redirect_uris` | `["http://localhost:5173", "http://localhost:3000"]` | Redirect URIs for the frontend SPA |
| `cost_alert_emails` | `["zach.zhao@atos.net"]` | Email addresses for cost budget alerts |
| `monthly_budget_amount` | `500` | Monthly budget cap in USD |
| `github_organization` | `""` | GitHub org for workload identity federation |
| `github_repository` | `""` | GitHub repo for workload identity federation |

> **Note:** The `content_safety_endpoint` and `content_safety_key` variables are defined in `variables.tf` but are **not used** — the `core` module provisions Content Safety directly and passes its outputs to `apim`. These variables are kept for backward compatibility and can be removed in a future cleanup.

> **Note:** The `cost` module's budget has a hardcoded `start_date` of `2026-11-01`. Update this to the current month before applying.

---

## Object-Level Access Control in AI Search

The infrastructure supports object-level security via **Entra ID identity propagation**, but the following must be implemented in **code** (not Terraform):

### 1. Search Index Schema
Each document in the index must include a security field:
```json
{
  "name": "allowed_users",
  "type": "Collection(Edm.String)",
  "filterable": true
}
```

### 2. Ingestion Pipeline
When indexing HR documents from Blob Storage, populate `allowed_users` with the list of user principal names (UPNs) or group object IDs authorized to view each document.

### 3. MCP Server Query Filtering
The MCP server must extract the caller identity from the `X-User-Id` header (set by APIM policy) and apply a filter:
```
$filter=allowed_users/any(u: u eq '{userPrincipalName}')
```

### 4. Identity Propagation Flow
```
Frontend (user) → APIM (validates JWT, sets X-User-Id) → Supervisor Agent → MCP Server → AI Search (filtered)
```

---

## Limitations & Tradeoffs

| Area | Limitation | Impact |
|---|---|---|
| **APIM SKU** | Consumption (serverless) | No VNet integration, no zone redundancy, 60s timeout, no rate-limit-by-key policy |
| **WAF SKU** | Standard | No custom managed rule sets, no bot manager, built-in OWASP rules only |
| **AOAI Scale** | GlobalStandard | Slightly higher latency than DataZone, but multi-region failover |
| **ACA Networking** | Subnet delegation | NSG rules partially managed by ACA platform |
| **Identity Model** | Shared app registration (ABAC) | All agents share same Azure RBAC; data-level access must be in application code |
| **Search SKU** | Basic | Limited to 2 replicas, no semantic search, no indexer-based vector search |
| **Sentinel** | Pay-per-GB | Cost scales with log volume; at pilot scale ~$0.50/month |
| **No Availability Tests** | Web tests skipped | No synthetic transaction monitoring from external locations |
| **No AOAI Token Alert** | Metric unavailable in S0 SKU | Cannot alert on token consumption thresholds |
| **Storage** | LRS only | No geo-redundancy for disaster recovery |
