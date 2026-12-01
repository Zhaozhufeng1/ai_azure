# STSS Pilot 1

A reference implementation of a **multi-agent system** (A2A) with an **MCP tool server**, an
**Azure AI Search** knowledge base with **document-level access control**, a **React/TypeScript**
chatbot, and **Terraform** infrastructure. It runs on **Azure Container Apps (ACA)** behind
**API Management (APIM)**, which fronts the supervisor, **Azure AI Foundry (Azure OpenAI)** and every
other outbound HTTP call of the agents and MCP (Content Safety, Key Vault, Table and Blob Storage,
AI Search, the Foundry web search project, MCP itself). Web search runs as an **Azure AI Foundry
agent with Grounding with Bing Search**. **Azure Service Bus** is in front of every agent: the
chatbot's request is accepted with `202` and queued for the supervisor, the supervisor delegates
to the specialists over the same topic, and the chatbot polls for the answer. All telemetry flows
to **Application Insights / Log Analytics**, with **Azure Monitor** alerts and **Microsoft
Sentinel** analytics rules on top.

Two governance features sit across the whole platform:

- a **kill switch** (Mode 1) that stops one agent, one route, one model or everything, enforced
  in APIM and inside every service, engaged by an operator or, for web egress, by Sentinel after
  an email approval ([Kill switch](#kill-switch));
- a **Unified Audit Envelope**: one curated audit record per conversation turn in the Log
  Analytics table `StssTurnEnvelope_CL` ([Audit envelope](#audit-envelope)).

Users rate each answer with 👍 / 👎; ratings are kept even after the conversation is deleted
([Answer ratings](#answer-ratings)). Each user's conversations are kept for 90 days and reused as
**labelled context** (the last 10 turns of the current conversation, opt-in long-term memory built
by a nightly job), filtered per destination agent by sensitivity labels
([Conversation history and memory](#conversation-history-and-memory)). Documents reach the
knowledge base through an operator script or an **event-driven Azure Function**
([Document ingestion](#document-ingestion)). The agents are defined once in
[`infra/agents.yaml`](infra/agents.yaml) (the agent registry), from which Terraform builds their
apps, identities, permissions, user groups and catalog entries.

There are no static secrets in the request path: no APIM subscription keys, no service keys or
connection strings in the apps, no storage account keys (shared key access is disabled on every
storage account); every hop authenticates with an Entra token (user, on-behalf-of or managed
identity).

> 📄 Design & scope: [`docs/plans/build-scope.md`](docs/plans/build-scope.md) ·
> Infrastructure: [`infra/README.md`](infra/README.md) ·
> Code: [`backend/README.md`](backend/README.md) ·
> Kill switch: [`backend/kill_switch/README.md`](backend/kill_switch/README.md) ·
> Audit envelope: [`backend/audit_envelope/README.md`](backend/audit_envelope/README.md) ·
> Test plan and latest results: [`test-plan.md`](test-plan.md)

---

## Contents

- [Architecture](#architecture)
  - [System context](#system-context)
  - [Containers and services](#containers-and-services)
  - [Network and private connectivity](#network-and-private-connectivity)
- [Request and token flow](#request-and-token-flow)
- [Security model](#security-model)
  - [Identities and app roles](#identities-and-app-roles)
- [Conversation history and memory](#conversation-history-and-memory)
- [Document ingestion](#document-ingestion)
- [Kill switch](#kill-switch)
- [Observability](#observability)
- [Audit envelope](#audit-envelope)
- [Agent evals](#agent-evals)
- [Repository layout](#repository-layout)
- [Components](#components)
- [Prerequisites](#prerequisites)
- [Local development](#local-development)
- [Deploy to Azure](#deploy-to-azure)
- [Testing](#testing)
- [Operations and troubleshooting](#operations-and-troubleshooting)
- [Known limitations](#known-limitations)

---

## Architecture

### System context

Who and what the platform talks to. Everything inside the box is in one resource group and
defined in Terraform (`infra/`); people's access is a separate operator-applied configuration
(`infra/access`).

```text
  Employees (browser)                          Operators and developers
  chatbot: ask, rate answers, history,         az login · make · kill switch CLI · Phoenix UI ·
  long-term memory opt-in                      Log Analytics / Sentinel · access review
          │ HTTPS, Entra user token                      │ ARM and Entra tokens (own identity)
          ▼                                              ▼
  ┌────────────────────────────────────────────────────────────────────────────────────┐
  │ STSS Pilot 1 platform (Azure, resource group rg-stss-architecture-design, eastus)    │
  │ Front Door + WAF · APIM gateway · agents, MCP and jobs on Container Apps ·         │
  │ Service Bus · AI Search · Storage · Key Vault · Azure OpenAI · Content Safety ·    │
  │ doc ingestion Function · App Insights / Log Analytics / Sentinel · Phoenix evals   │
  └──────┬──────────────────────┬─────────────────────┬────────────────────────▲───────┘
         │ sign-in, validation, │ web_search queries  │ approval emails        │ OIDC: plan,
         │ OBO, groups claim    │ (outbound-checked)  │ (automatic kill)       │ apply, deploy
         ▼                      ▼                     ▼                        │
  Microsoft Entra ID      Grounding with Bing    Office 365 (Outlook    GitHub Actions
  (Free tier: groups,     Search → public web    connection, kill       ci.yml · cd.yml ·
  app roles, no P1)                              switch approvers)      deploy.yml ·
                                                                        access-review.yml
```

### Containers and services

```text
                       ┌───────────────────────────────────┐
                       │   React/TS chatbot (static site)  │
                       │   MSAL sign-in (Entra ID)         │
                       └───────────────┬───────────────────┘
                                       │ HTTPS: user token (scope agent_access)
                                       │ POST /supervisor/a2a/tasks → 202 + task ID
                                       │   with X-Conversation-Id, X-Turn-Id (per turn)
                                       │ then GET /supervisor/a2a/tasks/{id} until done
                                       │ also /supervisor/conversations[/…], …/feedback,
                                       │   /supervisor/memory/settings
                                       ▼
                       ┌───────────────────────────────────┐
                       │   Azure Front Door + WAF (edge)   │
                       │   /*            → static website  │
                       │   /supervisor/* → APIM            │
                       └───────────────┬───────────────────┘
                                       ▼
                       ┌───────────────────────────────────────┐
                       │   APIM (Consumption, TLS 1.2+)        │
                       │   token only: no subscription keys    │
                       │   kill switch fragment (503 if killed)│
                       │   validate-jwt · turn IDs · logging   │
                       │   platform access gate (else 403)     │
                       │   /supervisor/* → Supervisor (ACA)    │
                       │   /openai/*     → Azure OpenAI        │
                       │     (Agent app role only, else 403)   │
                       │   /governance/kill-switch → state     │
                       │     (named value kill-switch-state)   │
                       │   /governance/agents → agents.yaml    │
                       │     + live kill switch status         │
                       │   outbound facades (caller allow-list,│
                       │     caller's token forwarded as is):  │
                       │     /content-safety /keyvault /tables │
                       │     /feedback-blob /blob /search      │
                       │     /foundry /mcp                     │
                       └───────┬───────────────────────┬───────┘
     user token, APIM MI       │                       │  APIM MI token
     token (Gateway role),     │                       │  (only OpenAI role
     X-User-Id, turn IDs       ▼                       ▼  holder, keys off)
              ┌──────────────────────────┐  ┌─────────────────────┐
              │  Supervisor (ACA)        │  │  Azure OpenAI       │
              │  POST: moderate · OBO ·  │  │  gpt-6-luna,        │
              │    seal · queue → 202    │  │  gpt-5-mini (its    │
              │  GET: task state (owner) │  │  fallback), embed-  │
              │  /conversations, /memory │  │  dings, eval deps   │
              │  inbox worker: context · │  └─────────────────────┘
              │    route · seal · fan out│   task state: Table supervisortasks
              │    · aggregate · moderate│   history: Table conversations
              │    · store the answer    │   (st<prefix>state, via APIM /tables)
              └──────┬────────────▲──────┘   memory: index user-lt-memory (/search)
             publish │            │ receive
                     ▼            │
    ┌─────────────────────────────┴────────────────────────────┐
    │  Service Bus topic agent-tasks (sessions, TTL 5 min)     │
    │  sub supervisor-inbox    target='supervisor' AND         │
    │                          message_type='request'          │
    │  sub hr, sub research    target='<specialist>'           │
    │  sub supervisor-replies  message_type='reply'            │
    │  messages carry the sealed MCP token (never the user's   │
    │  token), traceparent and baggage (turn IDs)              │
    └────────┬────────────────────────┬────────────────────────┘
             ▼                        ▼
    ┌─────────────────┐      ┌─────────────────┐
    │ HR specialist   │      │ Research        │   no HTTP task endpoint; unseal the
    │ (ACA)           │      │ specialist (ACA)│   token (own Key Vault key), verify,
    └────────┬────────┘      └────────┬────────┘   call MCP, call /openai with own MI
             └──────────┬─────────────┘
                        ▼  APIM /mcp: user's MCP token (OBO, scope tool_access)
              ┌──────────────────────────┐
              │  MCP server (ACA)        │
              │  ai_search · web_search  │
              │  key_vault · storage_docs│
              │  web_search: outbound    │
              │    check before Bing     │
              └────┬────────────────┬────┘
                   │                │
  APIM /search,    ▼                ▼  APIM /foundry (MCP managed identity, no key):
  /blob, /keyvault (MCP MI, no key):   Foundry project web-search (aif-stsspilot)
     AI Search (index hr-docs)         agent stss-pilot-web-search (gpt-4.1-mini)
     Blob Storage (hr-docs)              → Grounding with Bing Search (bing-stsspilot)
     Key Vault (policy secrets)          → public web

  Supervisor, specialists → APIM /openai with their own MI token (Agent app role)
  Supervisor (prompt, answer), MCP (tool input) → APIM /content-safety → Content Safety
                  (own MI, fails closed)
  Supervisor, specialists → APIM /keyvault → their task-token keys (own MI)
  All four apps → APIM GET /governance/kill-switch, cached 5 s (own MI token;
                  unreadable for 60 s → fail closed, as if globally killed)
  Not through APIM: Service Bus (AMQP), Entra token requests, telemetry (App Insights,
                  Phoenix OTLP export inside the environment)
  Operator CLI (python -m stss_kill_switch) → ARM: named value kill-switch-state
  All apps → Application Insights (traces, logs, metrics; turn.id on each)
           → Log Analytics → Azure Monitor log alerts · Sentinel rules · workbook
  Curator ACA job (every 10 min) → StssTurnEnvelopes() over Log Analytics
           → DCE/DCR (Logs Ingestion API) → StssTurnEnvelope_CL (one row per turn)
  Memory job caj-stsspilot-memory-builder (daily 02:30 UTC) → APIM /tables, /openai,
           /content-safety, /search → long-term memory index (opt-in users only)
  Blob upload/delete in hr-docs → Event Grid → queue doc-events → Function
           func-stsspilot-doc-ingest → APIM /blob, /openai, /search → index hr-docs
  Agents → Phoenix ca-stsspilot-phoenix (internal): redacted agent workflow spans
```

Arrows show the request path of one turn. Every arrow into APIM or a service carries an Entra
token; none carries a key. No agent answers a task over HTTP: the supervisor's HTTP API only
accepts a request (queues it, `202`) and reports its state, and every agent, the supervisor
included, gets its work from Service Bus. The specialists' ingress is internal to the Container
Apps environment (only `/healthz` and the agent card). The supervisor and MCP have external
ingress, because Consumption APIM is not VNet-integrated and reaches them on their public
endpoints: the supervisor accepts only requests carrying APIM's token, and MCP accepts only a
user's delegated MCP token (and APIM `/mcp` admits only tokens issued to the agents app).

| Layer | Resource | Notes |
|---|---|---|
| Edge | Azure Front Door + WAF | Serves the SPA (`/*`) and forwards `/supervisor/*` to APIM, so the SPA and its API share one origin |
| Gateway | APIM Consumption (`apim-stsspilot`) | User traffic (`/supervisor`), all LLM calls (`/openai`), the kill switch state (`/governance/kill-switch`), the agent registry with each agent's kill switch status (`/governance/agents`, from `infra/agents.yaml`) and the outbound facades `/content-safety`, `/keyvault`, `/tables`, `/feedback-blob`, `/blob`, `/search`, `/foundry`, `/mcp` (`infra/apim_outbound.tf`, see [Security model](#security-model)); Entra tokens only, no subscription keys. TLS 1.0/1.1 and SSL 3.0 disabled on both sides |
| Agents | ACA apps `ca-stsspilot-supervisor`, `ca-stsspilot-hr`, `ca-stsspilot-research` (one per supervisor/specialist in `infra/agents.yaml`), identities `id-stsspilot-<agent>` | Port 8080 in the container; one image each; 0.5 vCPU / 1 GiB; 1–3 replicas (`min_replicas = 1`: Service Bus work can't wake a replica scaled to zero). Only the supervisor has external ingress and an HTTP API (`POST`/`GET /a2a/tasks`, `/conversations`, `/memory/settings`) |
| Tools | ACA app `ca-stsspilot-mcp` (identity `id-stsspilot-mcp`) | External ingress, reached through APIM `/mcp`; 0–3 replicas; calls Search, Key Vault, Blob Storage and the Foundry project through the APIM facades with its managed identity (narrowly scoped roles) |
| Memory job | ACA job `caj-stsspilot-memory-builder` (identity `id-stsspilot-memory-builder`) | Daily (`memory_job_schedule`, default `30 2 * * *` UTC); builds opt-in users' long-term memory into the AI Search index `memory_index_name` (dev: `user-lt-memory`). See [Conversation history and memory](#conversation-history-and-memory) |
| Doc ingestion | Function `func-stsspilot-doc-ingest` (Flex Consumption, identity `id-stsspilot-doc-ingest`), Event Grid system topic `egst-stsspilot-docs`, queue `doc-events` on `ststsspilotfunc`, dead letters in `ststsspilotevdl` | Terraform module `infra/modules/doc_ingest`; event subscription only with `doc_ingest_events_enabled` (on in dev). See [Document ingestion](#document-ingestion) |
| Messaging | Service Bus namespace `sb-stsspilot`, topic `agent-tasks` | Subscriptions `supervisor-inbox` (user requests), `hr`, `research`, `supervisor-replies`; sessions required, lock 1 min, TTL 5 min, max delivery 3 |
| Task state | Storage account `ststsspilotstate`, table `supervisortasks` | One row per accepted request (`submitted` → `working` → `completed`/`failed`), written by the supervisor through APIM `/tables` |
| Conversation history | Same account, table `conversations` | Each user's conversations, one partition per user; deleted by the user or after 90 days |
| Answer ratings (feedback store) | Same account, table `feedback` and container `feedback` (versioning, 365-day soft delete) | Every rating with the user, the redacted question and answer, the agent workflow and the turn's audit envelope; never deleted. See [Answer ratings](#answer-ratings) |
| AI | Azure OpenAI (`aoai-stsspilot`), Content Safety (`cs-stsspilot`) | Deployments `gpt-6-luna` (`aoai_chat_model`, the agents), `gpt-5-mini` (`aoai_fallback_model`: the agents' client switches to it when `gpt-6-luna` is killed or answers 429/5xx/timeout), `gpt-6-luna-eval` (Phoenix; APIM falls back to `gpt-5-mini-eval`), `gpt-5-mini-eval` (eval judges) and `text-embedding-3-small`. Azure OpenAI: API keys disabled, reachable only through APIM |
| Web search | Foundry account `aif-stsspilot` (project `web-search`, deployment `gpt-4.1-mini`), Grounding with Bing Search `bing-stsspilot` | MCP `web_search` runs a Foundry agent (`stss-pilot-web-search`) with its managed identity (custom least-privilege role); replaces the retired Bing Search v7 API |
| Data | AI Search (`srch-stsspilot`: indexes `hr-docs` and `user-lt-memory`), Storage (`ststsspilotdocs`, container `hr-docs`), Key Vault `kv-stsspilot` | Document-level ACL by Entra group (Terraform-managed groups `stss-pilot-hr-admins`, `stss-pilot-people-managers`). All five storage accounts (`docs`, `web`, `state`, and the Function's `func` and `evdl`) have shared key access disabled (Entra only) |
| Eval platform | ACA apps `ca-stsspilot-phoenix` (internal) and `ca-stsspilot-phoenix-edge` (Front Door origin), PostgreSQL `psql-stsspilot-phoenix` (private endpoint, eastus2 in dev), Front Door endpoint `afd-stsspilot-phoenix` | Terraform module `infra/modules/phoenix`, with `phoenix_enabled` (on in dev). See [Agent evals](#agent-evals) |
| Agent catalog | Azure API Center `apic-stsspilot` (Free) | Terraform module `infra/modules/api_center`, with `api_center_enabled` (on in dev): one API per agent of `infra/agents.yaml`; nothing on the request path reads it |
| Network | VNet `vnet-stsspilot`, private endpoints, Container Apps environment `cae-stsspilot` | See [Network and private connectivity](#network-and-private-connectivity) |
| Observability | Log Analytics `log-stsspilot`, Application Insights `appi-stsspilot`, Sentinel | See [Observability](#observability) |
| Kill switch | APIM named values `kill-switch-state`, `kill-switch-agent-ids`; policy fragment `stss-kill-switch`; API `governance` | Terraform module `infra/modules/kill_switch`; 3 Sentinel rules. See [Kill switch](#kill-switch) |
| Kill switch automation | Logic App `la-stsspilot-kill-switch` (playbook), Container Apps job `caj-stsspilot-kill-switch` and its identity `id-stsspilot-kill-switch`, API connections `con-stsspilot-sentinel` and `con-stsspilot-office365` (approval email), Sentinel automation rule | Terraform module `infra/modules/kill_switch_automation`; 2 Sentinel rules (*Web egress blocked across users*, *Automatic containment failed*); grants in `infra/access`. See [Kill switch](#kill-switch) |
| Audit envelope | Table `StssTurnEnvelope_CL`, DCE `dce-stsspilot-audit`, DCR `dcr-stsspilot-turn-envelope`, ACA job `caj-stsspilot-turn-curator` (identity `id-stsspilot-turn-curator`) | Terraform module `infra/modules/audit_envelope`; 4 workspace functions and a hunting query. See [Audit envelope](#audit-envelope) |

Names come from `name_prefix = "stsspilot"` and resource group `rg-stss-architecture-design`, set
for the `dev` stage (the pilot) in [`infra/env/dev/stage.tfvars`](infra/env/dev/stage.tfvars).

What runs where (images from ACR `crstsspilot`, pulled with each workload's own identity):

```text
 Container Apps environment cae-stsspilot (subnet snet-stsspilot-aca, Consumption profile)
 ┌─ apps ───────────────────────────────────────────────────────────────────────────────┐
 │ ca-stsspilot-supervisor     agents/supervisor   external ingress :8080   1–3 replicas │
 │ ca-stsspilot-hr             agents/hr           internal ingress :8080   1–3          │
 │ ca-stsspilot-research       agents/research     internal ingress :8080   1–3          │
 │ ca-stsspilot-mcp            mcp-server          external ingress :8080   0–3          │
 │ ca-stsspilot-phoenix        eval/phoenix + Entra sign-in sidecar, internal :6006   1  │
 │ ca-stsspilot-phoenix-edge   eval/phoenix (nginx), external :8080, Front Door only 1–2 │
 ├─ jobs ───────────────────────────────────────────────────────────────────────────────┤
 │ caj-stsspilot-turn-curator     audit/turn-curator   schedule */10 * * * *             │
 │ caj-stsspilot-memory-builder   jobs/memory-builder  schedule 30 2 * * * (UTC)         │
 │ caj-stsspilot-kill-switch      jobs/kill-switch     manual, started by the playbook   │
 └──────────────────────────────────────────────────────────────────────────────────────┘
 Outside it: func-stsspilot-doc-ingest (Azure Functions Flex Consumption, zip package)
             la-stsspilot-kill-switch (Logic App playbook) · SPA on the static website
```

### Network and private connectivity

```text
                 Internet
                    │
     ┌──────────────┴──────────────┐
     ▼                             ▼
 afd-stsspilot (Front Door +    afd-stsspilot-phoenix (same WAF policy wafstsspilot)
 WAF, Prevention mode)               │ X-Azure-FDID checked by the edge app
  /*            → ststsspilotweb $web │
  /supervisor/* → APIM               ▼
     │                         ca-stsspilot-phoenix-edge ──► ca-stsspilot-phoenix (internal)
     │                         (both in cae-stsspilot, below)
     ▼
 apim-stsspilot (Consumption: public, not VNet-integrated)
     │ public endpoints only: supervisor and MCP ingress, Azure OpenAI, Content Safety,
     │ Key Vault, Storage, AI Search, Foundry (their public network access stays enabled)
     ▼
 ┌─ vnet-stsspilot 10.0.0.0/16 ──────────────────────────────────────────────────────────┐
 │ snet-stsspilot-aca 10.0.2.0/23 (delegated to Microsoft.App/environments, NSG)         │
 │   cae-stsspilot: agents, MCP, Phoenix, jobs                                           │
 │ snet-stsspilot-pe 10.0.1.0/24 (NSG): private endpoints + private DNS zones            │
 │   pe-stsspilot-openai   → aoai-stsspilot       privatelink.cognitiveservices.azure.com │
 │   pe-stsspilot-search   → srch-stsspilot       privatelink.search.windows.net          │
 │   pe-stsspilot-kv       → kv-stsspilot         privatelink.vaultcore.azure.net         │
 │   pe-stsspilot-stdocs   → ststsspilotdocs blob privatelink.blob.core.windows.net       │
 │   pe-stsspilot-acr      → crstsspilot          privatelink.azurecr.io                  │
 │   pe-stsspilot-psql-phoenix → psql-stsspilot-phoenix (public access off; eastus2 in    │
 │                              dev)            privatelink.postgres.database.azure.com │
 └──────────────────────────────────────────────────────────────────────────────────────┘
 Not in the VNet: Service Bus (AMQP, public), the doc ingestion Function and its storage,
 Log Analytics / App Insights ingestion
```

The private endpoints give workloads in the VNet private name resolution to those services
(`infra/modules/network`), but every one of them except Phoenix's PostgreSQL keeps public network
access: APIM Consumption, which fronts all outbound HTTP, reaches them publicly. Only the PostgreSQL
server is private-only. The supervisor's and MCP's ingress is public for the same reason, and each
admits only the tokens described in [Security model](#security-model).

---

## Request and token flow

One turn, end to end (each number is explained in the steps below the diagram):

```text
  SPA       FD + APIM   supervisor   task table   agent-tasks     inbox     specialist       MCP
   │            │            │            │            │            │            │            │
   │─ 1 POST ──►│            │            │            │            │            │            │
   │            │─ 2 ───────►│            │            │            │            │            │
   │            │            │─ 3 ───────►│            │            │            │            │
   │            │            │─ 4 ────────┼───────────►│            │            │            │
   │◄─ 5 202 ───┼────────────│            │            │            │            │            │
   │            │            │            │            │─ 6 ───────►│            │            │
   │            │            │            │◄─ 7 ───────┼────────────│            │            │
   │            │            │            │            │◄─ 8 ───────│            │            │
   │            │            │            │            │─ 9 ────────┼───────────►│            │
   │            │            │            │            │            │            │─ 10 ──────►│
   │            │            │            │            │            │            │◄─ 11 ──────│
   │            │            │            │            │◄─ 12 ──────┼────────────│            │
   │            │            │            │            │─ 13 ──────►│            │            │
   │            │            │            │◄─ 14 ──────┼────────────│            │            │
   │─ 15 GET ───┼───────────►│            │            │            │            │            │
   │            │            │─ 16 ──────►│            │            │            │            │
   │◄─ 17 ──────┼────────────│            │            │            │            │            │

  1  POST /supervisor/a2a/tasks: user token (agent_access), X-Turn-Id, X-Conversation-Id
  2  APIM: kill switch → validate-jwt → platform access gate → adds X-Gateway-Authorization
     (APIM MI, Gateway role) and X-User-Id; turn IDs checked
  3  supervisor (HTTP): both tokens, rate limit, turn_started, kill switch, prompt moderated
     (/content-safety), OBO → MCP token, sealed with task-token-supervisor (/keyvault);
     task `submitted` in table supervisortasks (/tables)
  4  request message: target=supervisor, message_type=request, session = task ID
  5  202 Accepted, task ID, Location, Retry-After: 2
  6  inbox worker (any supervisor replica): subscription supervisor-inbox; age, kill switch,
     unseal, verify the MCP token
  7  task `working`; context per destination (history, memory), router LLM (/openai, own MI)
  8  per target: delegation, kill switch and label checks; token sealed with
     task-token-<target>; one task per specialist (or the supervisor answers a general
     question itself, route supervisor:general, and skips 8–13)
  9  subscription hr / research (filter target='<specialist>'): age, kill switch, unseal with
     its own key, verify, delegation
  10 MCP /tools/call through APIM /mcp with the user's MCP token
  11 tool result (documents trimmed by group_ids, web answer with citations)
  12 reply (message_type=reply, same session) after the specialist's LLM call (/openai)
  13 subscription supervisor-replies: collect (~2 min), aggregate (LLM), moderate
  14 task `completed` or `failed` with the answer; turn recorded in table conversations;
     turn_completed logged
  15 GET /supervisor/a2a/tasks/{id} through Front Door and APIM (same policy), every
     Retry-After, ×1.5 backoff up to 5 s, for up to 6 minutes
  16 task read: owner only (404 otherwise); still pending after 600 s → `failed`
  17 state, and the answer once `completed`
```

1. **Sign-in.** The SPA signs the user in with MSAL and gets an Entra token for
   `api://stss-pilot-agents/agent_access` (the *agents app*). Anyone in the tenant can sign in (the
   app does not require assignment); APIM decides who gets through (below). Each message is one
   **turn**: the SPA
   (`frontend/src/api.ts`) sends `POST /supervisor/a2a/tasks` with the token, a fresh
   `X-Turn-Id` (a UUID, also sent as `task_id` in the body, which the server ignores) and
   `X-Conversation-Id` (the chat's ID).
2. **APIM** (`infra/modules/apim/policies/agent.xml`), in order:
   - the **kill switch fragment** returns 503 (`X-STSS-Kill-Switch: engaged`) if a global kill or
     a kill of agent `supervisor` is engaged, before any authentication;
   - `validate-jwt` checks the user token (audience `api://stss-pilot-agents`);
   - the **platform access fragment** (`stss-platform-access`) admits the user only if their
     `groups` claim contains an agent user group or an environment group; anyone else gets 403
     with a message the chatbot shows ([security model](#security-model));
   - APIM gets its own managed identity token for the agents app (`Gateway` app role) and puts it
     in `X-Gateway-Authorization`, and puts the user's object ID in `X-User-Id` (the supervisor
     rate-limits on it). Client-supplied values of both are always replaced;
   - `X-Turn-Id` is kept if it matches `^[A-Za-z0-9._:-]{1,64}$`, else replaced with a new GUID;
     a malformed `X-Conversation-Id` is blanked; a client `baggage` header is dropped. APIM's App
     Insights diagnostic logs both headers.
3. **Supervisor intake** (`POST /a2a/tasks`, `stss_shared/agent_app.py`, `task_intake.py`).
   Requires both tokens (`REQUIRE_GATEWAY_TOKEN=true`), so its public ingress can't be used to
   bypass APIM, then applies the per-user rate limit. It **starts the turn** (binds the turn IDs as
   OpenTelemetry baggage, logs `turn_started`, echoes `X-Turn-Id` on the response, errors
   included), checks its own kill switch (global or agent `supervisor`; 503), and moderates the
   prompt with Content Safety (400 if blocked). It then **submits the task**: it exchanges the user
   token (on-behalf-of, via a federated credential on its managed identity) for an **MCP-only
   token** (`api://stss-pilot-mcp/tool_access`), seals it with its **own** Key Vault key
   `task-token-supervisor`, records the task as `submitted` in the task store (Table Storage
   `supervisortasks`, through APIM `/tables`), and publishes a request message to `agent-tasks`
   (target `supervisor`, session ID = task ID). It answers **`202 Accepted`** with the task ID,
   `Location: tasks/{id}` and `Retry-After: 2`. The turn stays open (`turn_completed` comes later).
4. **Polling.** The SPA polls `GET /supervisor/a2a/tasks/{id}` (same APIM policy and tokens) with
   a fresh MSAL token each time, honouring `Retry-After`, backing off ×1.5 up to 5 s, and gives up
   after 6 minutes. Only the task's owner can read it (another user's task ID gets 404). A task
   still `submitted` or `working` after `TASK_RESULT_TIMEOUT_SECONDS` (600 s) is reported as
   `failed` (timed out). A `failed` task's message becomes the error the chatbot shows.
5. **Supervisor inbox worker** (`InboxWorker`). Reads the next session of subscription
   `supervisor-inbox` (any replica), drops tasks older than `TASK_MAX_AGE_SECONDS` (240 s), checks
   the kill switch (agent `supervisor`, route `gateway:supervisor`), unwraps the token with its own
   key, verifies it is a delegated MCP token, and marks the task `working`. It builds a separate
   **context** for each destination from the caller's own labelled history and memory, and a
   standalone rewrite of the message per destination
   ([Conversation history and memory](#conversation-history-and-memory)). It asks the LLM which
   specialists to use (the router prompt is built from the `route` lines of `infra/agents.yaml`:
   `hr`, `research`); with none, it answers a simple general question itself (kill switch route
   `supervisor:general`). It checks the **delegation policy** for the user's groups, and that each
   rewrite's labels may go to that specialist (else a `context_withheld` security event).
   It encrypts the MCP token it already holds (no second OBO) per specialist (AES-256-GCM, content
   key wrapped with the specialist's Key Vault RSA key `task-token-<specialist>`, RSA 3072) and
   publishes one task per specialist. Before publishing, each target is checked against the kill
   switch (agent `<target>`, route `supervisor:<target>`); a killed or denied target is reported as
   an error and nothing is published for it. Messages carry the W3C `traceparent` and the turn's
   `baggage`, so every hop continues the same trace and turn. The user's own token is never
   published. Its LLM calls go to APIM `/openai` with its **own managed identity** (`Agent` app
   role), not the user's token.
6. **Specialist.** Accepts the next Service Bus session, drops tasks older than
   `TASK_MAX_AGE_SECONDS`, checks the kill switch (agent `<self>`, route `<source>:<self>`; a killed
   task gets an error reply and is completed, not dead-lettered), unwraps the token with **its own**
   key only (through APIM `/keyvault`), verifies it is a delegated MCP token, re-checks delegation,
   then calls MCP through APIM `/mcp` with it. It calls `/openai` with its **own managed identity**,
   which holds the `Agent` app role (APIM admits only tokens with that role; anything else,
   including a plain user token, gets 403). Specialists have no HTTP task endpoint.
7. **MCP.** Validates the MCP token (delegated only; app-only tokens get 401), takes the user's
   groups **only from the token**, checks the kill switch (agent `mcp`, route `*:<tool>`; 503 if
   killed), moderates tool input, and runs the tool. Every tool calls its service with **MCP's
   managed identity** through an APIM facade (`/search`, `/blob`, `/keyvault`, `/foundry`; no key).
   AI Search results are filtered by `group_ids`, blobs by metadata, Key Vault secrets by
   `KEY_VAULT_SECRET_POLICY`. `web_search` runs a Foundry agent with Grounding with Bing Search
   (and first checks the kill switch for its model). Every web query first passes the **outbound
   check** (`mcp_server/tools/outbound_check.py`): a restricted term from the Key Vault secret
   `OUTBOUND_TERMS_SECRET`, an email, phone number, US SSN or IBAN, or an amount of 1,000 or more
   blocks it before it leaves the tenant (security event `outbound_blocked`; fails closed if the
   term list can't be read).
8. **Reply and result.** The specialist replies to `supervisor-replies` in the task's session; the
   inbox worker collects replies (up to about 2 minutes, session lock auto-renewed) and aggregates
   them with the LLM. If every specialist the question needs was denied by the delegation policy,
   the answer is "I encountered an issue while processing your request because you lack permission
   or access to the <assistant>"; on a partial denial the answer says so plainly (no group names or
   policy text). It moderates the answer (a censored answer is replaced by a fixed refusal),
   stores the task as `completed` or `failed` (a kill → "This assistant is temporarily
   unavailable"; no answer at all, because routing or every specialist failed, or any other
   error → the generic failure message, details in the logs), records the
   turn in the user's history (table `conversations`: the prompt, the answer and each specialist's
   reply with its labels) and logs `turn_completed` with the turn's outcome and duration since the
   request was accepted.

**Who calls what, with which credential:**

| Caller | Target | Credential | Role or scope that admits it |
|---|---|---|---|
| User (SPA) | Front Door → APIM `/supervisor` (`POST /a2a/tasks`, `GET /a2a/tasks/{id}`) | User token, MSAL | Scope `agent_access` on the agents app; the user must be in an agent user group or an environment group (APIM fragment `stss-platform-access`, else 403) |
| APIM | Supervisor `/a2a/tasks` | User token (forwarded) + APIM system MI token in `X-Gateway-Authorization` | `Gateway` app role on the agents app |
| APIM | Azure OpenAI | APIM system MI | `Cognitive Services OpenAI User` (the only OpenAI role assignment) |
| Supervisor, hr, research | APIM `/openai` | Own user-assigned MI token for `api://stss-pilot-agents` | `Agent` app role (granted because each lists `openai` under `calls` in `infra/agents.yaml`) |
| Supervisor | Entra (OBO) | Federated identity credential on the agents app for its MI (no secret) | Agents app pre-authorized for `api://stss-pilot-mcp/tool_access`. Every agent listing `mcp` under `calls` gets such a credential: only the supervisor, the one agent that exchanges tokens (the specialists use the sealed MCP token on the message) |
| Supervisor | Key Vault keys `task-token-*` (APIM `/keyvault`) | Own MI | `Key Vault Crypto Service Encryption User` on each key (wrap; its own `task-token-supervisor` also unwrap) |
| hr, research | Key Vault key `task-token-<self>` (APIM `/keyvault`) | Own MI | Same role, own key only (unwrap) |
| Supervisor, hr, research | Service Bus `agent-tasks` | Own MI | `Data Sender` on the topic, `Data Receiver` on its own subscription (the supervisor: `supervisor-replies` and `supervisor-inbox`) |
| Supervisor | Table `supervisortasks` (APIM `/tables`) | Own MI | `Storage Table Data Contributor` on that one table |
| Supervisor | Tables `conversations` and `feedback` (APIM `/tables`), container `feedback` (APIM `/feedback-blob`) | Own MI | `Storage Table Data Contributor` on each table, `Storage Blob Data Contributor` on the container |
| Supervisor | Long-term memory index (APIM `/search`) | Own MI | `Search Index Data Contributor` on that index only (reads at each turn, deletes with the user's history) |
| hr, research | MCP `/tools/call` (APIM `/mcp`) | The user's OBO token from the task | Delegated scope `tool_access` |
| MCP | AI Search, Blob Storage, Key Vault (APIM `/search`, `/blob`, `/keyvault`) | MCP MI | `Search Index Data Reader` on index `hr-docs`; `Storage Blob Data Reader` on container `hr-docs`; `Key Vault Secrets User` per policy secret and on `outbound_terms_secret` |
| MCP | Foundry project `web-search` (APIM `/foundry`) | MCP MI | Custom role `stsspilot Foundry agent runner` |
| Supervisor, MCP, memory job | Content Safety (APIM `/content-safety`) | Own MI | `Cognitive Services User` (supervisor: from `content_safety` under `calls`; the specialists don't moderate and don't list it) |
| Supervisor, hr, research, MCP | APIM `/governance/kill-switch` | Own MI token for `api://stss-pilot-agents` | A token for the agents app that passes the platform access gate: an app role other than `User` (every agent, MCP and the kill-switch job hold `KillSwitch.Read`, which alone gives no `/openai` access), or a user in an agent user group or environment group (the kill switch CLI) |
| Memory job | Table `conversations` (APIM `/tables`), memory index (APIM `/search`), APIM `/openai` | Memory job MI | `Storage Table Data Contributor` on `conversations`, `Search Index Data Contributor` on the memory index, `Agent` app role; no Search service role (can't create indexes) |
| Doc ingestion Function | Container `hr-docs` (APIM `/blob`), index `hr-docs` (APIM `/search`), APIM `/openai`; its queue | Function MI | `Storage Blob Data Reader` on `hr-docs`, `Search Index Data Contributor` on `hr-docs`, `Agent` app role; queue and runtime roles on `ststsspilotfunc` |
| Phoenix | APIM `/openai` | Phoenix MI token for `https://cognitiveservices.azure.com` | APIM checks its object ID and admits only `gpt-6-luna-eval` and `gpt-5-mini-eval` (with `phoenix_llm_enabled`) |
| Agents | Phoenix OTLP (inside the environment) | Phoenix system API key (Key Vault reference `phoenix-ingest-key`) | `Key Vault Secrets User` on that secret only |
| Curator job | Log Analytics (query), DCR (ingest), ACR; table and container `feedback` (directly, not through APIM) | Curator MI | `Log Analytics Reader` on the workspace, `Monitoring Metrics Publisher` on the DCR, `AcrPull`; `Storage Table Data Contributor` on table `feedback`, `Storage Blob Data Contributor` on container `feedback` |
| Operator (`az login`) | APIM named value `kill-switch-state` | Operator's ARM token | `API Management Service Contributor` on `apim-stsspilot` |

**APIM outbound facades** (`infra/apim_outbound.tf`, policy
`infra/modules/apim/policies/passthrough.xml`). Every HTTP call the agents and MCP make goes
through APIM; the apps' endpoint settings point at these paths (for example
`KEY_VAULT_URL=<gateway>/keyvault`, `MCP_SERVER_URL=<gateway>/mcp`, `TASK_TOKEN_KEYS` →
`<gateway>/keyvault/keys/<name>`; output `outbound_api_urls`). Each facade checks the kill switch
(global, route `*:<facade>`), validates the caller's own token for that backend's audience (v1
and v2 issuers), returns 403 unless the token's `azp`/`appid` is in its caller list, checks the
kill switch for the calling agent, and forwards the request with the **caller's token unchanged**.
APIM does not call the backend with its own identity, so each backend still authorizes each
caller's identity and the roles above stay as narrow as before.

| Facade | Backend | Admitted callers (`azp`/`appid`) |
|---|---|---|
| `/content-safety` | Content Safety | The agents whose `calls` list `content_safety` (the supervisor today), MCP and memory job managed identities |
| `/keyvault` | Key Vault (task-token keys; MCP: policy secrets and the outbound term list) | Supervisor, hr, research and MCP managed identities |
| `/tables` | Table endpoint of `ststsspilotstate` | Supervisor (tasks, history, ratings) and memory job (`conversations` only, by RBAC) managed identities |
| `/feedback-blob` | Blob endpoint of `ststsspilotstate` (the `feedback` container, by RBAC) | Supervisor managed identity |
| `/blob` | Blob endpoint of `ststsspilotdocs` | MCP and doc ingestion Function managed identities |
| `/search` | AI Search (RBAC scopes each caller to its index) | MCP (`hr-docs`, read), supervisor (memory index), memory job (memory index, write), doc ingestion Function (`hr-docs`, write) managed identities |
| `/foundry` | Foundry account host (web search project) | MCP managed identity |
| `/mcp` | MCP server | The agents app (the client of the user's OBO token for MCP) |

Not through APIM: Service Bus (AMQP), Entra token requests and telemetry (Application Insights,
and the agents' trace export to Phoenix inside the environment). APIM Consumption reaches the
backends on their public endpoints, so their public network access must stay enabled.

**Tokens at scale.** Every process uses one Azure credential (`stss_shared/azure_auth.py`:
`credential()`, `async_credential()`), so Content Safety, Key Vault, task tokens, Service Bus,
telemetry, the documents index and web search share one token cache: one token request per scope
per hour per process. The OBO exchange (`stss_shared/obo.py`) caches exchanged tokens per (user
token, scope) until a minute before expiry in an LRU of 10,000 entries, shares one in-flight
exchange among concurrent requests for the same user and scope, and retries 429/5xx/network
errors up to 3 times, honouring `Retry-After` (at most 10 s). It never falls back to forwarding
the user's token.

Details: [`infra/README.md`](infra/README.md) (identities, roles, policies),
[`backend/README.md`](backend/README.md) (code), [`backend/mcp_server/README.md`](backend/mcp_server/README.md).

---

## Security model

- **No static secrets in the services.** No APIM subscription keys exist; the apps get no keys or
  connection strings. ACA apps use user-assigned **managed identities** for Service Bus, Content
  Safety, Key Vault, ACR, AI Search, Blob Storage, APIM `/openai` and the web search Foundry
  project. OBO uses a **federated identity credential** (no client secret). Keys still held in
  configuration: the Bing key in the Foundry project connection (also in Terraform state, as are
  the account keys of AI Search and Content Safety). AI Search and Content Safety still have their
  account keys enabled, but no service uses them; `CONTENT_SAFETY_KEY` and `SEARCH_API_KEY` are
  for local dev only. The workflows have no secrets (OIDC).
- **Secretless storage.** All five storage accounts (`ststsspilotdocs`, `ststsspilotweb`,
  `ststsspilotstate`, and the doc ingestion Function's `ststsspilotfunc` and `ststsspilotevdl`) have
  shared key access disabled and default to Entra authorization, with no
  public blob access, no cross-tenant replication, TLS 1.2 and HTTPS only. Account keys and SAS
  tokens don't work; every client (agents, MCP, ingestion, the deploy workflow, Storage Explorer)
  must sign in with Entra and hold a data role. Terraform creates them with `azapi` (azurerm 3.x
  reads the data plane with the account key). The Terraform state account `ststsstfstate` has no
  shared keys either.
- **APIM can't be bypassed.** The supervisor's `/a2a/tasks` requires APIM's managed identity token
  (`Gateway` app role) as well as the user's token. Specialists have internal ingress and no HTTP
  task endpoint. MCP's ingress is external so that APIM can reach it, but it accepts only
  delegated MCP tokens, and APIM `/mcp` admits only tokens issued to the agents app. Azure OpenAI
  has API keys disabled and APIM's managed identity is the only principal with an OpenAI role, so
  `/openai` is the only way in. Phoenix's LLM features use it too, with its managed identity's
  token, on its own deployments only: `gpt-6-luna-eval`, which APIM swaps for `gpt-5-mini-eval`
  when it is killed or answers 429/5xx (response header `X-STSS-Model-Fallback`), so Phoenix never
  uses the agents' quota.
- **Permissions from the agent registry.** Each agent's `calls` in `infra/agents.yaml` (`openai`,
  `mcp`, `content_safety`) is exactly what Terraform grants its managed identity
  (`infra/modules/identity`): the `Agent` app role, a federated credential on the agents app for
  OBO, and `Cognitive Services User` on Content Safety; nothing by default. Every agent also gets
  `KillSwitch.Read` (it fails closed without it). Today the supervisor lists all three and hr and
  research only `openai` (`test_agent_registry.py` fails if a specialist's code starts to
  exchange tokens or moderate without declaring it). The plan rejects unknown values, `calls` on a
  tool, and more than 20 agents calling `mcp` (Entra's limit of federated credentials per app).
- **APIM on every outbound call.** The agents' and MCP's HTTP calls go through the
  [outbound facades](#request-and-token-flow), each with a caller allow-list and the kill switch,
  and keep the caller's own token, so least privilege per identity is unchanged.
- **Service Bus in front of every agent.** No agent does work on an HTTP request: user requests
  are queued for the supervisor's inbox worker, and specialists receive only Service Bus tasks.
- **Platform users only.** The agents app does not require assignment (on Entra ID Free an app
  cannot be assigned to a group), so APIM decides instead: the policy fragment
  `stss-platform-access` (`infra/modules/apim/policies/platform_access_fragment.xml`, created in
  `infra/apim_platform_access.tf`), included right after `validate-jwt` on `/supervisor`,
  `GET /governance/kill-switch` and `GET /governance/agents`, admits a token holding any app role
  of the agents app other than `User` (the managed identities' `Agent`, `Gateway` and
  `KillSwitch.Read`; ingestion users' `Agent`), or a user whose `groups` claim contains one of
  the named value `platform-user-groups` (the agent user groups and the environment groups
  developers, operators and admins). Groups are transitive, so members of a nested team group
  count. Everyone else gets 403 with a JSON `detail` that the chatbot shows; a user in more than
  200 groups (no `groups` claim) is refused (fail closed). The `User` app role still exists but is
  no longer assigned and the gate ignores it. Passing the gate grants nothing by itself:
  `/openai` still requires `Agent`, and which specialists answer is decided by the agent user
  groups (a user in the HR group only still gets nothing delegated to research).
- **Task results for their owner only.** `GET /a2a/tasks/{id}` returns a task only to the user
  whose token submitted it (anyone else gets 404). Task records hold the caller's object ID and
  the answer (capped at 30,000 characters), never a token.
- **People's access is separate from CI.** Group memberships, people's app role assignments,
  operators' data-plane roles and the GitHub CI identities are a separate Terraform configuration
  (`infra/access`) applied only by an operator. The CI apply identity can manage the platform but
  not its own or anyone's access ([CI/CD](#cicd)). People are listed in committed YAML files
  under `infra/env/<stage>/people/`, one per group, changed in pull requests (`.github/CODEOWNERS`
  names who approves each file) and applied by an operator after the merge. Every Entra group is
  named `<group_name_prefix><name>` (default `stss-pilot-`), checked at plan time.
  `make access-review` (also weekly, `.github/workflows/access-review.yml`) reports the platform
  groups' owners and members and flags disabled accounts, users with no chatbot turn in 30 days,
  guests and groups without owners; it changes nothing.
- **Identity only from tokens.** Every hop takes `oid`/`groups` from a validated Entra token,
  never from request bodies or message fields.
- **Delegation policy** (`DELEGATION_POLICY` env var): which Entra groups may use which
  specialist, checked by the supervisor before publishing and again by the specialist. Terraform
  creates one user group per specialist (`stss-pilot-hr-agent-users`,
  `stss-pilot-research-agent-users`; members in `infra/env/<stage>/people/agent-users/<agent>.yaml`,
  set by `infra/access`)
  and builds the policy from their IDs, so only members get answers from that specialist.
  `delegation_policy` overrides it. A user denied every specialist the question needs is told they
  lack access to that assistant, without group names or policy text.
- **Scoped tokens.** MCP accepts only delegated (user) tokens for its own API, obtained by OBO;
  app-only tokens get 401 (`validate_user_token`).
- **Secrets per caller.** The MCP `key_vault` tool returns only secrets listed for the caller's
  groups in `KEY_VAULT_SECRET_POLICY` (Terraform `key_vault_secret_policy`); unlisted secrets are
  denied and the default `{}` denies all. MCP's identity can read only the secrets named in that
  policy (one role assignment per secret, none by default), so `list_secrets` lists the policy's
  secrets the caller may read, not the vault.
- **Narrow data roles.** MCP holds Search Index Data Reader on the `hr-docs` index only and Storage
  Blob Data Reader on the `hr-docs` container only. The agents read no Key Vault secrets (only their
  task-token keys).
- **Sealed task tokens.** Bus messages carry only ciphertext; each specialist can unwrap only its
  own key, and the requests in `supervisor-inbox` are sealed with the supervisor's own key. With a
  tenant configured, unsealed or unsealable tokens are rejected (fail closed).
- **Short-lived tasks.** Message TTL 5 minutes; workers drop tasks older than 240 s.
- **Least-privilege `/openai`.** Only tokens with the `Agent` app role (the agents' managed
  identities, and from `infra/access` the GitHub deploy identity and the `ingestion:` users of
  `people/app-roles.yaml`); plain
  user tokens get 403, so users
  reach the LLM only through the agents. No gateway rate limit (on Consumption `rate-limit` counts
  per subscription key and `rate-limit-by-key` is unavailable); the limits are the per-user rate
  limit in the supervisor and MCP, the Azure OpenAI deployment quota and the token budget alert.
- **Document-level trimming.** The user's group claims drive the `group_ids` OData filter in
  AI Search and the blob metadata check in Storage. Demo:
  [`docs/demo-runbooks/KB-access-trimming-demo-runbook.md`](docs/demo-runbooks/KB-access-trimming-demo-runbook.md).
- **Labelled context, checked egress.** Reused history and memory carry sensitivity labels set by
  the platform, and each destination agent receives only what its label policy allows
  ([Conversation history and memory](#conversation-history-and-memory)); a query for an agent
  whose data leaves the tenant (research, Bing) gets a generic rewrite and then the MCP outbound
  check.
- **Content Safety fails closed.** Prompts, answers and MCP tool input are moderated; errors block
  content instead of passing it through.
- **Hardened gateway.** TLS 1.2+ only; a global APIM policy strips backend-identifying headers and
  returns generic error bodies.
- **Containment.** A kill switch stops an agent, a delegation or tool route, a model, or
  everything within seconds, and fails closed if its state can't be read ([Kill switch](#kill-switch)).
- **Turn IDs are correlation, not identity.** `X-Turn-Id`/`X-Conversation-Id` come from the
  client and are only format-checked by APIM; the caller in every audit record (`CallerOid`)
  always comes from the validated token.
- **Security events.** Rejected tokens, gateway bypass attempts, delegation denials, task-token
  tampering, denied secret reads, Content Safety blocks, rate limiting, withheld context, blocked
  web queries and kill switch changes and refusals are logged as structured events and watched by
  Sentinel ([Observability](#observability)).

> See `docs/plans/build-scope.md` for the full security and governance section and open questions.

### Identities and app roles

Entra objects from `infra/modules/identity` (and `infra/modules/phoenix`); assignments to people
come from `infra/access` (people files), never from the platform apply.

```text
 agents app  api://stss-pilot-agents  (does not require assignment: APIM gates instead)
 ├─ scope agent_access ◄── frontend SPA app (MSAL), Azure CLI (preauthorize_azure_cli)
 ├─ app role Gateway ─────────► APIM system MI          (supervisor requires it)
 ├─ app role Agent ───────────► agents listing `openai` · memory job · doc ingestion Function
 │                              · infra/access: GitHub deploy identity, `ingestion:` users
 ├─ app role KillSwitch.Read ─► every agent · MCP · kill-switch job
 ├─ app role User ────────────► no longer assigned (the gate ignores it)
 └─ federated credentials ────► MI of each agent listing `mcp` (OBO client, no secret)

 MCP app  api://stss-pilot-mcp
 └─ scope tool_access ◄── agents app pre-authorized (OBO: user token → MCP-only token)

 Phoenix app (phoenix_enabled): app roles Phoenix.Admin / Member / Viewer ◄── infra/access

 Entra groups (prefix stss-pilot-, members from infra/env/<stage>/people/*.yaml)
 ├─ agent user groups  stss-pilot-hr-agent-users, stss-pilot-research-agent-users
 │    → DELEGATION_POLICY and APIM named value platform-user-groups
 ├─ document groups    stss-pilot-hr-admins, stss-pilot-people-managers → group_ids in documents
 ├─ environment groups (azure_ad_groups: developers, operators, admins) → Contributor on the
 │    resource group, and platform-user-groups
 └─ team groups        stss-pilot-team-<key> (created by infra/access from teams.yaml; owners
      manage members), nested into the groups above

 User-assigned managed identities (Azure RBAC, see "Who calls what")
   id-stsspilot-supervisor · -hr · -research · -mcp · -memory-builder · -doc-ingest ·
   -turn-curator · -kill-switch · -phoenix ; APIM: system-assigned
```

---

## Conversation history and memory

Design: [`docs/plans/conversation-history-and-memory.md`](docs/plans/conversation-history-and-memory.md);
code: `stss_shared/conversation_store.py`, `context.py`, `labels.py`, `memory_store.py`,
`memory_builder.py`, `backend/memory_job/`.

```text
 SPA ── /supervisor/conversations (list, open, delete one, delete recent/all)
     ── /supervisor/conversations/{c}/turns/{t}/feedback (rating)
     ── /supervisor/memory/settings (long-term memory opt-in; off deletes it)
                    │ supervisor, caller's own partition only (oid from the token)
                    ▼
 conversations table (st<prefix>state, one partition per user, via APIM /tables)
   conversation · turn (prompt, combined answer, labels) · reply per specialist (labels) ·
   summary per (conversation, agent) · memory setting; sidebar 30 days, purged after 90

 Each turn, in the supervisor's inbox worker (context.py):
   current conversation: last CONTEXT_CURRENT_TURNS (10) turns, prompts + each agent's reply
   other conversations of the last SHORT_TERM_DAYS (10): per-agent summaries within
     CONTEXT_SHORT_MEMORY_TOKENS, 0 = off (the default: summaries neither read nor written)
   long-term memory (opt-in): items of conversations 10–90 days old, own and current
     groups, relevance × time decay, ≤ MEMORY_ITEMS (5) within CONTEXT_LONG_MEMORY_TOKENS
          │
          ▼ per destination (hr, research, general, aggregation), labels.may_receive:
   caller still in every document group of the piece · piece's source group accepted ·
   sensitivity ≤ destination max · external egress (research) receives general only
          │
          ▼ standalone rewrite per destination (generic query for external egress)
   may_send check on the rewrite's labels → else not sent (security event context_withheld)
          │
          ▼ route · fan out · aggregate → record_turn (turn, replies, labels)

 caj-stsspilot-memory-builder, daily 02:30 UTC, users who opted in (memory_builder.py):
   conversations 10–90 days old, not yet built → distil ≤ 5 facts per agent (that agent's
   labels) + facts from the user's general prompts → moderate → embed → memory index
   (memory_index_name; dev user-lt-memory) via APIM /tables, /content-safety, /openai,
   /search; deletes items whose conversation is gone or past retention
```

- **Labels** (`labels.py`): every reusable piece carries `source_agent`, `document_groups` (the
  access groups of the documents it came from, reported by MCP `ai_search`) and `sensitivity`
  (`general` < `confidential` < `restricted`: the highest of its groups' sensitivities from
  `DOCUMENT_GROUP_SENSITIVITY`, else the agent's default). Labels are set by the platform, never
  by an agent's text; a reply that doesn't report its documents gets the agent's maximum (fail
  closed). Each agent's policy (`default`, `max`, `group`, `accepts`, `egress`) comes from
  `labels` in `infra/agents.yaml`, as `AGENT_LABEL_POLICY`; an agent missing from it fails closed.
- **Short-term memory is off by default** (`context_short_memory_tokens = 0`): summaries of the
  user's other recent conversations are neither read nor written. The current conversation's last
  10 turns and opt-in long-term memory are unaffected; with it off, memory items of the user's
  other recent conversations are no longer skipped, since no summary stands in for them.
- **Long-term memory** is off per user until they opt in (`PUT /memory/settings`); opting out
  deletes their items. Deleting a conversation, or Forget everything, deletes its memory items
  first (if they can't be deleted, nothing is). Terraform's `context_long_memory_tokens` defaults
  to 30,000, the same as the code's own default.
- **The memory index** has no default name and is created by an operator before the apply that
  grants the roles on it: `make memory-index MEMORY_INDEX_NAME=<name>`. The job's identity can
  write documents in that index only (no Search service role). `make memory-job-run` starts a run
  now; `make memory-job-status` shows the last runs.

---

## Document ingestion

Two paths fill the documents index `hr-docs`, both with the index definition in
`stss_shared/doc_index.py` (`make doc-index DOC_INDEX=<name>` creates or updates it) and embeddings
from `text-embedding-3-small` through APIM `/openai` (`Agent` app role):

```text
 Operators: make ingest_local                 Event-driven: a blob is uploaded to or deleted
 (backend/ingestion_local, as your az login)  from ststsspilotdocs / hr-docs (.md, .txt)
   │ HR sample corpus, manifest group names        │ BlobCreated / BlobDeleted
   │ → Entra object IDs (DOCUMENT_GROUP_IDS)       ▼
   │                                         Event Grid system topic egst-stsspilot-docs
   │                                           │ (undeliverable: ststsspilotevdl / deadletter)
   │                                           ▼
   │                                         queue doc-events on ststsspilotfunc
   │                                           │ pulled by the host with the Function's MI
   │                                           │ (no trigger endpoint, no function key)
   │                                           ▼
   │                                         func-stsspilot-doc-ingest (Flex Consumption,
   │                                           id-stsspilot-doc-ingest, ≤ 2 instances);
   │                                           failed 12 times → doc-events-poison
   │ Search, Blob directly;                    │ APIM /blob (read blob + metadata),
   │ APIM /openai (embeddings)                 │ /openai (embeddings), /search (upsert, or
   ▼                                           ▼ delete by source_blob)
 AI Search index hr-docs: one document per file, group_ids (ACL), source_blob, 1536-dim vector
 Blob Storage hr-docs: the documents, group_ids in metadata (MCP storage_docs checks it)
```

- `make ingest_local` needs you under `ingestion:` in `people/app-roles.yaml` (the `Agent` app
  role) and in `people/operators.yaml` (data roles); its settings default to Terraform outputs.
- The event subscription is created only with `doc_ingest_events_enabled` (on in dev); events
  wait in the queue until the code is deployed, so it can be on from the first apply. The handler
  reads the blob's current state, so redeliveries and out-of-order events are safe.
- The Function package is published by `deploy.yml` (`functions` input, on in CD).
  `scripts/doc-ingest-rollout.sh` walks a stage through the rollout (`infra`, `reindex`, `enable`,
  `verify`, `status`). Details: [`backend/ingest_docs/README.md`](backend/ingest_docs/README.md).

---

## Kill switch

Mode 1 incident containment ([`backend/kill_switch/README.md`](backend/kill_switch/README.md),
design in `docs/SAE_AI_Incident_Containment_and_Kill_Switch_Design_Updated.docx`). An operator
engages a kill with a CLI; APIM and every service refuse the killed calls.

```text
 operator (az login)                                 APIM apim-stsspilot
 python -m stss_kill_switch engage ...                ┌──────────────────────────────────────┐
        │ ARM PATCH named value (If-Match ETag)      │ named value kill-switch-state        │
        └───────────────────────────────────────────►│   base64 JSON {version, kills[]}     │
                                                     │ fragment stss-kill-switch → 503       │
                                                     │   /supervisor/*  agent supervisor    │
                                                     │   /openai/*      model, calling agent│
                                                     │   outbound facades  route, caller    │
                                                     │ GET /governance/kill-switch (JSON)   │
                                                     └──────────────────┬───────────────────┘
                                                                        │ read on demand,
                                                                        │ cached 5 s (MI token)
               ┌───────────────────────────┬─────────────────────┬──────┴────────────────┐
               ▼                           ▼                     ▼                       ▼
          supervisor                  hr specialist        research specialist      MCP server
          /a2a/tasks, inbox worker,   bus worker,          bus worker,              /tools/call,
          general answer, fan-out,    LLM, MCP client      LLM, MCP client          web_search model
          LLM client

 Also reading the state: the memory job and the doc ingestion Function (their /openai calls).
 Enforced only in APIM: Phoenix (agent phoenix, by its client ID in kill-switch-agent-ids).
 Engaged automatically: caj-stsspilot-kill-switch, after an approval (see below).
```

**Scopes** (narrowest first; prefer the narrowest that contains the incident):

| Scope | Target | Stops |
|---|---|---|
| `route` | `<source>:<target>`, e.g. `supervisor:hr`, `hr:ai_search`, `*:web_search`, `supervisor:*`, `*:keyvault` | One delegation, tool path or APIM outbound facade (facades only as `*:<facade>`). `*:*` is refused (use `global`) |
| `agent` | `supervisor`, `hr`, `research`, `mcp`, `phoenix` | That agent serving, receiving delegated work, calling models and tools (`phoenix`: its `/openai` calls) |
| `model` | Deployment, e.g. `gpt-6-luna` | Every call to that model by any agent; the agents' chat calls then fall back to `gpt-5-mini` (kill both to stop them). Phoenix's `gpt-6-luna-eval` falls back to `gpt-5-mini-eval` in APIM |
| `global` | `*` | Every governed call. The CLI requires `--confirm-global` |

**State.** One source of truth: the APIM named value `kill-switch-state` (base64 JSON with a
version and the list of kills; each kill records `reason`, `incident_id`, `engaged_by`,
`engaged_at`). APIM reads it on every request, so APIM enforcement is immediate. The services read
it through the governance API and cache it for `KILL_SWITCH_REFRESH_SECONDS` (5 s), which is the
longest a replica keeps serving after a kill. Terraform creates the state empty and then ignores
its value, so `terraform apply` never releases an engaged kill. The CLI refuses targets that are
not in the agent manifest (`backend/kill_switch/stss_kill_switch/data/agent_manifest.json`).

**Fail mode.** Closed. A service that cannot read the state for `KILL_SWITCH_MAX_STALE_SECONDS`
(60 s), or has never read it, behaves as if a global kill were engaged and refuses everything
(`KILL_SWITCH_FAIL_MODE=open` is for local dev only). With `KILL_SWITCH_STATE_URL` empty (the `.env.example`
default for local runs) the kill switch is disabled; `file:///path` reads a local state file.
Terraform sets it on all four apps to `<apim>/governance/kill-switch`, with
`KILL_SWITCH_TOKEN_SCOPE=api://stss-pilot-agents/.default` and `AGENT_ROLE` (`supervisor`, `hr`,
`research`, `mcp`), which tells each process which agent it is.

**Where it is enforced:**

| Point | Code | Checks | When killed |
|---|---|---|---|
| `apim.agent_facade` | `infra/modules/apim/policies/agent.xml` (before `validate-jwt`) | global, agent `supervisor` | 503, `X-STSS-Kill-Switch: engaged` |
| `apim.aoai` | `infra/modules/apim/policies/aoai.xml` (before and after `validate-jwt`) | global, model in the path; then the calling agent (token `azp`/`appid` → `kill-switch-agent-ids`) | 503 |
| outbound facades | `infra/modules/apim/policies/passthrough.xml` (before and after `validate-jwt`) | global, route `*:<facade>` (e.g. `*:keyvault`); then the calling agent | 503 |
| `a2a_tasks` | `stss_shared/agent_app.py` (`POST`, supervisor) | global, this agent | 503, nothing queued; turn outcome `killed` |
| `general` | `agents/supervisor/app.py` (inbox worker) | agent `supervisor`, route `supervisor:general` | The supervisor declines to answer a general question itself |
| `fan_out` | `stss_shared/message_bus.py` (supervisor) | agent `<target>`, route `supervisor:<target>` | Target reported as an error, nothing published |
| `agent_worker` | `stss_shared/message_bus.py` (specialists, and the supervisor's inbox worker) | this agent, route `<source>:<this>` (`gateway:supervisor` for the inbox) | Specialist: error reply, message completed; `agent.tasks` outcome `killed`. Inbox: task `failed` ("temporarily unavailable"), turn outcome `killed`, but only for a route kill such as `*:supervisor`: a global or `agent supervisor` kill also closes the supervisor's own `/tables` facade, so the result cannot be stored (message dead-lettered, turn `incomplete`; the SPA's polls get APIM's 503 meanwhile) |
| `aoai_client` | `stss_shared/aoai_client.py` | this agent, model | `KillSwitchEngaged`, no HTTP call |
| `mcp_client` | `stss_shared/mcp_client.py` | this agent, route `<this>:<tool>` | `KillSwitchEngaged`, no HTTP call |
| `mcp.tools_call` | `mcp_server/app.py` | agent `mcp`, route `*:<tool>` | 503 |
| `mcp.web_search` | `mcp_server/tools/web_search.py` | model `WEB_SEARCH_AGENT_MODEL` | Refused before the Foundry agent runs |

A request already in flight is stopped at the next point it reaches. MCP can't tell which agent
called it (the OBO token's `azp` is the shared agents app), so agent-specific tool routes such as
`hr:ai_search` are enforced in the calling agent's `McpClient`. The CLI accepts only targets in
the agent manifest. It lists the APIM outbound facades, so `*:keyvault`, `*:search`, `*:foundry`
and the others can be engaged (APIM refuses that backend for every caller; a facade route with a
source such as `supervisor:keyvault` is refused, since APIM would never match it), and `verify`
probes them. It has no `gateway` source: stop the inbox with `*:supervisor`.

**Operate it** (as yourself, `az login`; writing needs *API Management Service Contributor* on
`apim-stsspilot`):

```bash
make kill-switch-status                      # = cd backend/kill_switch && python -m stss_kill_switch status

cd backend/kill_switch
python -m stss_kill_switch engage agent hr \
  --reason "HR answers leaking restricted docs" \
  --incident INC0012345 \
  --verify
python -m stss_kill_switch engage route '*:web_search' --reason "..." --incident INC0012346
python -m stss_kill_switch engage model gpt-6-luna --reason "..." --incident INC0012347
python -m stss_kill_switch engage global '*' --confirm-global --reason "..." --incident INC0012348
python -m stss_kill_switch release agent hr --verify
python -m stss_kill_switch release-all
python -m stss_kill_switch verify agent hr --released   # after a release: expect it open again
python -m stss_kill_switch verify                       # every engaged kill still enforced
python -m stss_kill_switch manifest                     # the governed inventory
```

`--verify` (or `verify`) measures how long the governance endpoint took to serve the new version,
probes APIM without a token (a killed scope answers 503 with `X-STSS-Kill-Switch: engaged`, an open
one 401), and prints a KQL query showing each replica acknowledging the version. Defaults:
`--resource-group rg-stss-architecture-design`, `--apim-name apim-stsspilot`; `--file PATH` uses a
local state file for drills. Releasing only reverses the technical command: confirm root cause,
remediation and approval first.

**Evidence and detection.** Each replica logs `kill_switch_state_changed` when it picks up a new
version, and every refusal is logged as `kill_switch_blocked` (with enforcement point, scope,
target, incident ID and caller); APIM traces its own refusals (`source stss-kill-switch`). Sentinel
rules: *STSS: Kill switch engaged* (High), *STSS: Kill switch failing closed (state unavailable)*
(Medium), *STSS: Calls blocked by the kill switch* (Low); saved search *Kill switch activity*. A
specialist `killed` outcome also counts toward the existing "specialist failures" alert.

**Automatic containment.** Sentinel can engage one kill without an operator at the keyboard,
but not without a person's approval:

```text
outbound check blocks web queries (5+ in 15 min, 2+ users)
  ─► Sentinel incident "STSS: Web egress blocked across users (automatic containment)"
  ─► automation rule ─► playbook la-stsspilot-kill-switch (Logic App, managed identity)
  ─► approval email to kill_switch_approvers via con-stsspilot-office365 (Approve / Reject, 15 min)
  ─► Approve: job caj-stsspilot-kill-switch (identity id-stsspilot-kill-switch) runs
       python -m stss_kill_switch engage route '*:web_search' --reason "auto: ..." \
         --incident SENTINEL-<n> --verify
  ─► incident comment (decision, approver, kill, result)
```

Reject engages nothing. No answer, an answer from an unlisted address, or a failed email engages
nothing and raises *STSS: Automatic containment failed* (High). The job runs the same CLI in
automation mode, which only engages kills mapped in Terraform, never `global` or `agent
supervisor`, never releases, and allows at most 3 automatic kills an hour. A person always
releases. The roles that allow any of this are granted only by the operator-applied access
configuration (`infra/access/kill_switch_automation.tf`). Turned on per stage with
`kill_switch_automation_enabled` and `kill_switch_approvers` (on in dev); details and the drill in
[`backend/kill_switch/README.md`](backend/kill_switch/README.md#automatic-containment), demo in
[`docs/demo-runbooks/kill-switch-demo-runbook.md`](docs/demo-runbooks/kill-switch-demo-runbook.md).

---

## Observability

Every app sets up OpenTelemetry in `stss_shared/telemetry.py` and exports **traces, logs and
metrics** to Application Insights with the Azure Monitor exporters. Application Insights is
workspace-based, so everything is queryable in the Log Analytics workspace `log-stsspilot`.

| Signal | Table | Content |
|---|---|---|
| Traces | `AppRequests`, `AppDependencies` | FastAPI and HTTPX calls plus custom spans; one trace runs APIM → supervisor intake → Service Bus (W3C `traceparent`) → supervisor inbox worker → Service Bus → specialist → APIM `/mcp` → MCP. Every span carries `turn.id` and `conversation.id` |
| Logs | `AppTraces` | App logs (INFO and up). `Properties.event_category` is `conversation` (redacted prompt/answer), `security` or `turn` (`turn_started`/`turn_completed`), with `turn_id` on every record |
| Metrics | `AppMetrics` | `llm.tokens.total`, `llm.tokens.prompt`, `llm.tokens.completion`, `llm.request.duration`, `agent.tasks` (outcomes include `killed`), `agent.task.duration`, `agent.fanout.results`, `security.events`. Not tagged with the turn (unbounded dimension) |
| Console | `ContainerAppConsoleLogs_CL` | Raw container stdout/stderr; app log lines are formatted `LEVEL logger [turn=<id> trace=<id>]: message` |
| Platform | `ContainerAppSystemLogs_CL`, `AzureMetrics`, `AzureDiagnostics` | Container events, per-app CPU/memory/replica metrics and Azure OpenAI `RequestResponse` logs (diagnostic settings from `infra/modules/audit_envelope`), plus the other resources' diagnostics |
| Audit | `StssTurnEnvelope_CL` | One curated record per conversation turn ([Audit envelope](#audit-envelope)) |

Apps appear as `AppRoleName` `stss-pilot.<service>` (for example `stss-pilot.supervisor`,
`stss-pilot.specialist-hr`); APIM as `apim-stsspilot <region>`.

**Security events** (`AppTraces`, `Properties.event_type`): `token_rejected`, `gateway_bypass`,
`app_token_as_user`, `delegation_denied`, `task_token_invalid`, `task_token_rejected`,
`content_blocked`, `rate_limited`, `secret_access_denied`, `context_withheld` (a rewrite's labels
may not go to its destination), `outbound_blocked` (a web query stopped by the outbound check),
`kill_switch_state_changed`, `kill_switch_blocked`. Each has `reason`, `caller_oid`, `client_ip` and `agent`, and the turn ID
when raised inside a turn.

### Answer ratings

Each answer in the chatbot has 👍 / 👎 (click the selected one again to clear it). The SPA calls
`PUT /supervisor/conversations/{conversation}/turns/{turn}/feedback` with `{"rating": "up" |
"down" | null}`; only the user who asked can rate a turn (404 otherwise). There is no comment
box.

**The feedback store** ([`stss_shared/feedback_store.py`](backend/shared/stss_shared/feedback_store.py),
module notes in [backend/README.md](backend/README.md#feedback_store)) keeps every rating with the
user, the turn's redacted question and answer, and the turn's agent workflow, **outside the
user's history**: deleting the conversation, Forget everything and the 90-day history purge never
remove it, and nothing else does. The turn curator later adds the turn's audit envelope. All of
it is in the storage account `st<prefix>state`:

| Where | Written by | When | Holds |
| --- | --- | --- | --- |
| Table `feedback`, one row per rated turn and user | Supervisor | Each rating | The rating, the user, the redacted question and answer (fields below) |
| Container `feedback`, `<user object ID>/<turn ID>.record.json` | Supervisor | Each rating | The same, plus the agent workflow and every rating change |
| Container `feedback`, `<user object ID>/<turn ID>.trace.json` | Turn curator ([`feedback_traces.py`](backend/audit_envelope/curator/feedback_traces.py)) | Once, 15+ minutes after the turn (the next curator run after its envelope is stored) | The turn's audit envelope |

**Table `feedback`** (PartitionKey = turn ID, RowKey = user object ID: the turn ID is chosen by
the client, so it is unique only together with the user):

| Field | Meaning |
| --- | --- |
| `rating` | `up`, `down`, or `none` (the user cleared it; the row stays) |
| `rated_at`, `first_rated_at` | Latest and first rating time (Unix seconds, UTC) |
| `caller_oid` | The user's Entra object ID (from the validated token) |
| `caller_name` | The user's display name (`name` claim) |
| `caller_username` | The user's sign-in name (`preferred_username`, or `upn` in v1 tokens) |
| `conversation_id`, `turn_id` | The rated turn (`turn_id` = `TurnId` in the audit envelope) |
| `accepted_at` | When the question was asked (Unix seconds, UTC) |
| `question_redacted`, `answer_redacted` | The question and the final answer, redacted (see below), up to 30,000 characters each |
| `answer_sensitivity` | The answer's sensitivity label (`general`, `confidential`, `restricted`) |
| `record_blob` | Name of the record blob |
| `trace_status` | `pending` (waiting for the envelope), `complete`, or `missing` (no envelope a day after the turn) |
| `trace_blob`, `trace_at` | Name of the trace blob and when the curator wrote it (set when `complete` or `missing`) |
| `trace_id` | The turn's W3C trace ID, from its envelope (set with `complete`) |
| `phoenix_status` | `pending` after every rating change, then `synced` once the curator has copied it to the eval platform as the trace annotation `user_feedback`, or `missing` (no such trace in Phoenix a day after the turn) |
| `phoenix_at`, `phoenix_trace_url` | When it was copied, and the turn's trace in the Phoenix UI (set with `synced`) |

**`<oid>/<turn>.record.json`**:

| Field | Meaning |
| --- | --- |
| `schema_version` | `1` |
| `user` | `oid`, `name` (display name), `username` (sign-in name) |
| `conversation_id`, `turn_id`, `accepted_at` | The rated turn |
| `question_redacted`, `answer_redacted` | As in the table |
| `question_labels`, `answer_labels` | `source_agent`, `document_groups`, `sensitivity` of the question (the context its rewrite used) and of the answer |
| `memories_redacted` | The long-term memory items the answer used ("Memories used"), redacted |
| `steps` | The **agent workflow**: one entry per specialist the supervisor routed to, with `agent`, `question_redacted` (the question that agent was given), `answer_redacted` (its reply) and `labels` |
| `rating` | The current rating |
| `ratings` | **Every rating change**, oldest first: `rating`, `rated_at` |

**`<oid>/<turn>.trace.json`**: the turn's stored envelope as is, every column of
[Envelope columns](backend/audit_envelope/README.md#envelope-columns): the route (`RoutedTo`),
the agents, every span with its attributes, MCP tool calls, model calls and tokens, gateway calls,
app logs, security events, exceptions, platform logs and metrics. Its list columns may be trimmed
to the 32 KB column limit, as its `TruncatedColumns` says. The envelope itself is deleted after
365 days; this copy is not.

**Redaction.** Every text in the table and the record goes through `stss_shared.redaction.redact()`,
as the logs do (see **Redaction** below), but is not cut to the 8,000-character log limit. Names,
HR details and other free text are not detected, which is why each text keeps its sensitivity
labels. The envelope's text in `trace.json` was redacted when it was logged.

**Protection and access.** Blob versioning keeps every earlier version of a record; deleted or
overwritten blobs and a deleted container can be restored for 365 days
(`feedback_soft_delete_days`). The supervisor has write access to the `feedback` table and
container only, the curator likewise; nothing else in the account. Reads and writes are logged
(`StorageTableLogs`, `StorageBlobLogs`). To browse: portal → `st<prefix>state` → Storage browser
→ Tables → `feedback`, or Blob containers → `feedback`.

More copies of a rating, for the app, for analysis and for evals:

| Where | What | Kept | Use it for |
| --- | --- | --- | --- |
| Turn row in the user's history (`conversations` table) | `feedback`, `feedback_at` | With the conversation | Showing the selected thumb when the conversation is reopened |
| `AppTraces` event `turn_feedback` (`Properties.turn_id`, `conversation_id`, `rating`, `caller_oid`; no text) | Every change | 90 days | Analysis joined with the turn's audit envelope on `TurnId` and `CallerOid` ([queries](backend/audit_envelope/README.md#query)) |
| Phoenix trace annotation `user_feedback` on the turn's trace (label `up` / `down` / `none`, score 1 / 0; annotator: a hash of the user's object ID; no text) | The latest rating per user, copied by the curator ([`phoenix_feedback.py`](backend/audit_envelope/curator/phoenix_feedback.py)) when the eval platform is on | No expiry | Reviewing rated answers with their trace, and the thumbs-down eval dataset ([Agent evals](#agent-evals)) |

**Redaction.** Prompts and answers are logged only after `stss_shared.redaction.redact()`: tokens
and JWTs, emails, US SSNs, card numbers and phone numbers are masked, and text is truncated to
8000 characters. Names and other free-text personal details are **not** detected.

**On top of the data** (in `infra/modules/monitoring`; the kill switch and audit envelope modules
add their own, listed after the table):

| What | Items |
|---|---|
| Azure Monitor log alerts (6) | Specialist failures, specialist timeouts, LLM failures, LLM token budget (`llm_token_budget_per_hour`, default 500,000), app exceptions, security event spike |
| Metric alerts | APIM 5xx/4xx/latency, ACA CPU, Key Vault throttling, Storage availability, WAF, Service Bus dead letters and backlog |
| Sentinel rules (11) | APIM brute force, WAF blocked spike, task-token tampering (High), gateway bypass, token rejections, delegation denials, query to the web blocked (`outbound_blocked`, `context_withheld`), harmful content, rate-limit abuse, repeated Key Vault secret access denials, unauthorized `/openai` callers. App rules map the caller (Entra object ID) and IP as entities |
| Saved searches | Agent logs, conversations (redacted), security events, token usage, APIM errors/latency/traffic/auth failures, WAF, Front Door |
| Workbook | "STSS Pilot Operations Dashboard": requests and failures by app, LLM tokens and latency, specialist outcomes, supervisor results, security events, Sentinel incidents |
| Query pack | `stsspilot-query-pack`: agent performance, token consumption, LLM latency, specialist outcomes, security events, content safety, rate limiting |

Added by the other modules: 3 Sentinel rules and the saved search *Kill switch activity*
(`infra/modules/kill_switch`); 2 Sentinel rules for automatic containment
(`infra/modules/kill_switch_automation`); the workspace functions `StssTurnEnvelopes`,
`StssTurnEnvelope`, `StssTurnTimeline`, `StssRecentTurns` and the Sentinel hunting query *STSS:
conversation turns with security events, failures or blocked content*
(`infra/modules/audit_envelope`); the workbook *STSS agent evals* and a PostgreSQL storage alert
(`infra/modules/phoenix`). That makes 16 Sentinel analytics rules in total.

Alerts notify the action group built from `cost_alert_emails`.

---

## Audit envelope

The Unified Audit Envelope ([`backend/audit_envelope/README.md`](backend/audit_envelope/README.md))
is **one record per conversation turn**: one user prompt and its answer, with everything the
platform recorded for it. Records land in `StssTurnEnvelope_CL`, in the same workspace Sentinel
uses, and are kept 90 days interactive, 365 days in total (the source tables keep 30 days).

```text
 SPA           X-Conversation-Id (per chat), X-Turn-Id (per message)
  │
  ▼
 APIM          agent.xml: keep or generate X-Turn-Id, blank a bad X-Conversation-Id,
  │            drop client baggage; APIM's App Insights diagnostic logs both headers
  ▼
 Supervisor    POST: start_turn(): IDs → OpenTelemetry baggage; turn_started;
  │            X-Turn-Id on the response (202 or error)
  ▼            Service Bus message properties: traceparent + baggage
 Supervisor    inbox worker: same trace, same turn IDs; turn_completed when the
 inbox worker  answer is stored (record_turn_completed)
  │
  ▼            Service Bus message properties: traceparent + baggage
 Specialist    same trace, same turn IDs
  │
  ▼            HTTP through APIM /mcp (headers passed through): traceparent + baggage
 MCP           same trace, same turn IDs

 Every service stamps turn.id / conversation.id on spans and logs, [turn=<id> trace=<id>] on
 console lines, and exports to Application Insights / Log Analytics:
  │
  ▼
 Log Analytics   exact (TraceId, turn ID):  AppRequests · AppDependencies · AppTraces ·
  │                                         AppExceptions · ContainerAppConsoleLogs_CL
  │              window (turn ±1 min):      ContainerAppSystemLogs_CL · AzureMetrics ·
  │                                         AzureDiagnostics
  ▼
 StssTurnEnvelopes(start, end)   workspace function (kql/turn_envelopes.kql)
  │
  ▼
 caj-stsspilot-turn-curator      ACA job, every 10 min, lag 15 min, catch-up 2 h,
  │                             identity id-stsspilot-turn-curator
  ▼  Logs Ingestion API
 DCE dce-stsspilot-audit ──► DCR dcr-stsspilot-turn-envelope ──► StssTurnEnvelope_CL
                                                                  │
                                                                  ▼
                              StssTurnEnvelope (latest per turn) · Sentinel hunting query

 The same curator run, for rated turns (direct to Storage with its own MI, not through APIM):
   envelope → feedback/<oid>/<turn>.trace.json (st<prefix>state), table feedback updated
   rating   → Phoenix trace annotation user_feedback (when the Phoenix export is on)
```

**How the IDs flow.** The SPA sends a new `X-Turn-Id` (a UUID; the server's task ID is a
different one) per message and keeps
`X-Conversation-Id` per chat. APIM keeps well-formed IDs, generates a turn ID if it is missing or
malformed, blanks a malformed conversation ID and drops any client `baggage`. The supervisor
(`stss_shared/agent_app.py`) starts the turn (`stss_shared/turn_context.py`): the IDs become
OpenTelemetry baggage, which the default propagators carry over HTTP and, with the `traceparent`,
in Service Bus message properties to the supervisor's inbox worker, the specialists and on to
MCP. A span processor stamps
`turn.id`/`conversation.id` on every span, and a log filter stamps every log record and console
line. The supervisor logs `turn_started` when it accepts the request and returns `X-Turn-Id` on
that response, errors included. A request rejected before it is queued (kill switch, blocked
prompt, queueing failure) logs `turn_completed` at once; an accepted one is *deferred*: the inbox
worker that answers it, on any replica, logs `turn_completed` when it stores the result
(`record_turn_completed`), with the duration measured from acceptance. Outcomes: `completed`,
`blocked_input`, `censored_output`, `killed`, `error`; the envelope query marks a turn
`incomplete` when `turn_completed` is still missing after 10 min.

**What an envelope holds.** Identity and outcome (`TurnId`, `ConversationId`, `TraceId`,
`CallerOid` from the validated token, `ClientIp`, `StartedAt`/`EndedAt`, `Outcome`); the agent
trace (`Spans`, `Agents`, `RoutedTo`, `ToolCalls`, `GatewayCalls`, `LlmCalls`, token counts,
`DurationMs`); app logs (`AppLogs`, `SecurityEvents`, `Exceptions`, `PromptRedacted`/
`AnswerRedacted`, `ContainerLogs`); and platform data (`PlatformLogs`, `EdgeRequests`,
`PlatformMetrics`). App data is matched **exactly** by trace or turn ID; platform data carries no
request IDs, so it is matched by **window** (the resources the turn used, during the turn) and
can be shared by concurrent turns. List columns are capped and trimmed under the 32 KB column
limit; trimmed ones are named in `TruncatedColumns`. Schema:
[`backend/audit_envelope/schema/envelope.schema.json`](backend/audit_envelope/schema/envelope.schema.json).

**Curator and lag.** The job runs every 10 minutes, assembles envelopes for turns that ended at
least 15 minutes ago (so platform logs and metrics have arrived) over a 2-hour window, skips turns
already stored and posts the rest through the Logs Ingestion API. A turn is therefore stored 15–25
minutes after it ends, and missed runs are caught up. For anything newer, query the source tables
live with `StssTurnTimeline` or `StssTurnEnvelopes`.

**Query** (Log Analytics or Sentinel; the turn ID is the `X-Turn-Id` response header):

```kusto
// Stored envelopes, one per turn
StssTurnEnvelope
| where TimeGenerated > ago(1d)
| project TimeGenerated, TurnId, CallerOid, Outcome, DurationMs, TotalTokens, RoutedTo

// One turn, live and time-ordered (no curator lag)
StssTurnTimeline("<turn-id>")

// Find a turn ID by what was asked: recent turns of one caller, with their prompts
StssRecentTurns("<caller-object-id>")

// A whole conversation
StssTurnEnvelope | where ConversationId == "<conversation-id>" | order by StartedAt asc

// Assemble envelopes for any window, before the curator has run
StssTurnEnvelopes(ago(2h), now())
```

Backfill a window with `python curator.py --start … --end …` in `backend/audit_envelope/curator/`
(the Logs Ingestion API accepts data at most 2 days old); `--dry-run` prints instead of uploading.

---

## Agent evals

The eval platform ([`backend/eval/README.md`](backend/eval/README.md)) runs Arize Phoenix with
its **own store of agent workflow traces**: routing, delegation, tool calls and LLM calls of each
turn, redacted, and kept with no expiry. It holds no infra or app logs. The agents mark their
workflow spans (`stss_shared.eval_tracing`). Phoenix receives only those, redacted at the source
and again in the exporter. App Insights receives the same spans without their content.

On top of the traces:

- the users' thumbs up/down become Phoenix trace annotations (the curator's last step, `phoenix_feedback.py`);
- `make eval-experiment` runs a golden dataset through the deployed agents, with release gates;
- `make eval-annotate` LLM-judges production turns;
- the workbook **STSS agent evals** shows the scores to stakeholders.

Turn functions and rating rows link to each turn's Phoenix trace. Deployed with
`phoenix_enabled` and then, after `make phoenix-ingest-key` stored the agents' key in Key Vault,
`phoenix_export_enabled` (`infra/modules/phoenix`; both on in dev). People open Phoenix through
its own Front Door endpoint with the WAF and sign in with Entra ID only (app roles
`Phoenix.Admin` / `Member` / `Viewer`, from `phoenix:` in `people/app-roles.yaml`; Admins and
Members can delete traces). Its trace store is a PostgreSQL flexible server reached only through a
private endpoint, with no retention policy and `prevent_destroy`. With `phoenix_llm_enabled`, its
playground, assistant and LLM evaluators call APIM `/openai` with its managed identity on
`gpt-6-luna-eval` (`aoai_phoenix_deployment`), which APIM switches to `gpt-5-mini-eval`
(`aoai_eval_deployment`, also the eval runner's judge) when it is killed or answers 429/5xx. Demo in
[`docs/demo-runbooks/agent-eval-demo-runbook.md`](docs/demo-runbooks/agent-eval-demo-runbook.md).

---

## Repository layout

| Path | Purpose | Docs |
|---|---|---|
| `backend/` | All Python services (one shared library, three agents, MCP server, both ingestion paths, memory job, kill switch, audit envelope curator, eval runner, tests) | [`backend/README.md`](backend/README.md) |
| `backend/shared/stss_shared/` | Shared library: `config`, `auth`, `azure_auth`, `a2a`, `agent_app`, `task_intake` (`submit_task`, `InboxWorker`), `task_store` (task state in Table Storage, in-process without `TASK_STORE_ENDPOINT`), `conversation_store` (history), `context` (context per destination), `labels`, `memory_store`, `memory_builder` (long-term memory), `feedback_store` (kept ratings), `registry` (the agent registry at runtime), `aoai_client`, `mcp_client`, `message_bus`, `obo`, `task_token`, `delegation`, `content_safety`, `rate_limiter`, `telemetry`, `turn_context`, `redaction`, `key_vault`, `doc_index` (the documents index definition, shared by both ingestion paths), `eval_tracing` (agent workflow spans for Phoenix, redacted) | [`backend/README.md`](backend/README.md) |
| `backend/kill_switch/` | Package `stss_kill_switch` (state model, enforcer, guards, APIM controller, agent manifest) and its CLI `python -m stss_kill_switch`; installed into every image | [`backend/kill_switch/README.md`](backend/kill_switch/README.md) |
| `backend/audit_envelope/` | Turn-envelope curator (`curator/`, own Dockerfile, image `audit/turn-curator`), envelope JSON Schema, `scripts/run_kql.py` | [`backend/audit_envelope/README.md`](backend/audit_envelope/README.md) |
| `backend/eval/` | Eval platform: the runner `stss-eval` (datasets, experiments with release gates, LLM judges, online evals), the golden dataset, and the Phoenix image with its Entra sign-in sidecar (`phoenix/`) | [`backend/eval/README.md`](backend/eval/README.md) |
| `backend/agents/supervisor/` | Accepts requests (`202`), then in its inbox worker routes, seals tokens, fans out over Service Bus, aggregates and stores the answer | [`backend/README.md`](backend/README.md) |
| `backend/agents/specialist_hr/` | Service Bus worker: answers from AI Search (group-trimmed) via MCP `ai_search` | [`backend/README.md`](backend/README.md) |
| `backend/agents/specialist_research/` | Service Bus worker: answers from the web via MCP `web_search` (Grounding with Bing Search) | [`backend/README.md`](backend/README.md) |
| `backend/mcp_server/` | MCP tool server: `ai_search`, `web_search`, `key_vault`, `storage_docs` | [`backend/mcp_server/README.md`](backend/mcp_server/README.md) |
| `backend/ingestion_local/` | Operators' ingestion: HR sample corpus, `ingest_local.py` | [`backend/ingestion_local/README.md`](backend/ingestion_local/README.md) |
| `backend/ingest_docs/` | Event-driven ingestion: Azure Function, one blob event → the documents index | [`backend/ingest_docs/README.md`](backend/ingest_docs/README.md) |
| `backend/memory_job/` | The long-term memory job (`memory_job.py`, image `jobs/memory-builder`) and the memory index schema (`create-index`, used by `make memory-index`) | [`backend/memory_job/README.md`](backend/memory_job/README.md) |
| `backend/tests/` | Pytest suite (946 tests): 686 for the services, 169 in `kill_switch/`, 55 in `audit_envelope/`, 36 in `eval/` (the eval runner, `test.sh` 3.18) | [`test-plan.md`](test-plan.md) |
| `frontend/` | React + TypeScript + Vite chatbot with MSAL; `Dockerfile` + `nginx.conf` build an optional nginx image (`make images`; Azure uses the static website) | [`frontend/README.md`](frontend/README.md) |
| `infra/` | Terraform root and modules: `core`, `ai`, `web_search`, `apim`, `search`, `network`, `messaging`, `container_apps` (agents, MCP, memory job), `doc_ingest`, `identity`, `waf`, `monitoring`, `cost`, `kill_switch`, `kill_switch_automation`, `audit_envelope` (with its KQL in `kql/`), `phoenix` (the eval platform, off unless `phoenix_enabled`), `api_center` (off unless `api_center_enabled`); `agents.yaml` (the agent registry); `apim_outbound.tf` (the APIM outbound facades, policy `modules/apim/policies/passthrough.xml`); `apim_platform_access.tf` (the platform access gate) | [`infra/README.md`](infra/README.md) |
| `infra/env/` | One folder per stage (`dev` = the pilot, `staging`, `prod` = templates): `stage.tfvars` (settings), `backend.hcl` (where the state lives), `access.tfvars`, `access-backend.hcl` (committed); `people/` (who may do what: YAML files, one per group, committed and reviewed in pull requests; template `env/people.example/`) | [`infra/README.md`](infra/README.md#apply) |
| `infra/access/` | The access configuration (own state, operator only): GitHub OIDC identities (`github.tf`), GitHub environments and variables (`github_settings.tf`), people's memberships and roles (`people.tf`, `teams.tf`, `directory_roles.tf`) | [`infra/README.md`](infra/README.md#access-configuration) |
| `infra/bootstrap/` | `state-storage.sh`: creates the Terraform state storage (`ststsstfstate`), outside Terraform | [`infra/README.md`](infra/README.md#apply) |
| `scripts/test.sh` | Eight-phase test runner (static checks → unit → integration → app → frontend → end-to-end → kill switch → audit envelope) | [`test-plan.md`](test-plan.md) |
| `scripts/tf-script.sh` | Unattended `terraform apply -auto-approve` for one stage (`TF_STAGE`, default `dev`), in the background, logging to `infra/tf-apply.log` | [`infra/README.md`](infra/README.md) |
| `scripts/github-setup.sh` | `scripts/github-setup.sh [stage]`: signs in to `gh`, then `make access-init access-plan`, asks, and `make access-apply` (the GitHub environments and variables) | — |
| `scripts/access_review.py` | The read-only access review (`make access-review`, weekly workflow): Graph JSON batching (20 requests per `$batch`), throttled requests retried, next pages followed | [Security model](#security-model) |
| `scripts/doc-ingest-rollout.sh` | Rolls the doc ingestion Function out to a stage through the workflows (`infra`, `reindex`, `enable`, `verify`, `status`, `all`) | [Document ingestion](#document-ingestion) |
| `docs/` | `plans/` (`build-scope.md`: scope and design; `conversation-history-and-memory.md`), `demo-runbooks/` (kill switch, audit envelope, agent eval and access-trimmed knowledge base demos); `addnl/` (decks and agendas, gitignored) | — |
| `.github/workflows/` | `ci.yml` (checks and a read-only plan), `cd.yml` (plan, manual apply and deploy of `main` to dev), `deploy.yml` (images, jobs, rollout, doc ingestion Function, SPA, optional ingestion and Phoenix), `access-review.yml` (weekly access review) | [CI/CD](#cicd) |
| `Makefile` | Developer shortcuts (`make help`) | — |
| `.env.example` | Backend environment template | — |
| `test-plan.md` | Every `test.sh` check with its latest status | — |

---

## Components

| Component | Tech | Description |
| --- | --- | --- |
| **Supervisor** | FastAPI (Python) + Service Bus worker | `POST /a2a/tasks`: starts the conversation turn, enforces the kill switch, moderates the prompt, exchanges and seals the MCP token, records and queues the task, answers `202`. `GET /a2a/tasks/{id}`: the task's state and answer (owner only). Inbox worker (subscription `supervisor-inbox`): builds the labelled context per destination, routes with the LLM (its managed identity) or answers a general question itself, enforces delegation, labels and the kill switch, fans out over Service Bus, aggregates and moderates the replies, stores the answer and the turn. `/conversations`, `/memory/settings`: the caller's own history, ratings and memory opt-in; a daily purge of history older than 90 days. |
| **HR specialist** | Service Bus worker (FastAPI serves `/healthz` and the agent card only) | Pulls tasks from subscription `hr`; calls MCP `ai_search` with the user's MCP token; answers with the LLM using its managed identity. |
| **Research specialist** | Service Bus worker (FastAPI serves `/healthz` and the agent card only) | Pulls tasks from subscription `research`; calls MCP `web_search` (external egress: receives general context only). |
| **MCP server** | FastAPI | Validates MCP tokens, trims by token groups, moderates tool input, runs `ai_search`, `key_vault` and `storage_docs` against AI Search, Key Vault and Blob Storage with its managed identity (through the APIM facades), and `web_search` as a Foundry agent with Grounding with Bing Search, after the outbound check. |
| **Ingestion (operators)** | Python | Creates the `hr-docs` index and uploads HR documents with `group_ids` (manifest group names mapped to Entra object IDs via `DOCUMENT_GROUP_IDS`) and 1536-dimension embeddings (through APIM `/openai`, which needs the `Agent` app role: the `ingestion:` users of `people/app-roles.yaml` or the GitHub deploy identity), and to Blob Storage. |
| **Frontend** | React + TS + MSAL | Chat UI calling `/supervisor` through Front Door → APIM: posts each message (`X-Conversation-Id`, `X-Turn-Id`), then polls the task until it is `completed` or `failed` (up to 6 minutes). |
| **Kill switch** | Python package + CLI, APIM policy fragment | Holds the kill state in APIM, enforces it in APIM and in every service, fails closed. See [Kill switch](#kill-switch). |
| **Doc ingestion Function** | Python, Azure Functions (Flex Consumption) | Pulls blob events of `hr-docs` from a storage queue and upserts or deletes the matching document in the index. See [Document ingestion](#document-ingestion). |
| **Memory job** | Python, scheduled ACA job | Daily, distils opt-in users' conversations 10–90 days old into labelled memory items. See [Conversation history and memory](#conversation-history-and-memory). |
| **Turn curator** | Python, scheduled ACA job | Every 10 minutes, assembles one audit envelope per finished turn and writes it to `StssTurnEnvelope_CL`; copies envelopes and ratings for rated turns. See [Audit envelope](#audit-envelope). |
| **Eval platform** | Arize Phoenix on ACA, PostgreSQL, `stss-eval` runner | Stores redacted agent workflow traces with no expiry; datasets, experiments with release gates, LLM judges. See [Agent evals](#agent-evals). |
| **Infra** | Terraform (azurerm 3.x, azuread 2.x, azapi 2.x; remote state in Azure Storage) | Everything above plus identities, Entra groups, RBAC, private endpoints, monitoring, Sentinel, budget and the API Center catalog, per stage (`infra/env/<stage>/`), with the agents from `infra/agents.yaml`. People's access and the CI identities are the separate access configuration (`infra/access`). |

---

## Prerequisites

- Python 3.11+, Node 20+, Docker (for local runs; `az acr build` needs no local Docker)
- Terraform 1.17.0 (the version CI/CD pins and that writes the state; an older one can't read it),
  Azure CLI (`az login`; Terraform also runs `az storage blob service-properties update` to switch
  on the static website, a data-plane setting)
- Owner on the target resource group, plus Entra rights to create app registrations, app roles,
  app role assignments and security groups (see [`infra/README.md`](infra/README.md#prerequisites));
  Storage Blob Data Contributor on the state container (`ststsstfstate`/`tfstate`)
- For the access configuration (`infra/access`): an operator who can grant Microsoft Graph
  application permissions (Global Administrator or Privileged Role Administrator), and the GitHub CLI (`gh auth login`; `GITHUB_TOKEN` with admin rights on the repository)
- For the end-to-end and monitoring tests: Log Analytics Reader on `log-stsspilot` and the
  `log-analytics` CLI extension (`az extension add --name log-analytics`)

---

## Local development

```bash
# 1. Configure environment
cp .env.example .env                              # APIM, Search, Service Bus, web search values
cp frontend/.env.example frontend/.env.local

# 2. Install the shared library and service dependencies into your venv
make install
make frontend-install

# 3. Run the services you need with uvicorn (see backend/README.md#running-locally)
cd backend && uvicorn agents.supervisor.app:app --port 8100 --reload

# 4. Run the frontend with the Vite dev server
make dev-frontend                                 # http://localhost:5173
```

Local ports: supervisor `8100`, research `8101`, hr `8102`, MCP `8200`, frontend `5173` (Vite dev
server). The dev server proxies `/supervisor/*` straight to the supervisor with the prefix
stripped. Set `AGENT_ROLE` (`supervisor`, `hr`, `research`, `mcp`) for each service you start;
the kill switch is off unless `.env` sets `KILL_SWITCH_STATE_URL`.

With `AZURE_TENANT_ID` empty, tokens are accepted unverified, no OBO exchange happens, task tokens
travel unsealed (`TASK_TOKEN_KEYS={}`), and Content Safety is skipped unless configured. Every
agent, the supervisor included, needs a Service Bus namespace (`SERVICE_BUS_CONNECTION_STRING` or
`SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE`) with the `supervisor-inbox`, `hr`, `research` and
`supervisor-replies` subscriptions: without it `POST /a2a/tasks` answers 503. With
`TASK_STORE_ENDPOINT` empty the task state is kept in memory, which works with one supervisor
replica only. LLM calls need a reachable APIM (`APIM_BASE_URL`; no key, an Entra token with the
`Agent` app role), and the MCP tools need `SEARCH_ENDPOINT`, `KEY_VAULT_URL` and
`STORAGE_DOCS_ENDPOINT` plus an Azure credential with data roles on them (the services' own
endpoints locally; in Azure Terraform sets the APIM facade URLs).
`web_search` needs `FOUNDRY_PROJECT_ENDPOINT`,
`BING_CONNECTION_ID` and an Azure credential allowed to run agents in the Foundry project.

The kill switch is off locally unless `KILL_SWITCH_STATE_URL` is set; for a drill without Azure,
point it at a file (`file:///tmp/kill-switch.json`) and write kills with
`python -m stss_kill_switch --file /tmp/kill-switch.json engage …`. Locally there is no APIM, so the
supervisor applies the same turn ID format check itself (`turn_context.valid_id`) to the
headers the frontend sends.

Key environment variables (full list with comments in [`.env.example`](.env.example)):

| Variable | Used by | Purpose |
|---|---|---|
| `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` | all | Tenant for token validation; managed identity / SP client ID |
| `API_AUDIENCE`, `API_CLIENT_ID` | all | Audience this service accepts |
| `AGENTS_APP_CLIENT_ID`, `MCP_API_SCOPE`, `AZURE_CLIENT_SECRET` | supervisor (OBO) | Token exchange; secret only for local dev |
| `MCP_API_AUDIENCE`, `MCP_API_CLIENT_ID` | specialists | Verify the MCP token in bus tasks |
| `TASK_TOKEN_KEYS`, `TASK_MAX_AGE_SECONDS` | supervisor, specialists | Key Vault key per agent (in Azure addressed through APIM `/keyvault`); task age limit (240 s) |
| `SUPERVISOR_INBOX_SUBSCRIPTION` | supervisor | Subscription of queued user requests (default `supervisor-inbox`) |
| `TASK_STORE_ENDPOINT`, `TASK_STORE_TABLE` | supervisor | Task state: Table Storage endpoint (in Azure APIM `/tables`; empty = in memory), table (default `supervisortasks`) |
| `TASK_RESULT_TIMEOUT_SECONDS` | supervisor | A task still pending after this is reported `failed` (default 600) |
| `FEEDBACK_STORE_TABLE`, `FEEDBACK_BLOB_ENDPOINT`, `FEEDBACK_CONTAINER` | supervisor | Feedback store: table (default `feedback`, same endpoint as the task store), blob endpoint (in Azure APIM `/feedback-blob`; empty = in memory), container (default `feedback`) |
| `CONVERSATION_STORE_TABLE`, `HISTORY_SIDEBAR_DAYS`, `HISTORY_RETENTION_DAYS` | supervisor, memory job | History table (default `conversations`, same endpoint as the task store), days shown in the sidebar (30), days kept (90) |
| `CONTEXT_CURRENT_TURNS`, `SHORT_TERM_DAYS`, `CONTEXT_SHORT_MEMORY_TOKENS` | supervisor | Turns of the current conversation used as context (10); summaries of other conversations of the last 10 days within this budget (default 0 = off) |
| `MEMORY_INDEX_NAME`, `CONTEXT_LONG_MEMORY_TOKENS`, `MEMORY_ITEMS`, `MEMORY_CANDIDATES`, `MEMORY_HALF_LIFE_DAYS` | supervisor, memory job | Long-term memory index (no default: memory unavailable without it), token budget (30,000 in code and Terraform; the items cap binds first), items (5) of candidates (20), time-decay half-life (30 days) |
| `AGENT_REGISTRY`, `AGENT_LABEL_POLICY`, `DOCUMENT_GROUP_SENSITIVITY` | agents, memory job | From `infra/agents.yaml` and the document groups (set by Terraform); local defaults match the registry |
| `MCP_SERVER_URL` | specialists | MCP server (in Azure APIM `/mcp`) |
| `DELEGATION_POLICY` | supervisor, specialists | Specialist → allowed Entra group IDs |
| `CONTENT_SAFETY_ENDPOINT`, `CONTENT_SAFETY_KEY` | agents, MCP | Moderation (key for local dev only) |
| `APIM_BASE_URL` | agents, ingestion | Gateway for LLM calls (`/openai`; Entra token with the `Agent` role, no key) |
| `AOAI_CHAT_DEPLOYMENT`, `AOAI_CHAT_FALLBACK_DEPLOYMENT`, `AOAI_EMBEDDING_DEPLOYMENT`, `AOAI_API_VERSION` | agents, ingestion | Model deployments behind APIM (chat, its fallback, embeddings) |
| `SEARCH_ENDPOINT`, `SEARCH_INDEX_NAME`, `SEARCH_API_KEY` | MCP, ingestion | AI Search (key for local dev only) |
| `FOUNDRY_PROJECT_ENDPOINT`, `BING_CONNECTION_ID`, `WEB_SEARCH_AGENT_MODEL` | MCP | Web search: Foundry agent with Grounding with Bing Search (no key) |
| `KEY_VAULT_URL`, `KEY_VAULT_SECRET_POLICY` | MCP | Vault for the `key_vault` tool; secret name → Entra group IDs allowed to read it (`{}` denies all) |
| `OUTBOUND_TERMS_SECRET` | MCP | Key Vault secret with the restricted-term list for the outbound check (empty = no term list; the personal-data and amount checks still run) |
| `STORAGE_DOCS_ENDPOINT`, `DOCUMENT_GROUP_IDS` | MCP, ingestion | Docs blob endpoint; manifest group name → Entra group object ID (ingestion) |
| `SERVICE_BUS_*` | agents | Connection string (local) or namespace (Azure, managed identity) |
| `APP_INSIGHTS_CONNECTION_STRING` | all | Telemetry export (set by Terraform in Azure) |
| `PHOENIX_COLLECTOR_ENDPOINT`, `PHOENIX_API_KEY`, `PHOENIX_PROJECT_NAME` | agents | Agent workflow trace export to Phoenix (set only with `phoenix_export_enabled`; empty = off) |
| `AGENT_ROLE` | all | This process's agent ID for the kill switch (`supervisor`, `hr`, `research`, `mcp`) |
| `KILL_SWITCH_STATE_URL`, `KILL_SWITCH_TOKEN_SCOPE` | all | Kill switch state (governance API, or `file:///path`; empty disables) and the token scope to read it |
| `KILL_SWITCH_REFRESH_SECONDS`, `KILL_SWITCH_MAX_STALE_SECONDS`, `KILL_SWITCH_FAIL_MODE` | all | State cache (5 s), how long a stale state is kept (60 s), `closed` (default) or `open` (dev only) |

Common `make` targets (`make help` lists all):

| Target | What it does |
|---|---|
| `make install` | `pip install -e backend/shared` and `-e backend/kill_switch`, plus each service's and ingestion's `requirements.txt` |
| `make frontend-install` | `npm install` in `frontend/` |
| `make compile` | Byte-compile all backend Python |
| `make check` | `compile` + `frontend-build` + `tf-validate` |
| `make dev-frontend` | Vite dev server |
| `make ingest_local` | `ingest_local.py --all`: create index, upload documents (with embeddings) and blobs; settings (including `DOCUMENT_GROUP_IDS`) from Terraform outputs unless set. You must be under `ingestion:` in `people/app-roles.yaml` (`Agent` app role) and in `people/operators.yaml` (data roles) |
| `make fmt` / `make tf-validate` | Terraform format; validate (`init -backend=false`) |
| `make tf-init` / `make tf-plan` / `make tf-apply` | For `STAGE` (default `dev`): `init` against the stage's remote state (`env/<stage>/backend.hcl`); plan from `env/<stage>/stage.tfvars`, saved to `infra/env/<stage>/<stage>.tfplan` (`TF_TARGET=<address>` plans only that, e.g. `module.search` on a new stage); apply that saved plan. `TF_DATA_DIR=.terraform-<stage>` is exported for every target |
| `make access-init` / `make access-plan` / `make access-apply` | The same for the access configuration (`infra/access`, operators only): `access-plan` reads `env/<stage>/people/`, refuses people files that differ from `origin/main` (merge the pull request first, or `ALLOW_UNMERGED_PEOPLE=1`), needs `GITHUB_TOKEN`, and saves `<stage>-access.tfplan` |
| `make access-review` | Read-only report of the platform groups (found by name prefix): owners and transitive members; flags disabled accounts, users with no chatbot turn in 30 days, guests and groups without owners (`scripts/access_review.py`; also weekly in `.github/workflows/access-review.yml`) |
| `make frontend-build` | Type-check and build the SPA |
| `make deploy-frontend` | Build the SPA and upload `frontend/dist` to the `$web` container of `ststsspilotweb` |
| `make images` / `make push` | Local `docker build --platform linux/amd64` / `push` of the four backend images under the ACR repository names (`agents/supervisor`, `agents/hr`, `agents/research`, `mcp-server`), the curator (`audit/turn-curator`, built from `backend/audit_envelope/curator`), the memory job (`jobs/memory-builder`) and the kill-switch job (`jobs/kill-switch`); `images` also builds a local `stsspilot-frontend` image, which is not pushed |
| `make acr-build` | Build the same seven images in ACR (no local Docker), tagged `latest` (`TAG`) and the git short SHA |
| `make rollout` | `az containerapp update` all four apps to `:latest` with a fresh revision suffix (`r<MMDDHHMM>`), then `az containerapp job update` the curator, the memory job and (if it exists) the kill-switch job to their `:latest` |
| `make min-replicas` | Set hr and research to 1 replica. Terraform now keeps every agent at 1, so this is only a repair for a replica count changed by hand |
| `make doc-index` / `make memory-index` | Create or update a documents index (`DOC_INDEX=<name>`) or the long-term memory index (`MEMORY_INDEX_NAME=<name>`), as your `az login`; no default names |
| `make memory-job-run` / `make memory-job-status` | Start one memory job run now / show its last runs |
| `make phoenix-image` / `make phoenix-rollout` / `make phoenix-ingest-key` | Build the pinned Phoenix image in ACR / roll Phoenix, its sign-in sidecar and its edge app to it / mint the agents' Phoenix API key into Key Vault (`phoenix-ingest-key`) |
| `make eval-dataset` / `eval-feedback-dataset` / `eval-experiment` / `eval-annotate` | Upload the golden set / a dataset of thumbs-down turns / run a dataset through the agents with release gates / LLM-judge recent production turns ([Agent evals](#agent-evals)) |
| `make kill-switch-status` | Show the engaged kills (reads the APIM named value; needs `az login`) |

---

## Deploy to Azure

The order matters: **infrastructure first, then images.** The images read the kill switch state
from the APIM governance API that Terraform creates, and fail closed (every call 503) if they
can't. Since the asynchronous intake, deploy Terraform, the images and the SPA together: the
images need the facades, the task table and `supervisor-inbox`, and the SPA must poll (an older
SPA expects the answer in the `POST` response). In short,
from the repo root (on `main`, [CD](#cicd) runs the plan, apply and deploy steps):

```bash
make tf-init                                      # once per stage (STAGE=dev by default)
make tf-plan                                      # review it
make tf-apply                                     # applies exactly that plan
make access-plan access-apply                     # first deploy, or after a people change
make acr-build rollout deploy-frontend
make ingest_local                                 # first deploy, or after document changes
./scripts/test.sh phase6
AUDIT_ENVELOPE_WAIT=1 ./scripts/test.sh phase8
```

`make tf-plan` plans one stage (`STAGE=dev` by default) from `infra/env/dev/stage.tfvars`
(settings, committed; the only input of the platform plan, locally and in CI/CD) against the
stage's remote state (`infra/env/dev/backend.hcl`: `ststsstfstate`/`tfstate`, key `dev.tfstate`,
Entra auth), and `make tf-apply` applies that saved plan. People are not in the platform plan:
they are the access configuration below. The steps in detail:

### 1. Provision infrastructure

```bash
export GITHUB_TOKEN=$(gh auth token)              # access-plan only (GitHub environments)
make tf-init tf-plan                              # STAGE=dev
make tf-apply
make access-init access-plan                      # people and CI identities, operators only
make access-apply
```

- **State is remote**, one blob per stage, created once by `infra/bootstrap/state-storage.sh`
  (outside Terraform: ZRS, versioning, soft delete, a delete lock; `STATE_PRINCIPALS` get Storage
  Blob Data Contributor on the container). Until 2026-11-10 the dev state was local. Each stage
  has its own Terraform data directory (`TF_DATA_DIR=.terraform-<stage>`), set by the Makefile,
  `scripts/tf-script.sh`, `scripts/test.sh` and CI/CD; when running `terraform` by hand, export it
  first. `infra/env/staging` and `infra/env/prod` are templates with placeholders. See
  [`infra/README.md`](infra/README.md#apply).
- `scripts/tf-script.sh` is the operator's unattended alternative to `make tf-apply`:
  `terraform apply -auto-approve` for `TF_STAGE` (default `dev`) from `env/<stage>/stage.tfvars`,
  in the background (`--foreground` waits, `--init` runs `init` first), logging to
  `infra/tf-apply.log`. It has no plan step: review `make tf-plan` first.
- **A new stage** is applied in this order: `make tf-apply` with `entra_owner_ids` = the operators;
  `make access-apply` (creates the CI identities); add the apply identity's object ID
  (`terraform -chdir=infra/access output github_object_ids`, key `apply`) to `entra_owner_ids` in
  `stage.tfvars`; `make tf-apply` again.
- Needs Entra rights for the app registrations, app role assignments (`Gateway`, `Agent`,
  `KillSwitch.Read`) and security groups.
- Besides the platform, the apply creates the kill switch (two APIM named values, the
  `stss-kill-switch` fragment, the `governance` API with `/kill-switch` and `/agents`, 3 Sentinel
  rules, a saved search), automatic containment (playbook, job, 2 Sentinel rules), the audit
  envelope (table `StssTurnEnvelope_CL`, DCE, DCR, four workspace functions, a hunting query, the
  curator job with its identity and roles, and diagnostic settings for the four container apps and
  Azure OpenAI), the memory job, the doc ingestion Function with its Event Grid topic and queue,
  and, when enabled, Phoenix and the API Center catalog. The kill switch state starts empty; later
  applies never change it.
- `memory_index_name` has no default; create that index before the apply that grants the
  supervisor's and the memory job's roles on it: `make memory-index MEMORY_INDEX_NAME=<name>`
  (dev: `user-lt-memory`). On a **new stage** the search service comes first:
  `make tf-plan TF_TARGET=module.search && make tf-apply`, then `make doc-index DOC_INDEX=hr-docs`
  and `make memory-index`, then the full plan and apply (see
  [infra/README.md](infra/README.md#access-configuration)).
- On the **first** apply the curator, memory and kill-switch jobs are created with their
  `:latest` images (`audit/turn-curator`, `jobs/memory-builder`, `jobs/kill-switch`); their runs
  fail until step 2 pushes those images.
- Who may use what is the **access configuration** (`infra/access`, its own state
  `dev-access.tfstate`, applied by an operator, never by CI). People are listed in committed YAML
  files under `infra/env/dev/people/`, one file per group (template for a new stage:
  `infra/env/people.example/`): `operators.yaml` (required), `agent-users/<agent>.yaml` (who may
  use each specialist), `documents/<group>.yaml` (who may read restricted HR documents),
  `env/<group>.yaml` (developers, operators, admins), `app-roles.yaml` (`ingestion:` and
  `phoenix:` users), `teams.yaml` (team groups `stss-pilot-team-<key>` whose owners manage the
  members themselves; a group file can list one as `- team: <key>`) and `directory-roles.yaml`
  (least-privilege built-in Entra roles). A user is `- id: <object ID>` with
  `name: <display name>`; app roles and directory roles take users only (Entra ID Free cannot
  assign them to groups). Change a file in a pull request (`.github/CODEOWNERS` names who
  approves it); after the merge an operator runs `make access-plan` and `make access-apply` (or
  `scripts/github-setup.sh dev`, which also signs in to `gh`). All lists are authoritative;
  members need a new token (sign in again) before the group shows up in their claims. Anyone in
  the tenant can sign in to the chatbot, but APIM refuses (403) a user in no agent user group and
  no environment group ([security model](#security-model)). It also creates the GitHub CI identities and environments
  ([CI/CD](#cicd)) and reads the platform's `access_targets` output from its state, so it runs
  after the platform apply.
- To run `make ingest_local` yourself, add yourself under `ingestion:` in `people/app-roles.yaml`
  (gives you the `Agent` app role for `/openai`), merge, `make access-plan` and
  `make access-apply`, then sign in again (`az login`).
- The first apply may fail creating the Key Vault task-token keys (one per agent,
  `task-token-supervisor` included) with 403: the *Key Vault Crypto Officer* role (from
  `infra/access`: `people/operators.yaml` and the CI apply identity) takes a few minutes to propagate. Run
  the apply again.
- The static website on `ststsspilotweb` is switched on by a `local-exec` running
  `az storage blob service-properties update --auth-mode login`, so the machine or identity that
  applies needs `az` signed in.
- Useful variables (in `stage.tfvars`): `aoai_chat_model` (default `gpt-6-luna`),
  `aoai_fallback_model` (`gpt-5-mini`, must differ), `aoai_embedding_model`,
  `aoai_phoenix_deployment` (`gpt-6-luna-eval`) and `aoai_eval_deployment` (`gpt-5-mini-eval`),
  `delegation_policy`,
  `key_vault_secret_policy` (a secret must exist in Key Vault before it is listed: MCP gets a role
  on each listed secret), `outbound_terms_secret` (the outbound check's term list),
  `web_search_model` (default `gpt-4.1-mini`), `memory_index_name` (required),
  `context_short_memory_tokens` (default `0`, off), `context_long_memory_tokens` (default
  `30000`), `memory_job_schedule`, `doc_ingest_events_enabled`, `phoenix_enabled`,
  `phoenix_export_enabled`, `phoenix_llm_enabled`, `api_center_enabled`, `entra_owner_ids`,
  `llm_token_budget_per_hour`,
  `preauthorize_azure_cli` (default `true`: lets `az account get-access-token --resource
  api://stss-pilot-agents` return a user token for testing), `cost_alert_emails`,
  `frontend_redirect_uris`. See [`infra/README.md`](infra/README.md).
- The access configuration gives each operator (`people/operators.yaml`) the roles `make ingest_local` needs
  (Storage Blob Data Contributor on the docs account, Search Service Contributor and Search Index
  Data Contributor); the `Agent` app role for its embeddings comes from `ingestion:` in
  `people/app-roles.yaml`.
- Terraform keeps every agent at `min_replicas = 1` (see step 4); MCP stays at 0.
- The backends behind the APIM facades must keep public network access enabled (Consumption
  APIM reaches them publicly).
- Storage resource addresses changed with the secretless storage (`module.core.azapi_resource.docs`,
  `.hrdocs`, `.frontend`, `.state`, `.supervisor_tasks`); the state migration is done and its
  file removed.
- **RBAC propagation.** New role assignments take a few minutes to apply. Right after the first
  apply, expect the curator's first scheduled run to fail with `InsufficientAccessError` (its Log
  Analytics Reader role is not effective yet); later runs succeed and the 2-hour catch-up window
  covers the gap. The same delay explains a first-apply 403 on the Key Vault keys (below).
- After an apply that changes app roles or assignments, sign in again (`az login`, or
  `unset AGENT_TOKEN`) so tokens carry the new `roles`/`groups`.
- The secretless change (no APIM subscription keys, APIM tool APIs removed, Azure OpenAI local
  auth disabled) was applied on 2026-11-01, with the kill switch and audit envelope modules; the
  `KillSwitch.Read` role for MCP was added on 2026-11-02.

### 2. Build and push container images

Each container app pulls from ACR (`crstsspilot`) with its user-assigned managed identity, and the
jobs with theirs (the curator `id-stsspilot-turn-curator`, AcrPull). `az acr build` builds in Azure
(no local Docker). From the repo root, `make acr-build` builds all seven images (tags `latest` and
the git short SHA): the four services, the memory job (`jobs/memory-builder`) and the kill-switch
job (`jobs/kill-switch`) with build context `backend/`, and the curator (`audit/turn-curator`)
with context `backend/audit_envelope/curator`. The equivalent by hand for the four services:

```bash
for spec in \
  "agents/supervisor backend/agents/supervisor/Dockerfile" \
  "agents/hr backend/agents/specialist_hr/Dockerfile" \
  "agents/research backend/agents/specialist_research/Dockerfile" \
  "mcp-server backend/mcp_server/Dockerfile"
do
  set -- ${=spec}            # zsh word split; in bash use: set -- $spec
  az acr build \
    --registry crstsspilot \
    --image "${1}:latest" \
    --file "${2}" \
    backend/
done
```

- `--file` is relative to the **current directory**, not the build context (`backend/`).
- Write the tag as `"${1}:latest"`. In zsh, `$1:latest` is read as the `:l` (lowercase) modifier
  and pushes to a repository named `…atest`.
- Every service image and the memory job install the shared library and the kill switch package,
  so a change under `backend/shared` or `backend/kill_switch` needs them all rebuilt (the
  kill-switch job too, for `backend/kill_switch`). The curator image does not include them.
- The curator by hand: `az acr build --registry crstsspilot --image "audit/turn-curator:latest"
  backend/audit_envelope/curator`.
- Confirm the push before rolling out:

```bash
for r in agents/supervisor agents/hr agents/research mcp-server audit/turn-curator; do
  az acr repository show \
    --name crstsspilot \
    --image "${r}:latest" \
    --query "lastUpdateTime" \
    -o tsv
done
```

### 3. Roll out the new images

`make rollout` does this for all four apps, the curator and memory jobs and the kill-switch job.
By hand:

```bash
SUF="rel$(date +%m%d%H%M)"

for pair in \
  "supervisor agents/supervisor" \
  "hr agents/hr" \
  "research agents/research" \
  "mcp mcp-server"
do
  set -- ${=pair}
  az containerapp update \
    -n "ca-stsspilot-${1}" \
    -g rg-stss-architecture-design \
    --image "crstsspilot.azurecr.io/${2}:latest" \
    --revision-suffix "${SUF}"
done

# The curator is a scheduled job, not an app: it has no revisions, so no suffix.
az containerapp job update \
  -n caj-stsspilot-turn-curator \
  -g rg-stss-architecture-design \
  --image "crstsspilot.azurecr.io/audit/turn-curator:latest"
```

The image string `…:latest` doesn't change between builds, so without a new **revision suffix**
Azure may not create a revision and the app keeps its old image. The suffix (unique per app;
lowercase letters, digits, hyphens) forces a new revision, named `ca-stsspilot-<app>--<suffix>`,
which pulls whatever `:latest` points to **at that moment**. Build first, then update.

Old images stay in ACR untagged after `:latest` moves; list them with
`az acr manifest list-metadata --registry crstsspilot --name agents/supervisor` and roll back by
digest (`…/agents/supervisor@sha256:<digest>`).

### 4. Keep the specialists running

Every agent, the supervisor included, **pulls** its work from Service Bus. With 0 replicas
nothing would wake it (the only scale rule is HTTP), so tasks would wait and expire to the
dead-letter queue, and polled tasks would end `failed`. Terraform therefore sets
`min_replicas = 1` on all three agents, and an apply no longer resets them. `make min-replicas`
(hr and research to 1) remains as a repair after a manual change, or by hand:

```bash
for a in hr research; do
  az containerapp update \
    -n "ca-stsspilot-${a}" \
    -g rg-stss-architecture-design \
    --min-replicas 1
done
```

MCP can stay at 0: requests through APIM `/mcp` wake it through its ingress. A new replica reads
the kill switch state inline on its first check; if that read fails it refuses the call (fail
closed), so a cold start never bypasses an engaged kill.

### 5. Deploy the frontend

Create `frontend/.env.local` from `frontend/.env.example` with values from `terraform output`:

| Variable | Value |
|---|---|
| `VITE_AAD_TENANT_ID` | Tenant ID |
| `VITE_AAD_CLIENT_ID` | `frontend_app_id` |
| `VITE_API_SCOPE` | `agent_access_scope` (`api://stss-pilot-agents/agent_access`) |
| `VITE_API_BASE_URL` | `/supervisor` |

```bash
make deploy-frontend
```

Uses your Entra login (`--auth-mode login`; the account has no keys); the access configuration
grants each operator (`people/operators.yaml`) *Storage Blob Data Contributor* on the static-site account.
Deploy the SPA together with the images: the current SPA expects `202` and polls. Use the app
through the Front Door URL
(`terraform output frontdoor_url`): the relative `/supervisor` path only reaches APIM there.

### 6. Load the search index and verify

```bash
make ingest_local                                 # create hr-docs, embed and upload documents

export AGENT_TOKEN=$(az account get-access-token \
  --resource api://stss-pilot-agents \
  --query accessToken -o tsv)
./scripts/test.sh phase6
./scripts/test.sh phase8                          # add AUDIT_ENVELOPE_WAIT=1 to wait ~30 min for the stored envelope
make kill-switch-status                           # expect no kills engaged
```

`make ingest_local` stores the object IDs of the Terraform-managed document groups
(`document_group_ids` output) in each document's `group_ids`; an unmapped group name stops it.
`test.sh` gets the same Azure CLI token itself when `AGENT_TOKEN` is unset; get a fresh one after
group membership changes. The checks that ask a question submit it and poll for the answer, as
the chatbot does ([Testing](#testing)); expect each to take as long as a chat answer.

### CI/CD

Four workflows, all signing in to Azure with **OIDC** (no secrets); Terraform 1.17.0:

| Workflow | Runs on | Jobs |
|---|---|---|
| `.github/workflows/ci.yml` | Push to any branch but `main`, pull requests into `main`, and called by `cd.yml` (the `main` gate) | `backend`: Python 3.11, `ruff check`, `ruff format --check`, `pytest` (the whole suite). `frontend`: `npm ci`, `npm test` (Vitest), `npm run build`. `terraform`: `fmt -check`, `init -backend=false`, `validate`. `plan`: `terraform plan` of dev against the remote state with the read-only plan identity (environment `dev-plan`), plan in the job summary; only when the repository variable `TF_PLAN_ENABLED` is `true`, not for forks, skipped when called by CD |
| `.github/workflows/cd.yml` | Push to `main`, and by hand (inputs `apply`, `skip_terraform`, `phoenix`) | `checks` (`ci.yml`) → `plan` (environment `dev-plan`, `-detailed-exitcode`, saved plan uploaded for 1 day) → `apply` (environment `dev-infra`, main only; **only in a run started by hand with `apply` ticked**, and it applies exactly the saved plan) → `deploy` (`deploy.yml`, `ingest: false`; Phoenix only when `backend/eval/phoenix/` changed, or with `phoenix` ticked). A push whose plan has changes stops before the deploy: read the plan in the run summary, then run CD by hand with `apply`. A push with no changes deploys straight away. `skip_terraform` runs only the checks and the deploy |
| `.github/workflows/deploy.yml` | By hand (`workflow_dispatch`, environment `dev`/`staging`/`prod`), or called by `cd.yml`. Inputs `agents`, `functions`, `frontend` (default on), `ingest` (on by hand, off when called), `phoenix` (off) | `agents`: builds the four service images, the memory job, the kill-switch job and the curator in ACR under the Terraform repository names (tags `<git sha>` and `latest`), deploys the commit tag with `az containerapp update` (a new image name always creates a new revision) and `az containerapp job update`. `functions`: packages `backend/ingest_docs` and publishes it to `func-<prefix>-doc-ingest`. `frontend`: builds the SPA with its `VITE_*` values and uploads it. `ingest`: runs `ingest_local.py --all`. `phoenix`: builds `eval/phoenix` and rolls `ca-<prefix>-phoenix` (both containers) and its edge app to it, or only pushes the image while Phoenix doesn't exist yet. It does **not** run Terraform (run by hand, Terraform must already match the commit) |
| `.github/workflows/access-review.yml` | Mondays 06:00 UTC, and by hand; `main` only (environment `dev-access-review`) | `scripts/access_review.py` with the read-only review identity: report in the job summary, `snapshot.json` kept as an artifact (the membership history Entra ID Free does not keep) |

Required reviewers on `dev-infra` need GitHub Enterprise for a private repository, so applying
stays a manual run instead of an approval. CI plan and CD plan/apply share the concurrency group
`tfstate-dev` (one Terraform run at a time against the dev state); CD runs one at a time
(`cd-dev`).

One identity per job kind, each trusting exactly one GitHub environment, all created by the
access configuration (`infra/access/github.tf`, see
[`infra/README.md`](infra/README.md#access-configuration)):

| Identity | Environment | Rights |
|---|---|---|
| `deploy` (`stsspilot-github-deploy`) | `dev` (main only) | Contributor on the resource group, Storage Blob Data Contributor on the frontend and docs accounts, Search Service Contributor and Search Index Data Contributor, the `Agent` app role (embeddings through `/openai`) |
| `plan` (`stsspilot-github-plan`) | `dev-plan` (any branch) | Reader and a read/list custom role on the resource group, Key Vault Reader, the state container (it takes the lock), Graph read permissions |
| `apply` (`stsspilot-github-terraform`) | `dev-infra` (main only) | Contributor and Role Based Access Control Administrator on the resource group, a custom role-definition writer, Key Vault Crypto Officer, the state container; Graph `Application.ReadWrite.OwnedBy`, `Group.Create` and read. It can't change people's access or any CI identity |
| `review` (`stsspilot-github-access-review`) | `dev-access-review` (main only) | Graph `Group.Read.All` and `User.Read.All`, Log Analytics Reader on the workspace (the activity check); read-only |

One-time setup: `scripts/github-setup.sh dev` (or `export GITHUB_TOKEN=$(gh auth token)` and
`make access-plan access-apply`) creates the identities, the GitHub environments with their
variables (`AZURE_CLIENT_ID` per environment, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, and for
`dev` the deploy settings `VITE_AAD_TENANT_ID`, `VITE_AAD_CLIENT_ID`, `SEARCH_ENDPOINT`,
`APIM_BASE_URL`, `STORAGE_DOCS_ENDPOINT`, `DOCUMENT_GROUP_IDS`, read from the platform state), the
branch policies and the repository variables `TF_PLAN_ENABLED` and `ACCESS_REVIEW_ENABLED`. A variable changed on github.com
is put back by the next `make access-apply`. Then add the apply identity to `entra_owner_ids`
(see [Provision infrastructure](#1-provision-infrastructure)). Until the CI identities exist, apply
Terraform locally and run CD by hand with `skip_terraform`.

The agents are defined once in `infra/agents.yaml` (the agent registry). Terraform builds from it
the container apps and identities, each agent's permissions (`calls`), the specialists' user
groups, `DELEGATION_POLICY`, Service Bus subscriptions, `AGENT_LABEL_POLICY` and
`AGENT_REGISTRY` (the router's prompt lines and the agent cards), serves it with live kill switch
status at `GET /governance/agents`, and, with
`api_center_enabled`, registers every agent in **Azure API Center** (Free plan, `apic-<prefix>`)
as the catalog (`infra/modules/api_center`). Registering them in **Agent 365** needs an Agent 365
license in the tenant and is not done (see `docs/plans/build-scope.md`).

---

## Testing

`scripts/test.sh` runs eight phases; every check is listed with its latest result in
[`test-plan.md`](test-plan.md). Phases 1–5 and 7 run locally without Azure; Phase 6 and most of
Phase 8 run against the deployment.

| Phase | Command | What it runs |
|---|---|---|
| 1 | `./scripts/test.sh phase1` | Python syntax, ruff lint/format, `tsc`, Vite build, `terraform validate`/`fmt` |
| 2 | `./scripts/test.sh phase2` | Shared-library unit tests (109) + pytest warnings as errors |
| 3 | `./scripts/test.sh phase3` | Mocked integration tests (113): AOAI, MCP, Key Vault, Service Bus, task tokens, observability, ingestion ACL group mapping, the task store (3.12) and the APIM outbound facade policy (3.13) |
| 4 | `./scripts/test.sh phase4` | FastAPI app tests (76), including the `202` intake and `GET` polling (owner only, timeout), the supervisor's inbox worker and the specialists' Service Bus handlers, gateway enforcement, the MCP `key_vault` secret policy, the `ai_search` ACL filter, managed identity tool calls and the `web_search` Foundry agent |
| 5 | `./scripts/test.sh phase5` | Frontend tests with Vitest (30, including the `202` + polling flow in `api.test.ts`) |
| 6 | `./scripts/test.sh phase6` | End-to-end against Azure (35 checks): routing and auth through APIM, `/search` only through its token-checked facade and the old key-based tool APIs gone, `/openai` caller rule (`Agent` role only), an HR question end to end (submitted, then polled until answered), telemetry arrival, Sentinel rules and log alerts, research routing and Grounding with Bing Search, document ACLs, delegation policy groups, a non-member of the platform groups refused by APIM (6.31) and the agents app gated by APIM on the agent user groups (6.32), Azure OpenAI reachable only through APIM, MCP data roles narrowly scoped, every outbound facade closed without the backend's token (6.35), the access review of the platform groups (6.46) |
| 7 | `./scripts/test.sh phase7` | Kill switch (129 tests, no Azure): state matching and encoding, manifest consistency with the code, enforcer caching/staleness/fail-closed, the controller against a mocked ARM, the CLI, every choke point in the services, the APIM policy files, and killed turns in the audit envelope |
| 8 | `./scripts/test.sh phase8` | Unified Audit Envelope (11 checks): lint and Terraform format (8.1–8.2), curator and schema consistency (8.3, 11 tests), turn context hooks (8.4, 26 tests), envelope KQL on live data (8.5), one real turn through APIM (submitted, polled until the inbox worker stores the answer): `X-Turn-Id` echoed on the `202`, turn events, turn IDs on spans across Service Bus, console lines tagged (8.6–8.9), table/rule/job/functions deployed (8.10), and opt-in 8.11 (`AUDIT_ENVELOPE_WAIT=1`, up to 35 min) for the stored envelope |

`./scripts/test.sh` with no argument runs all phases; `FAIL_FAST=true` stops at the first failure.
Phase 1.6 (`terraform validate`) needs the providers that `make tf-init` installs in the stage's
data directory (`test.sh` exports `TF_DATA_DIR=.terraform-${STAGE:-dev}`).

**Asking the supervisor in tests.** Every check that asks a question (6.14, 6.26–6.29, 8.6) uses one helper, `ask_supervisor`: it submits the question (`POST /supervisor/a2a/tasks`
must return `202`), then polls `GET /supervisor/a2a/tasks/{id}` every `Retry-After` seconds (at
most 5) until the task is `completed` or `failed`, for up to `TASK_POLL_TIMEOUT` seconds (default
360, as the SPA). A refused POST or poll fails the check with its status; a request that is never
answered fails as a timeout. 6.26/6.27 query the logs with the server's task ID.

**Latest results** ([`test-plan.md`](test-plan.md)). On 2026-11-11, after `test.sh` was updated
for the asynchronous flow: local phases 1–5 and 7 and the 37 Phase 8 unit tests all pass; Phases 6
and 8 have not been run against the new deployment yet. Before the asynchronous change: full run on
2026-11-01 right after deploying the secretless change, kill switch and audit envelope: 59 passed,
3 failed, 4 skipped (opt-in).
The 3 failures (6.14, 6.27, 6.28) had one cause, MCP failing closed on the kill switch
(`invalid_scope`), fixed with the `KillSwitch.Read` role; the Phase 6 rerun on 2026-11-02 passed
30 with 4 opt-in checks skipped. Phase 7: 128 passed. Phase 8: all 11 passed, including 8.11.

Phase 6 environment variables:

| Variable | Needed for | How to get it |
|---|---|---|
| `AGENT_TOKEN` | 6.4 (authenticated), 6.11, 6.12, 6.14, 6.15, 6.22–6.24, 6.26–6.28, 6.35 (the user-token half) | `az account get-access-token --resource api://stss-pilot-agents --query accessToken -o tsv`; `test.sh` gets this itself if unset, and warns if the token lacks the agent user group claims |
| `APP_ONLY_TOKEN` | 6.13 | Client-credentials token for `api://stss-pilot-agents` from a service principal **without** the `Agent` role (expects 403) |
| `SENTINEL_DRILL=1` | 6.21 | Sends 25 unauthenticated requests and waits up to 20 min for the brute-force alert. **Creates a real Sentinel alert/incident** |
| `LIMITED_TOKEN` | 6.29 | Token of a second user in `stss-pilot-hr-agent-users` but in no document group (must not see restricted documents) |
| `OUTSIDER_TOKEN` | 6.31 | Token of a user in no agent user group and no environment group (expects APIM's 403 on `POST /supervisor/a2a/tasks` and `GET /governance/agents`). The agents app does not require assignment, so any other tenant user gets one; no manual app assignment is needed |
| `TASK_POLL_TIMEOUT` | 6.14, 6.26–6.29, 8.6 | Seconds to poll a submitted question for its answer (default 360) |
| `FRONTEND_URL`, `FRONTDOOR_URL`, `APIM_URL`, `SUPERVISOR_URL`, `RESOURCE_GROUP`, `SERVICEBUS_NAMESPACE`, `SERVICEBUS_TOPIC`, `SEARCH_ENDPOINT`, `EMBEDDING_DEPLOYMENT`, `NAME_PREFIX`, `LOG_ANALYTICS_WORKSPACE`, `AGENT_GROUP_PREFIX` | overrides | Defaults match the current deployment |

6.12 expects 200 if `AGENT_TOKEN` carries the `Agent` role (you are under `ingestion:` in
`people/app-roles.yaml`) and 403
otherwise; both pass. 6.32–6.34 read the Entra app, the APIM gate and role assignments with `az`
(no token variable needed). 6.46 runs the access review (`scripts/access_review.py`, read-only).

The Log Analytics checks (6.15–6.27) look for data from the last 30 minutes and retry for up to
5 minutes, because Log Analytics ingestion lags.

Phase 8 uses the same defaults as Phase 6 (`APIM_URL`, `RESOURCE_GROUP`, `NAME_PREFIX`,
`LOG_ANALYTICS_WORKSPACE`) and gets `AGENT_TOKEN` from the Azure CLI when unset, so 8.6 sends one
real turn through APIM whenever `az` is signed in.

Run the backend suite directly with `cd backend && python -m pytest -q` (946 tests, including
`tests/kill_switch`, `tests/audit_envelope` and `tests/eval`; all pass on 2026-11-24); the frontend with
`cd frontend && npm test` (60 tests). CI runs both on every push to a branch other than `main` and every pull
request into `main`.

---

## Operations and troubleshooting

**Where to look**

| Question | Where |
|---|---|
| Was a request accepted and answered? | Supervisor `AppTraces` / console logs: `Task <id> queued for supervisor` (POST), `Task <id> answered` (inbox worker), `Task not accepted: …` (503 at POST); the task row in table `supervisortasks` of `ststsspilotstate` (status, `caller_oid`, answer or error; Entra sign-in only) |
| Did a request reach a specialist? | `AppTraces` / console logs: `Published tasks to [...]` (supervisor), `hr: received task …`, `hr: replied to task …`, `Session … done: results from …, errors from …` |
| Why did a specialist fail? | Supervisor warning `Specialist <name> failed (session …, caller …): <error>`; specialist warning `<sub>: task … failed/unauthorized/expired` |
| Live container output | `az containerapp logs show -n ca-stsspilot-<app> -g rg-stss-architecture-design --tail 100` (needs a running replica) |
| History, including scaled-to-zero apps | Log Analytics `ContainerAppConsoleLogs_CL` and `AppTraces` |
| Prompts and answers (redacted) | Saved search "Agent Conversations (redacted)" |
| Security activity | Saved search "Application Security Events", Sentinel incidents, the workbook |
| Token use and LLM latency | Workbook panels, query pack "Token Consumption by Agent" / "LLM Latency and Failures" |
| Queue health | `az servicebus topic subscription list -g rg-stss-architecture-design --namespace-name sb-stsspilot --topic-name agent-tasks` (active and dead-letter counts, `supervisor-inbox` included) |
| Everything about one turn | `StssTurnTimeline("<X-Turn-Id>")` (live, every service, time-ordered); `StssTurnEnvelope \| where TurnId == "<id>"` once curated. No turn ID (chatbot)? `StssRecentTurns("<caller object ID>")` lists recent turns with their prompts |
| Is a kill engaged? | `make kill-switch-status`; refusals: `AppTraces` with `Properties.event_type == "kill_switch_blocked"`, saved search "Kill switch activity" |
| Curator runs | `az containerapp job execution list -n caj-stsspilot-turn-curator -g rg-stss-architecture-design -o table`; job logs in `ContainerAppConsoleLogs_CL` |
| Memory job runs | `make memory-job-status`; start one with `make memory-job-run` |
| Did an uploaded document reach the index? | `scripts/doc-ingest-rollout.sh status` / `verify`; failed events in queue `doc-events-poison` (`ststsspilotfunc`), undeliverable ones in `ststsspilotevdl/deadletter` (`terraform output doc_ingest_deadletter_url`); Function logs in App Insights |
| Was a web query blocked? | `AppTraces` with `Properties.event_type in ("outbound_blocked", "context_withheld")`; Sentinel rule *STSS: Query to the web blocked* |

**Common failures**

| Symptom | Cause | Fix |
|---|---|---|
| Error "I encountered an issue while processing your request" (task `failed`) with `Timed out waiting for specialist response` in the supervisor's logs | Specialist at 0 replicas (changed by hand; Terraform keeps 1) | `make min-replicas` |
| Chatbot shows "The request took too long to complete", or a polled task turns `failed` after 10 min | The request was queued but no inbox worker answered: supervisor at 0 replicas, its worker can't receive from `supervisor-inbox`, or the message dead-lettered | Check the supervisor's replicas and logs, and `supervisor-inbox` active/dead-letter counts |
| `POST /a2a/tasks` 503 with the generic failure, supervisor logs `Task not accepted: …` | OBO, sealing (Key Vault through `/keyvault`), the task table (`/tables`) or Service Bus failed before queuing | The error after `Task not accepted:` names the step; check the facade's caller list and the supervisor's roles |
| `GET /a2a/tasks/{id}` 404 | Another user's task ID (owner only), or the ID was never accepted | Poll with the token that submitted it |
| The chatbot shows no answer right after a deploy | SPA and images out of step: an SPA built before the asynchronous intake expects the answer in the `POST` response and doesn't poll | Deploy Terraform, images and the SPA together |
| An agent or MCP call through a facade gets 403 | The caller's client ID is not in that facade's allow-list (`infra/apim_outbound.tf`), or the token's audience doesn't match the backend | Add the caller to the facade in `apim_outbound.tf` and apply; call with a token for the backend's own audience |
| Storage `KeyBasedAuthenticationNotPermitted`, or Storage Explorer / SAS fails | Shared key access is disabled on every storage account | Use Entra sign-in (`--auth-mode login`, Storage Explorer with Entra) and a data role |
| Specialist error mentions a Search 404 | Index `hr-docs` not created | `make ingest_local` |
| "… because you lack permission or access to the <assistant>", with a `delegation_denied` security event | Caller not in the specialist's user group, or a token issued before they were added | Add them to `people/agent-users/<agent>.yaml` in a pull request, merge, `make access-plan` and `make access-apply`; sign in again (or `unset AGENT_TOKEN`) for a token with the new groups |
| HR answers miss restricted documents for a group member | Same stale-token issue, or documents ingested before the groups existed | New token; re-run `make ingest_local` |
| App still runs old code after a rollout | Image not rebuilt, or pushed to the wrong name (zsh `:l`) | Check `lastUpdateTime` of `:latest`; rebuild with `"${1}:latest"`; roll out with a new suffix |
| `/openai` 400 `Unsupported parameter: 'max_tokens'` | GPT-5-family models reject `max_tokens` and non-default `temperature` | Don't pass them (use `max_completion_tokens` only with enough headroom for reasoning tokens) |
| `/openai` 403 for an agent (supervisor or specialist) | Missing `Agent` app role for its managed identity | Re-run `terraform apply` (assignment `agent_role`) |
| `/openai` 403 with a user token (`AGENT_TOKEN`, `curl`) | Expected: only the `Agent` app role is admitted; users reach the LLM through the agents | For `make ingest_local`, add yourself under `ingestion:` in `people/app-roles.yaml`, merge, `make access-plan` and `make access-apply`, `az login` again |
| The chatbot shows "You do not have access to the STSS assistant yet …"; APIM `/supervisor` or `/governance/*` returns 403 with that `detail` | APIM's platform access gate: the user is in no agent user group and no environment group, the token predates the membership, or the user is in more than 200 groups (no `groups` claim, refused) | Add them to `people/agent-users/<agent>.yaml` (or an environment group) in a pull request, merge, `make access-plan` and `make access-apply`; sign in again |
| `make access-plan` stops: `people/ not found`, `differs from origin/main` or `GITHUB_TOKEN not set` | Every member list is authoritative, so it refuses to plan without the people files, or with people files not yet merged; the GitHub environments need an admin token | Copy `infra/env/people.example/` to `infra/env/<stage>/people/` and commit it; merge the pull request first (or `ALLOW_UNMERGED_PEOPLE=1`); `export GITHUB_TOKEN=$(gh auth token)` |
| `terraform` by hand plans against the wrong state, or asks to init | `TF_DATA_DIR` not set: plain `infra/.terraform` belongs to no stage | `export TF_DATA_DIR=.terraform-dev` (or use the `make` targets) |
| CD stops after the plan, no deploy | The push's plan has changes, and CD applies only in a manual run | Read the plan in the run summary, then run CD by hand with `apply` ticked |
| Supervisor `/openai` 403 or MCP tool 404s | Images older than the secretless change: the old supervisor calls `/openai` with the user's token, the old MCP calls the removed APIM tool APIs | Rebuild and roll out all four images; sign in again |
| Every HR/research answer is the fallback; MCP `/tools/call` (or an agent) 503; logs `Kill switch state could not be read` (a 403 from the governance API, or `ManagedIdentityCredential … (invalid_scope)` from when the agents app required assignment), then `kill_switch_blocked … (global)`; Sentinel *Kill switch failing closed* | The identity lacks the `KillSwitch.Read` app role, so APIM's platform access gate refuses its token, and the service fails closed | `KillSwitch.Read` (`mcp_kill_switch_reader`, `agent_kill_switch_reader` in `infra/modules/identity/main.tf`): `terraform apply`. Stop-gap only: `KILL_SWITCH_FAIL_MODE=open` on `ca-stsspilot-mcp` |
| 503 with `X-STSS-Kill-Switch: engaged`, or `kill_switch_blocked` events | A kill is engaged (or a service fails closed) | `make kill-switch-status`; release with `python -m stss_kill_switch release …` after approval. No kill engaged → look for `Kill switch state could not be read` in that app's logs |
| All four apps 503 right after a fresh deploy | Images rolled out before `terraform apply` created the governance API | Apply first, then roll out again |
| Curator job's first run fails with `InsufficientAccessError` | Its new Log Analytics Reader role has not propagated | None: later runs succeed and the 2-hour catch-up covers the gap |
| No envelope for a turn in `StssTurnEnvelope` | Fewer than 15–25 min since the turn ended, or the curator is failing | Use `StssTurnTimeline`; check the job executions |
| `X-Turn-Id` on the response differs from the one sent | It was malformed (allowed: `[A-Za-z0-9._:-]`, 1–64 characters), so APIM replaced it | Send a UUID |
| 401 `Invalid audience` at the supervisor | Old image | Rebuild and roll out |
| `az account get-access-token --resource api://stss-pilot-agents` fails with `AADSTS65001`/`AADSTS650057` | Azure CLI not pre-authorized on the agents app | `preauthorize_azure_cli = true` (default) and `terraform apply` |
| `make deploy-frontend` permission error | You are not in `people/operators.yaml`, or the data-plane role has not propagated yet | Add yourself and `make access-apply`; wait a few minutes, retry |
| Key Vault key creation 403 on first apply | RBAC propagation, or the applying identity lacks Key Vault Crypto Officer (from `infra/access`) | Run the apply again; check `people/operators.yaml` |

---

## Known limitations

- **APIM Consumption** has no VNet integration, so the supervisor's and MCP's ingress is public
  (protected by the gateway token and the OBO token check), and every backend behind the outbound
  facades keeps public network access enabled. APIM Standard v2 would allow private backends. The
  facades add a gateway hop, billed per call on Consumption, to every outbound call. It has no per-caller
  rate limit without subscription keys, so `/openai` has no gateway rate limit (app-level per-user
  limit, deployment quota and token budget alert instead).
- **No group assignment on Entra ID Free** (it needs Entra ID P1): the agents app does not require
  assignment and APIM's platform access gate checks the groups instead; app roles and directory
  roles are assigned per user.
- **Every agent keeps one replica running** (`min_replicas = 1`) until they get a Service Bus
  (KEDA) scale rule ([Deploy to Azure](#4-keep-the-specialists-running)).
- **Task state in memory without `TASK_STORE_ENDPOINT`** works with one supervisor replica only
  (local dev and tests). A request still pending after 10 minutes is reported `failed` even if an
  answer arrives later; the SPA stops polling after 6 minutes.
- **Facade routes can't be killed with the CLI yet**: APIM checks `*:<facade>`, but the agent
  manifest lists no facades, so the CLI refuses them ([Kill switch](#kill-switch)).
- **Staging and prod** are templates: their placeholders, and the Entra identifier URIs and group
  names still fixed in the modules (unique per tenant), must be dealt with before they can be
  applied.
- **CD applies only in a manual run**: required reviewers on `dev-infra` need GitHub Enterprise
  for a private repository.
- **Redaction is pattern-based**: names and free-text personal data in prompts can still reach
  Log Analytics and Sentinel.
- **Front Door logs** were not arriving in Log Analytics as of 2026-10-31, so the WAF/Front Door
  queries and the WAF Sentinel rule have no data yet.
- **Sentinel and log ingestion** are billed per GB.
- **Web search** sends queries out of Azure to Bing under the Grounding with Bing Search terms,
  billed per query; the Bing key is in Terraform state, so keep state private.
- **The supervisor's Key Vault role** also allows unwrap (built-in role); it already holds the user's
  token, so this grants nothing new.
- **Manual deploys use `:latest`** (`make rollout`); the deploy workflow uses the commit tag, and
  `make acr-build` also tags the git short SHA, which can be deployed for reproducible rollbacks.
- **The deploy workflow** does not run Terraform (CD does, before calling it).
- **Kill switch:** only one kill is automatic (`route *:web_search`, from the web egress rule,
  after an approver's email answer); every other kill, and every release, is a person's; one
  burst of blocked queries can raise up to three incidents and approval emails (no rule
  suppression); the agents fall back from `gpt-6-luna` to `gpt-5-mini` in the client only, so a
  model kill of `gpt-6-luna` alone is invisible to users;
  the route source on Service Bus (`<source>:<specialist>`) is taken from the message; Mode 2
  (vendor-hosted agents) is out of scope; manifest `owner` fields are still `TBD`. See
  [`backend/kill_switch/README.md`](backend/kill_switch/README.md#limitations-and-open-items).
- **Audit envelope:** stored 15–25 minutes after a turn ends; platform logs and metrics are
  window-correlated, so concurrent turns share them; a client can still send its own
  `traceparent`, which APIM continues (turn IDs make a reused one detectable); the APIM
  Consumption tier exports no gateway logs and no Front Door logs arrive, so `EdgeRequests` stays
  empty; no manifest or policy version columns yet.
- **Agent 365 and private APIM** are not done: the agents are catalogued in Azure API Center
  instead, as APIs of kind `rest` (its Agent asset type has no ARM/CLI support yet). The only
  Foundry agent is the web search agent behind the MCP tool.
- **Indexes** are not created by Terraform: an operator creates the documents and memory indexes
  (`make doc-index`, `make memory-index`) before the apply that grants roles on them. A new stage
  therefore applies the search service alone first (`make tf-plan TF_TARGET=module.search`).

## Status

🚧 **Pilot.** The infrastructure is defined end to end in Terraform and deployed, including the
secretless change, the kill switch and the Unified Audit Envelope (applied 2026-11-01; MCP
`KillSwitch.Read` fix applied 2026-11-02). Since then: the `User` sign-in role, the asynchronous
intake with Service Bus in front of every agent and the APIM outbound facades, secretless
storage, remote state per stage, the access configuration and CI/CD (`ci.yml`, `cd.yml`),
conversation history and long-term memory, event-driven document ingestion, the eval platform, the
agent registry with API Center, people files with the APIM groups gate, agent permissions from
`agents.yaml`, and short-term memory off by default. The backend suite passes (946 tests on
2026-11-24) and the frontend suite (60 tests); `test.sh` was updated for the
`202` + polling flow on 2026-11-11 and its local phases pass, but Phases 6 and 8 have not been run
against the new deployment yet ([Testing](#testing)). The last Phase 6 rerun, on 2026-11-02 before
these changes, passed 30 of 34 checks with the 4 opt-in checks skipped. See [`test-plan.md`](test-plan.md) for details and open items.
