# Azure Build Scope — IGM Pilot 1

> **Status:** Draft · **Owner:** TBD · **Last updated:** 2026-10-20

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
- [ ] Agent service code (containerized) for 3 agents.
- [ ] A2A Agent Cards published and discoverable.
- [ ] ACA apps with internal/external ingress as appropriate.

### 3.2 Identity & Agent Registration
- **Entra ID identity per agent** (user-assigned managed identity + app registration).
- **Workload Identity Federation** so ACA workloads obtain tokens without secrets.
- Register each agent in **Agent 365** and **Azure AI Foundry** (agent catalog/project).

**Deliverables**
- [ ] 3 Entra ID app registrations + user-assigned managed identities.
- [ ] Federated credential configuration (OIDC issuer ↔ ACA workload).
- [ ] Agent 365 registration records.
- [ ] AI Foundry project + agent registrations.

### 3.3 APIM as the Governance Gateway
- **All LLM and tool calls** are routed through **APIM** fronting AI Foundry.
- **Every agent invocation** also transits APIM (east‑west + north‑south).
- **Policies:** JWT validation (Entra), rate limiting/quotas, request/response logging,
  model routing, token usage metering, fallback and backend credential injection.

**Deliverables**
- [ ] APIM instance + API definitions for AI Foundry models and agent endpoints.
- [ ] Policy set: `validate-jwt`, `rate-limit`, `log-to-app-insights`, `set-backend`.
- [ ] Diagnostic settings → Log Analytics / Application Insights.

### 3.4 MCP Server (ACA)
- **MCP server** exposing two tools:
  - **AI Search tool** — queries the Azure AI Search index (respecting ACL trimming).
  - **Web Search tool** — calls an external web search provider.
- Deployed as its own **ACA app**; accessible to agents (tool calls via APIM).
- Authenticates callers via Entra; passes **user/agent identity context** to enforce ACL.

**Deliverables**
- [ ] MCP server implementation (2 tools) + container image.
- [ ] ACA deployment with managed identity.
- [ ] Tool schemas/manifests registered for agent discovery.

### 3.5 AI Search Ingestion & Index
- **Source:** sample HR documents in **Blob Storage**.
- **Doc‑level access control:** per‑document security trimming via security filter fields
  (e.g., `group_ids` / `allowed_users`) populated at ingestion and enforced at query time
  with OData filters using the caller's Entra group memberships.
- **Pipeline:** chunk → embed → index (indexer or custom skillset; vector + keyword hybrid).
- **Output:** deployed **Azure AI Search index** with a secured query **endpoint**.

**Deliverables**
- [ ] Sample HR corpus + storage container.
- [ ] Ingestion pipeline (skillset/indexer or custom job) with ACL field population.
- [ ] Deployed index with hybrid (vector + keyword) search and security filters.
- [ ] Query endpoint consumed by the MCP AI Search tool.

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
- [ ] React/TS SPA with MSAL OIDC login.
- [ ] Token acquisition + attachment to API calls.
- [ ] Minimal chat UX (send/receive, streaming, error states).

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
- [ ] Terraform modules per domain + root composition.
- [ ] Remote state backend (Storage + state locking).
- [ ] Environment tfvars (pilot) and CI plan/apply pipeline.

---

## 6. Security & Governance (Cross‑Cutting)
- **No static secrets** — managed identities + workload identity federation + Key Vault.
- **All traffic authenticated** with Entra OIDC/JWT; APIM validates tokens.
- **Least privilege** RBAC for each identity.
- **End‑to‑end identity propagation** so AI Search ACL trimming reflects the real caller.
- **Observability** — centralized logs/metrics/traces in Log Analytics + App Insights.

---

## 7. Open Questions
- [ ] Which **web search provider** for the MCP Web Search tool?
- [ ] Target **AI Foundry models** (chat + embeddings) and regions?
- [ ] ACL model: Entra **groups** vs. per‑document user lists vs. both?
- [ ] A2A framework/runtime choice and language (Python vs. .NET vs. TS)?
- [ ] Networking posture: public ingress vs. fully private (private endpoints)?

---

## 8. Proposed Phases
1. **Foundations** — Terraform core, identities, APIM, AI Foundry project.
2. **Knowledge** — Blob corpus, ingestion pipeline, AI Search index with ACL.
3. **Tools** — MCP server (AI Search + Web Search) on ACA.
4. **Agents** — Supervisor + 2 specialists on ACA via A2A; APIM routing.
5. **Frontend** — React/TS chatbot with OIDC.
6. **Hardening** — observability, security review, cost tuning.
