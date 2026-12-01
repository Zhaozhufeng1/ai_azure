# Azure Build Scope — STSS Pilot 1

> **Status:** Draft, mostly implemented · **Owner:** TBD · **Last updated:** 2026-11-24
>
> The scope below is the original plan (2026-10-20), kept as written. What was built, and
> where it differs, is in [2a. As built](#2a-as-built-2026-11-24) and in the
> **As built** notes under each deliverable. The code (`backend/`, `infra/`) is the source of
> truth.

This document scopes the Azure architecture and deliverables for a pilot that combines a
multi‑agent system (A2A), an MCP tool server, an AI Search knowledge base with document‑level
access control, a React chatbot front end, and Terraform‑based infrastructure as code.

---

## 1. Goals & Non‑Goals

### Goals
- Stand up a **3‑agent system** (1 supervisor + 2 specialists) communicating over **A2A**.
- Deploy all agents and the MCP server to **Azure Container Apps (ACA)**.
- Register each agent in **Microsoft Agent 365** and **Azure AI Foundry**.
- Give each agent its **own Entra ID identity** with **Workload Identity Federation**.
- Route **every LLM and tool call through APIM** fronting Azure AI Foundry.
- Provide an **MCP server** exposing **AI Search** and **Web Search** tools.
- Build an **AI Search ingestion pipeline** over sample HR docs with **doc‑level access control**.
- Ship a **React/TypeScript chatbot UI** secured with **OIDC**.
- Provision everything with **Terraform**.

### Non‑Goals (Pilot)
- Production‑grade SLAs, multi‑region HA, and DR.
- Fine‑tuning or custom model training.
- Full enterprise data governance beyond the HR sample corpus.

---

## 2. High‑Level Architecture

```text
                       ┌──────────────────────────────┐
                       │        React/TS Chatbot       │
                       │        (OIDC via Entra)        │
                       └───────────────┬───────────────┘
                                       │ HTTPS (OIDC token)
                                       ▼
                       ┌──────────────────────────────┐
                       │   APIM (AI Foundry gateway)    │
                       │  authN/Z · rate limit · logs   │
                       └───────────────┬───────────────┘
                                       │
                 ┌─────────────────────┼─────────────────────┐
                 ▼                     ▼                     ▼
        ┌─────────────────┐  ┌─────────────────┐   ┌─────────────────┐
        │   Supervisor    │  │  Specialist A   │   │  Specialist B   │
        │     Agent       │◄─┤   (A2A peer)    ├──►│   (A2A peer)    │
        │   (ACA + MI)    │  │   (ACA + MI)    │   │   (ACA + MI)    │
        └───────┬─────────┘  └────────┬────────┘   └────────┬────────┘
                │   all LLM/tool calls via APIM →            │
                └──────────────────────┬────────────────────┘
                                       ▼
                      ┌─────────────────────────────┐
                      │        MCP Server (ACA)      │
                      │  tools: AI Search · Web Search│
                      └───────┬──────────────┬───────┘
                              ▼              ▼
                   ┌────────────────┐  ┌──────────────┐
                   │  Azure AI      │  │  Web Search   │
                   │  Search Index  │  │  Provider     │
                   │ (doc-level ACL)│  └──────────────┘
                   └───────▲────────┘
                           │ ingestion pipeline
                   ┌────────────────┐
                   │  HR Sample Docs │
                   │  (Blob Storage) │
                   └────────────────┘
```

### 2a. As built (2026-11-24)

Differences from the diagram above: agents talk over **Service Bus**, not HTTP; only the
supervisor is reachable from outside (through APIM); every LLM, MCP, Search, Table and
Content Safety call goes through an APIM facade; Front Door with a WAF sits in front.

```text
  Browser: React/TS chatbot (MSAL)          served from st<prefix>web (static website)
      │ HTTPS, user token for api://stss-pilot-agents
      ▼
  Front Door + WAF ──► APIM apim-<prefix> (Consumption)
                         kill switch check · platform access gate (groups) · validate-jwt
                         · facades (no gateway rate limit on Consumption)
      │ /supervisor  POST /a2a/tasks → 202, then poll
      ▼
  Supervisor ca-<prefix>-supervisor ── Service Bus (A2A task messages) ──► hr, research
      │                                 ca-<prefix>-hr, ca-<prefix>-research (internal)
      │ each agent: own managed identity id-<prefix>-<agent>
      │
      ├── APIM /openai ──────► Azure OpenAI (gpt-6-luna, fallback gpt-5-mini; embeddings)
      ├── APIM /mcp (OBO) ───► MCP server ca-<prefix>-mcp
      │                          ├─ ai_search ─► APIM /search ─► AI Search index hr-docs
      │                          │                (group_ids trimming)
      │                          └─ web_search ─► APIM /foundry ─► Foundry agent + Bing grounding
      ├── APIM /tables ──────► Table Storage: tasks, conversations, feedback
      ├── APIM /search ──────► AI Search index user-lt-memory (long-term memory)
      └── APIM /content-safety ► Azure AI Content Safety

  HR docs (Blob, hr-docs) ─► blob events ─► queue doc-events ─► doc ingestion Function
                                                     (backend/ingest_docs) ─► hr-docs index
```

Beyond the original scope, also built: the kill switch (`backend/kill_switch`,
`infra/modules/kill_switch*`), the unified audit envelope and Sentinel rules
(`infra/modules/audit_envelope`, `monitoring`), conversation history and memory
([plan](conversation-history-and-memory.md)), Phoenix evals (`backend/eval`,
`infra/modules/phoenix`), the agent registry `infra/agents.yaml` with
`GET /governance/agents` and an Azure API Center catalog, and people access on Entra ID Free
(`infra/env/dev/people/`, `infra/access`).

Not done: registration in **Agent 365** (needs a license) and in Azure AI Foundry's agent
catalog (the agents are catalogued in Azure API Center instead; the only Foundry agent is the
web search agent behind the MCP tool); private networking for APIM.

---

## 3. Backend

### 3.1 Multi‑Agent System (A2A on ACA)
- **Agents:** `supervisor`, `specialist-1`, `specialist-2`.
- **Protocol:** Agent‑to‑Agent (A2A) — each agent exposes an A2A **Agent Card** endpoint
  and communicates via A2A tasks/messages.
- **Supervisor responsibilities:** intent routing, task decomposition, delegation to
  specialists, response aggregation.
- **Specialist responsibilities:** domain‑scoped reasoning + tool use via the MCP server.
- **Hosting:** each agent is a separate **ACA app** (own revision, scaling, ingress).
- **Scaling:** KEDA‑based scale rules (HTTP concurrency); scale‑to‑zero for pilot cost control.

**Deliverables**
- [x] Agent service code (containerized) for 3 agents: `supervisor`, `hr`, `research`
  (`backend/agents/`).
- [x] A2A Agent Cards published and discoverable: `/.well-known/agent-card.json`, description
  and owner from `infra/agents.yaml`.
- [x] ACA apps with internal/external ingress as appropriate: external for the supervisor only.

**As built:** tasks travel as A2A messages over **Service Bus** (one subscription per
specialist), not HTTP. Agents keep one replica (`min_replicas = 1`): work arrives on Service
Bus, which the HTTP scale rule cannot see, so they do not scale to zero.

### 3.2 Identity & Agent Registration
- **Entra ID identity per agent** (user-assigned managed identity + app registration).
- **Workload Identity Federation** so ACA workloads obtain tokens without secrets.
- Register each agent in **Agent 365** and **Azure AI Foundry** (agent catalog/project).

**Deliverables**
- [x] User-assigned managed identities per agent (`id-<prefix>-<agent>`), with one shared
  agents app registration (`api://stss-pilot-agents`, app roles) instead of one per agent.
- [x] Federated credential configuration: per agent on the agents app, for the OBO exchange to
  the MCP server (agents that declare `calls: [mcp]` in `infra/agents.yaml`).
- [ ] Agent 365 registration records. Not done (needs an Agent 365 license).
- [ ] AI Foundry project + agent registrations. A Foundry project exists for the web search
  agent only; the agents are catalogued in Azure API Center (`apic-<prefix>`).

### 3.3 APIM as the Governance Gateway
- **All LLM and tool calls** are routed through **APIM** fronting AI Foundry.
- **Every agent invocation** also transits APIM (east‑west + north‑south).
- **Policies:** JWT validation (Entra), rate limiting/quotas, request/response logging,
  model routing, token usage metering, fallback and backend credential injection.

**Deliverables**
- [x] APIM instance + API definitions for AI Foundry models and agent endpoints.
- [x] Policy set: `validate-jwt`, `set-backend` (managed identity to Azure OpenAI), the kill
  switch and the platform access gate. Not `rate-limit`: on Consumption it counts per
  subscription key and `rate-limit-by-key` is unavailable; the supervisor rate-limits per
  user, and an alert watches the hourly LLM token budget.
- [x] Diagnostic settings → Log Analytics / Application Insights.

**As built:** agent-to-agent traffic goes over Service Bus, not through APIM; APIM is the
Consumption tier (not VNet-integrated, no gateway log export).

### 3.4 MCP Server (ACA)
- **MCP server** exposing two tools:
  - **AI Search tool** — queries the Azure AI Search index (respecting ACL trimming).
  - **Web Search tool** — calls an external web search provider.
- Deployed as its own **ACA app**; accessible to agents (tool calls via APIM).
- Authenticates callers via Entra; passes **user/agent identity context** to enforce ACL.

**Deliverables**
- [x] MCP server implementation (2 tools) + container image (`backend/mcp_server`;
  web search is Grounding with Bing through a Foundry agent, behind an outbound check).
- [x] ACA deployment with managed identity (`ca-<prefix>-mcp`, `id-<prefix>-mcp`).
- [x] Tool schemas/manifests registered for agent discovery (MCP tool listing; `mcp` in
  `infra/agents.yaml` as a `tool`).

### 3.5 AI Search Ingestion & Index
- **Source:** sample HR documents in **Blob Storage**.
- **Doc‑level access control:** per‑document security trimming via security filter fields
  (e.g., `group_ids` / `allowed_users`) populated at ingestion and enforced at query time
  with OData filters using the caller's Entra group memberships.
- **Pipeline:** chunk → embed → index (indexer or custom skillset; vector + keyword hybrid).
- **Output:** deployed **Azure AI Search index** with a secured query **endpoint**.

**Deliverables**
- [x] Sample HR corpus + storage container (`backend/ingestion_local/sample_docs`, container
  `hr-docs`).
- [x] Ingestion pipeline with ACL field population: custom, event-driven
  (`backend/ingest_docs`, an Azure Function on queue `doc-events`), plus
  `backend/ingestion_local`.
- [x] Deployed index with hybrid (vector + keyword) search and security filters (`hr-docs`,
  `group_ids`).
- [x] Query endpoint consumed by the MCP AI Search tool.

---

## 4. Frontend

### 4.1 Chatbot UI (React / TypeScript)
- Simple chat interface: conversation thread, streaming responses, tool/agent trace view.
- Calls the backend (supervisor via APIM) with the user's OIDC access token.

### 4.2 OIDC AuthN/AuthZ
- **OIDC via Entra ID** (MSAL for React).
- Access tokens scoped to the APIM/agent API; group/role claims drive authorization and
  flow through to AI Search security trimming.

**Deliverables**
- [x] React/TS SPA with MSAL OIDC login (`frontend/`).
- [x] Token acquisition + attachment to API calls.
- [x] Minimal chat UX (send/receive, error states). No streaming: `POST /a2a/tasks` returns
  202 and the SPA polls for the result. Also: conversation history, memory opt-in, ratings.

---

## 5. Infrastructure (Terraform IaC)

Provision the full environment with **Terraform**:

| Domain | Resources |
| --- | --- |
| Core | Resource Group, Log Analytics, Application Insights, Key Vault |
| Networking | VNet, subnets, private endpoints (as needed), ACA environment |
| Compute | ACA environment + apps (3 agents, MCP server) |
| Identity | Entra app registrations, user-assigned managed identities, federated creds |
| AI | AI Foundry project, model deployments, APIM + policies |
| Search | Azure AI Search service, index, Blob Storage, indexer/skillset |
| Frontend | Static hosting (Static Web Apps / Storage static site) for the SPA |

**Deliverables**
- [x] Terraform modules per domain + root composition (`infra/modules/`, `infra/main.tf`;
  people and access in `infra/access`).
- [x] Remote state backend (Storage + state locking: `ststsstfstate`, `infra/env/dev/backend.hcl`).
- [x] Environment tfvars (pilot) and CI plan/apply pipeline (`infra/env/dev/stage.tfvars`;
  `.github/workflows/ci.yml`, `cd.yml`, `deploy.yml`).

**As built:** the SPA is a Storage static website (`st<prefix>web`) behind Front Door; the
"AI" row is an Azure OpenAI account plus a Foundry project for web search.

---

## 6. Security & Governance (Cross‑Cutting)
- **No static secrets** — managed identities + workload identity federation + Key Vault.
- **All traffic authenticated** with Entra OIDC/JWT; APIM validates tokens.
- **Least privilege** RBAC for each identity.
- **End‑to‑end identity propagation** so AI Search ACL trimming reflects the real caller.
- **Observability** — centralized logs/metrics/traces in Log Analytics + App Insights.

---

## 7. Open Questions
- [x] Which **web search provider** for the MCP Web Search tool? Grounding with Bing.
- [x] Target **AI Foundry models** (chat + embeddings) and regions? `gpt-6-luna`, fallback
  `gpt-5-mini`, `text-embedding-3-small`, in `eastus` (`infra/env/dev/stage.tfvars`).
- [x] ACL model: Entra **groups** vs. per‑document user lists vs. both? Groups (document
  groups, `group_ids`).
- [x] A2A framework/runtime choice and language (Python vs. .NET vs. TS)? Python (FastAPI),
  A2A messages over Service Bus.
- [ ] Networking posture: public ingress vs. fully private (private endpoints)? Private
  endpoints for OpenAI, Search, Key Vault, docs storage and ACR; APIM and the supervisor's
  ingress stay public.

---

## 8. Proposed Phases
1. **Foundations** — Terraform core, identities, APIM, AI Foundry project.
2. **Knowledge** — Blob corpus, ingestion pipeline, AI Search index with ACL.
3. **Tools** — MCP server (AI Search + Web Search) on ACA.
4. **Agents** — Supervisor + 2 specialists on ACA via A2A; APIM routing.
5. **Frontend** — React/TS chatbot with OIDC.
6. **Hardening** — observability, security review, cost tuning.
