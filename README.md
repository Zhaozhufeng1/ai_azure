# IGM Pilot 1

A reference implementation of a **multi-agent system** (A2A) with an **MCP tool server**, an
**Azure AI Search** knowledge base with **document-level access control**, a **React/TypeScript**
chatbot, and **Terraform** infrastructure. It runs on **Azure Container Apps (ACA)** behind
**API Management (APIM)**, which fronts the supervisor and **Azure AI Foundry (Azure OpenAI)**; the
MCP tools reach AI Search, Key Vault and Blob Storage directly with their managed identity, and
web search runs as an **Azure AI Foundry agent with Grounding with Bing Search**. Specialists
receive work asynchronously over **Azure Service Bus**, and all telemetry flows to
**Application Insights / Log Analytics**, with **Azure Monitor** alerts and **Microsoft Sentinel**
analytics rules on top.

Two governance features sit across the whole platform:

- a **kill switch** (Mode 1) that stops one agent, one route, one model or everything, enforced
  in APIM and inside every service ([Kill switch](#kill-switch));
- a **Unified Audit Envelope**: one curated audit record per conversation turn in the Log
  Analytics table `IgmTurnEnvelope_CL` ([Audit envelope](#audit-envelope)).

There are no static secrets in the request path: no APIM subscription keys, no service keys or
connection strings in the apps; every hop authenticates with an Entra token (user, on-behalf-of or
managed identity).

> 📄 Design & scope: [`docs/build-scope.md`](docs/build-scope.md) ·
> Infrastructure: [`infra/README.md`](infra/README.md) ·
> Code: [`backend/README.md`](backend/README.md) ·
> Kill switch: [`backend/kill_switch/README.md`](backend/kill_switch/README.md) ·
> Audit envelope: [`backend/audit_envelope/README.md`](backend/audit_envelope/README.md) ·
> Test plan and latest results: [`test-plan.md`](test-plan.md)

---

## Contents

- [Architecture](#architecture)
- [Request and token flow](#request-and-token-flow)
- [Security model](#security-model)
- [Kill switch](#kill-switch)
- [Observability](#observability)
- [Audit envelope](#audit-envelope)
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

```text
                       ┌───────────────────────────────────┐
                       │   React/TS chatbot (static site)  │
                       │   MSAL sign-in (Entra ID)         │
                       └───────────────┬───────────────────┘
                                       │ HTTPS: user token (scope agent_access)
                                       │ + X-Conversation-Id, X-Turn-Id (per turn)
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
                       │   /supervisor/* → Supervisor (ACA)    │
                       │   /openai/*     → Azure OpenAI        │
                       │     (Agent app role only, else 403)   │
                       │   /governance/kill-switch → state     │
                       │     (named value kill-switch-state)   │
                       └───────┬───────────────────────┬───────┘
     user token, APIM MI       │                       │  APIM MI token
     token (Gateway role),     │                       │  (only OpenAI role
     X-User-Id, turn IDs       ▼                       ▼  holder, keys off)
              ┌────────────────────────┐    ┌─────────────────────┐
              │  Supervisor (ACA)      │    │  Azure OpenAI       │
              │  moderate · route ·    │    │  chat + embeddings  │
              │  OBO · seal · aggregate│    └─────────────────────┘
              │  starts the turn       │
              └─────┬─────┬────────────┘
                    ▲     │ publish tasks: sealed MCP token,
            replies │     ▼ traceparent + baggage (turn IDs)
    ┌───────────────┴───────────────────────────────────────┐
    │  Service Bus topic: agent-tasks (sessions, TTL 5 min) │
    │  sub: hr    sub: research    sub: supervisor-replies  │
    └────────┬────────────────────────┬─────────────────────┘
             ▼                        ▼
    ┌─────────────────┐      ┌─────────────────┐
    │ HR specialist   │      │ Research        │   unseal token (own Key Vault key),
    │ (ACA)           │      │ specialist (ACA)│   verify, call MCP, call /openai
    └────────┬────────┘      └────────┬────────┘   with its managed identity
             └──────────┬─────────────┘
                        ▼  MCP token (OBO, scope tool_access)
              ┌──────────────────────────┐
              │  MCP server (ACA)        │
              │  ai_search · web_search  │
              │  key_vault · storage_docs│
              └────┬────────────────┬────┘
                   │                │
  direct, MCP MI   ▼                ▼  web_search (MCP managed identity, no key)
  (no APIM, no key):            Foundry project web-search (aif-igmpilot)
     AI Search (index hr-docs)  agent igm-pilot-web-search (gpt-4.1-mini)
     Key Vault (policy secrets)   → Grounding with Bing Search (bing-igmpilot)
     Blob Storage (hr-docs)       → public web

  Supervisor, specialists → APIM /openai with their own MI token (Agent app role)
  Supervisor, specialists, MCP → Content Safety (managed identity, fails closed)
  All four apps → APIM GET /governance/kill-switch, cached 5 s (own MI token;
                  unreadable for 60 s → fail closed, as if globally killed)
  Operator CLI (python -m igm_kill_switch) → ARM: named value kill-switch-state
  All apps → Application Insights (traces, logs, metrics; turn.id on each)
           → Log Analytics → Azure Monitor log alerts · Sentinel rules · workbook
  Curator ACA job (every 10 min) → IgmTurnEnvelopes() over Log Analytics
           → DCE/DCR (Logs Ingestion API) → IgmTurnEnvelope_CL (one row per turn)
```

Arrows show the request path of one turn. Every arrow into APIM or a service carries an Entra
token; none carries a key. The specialists' and MCP's ingress is internal to the Container Apps
environment, so only the supervisor is reachable from outside, and only with APIM's token.

| Layer | Resource | Notes |
|---|---|---|
| Edge | Azure Front Door + WAF | Serves the SPA (`/*`) and forwards `/supervisor/*` to APIM, so the SPA and its API share one origin |
| Gateway | APIM Consumption (`apim-igmpilot`) | User traffic (`/supervisor`), all LLM calls (`/openai`) and the kill switch state (`/governance/kill-switch`); Entra tokens only, no subscription keys. TLS 1.0/1.1 and SSL 3.0 disabled on both sides |
| Agents | ACA apps `ca-igmpilot-supervisor`, `ca-igmpilot-hr`, `ca-igmpilot-research` | Port 8080 in the container; one image each. Only the supervisor has external ingress |
| Tools | ACA app `ca-igmpilot-mcp` | Internal ingress only; calls Search, Key Vault and Blob Storage directly with its managed identity (narrowly scoped roles) |
| Messaging | Service Bus namespace `sb-igmpilot`, topic `agent-tasks` | Subscriptions `hr`, `research`, `supervisor-replies` (sessions required, lock 1 min, TTL 5 min) |
| AI | Azure OpenAI (`aoai-igmpilot`), Content Safety (`cs-igmpilot`) | Default deployments `gpt-5-mini` and `text-embedding-3-small`. Azure OpenAI: API keys disabled, reachable only through APIM |
| Web search | Foundry account `aif-igmpilot` (project `web-search`, deployment `gpt-4.1-mini`), Grounding with Bing Search `bing-igmpilot` | MCP `web_search` runs a Foundry agent with its managed identity (custom least-privilege role); replaces the retired Bing Search v7 API |
| Data | AI Search (`srch-igmpilot`, index `hr-docs`), Storage, Key Vault | Document-level ACL by Entra group (Terraform-managed groups `igm-pilot-hr-admins`, `igm-pilot-people-managers`) |
| Observability | Log Analytics `log-igmpilot`, Application Insights, Sentinel | See [Observability](#observability) |
| Kill switch | APIM named values `kill-switch-state`, `kill-switch-agent-ids`; policy fragment `igm-kill-switch`; API `governance` | Terraform module `infra/modules/kill_switch`; 3 Sentinel rules. See [Kill switch](#kill-switch) |
| Audit envelope | Table `IgmTurnEnvelope_CL`, DCE `dce-igmpilot-audit`, DCR `dcr-igmpilot-turn-envelope`, ACA job `caj-igmpilot-turn-curator` (identity `id-igmpilot-turn-curator`) | Terraform module `infra/modules/audit_envelope`; 3 workspace functions and a hunting query. See [Audit envelope](#audit-envelope) |

Default names come from `name_prefix = "igmpilot"` and resource group `rg-igm-architecture-design`
in [`infra/variables.tf`](infra/variables.tf).

---

## Request and token flow

1. **Sign-in.** The SPA signs the user in with MSAL and gets an Entra token for
   `api://igm-pilot-agents/agent_access` (the *agents app*). Each message is one **turn**: the SPA
   (`frontend/src/api.ts`) sends `POST /supervisor/a2a/tasks` with the token, a fresh
   `X-Turn-Id` (the message's task ID, a UUID) and `X-Conversation-Id` (the chat's ID).
2. **APIM** (`infra/modules/apim/policies/agent.xml`), in order:
   - the **kill switch fragment** returns 503 (`X-IGM-Kill-Switch: engaged`) if a global kill or
     a kill of agent `supervisor` is engaged, before any authentication;
   - `validate-jwt` checks the user token (audience `api://igm-pilot-agents`);
   - APIM gets its own managed identity token for the agents app (`Gateway` app role) and puts it
     in `X-Gateway-Authorization`, and puts the user's object ID in `X-User-Id` (the supervisor
     rate-limits on it). Client-supplied values of both are always replaced;
   - `X-Turn-Id` is kept if it matches `^[A-Za-z0-9._:-]{1,64}$`, else replaced with a new GUID;
     a malformed `X-Conversation-Id` is blanked; a client `baggage` header is dropped. APIM's App
     Insights diagnostic logs both headers.
3. **Supervisor.** Requires both tokens (`REQUIRE_GATEWAY_TOKEN=true`), so its public ingress can't
   be used to bypass APIM. It **starts the turn** (binds the turn IDs as OpenTelemetry baggage,
   logs `turn_started`, echoes `X-Turn-Id` on the response, errors included), checks its own kill
   switch (global or agent `supervisor`), moderates the prompt with Content Safety, asks the LLM
   which specialists to use (`hr`, `research`), and checks the **delegation policy** for the
   user's groups. Its LLM calls go to APIM `/openai` with its **own managed identity** (`Agent` app
   role), not the user's token.
4. **OBO and sealing.** The supervisor exchanges the user token (on-behalf-of, via a federated
   credential on its managed identity) for an **MCP-only token** (`api://igm-pilot-mcp/tool_access`).
   It encrypts that token per specialist (AES-256-GCM, content key wrapped with the specialist's
   Key Vault RSA key `task-token-<specialist>`, RSA 3072) and publishes one task per specialist to
   `agent-tasks`. Before publishing, each target is checked against the kill switch (agent
   `<target>`, route `supervisor:<target>`); a killed target is reported as an error and nothing is
   published for it. The message carries the W3C `traceparent` and the turn's `baggage`, so the
   specialist continues the same trace and turn. The user's own token is never published.
5. **Specialist.** Accepts the next Service Bus session, drops tasks older than
   `TASK_MAX_AGE_SECONDS` (240 s), checks the kill switch (agent `<self>`, route
   `<source>:<self>`; a killed task gets an error reply and is completed, not dead-lettered),
   unwraps the token with **its own** key only, verifies it is a delegated MCP token, re-checks
   delegation, then calls MCP with it. It calls `/openai` with its **own managed identity**, which
   holds the `Agent` app role (APIM admits only tokens with that role; anything else, including a
   plain user token, gets 403).
6. **MCP.** Validates the MCP token (delegated only; app-only tokens get 401), takes the user's
   groups **only from the token**, checks the kill switch (agent `mcp`, route `*:<tool>`; 503 if
   killed), moderates tool input, and runs the tool. Every tool calls its service **directly with
   MCP's managed identity** (no APIM hop, no key). AI Search results are filtered by `group_ids`,
   blobs by metadata, Key Vault secrets by `KEY_VAULT_SECRET_POLICY`. `web_search` runs a Foundry
   agent with Grounding with Bing Search (and first checks the kill switch for its model).
7. **Reply.** The specialist replies to `supervisor-replies` in the request's session; the
   supervisor collects replies (up to about 2 minutes, session lock auto-renewed), aggregates them
   with the LLM, moderates the answer, logs `turn_completed` with the turn's outcome and duration,
   and returns the answer with `X-Turn-Id`.

**Who calls what, with which credential:**

| Caller | Target | Credential | Role or scope that admits it |
|---|---|---|---|
| User (SPA) | Front Door → APIM `/supervisor` | User token, MSAL | Scope `agent_access` on the agents app; the user must be assigned to the app |
| APIM | Supervisor `/a2a/tasks` | User token (forwarded) + APIM system MI token in `X-Gateway-Authorization` | `Gateway` app role on the agents app |
| APIM | Azure OpenAI | APIM system MI | `Cognitive Services OpenAI User` (the only OpenAI role assignment) |
| Supervisor, hr, research | APIM `/openai` | Own user-assigned MI token for `api://igm-pilot-agents` | `Agent` app role |
| Supervisor | Entra (OBO) | Federated identity credential on its MI (no secret) | Agents app pre-authorized for `api://igm-pilot-mcp/tool_access` |
| Supervisor | Key Vault keys `task-token-*` | Own MI | `Key Vault Crypto Service Encryption User` on each key (wrap) |
| hr, research | Key Vault key `task-token-<self>` | Own MI | Same role, own key only (unwrap) |
| Supervisor, hr, research | Service Bus `agent-tasks` | Own MI | `Data Sender` on the topic, `Data Receiver` on its own subscription |
| hr, research | MCP `/tools/call` | The user's OBO token from the task | Delegated scope `tool_access` |
| MCP | AI Search, Blob Storage, Key Vault | MCP MI | `Search Index Data Reader` on index `hr-docs`; `Storage Blob Data Reader` on container `hr-docs`; `Key Vault Secrets User` per policy secret |
| MCP | Foundry project `web-search` | MCP MI | Custom role `igmpilot Foundry agent runner` |
| Supervisor, hr, research, MCP | Content Safety | Own MI | `Cognitive Services User` |
| Supervisor, hr, research, MCP | APIM `/governance/kill-switch` | Own MI token for `api://igm-pilot-agents` | Any valid token for the agents app; MCP holds `KillSwitch.Read` (no `/openai` access) because the app requires assignment |
| Curator job | Log Analytics (query), DCR (ingest), ACR | Curator MI | `Log Analytics Reader` on the workspace, `Monitoring Metrics Publisher` on the DCR, `AcrPull` |
| Operator (`az login`) | APIM named value `kill-switch-state` | Operator's ARM token | `API Management Service Contributor` on `apim-igmpilot` |

Details: [`infra/README.md`](infra/README.md) (identities, roles, policies),
[`backend/README.md`](backend/README.md) (code), [`backend/mcp_server/README.md`](backend/mcp_server/README.md).

---

## Security model

- **No static secrets in the services.** No APIM subscription keys exist; the apps get no keys or
  connection strings. ACA apps use user-assigned **managed identities** for Service Bus, Content
  Safety, Key Vault, ACR, AI Search, Blob Storage, APIM `/openai` and the web search Foundry
  project. OBO uses a **federated identity credential** (no client secret). Keys still held in
  configuration: the Bing key in the Foundry project connection (also in Terraform state, as are
  the account keys of the resources below). AI Search, Storage and Content Safety
  still have their account keys enabled, but no service uses them; `CONTENT_SAFETY_KEY` and
  `SEARCH_API_KEY` are for local dev only. The deploy workflow has no secrets (OIDC).
- **APIM can't be bypassed.** The supervisor's `/a2a/tasks` requires APIM's managed identity token
  (`Gateway` app role) as well as the user's token. Specialists and MCP have internal ingress only.
  Azure OpenAI has API keys disabled and APIM's managed identity is the only principal with an
  OpenAI role, so `/openai` is the only way in.
- **Assigned users only.** The agents app requires assignment: only members of
  `agent_user_group_members` (assigned per user by Terraform), `ingestion_user_ids` and identities
  holding an app role can get a token for `api://igm-pilot-agents`. Anyone else in the tenant gets
  `AADSTS50105` at sign-in.
- **Identity only from tokens.** Every hop takes `oid`/`groups` from a validated Entra token,
  never from request bodies or message fields.
- **Delegation policy** (`DELEGATION_POLICY` env var): which Entra groups may use which
  specialist, checked by the supervisor before publishing and again by the specialist. Terraform
  creates one user group per specialist (`igm-pilot-hr-agent-users`,
  `igm-pilot-research-agent-users`; members in `agent_user_group_members`) and builds the policy
  from their IDs, so only members get answers from that specialist. `delegation_policy` overrides it.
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
  own key. With a tenant configured, unsealed or unsealable tokens are rejected (fail closed).
- **Short-lived tasks.** Message TTL 5 minutes; workers drop tasks older than 240 s.
- **Least-privilege `/openai`.** Only tokens with the `Agent` app role (the agents' managed
  identities, the GitHub deploy identity, `ingestion_user_ids`); plain user tokens get 403, so users
  reach the LLM only through the agents. No gateway rate limit (on Consumption `rate-limit` counts
  per subscription key and `rate-limit-by-key` is unavailable); the limits are the per-user rate
  limit in the supervisor and MCP, the Azure OpenAI deployment quota and the token budget alert.
- **Document-level trimming.** The user's group claims drive the `group_ids` OData filter in
  AI Search and the blob metadata check in Storage.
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
  tampering, denied secret reads, Content Safety blocks, rate limiting and kill switch changes
  and refusals are logged as structured events and watched by Sentinel
  ([Observability](#observability)).

> See `docs/build-scope.md` for the full security and governance section and open questions.

---

## Kill switch

Mode 1 incident containment ([`backend/kill_switch/README.md`](backend/kill_switch/README.md),
design in `docs/SAE_AI_Incident_Containment_and_Kill_Switch_Design_Updated.docx`). An operator
engages a kill with a CLI; APIM and every service refuse the killed calls.

```text
 operator (az login)                                 APIM apim-igmpilot
 python -m igm_kill_switch engage ...                ┌──────────────────────────────────────┐
        │ ARM PATCH named value (If-Match ETag)      │ named value kill-switch-state        │
        └───────────────────────────────────────────►│   base64 JSON {version, kills[]}     │
                                                     │ fragment igm-kill-switch → 503       │
                                                     │   /supervisor/*  agent supervisor    │
                                                     │   /openai/*      model, calling agent│
                                                     │ GET /governance/kill-switch (JSON)   │
                                                     └──────────────────┬───────────────────┘
                                                                        │ read on demand,
                                                                        │ cached 5 s (MI token)
               ┌───────────────────────────┬─────────────────────┬──────┴────────────────┐
               ▼                           ▼                     ▼                       ▼
          supervisor                  hr specialist        research specialist      MCP server
          /a2a/tasks, fan-out,        bus worker,          bus worker,              /tools/call,
          LLM client                  LLM, MCP client      LLM, MCP client          web_search model
```

**Scopes** (narrowest first; prefer the narrowest that contains the incident):

| Scope | Target | Stops |
|---|---|---|
| `route` | `<source>:<target>`, e.g. `supervisor:hr`, `hr:ai_search`, `*:web_search`, `supervisor:*` | One delegation or tool path. `*:*` is refused (use `global`) |
| `agent` | `supervisor`, `hr`, `research`, `mcp` | That agent serving, receiving delegated work, calling models and tools |
| `model` | Deployment, e.g. `gpt-5-mini` | Every call to that model by any agent (no fallback model is approved) |
| `global` | `*` | Every governed call. The CLI requires `--confirm-global` |

**State.** One source of truth: the APIM named value `kill-switch-state` (base64 JSON with a
version and the list of kills; each kill records `reason`, `incident_id`, `engaged_by`,
`engaged_at`). APIM reads it on every request, so APIM enforcement is immediate. The services read
it through the governance API and cache it for `KILL_SWITCH_REFRESH_SECONDS` (5 s), which is the
longest a replica keeps serving after a kill. Terraform creates the state empty and then ignores
its value, so `terraform apply` never releases an engaged kill. The CLI refuses targets that are
not in the agent manifest (`backend/kill_switch/igm_kill_switch/data/agent_manifest.json`).

**Fail mode.** Closed. A service that cannot read the state for `KILL_SWITCH_MAX_STALE_SECONDS`
(60 s), or has never read it, behaves as if a global kill were engaged and refuses everything
(`KILL_SWITCH_FAIL_MODE=open` is for local dev only). With `KILL_SWITCH_STATE_URL` empty (the `.env.example`
default for local runs) the kill switch is disabled; `file:///path` reads a local state file.
Terraform sets it on all four apps to `<apim>/governance/kill-switch`, with
`KILL_SWITCH_TOKEN_SCOPE=api://igm-pilot-agents/.default` and `AGENT_ROLE` (`supervisor`, `hr`,
`research`, `mcp`), which tells each process which agent it is.

**Where it is enforced:**

| Point | Code | Checks | When killed |
|---|---|---|---|
| `apim.agent_facade` | `infra/modules/apim/policies/agent.xml` (before `validate-jwt`) | global, agent `supervisor` | 503, `X-IGM-Kill-Switch: engaged` |
| `apim.aoai` | `infra/modules/apim/policies/aoai.xml` (before and after `validate-jwt`) | global, model in the path; then the calling agent (token `azp`/`appid` → `kill-switch-agent-ids`) | 503 |
| `a2a_tasks` | `igm_shared/agent_app.py` | global, this agent | 503; turn outcome `killed` |
| `fan_out` | `igm_shared/message_bus.py` (supervisor) | agent `<target>`, route `supervisor:<target>` | Target reported as an error, nothing published |
| `agent_worker` | `igm_shared/message_bus.py` (specialists) | this agent, route `<source>:<this>` | Error reply, message completed; `agent.tasks` outcome `killed` |
| `aoai_client` | `igm_shared/aoai_client.py` | this agent, model | `KillSwitchEngaged`, no HTTP call |
| `mcp_client` | `igm_shared/mcp_client.py` | this agent, route `<this>:<tool>` | `KillSwitchEngaged`, no HTTP call |
| `mcp.tools_call` | `mcp_server/app.py` | agent `mcp`, route `*:<tool>` | 503 |
| `mcp.web_search` | `mcp_server/tools/web_search.py` | model `WEB_SEARCH_AGENT_MODEL` | Refused before the Foundry agent runs |

A request already in flight is stopped at the next point it reaches. MCP can't tell which agent
called it (the OBO token's `azp` is the shared agents app), so agent-specific tool routes such as
`hr:ai_search` are enforced in the calling agent's `McpClient`.

**Operate it** (as yourself, `az login`; writing needs *API Management Service Contributor* on
`apim-igmpilot`):

```bash
make kill-switch-status                      # = cd backend/kill_switch && python -m igm_kill_switch status

cd backend/kill_switch
python -m igm_kill_switch engage agent hr \
  --reason "HR answers leaking restricted docs" \
  --incident INC0012345 \
  --verify
python -m igm_kill_switch engage route '*:web_search' --reason "..." --incident INC0012346
python -m igm_kill_switch engage model gpt-5-mini --reason "..." --incident INC0012347
python -m igm_kill_switch engage global '*' --confirm-global --reason "..." --incident INC0012348
python -m igm_kill_switch release agent hr --verify
python -m igm_kill_switch release-all
python -m igm_kill_switch verify agent hr --released   # after a release: expect it open again
python -m igm_kill_switch verify                       # every engaged kill still enforced
python -m igm_kill_switch manifest                     # the governed inventory
```

`--verify` (or `verify`) measures how long the governance endpoint took to serve the new version,
probes APIM without a token (a killed scope answers 503 with `X-IGM-Kill-Switch: engaged`, an open
one 401), and prints a KQL query showing each replica acknowledging the version. Defaults:
`--resource-group rg-igm-architecture-design`, `--apim-name apim-igmpilot`; `--file PATH` uses a
local state file for drills. Releasing only reverses the technical command: confirm root cause,
remediation and approval first.

**Evidence and detection.** Each replica logs `kill_switch_state_changed` when it picks up a new
version, and every refusal is logged as `kill_switch_blocked` (with enforcement point, scope,
target, incident ID and caller); APIM traces its own refusals (`source igm-kill-switch`). Sentinel
rules: *IGM: Kill switch engaged* (High), *IGM: Kill switch failing closed (state unavailable)*
(Medium), *IGM: Calls blocked by the kill switch* (Low); saved search *Kill switch activity*. A
specialist `killed` outcome also counts toward the existing "specialist failures" alert.

---

## Observability

Every app sets up OpenTelemetry in `igm_shared/telemetry.py` and exports **traces, logs and
metrics** to Application Insights with the Azure Monitor exporters. Application Insights is
workspace-based, so everything is queryable in the Log Analytics workspace `log-igmpilot`.

| Signal | Table | Content |
|---|---|---|
| Traces | `AppRequests`, `AppDependencies` | FastAPI and HTTPX calls plus custom spans; one trace runs APIM → supervisor → Service Bus (W3C `traceparent`) → specialist → MCP. Every span carries `turn.id` and `conversation.id` |
| Logs | `AppTraces` | App logs (INFO and up). `Properties.event_category` is `conversation` (redacted prompt/answer), `security` or `turn` (`turn_started`/`turn_completed`), with `turn_id` on every record |
| Metrics | `AppMetrics` | `llm.tokens.total`, `llm.tokens.prompt`, `llm.tokens.completion`, `llm.request.duration`, `agent.tasks` (outcomes include `killed`), `agent.task.duration`, `agent.fanout.results`, `security.events`. Not tagged with the turn (unbounded dimension) |
| Console | `ContainerAppConsoleLogs_CL` | Raw container stdout/stderr; app log lines are formatted `LEVEL logger [turn=<id> trace=<id>]: message` |
| Platform | `ContainerAppSystemLogs_CL`, `AzureMetrics`, `AzureDiagnostics` | Container events, per-app CPU/memory/replica metrics and Azure OpenAI `RequestResponse` logs (diagnostic settings from `infra/modules/audit_envelope`), plus the other resources' diagnostics |
| Audit | `IgmTurnEnvelope_CL` | One curated record per conversation turn ([Audit envelope](#audit-envelope)) |

Apps appear as `AppRoleName` `igm-pilot.<service>` (for example `igm-pilot.supervisor`,
`igm-pilot.specialist-hr`); APIM as `apim-igmpilot <region>`.

**Security events** (`AppTraces`, `Properties.event_type`): `token_rejected`, `gateway_bypass`,
`app_token_as_user`, `delegation_denied`, `task_token_invalid`, `task_token_rejected`,
`content_blocked`, `rate_limited`, `secret_access_denied`, `kill_switch_state_changed`,
`kill_switch_blocked`. Each has `reason`, `caller_oid`, `client_ip` and `agent`, and the turn ID
when raised inside a turn.

**Redaction.** Prompts and answers are logged only after `igm_shared.redaction.redact()`: tokens
and JWTs, emails, US SSNs, card numbers and phone numbers are masked, and text is truncated to
1000 characters. Names and other free-text personal details are **not** detected.

**On top of the data** (in `infra/modules/monitoring`; the kill switch and audit envelope modules
add their own, listed after the table):

| What | Items |
|---|---|
| Azure Monitor log alerts (6) | Specialist failures, specialist timeouts, LLM failures, LLM token budget (`llm_token_budget_per_hour`, default 500,000), app exceptions, security event spike |
| Metric alerts | APIM 5xx/4xx/latency, ACA CPU, Key Vault throttling, Storage availability, WAF, Service Bus dead letters and backlog |
| Sentinel rules (10) | APIM brute force, WAF blocked spike, task-token tampering (High), gateway bypass, token rejections, delegation denials, harmful content, rate-limit abuse, repeated Key Vault secret access denials, unauthorized `/openai` callers. App rules map the caller (Entra object ID) and IP as entities |
| Saved searches | Agent logs, conversations (redacted), security events, token usage, APIM errors/latency/traffic/auth failures, WAF, Front Door |
| Workbook | "IGM Pilot Operations Dashboard": requests and failures by app, LLM tokens and latency, specialist outcomes, supervisor results, security events, Sentinel incidents |
| Query pack | `igmpilot-query-pack`: agent performance, token consumption, LLM latency, specialist outcomes, security events, content safety, rate limiting |

Added by the other modules: 3 Sentinel rules and the saved search *Kill switch activity*
(`infra/modules/kill_switch`); the workspace functions `IgmTurnEnvelopes`, `IgmTurnEnvelope`,
`IgmTurnTimeline` and the Sentinel hunting query *IGM: conversation turns with security events,
failures or blocked content* (`infra/modules/audit_envelope`). That makes 13 Sentinel analytics
rules in total.

Alerts notify the action group built from `cost_alert_emails`.

---

## Audit envelope

The Unified Audit Envelope ([`backend/audit_envelope/README.md`](backend/audit_envelope/README.md))
is **one record per conversation turn**: one user prompt and its answer, with everything the
platform recorded for it. Records land in `IgmTurnEnvelope_CL`, in the same workspace Sentinel
uses, and are kept 90 days interactive, 365 days in total (the source tables keep 30 days).

```text
 SPA           X-Conversation-Id (per chat), X-Turn-Id (per message)
  │
  ▼
 APIM          agent.xml: keep or generate X-Turn-Id, blank a bad X-Conversation-Id,
  │            drop client baggage; APIM's App Insights diagnostic logs both headers
  ▼
 Supervisor    start_turn(): IDs → OpenTelemetry baggage; turn_started / turn_completed;
  │            X-Turn-Id on every response
  ▼            Service Bus message properties: traceparent + baggage
 Specialist    same trace, same turn IDs
  │
  ▼            HTTP: traceparent + baggage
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
 IgmTurnEnvelopes(start, end)   workspace function (kql/turn_envelopes.kql)
  │
  ▼
 caj-igmpilot-turn-curator      ACA job, every 10 min, lag 15 min, catch-up 2 h,
  │                             identity id-igmpilot-turn-curator
  ▼  Logs Ingestion API
 DCE dce-igmpilot-audit ──► DCR dcr-igmpilot-turn-envelope ──► IgmTurnEnvelope_CL
                                                                  │
                                                                  ▼
                              IgmTurnEnvelope (latest per turn) · Sentinel hunting query
```

**How the IDs flow.** The SPA sends a new `X-Turn-Id` (its task ID) per message and keeps
`X-Conversation-Id` per chat. APIM keeps well-formed IDs, generates a turn ID if it is missing or
malformed, blanks a malformed conversation ID and drops any client `baggage`. The supervisor
(`igm_shared/agent_app.py`) starts the turn (`igm_shared/turn_context.py`): the IDs become
OpenTelemetry baggage, which the default propagators carry over HTTP and, with the `traceparent`,
in Service Bus message properties to the specialists and on to MCP. A span processor stamps
`turn.id`/`conversation.id` on every span, and a log filter stamps every log record and console
line. The supervisor logs `turn_started` and `turn_completed` with the outcome (`completed`,
`blocked_input`, `censored_output`, `killed`, `error`; the envelope query marks a turn
`incomplete` when `turn_completed` is still missing after 10 min) and returns `X-Turn-Id` on every response, errors included.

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
live with `IgmTurnTimeline` or `IgmTurnEnvelopes`.

**Query** (Log Analytics or Sentinel; the turn ID is the `X-Turn-Id` response header):

```kusto
// Stored envelopes, one per turn
IgmTurnEnvelope
| where TimeGenerated > ago(1d)
| project TimeGenerated, TurnId, CallerOid, Outcome, DurationMs, TotalTokens, RoutedTo

// One turn, live and time-ordered (no curator lag)
IgmTurnTimeline("<turn-id>")

// A whole conversation
IgmTurnEnvelope | where ConversationId == "<conversation-id>" | order by StartedAt asc

// Assemble envelopes for any window, before the curator has run
IgmTurnEnvelopes(ago(2h), now())
```

Backfill a window with `python curator.py --start … --end …` in `backend/audit_envelope/curator/`
(the Logs Ingestion API accepts data at most 2 days old); `--dry-run` prints instead of uploading.

---

## Repository layout

| Path | Purpose | Docs |
|---|---|---|
| `backend/` | All Python services (one shared library, three agents, MCP server, ingestion, kill switch, audit envelope curator, tests) | [`backend/README.md`](backend/README.md) |
| `backend/shared/igm_shared/` | Shared library: `config`, `auth`, `azure_auth`, `a2a`, `agent_app`, `aoai_client`, `mcp_client`, `message_bus`, `obo`, `task_token`, `delegation`, `content_safety`, `rate_limiter`, `telemetry`, `turn_context`, `redaction`, `key_vault` | [`backend/README.md`](backend/README.md) |
| `backend/kill_switch/` | Package `igm_kill_switch` (state model, enforcer, guards, APIM controller, agent manifest) and its CLI `python -m igm_kill_switch`; installed into every image | [`backend/kill_switch/README.md`](backend/kill_switch/README.md) |
| `backend/audit_envelope/` | Turn-envelope curator (`curator/`, own Dockerfile, image `audit/turn-curator`), envelope JSON Schema, `scripts/run_kql.py` | [`backend/audit_envelope/README.md`](backend/audit_envelope/README.md) |
| `backend/agents/supervisor/` | Routes, OBO-exchanges and seals tokens, fans out over Service Bus, aggregates | [`backend/README.md`](backend/README.md) |
| `backend/agents/specialist_hr/` | Answers from AI Search (group-trimmed) via MCP `ai_search` | [`backend/README.md`](backend/README.md) |
| `backend/agents/specialist_research/` | Answers from the web via MCP `web_search` (Grounding with Bing Search) | [`backend/README.md`](backend/README.md) |
| `backend/mcp_server/` | MCP tool server: `ai_search`, `web_search`, `key_vault`, `storage_docs` | [`backend/mcp_server/README.md`](backend/mcp_server/README.md) |
| `backend/ingestion/` | AI Search index schema, HR sample corpus, `ingest.py` | [`backend/ingestion/README.md`](backend/ingestion/README.md) |
| `backend/tests/` | Pytest suite (432 tests): 269 for the services (phases 2–4), 128 in `kill_switch/` (Phase 7), 35 in `audit_envelope/` (Phase 8) | [`test-plan.md`](test-plan.md) |
| `frontend/` | React + TypeScript + Vite chatbot with MSAL; `Dockerfile` + `nginx.conf` serve it in Docker Compose only (Azure uses the static website) | [`frontend/README.md`](frontend/README.md) |
| `infra/` | Terraform root and modules: `core`, `ai`, `web_search`, `apim`, `search`, `network`, `messaging`, `container_apps`, `identity`, `waf`, `monitoring`, `cost`, `kill_switch`, `audit_envelope` (with its KQL in `kql/`); `terraform.tfvars.example` (group members) | [`infra/README.md`](infra/README.md) |
| `scripts/test.sh` | Eight-phase test runner (static checks → unit → integration → app → frontend → end-to-end → kill switch → audit envelope) | [`test-plan.md`](test-plan.md) |
| `docs/` | `build-scope.md` (scope and design), `azure-build-scope.md`, the kill switch design and agenda, the audit agenda (`.docx`) | — |
| `.github/workflows/` | `ci.yml` (checks on push/PR to `main`), `deploy.yml` (manual deploy) | — |
| `docker-compose.yml` | Local stack: MCP, both specialists, supervisor, frontend (sets `AGENT_ROLE`; the kill switch is off unless `.env` sets `KILL_SWITCH_STATE_URL`) | — |
| `Makefile` | Developer shortcuts (`make help`) | — |
| `.env.example` | Backend environment template | — |
| `test-plan.md` | Every `test.sh` check with its latest status | — |

---

## Components

| Component | Tech | Description |
| --- | --- | --- |
| **Supervisor** | FastAPI (Python) | Starts the conversation turn, moderates the prompt, routes with the LLM (its managed identity), enforces delegation and the kill switch, exchanges and seals the MCP token, fans out over Service Bus, aggregates replies. |
| **HR specialist** | FastAPI + Service Bus worker | Pulls tasks from subscription `hr`; calls MCP `ai_search` with the user's MCP token; answers with the LLM using its managed identity. |
| **Research specialist** | FastAPI + Service Bus worker | Pulls tasks from subscription `research`; calls MCP `web_search`. |
| **MCP server** | FastAPI | Validates MCP tokens, trims by token groups, moderates tool input, runs `ai_search`, `key_vault` and `storage_docs` directly against AI Search, Key Vault and Blob Storage with its managed identity, and `web_search` as a Foundry agent with Grounding with Bing Search. |
| **Ingestion** | Python | Creates the `hr-docs` index and uploads HR documents with `group_ids` (manifest group names mapped to Entra object IDs via `DOCUMENT_GROUP_IDS`) and 1536-dimension embeddings (through APIM `/openai`, which needs the `Agent` app role: `ingestion_user_ids` or the GitHub deploy identity), and to Blob Storage. |
| **Frontend** | React + TS + MSAL | Chat UI calling `/supervisor` through Front Door → APIM; sends `X-Conversation-Id` and `X-Turn-Id` with every message. |
| **Kill switch** | Python package + CLI, APIM policy fragment | Holds the kill state in APIM, enforces it in APIM and in every service, fails closed. See [Kill switch](#kill-switch). |
| **Turn curator** | Python, scheduled ACA job | Every 10 minutes, assembles one audit envelope per finished turn and writes it to `IgmTurnEnvelope_CL`. See [Audit envelope](#audit-envelope). |
| **Infra** | Terraform (azurerm 3.x, azuread 2.x, azapi 2.x) | Everything above plus identities, Entra groups, RBAC, private endpoints, monitoring, Sentinel and budget. |

---

## Prerequisites

- Python 3.11+, Node 20+, Docker (for local runs; `az acr build` needs no local Docker)
- Terraform ≥ 1.6, Azure CLI (`az login`)
- Owner on the target resource group, plus Entra rights to create app registrations, app roles,
  app role assignments and security groups (see [`infra/README.md`](infra/README.md#prerequisites))
- For the end-to-end and monitoring tests: Log Analytics Reader on `log-igmpilot` and the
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

# 3. Run the stack (MCP, specialists, supervisor, nginx SPA) with Docker Compose
make up                                           # = docker compose up --build

# 4. Or run the frontend with the Vite dev server (stop the compose one first: same port)
docker compose stop frontend
make dev-frontend                                 # http://localhost:5173
```

Local ports: supervisor `8100`, research `8101`, hr `8102`, MCP `8200` (backend containers listen
on 8080), frontend `5173` (nginx on 80 in the container, or the Vite dev server). Both frontends
proxy `/supervisor/*` straight to the supervisor with the prefix stripped. The compose frontend
bakes `VITE_*` in at build time from the shell or the root `.env` (not `frontend/.env.local`), so
rebuild it after changing them.

With `AZURE_TENANT_ID` empty, tokens are accepted unverified, no OBO exchange happens, task tokens
travel unsealed (`TASK_TOKEN_KEYS={}`), and Content Safety is skipped unless configured. Specialists
still need a Service Bus namespace (`SERVICE_BUS_CONNECTION_STRING` or
`SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE`), LLM calls need a reachable APIM (`APIM_BASE_URL`; no
key, an Entra token with the `Agent` app role), and the MCP tools need `SEARCH_ENDPOINT`,
`KEY_VAULT_URL` and `STORAGE_DOCS_ENDPOINT` plus an Azure credential with data roles on them.
`web_search` needs `FOUNDRY_PROJECT_ENDPOINT`,
`BING_CONNECTION_ID` and an Azure credential allowed to run agents in the Foundry project.

The kill switch is off locally unless `KILL_SWITCH_STATE_URL` is set; for a drill without Azure,
point it at a file (`file:///tmp/kill-switch.json`) and write kills with
`python -m igm_kill_switch --file /tmp/kill-switch.json engage …`. Locally there is no APIM, so the
supervisor applies the same turn ID format check itself (`turn_context.valid_id`) to the
headers the frontend sends.

Key environment variables (full list with comments in [`.env.example`](.env.example)):

| Variable | Used by | Purpose |
|---|---|---|
| `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` | all | Tenant for token validation; managed identity / SP client ID |
| `API_AUDIENCE`, `API_CLIENT_ID` | all | Audience this service accepts |
| `AGENTS_APP_CLIENT_ID`, `MCP_API_SCOPE`, `AZURE_CLIENT_SECRET` | supervisor (OBO) | Token exchange; secret only for local dev |
| `MCP_API_AUDIENCE`, `MCP_API_CLIENT_ID` | specialists | Verify the MCP token in bus tasks |
| `TASK_TOKEN_KEYS`, `TASK_MAX_AGE_SECONDS` | supervisor, specialists | Key Vault key per specialist; task age limit |
| `DELEGATION_POLICY` | supervisor, specialists | Specialist → allowed Entra group IDs |
| `CONTENT_SAFETY_ENDPOINT`, `CONTENT_SAFETY_KEY` | agents, MCP | Moderation (key for local dev only) |
| `APIM_BASE_URL` | agents, ingestion | Gateway for LLM calls (`/openai`; Entra token with the `Agent` role, no key) |
| `AOAI_CHAT_DEPLOYMENT`, `AOAI_EMBEDDING_DEPLOYMENT`, `AOAI_API_VERSION` | agents, ingestion | Model deployments behind APIM |
| `SEARCH_ENDPOINT`, `SEARCH_INDEX_NAME`, `SEARCH_API_KEY` | MCP, ingestion | AI Search (key for local dev only) |
| `FOUNDRY_PROJECT_ENDPOINT`, `BING_CONNECTION_ID`, `WEB_SEARCH_AGENT_MODEL` | MCP | Web search: Foundry agent with Grounding with Bing Search (no key) |
| `KEY_VAULT_URL`, `KEY_VAULT_SECRET_POLICY` | MCP | Vault for the `key_vault` tool; secret name → Entra group IDs allowed to read it (`{}` denies all) |
| `STORAGE_DOCS_ENDPOINT`, `DOCUMENT_GROUP_IDS` | MCP, ingestion | Docs blob endpoint; manifest group name → Entra group object ID (ingestion) |
| `SERVICE_BUS_*` | agents | Connection string (local) or namespace (Azure, managed identity) |
| `APP_INSIGHTS_CONNECTION_STRING` | all | Telemetry export (set by Terraform in Azure) |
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
| `make up` / `make down` | Start / stop the local stack (backend + nginx SPA on `5173`) |
| `make dev-frontend` | Vite dev server |
| `make ingest` | `ingest.py --all`: create index, upload documents (with embeddings) and blobs; settings (including `DOCUMENT_GROUP_IDS`) from Terraform outputs unless set. You must be in `ingestion_user_ids` (`Agent` app role) |
| `make fmt` / `make tf-validate` / `make tf-plan` / `make tf-apply` | Terraform format, validate, plan, apply |
| `make frontend-build` | Type-check and build the SPA |
| `make deploy-frontend` | Build the SPA and upload `frontend/dist` to the `$web` container of `stigmpilotweb` |
| `make images` / `make push` | Local `docker build --platform linux/amd64` / `push` of the four backend images under the ACR repository names (`agents/supervisor`, `agents/hr`, `agents/research`, `mcp-server`) and the curator (`audit/turn-curator`, built from `backend/audit_envelope/curator`); `images` also builds a local `igmpilot-frontend` image, which is not pushed |
| `make acr-build` | Build the four backend images and the curator in ACR (no local Docker), tagged `latest` (`TAG`) and the git short SHA |
| `make rollout` | `az containerapp update` all four apps to `:latest` with a fresh revision suffix (`r<MMDDHHMM>`), then `az containerapp job update` the curator job `caj-igmpilot-turn-curator` to its `:latest` |
| `make min-replicas` | Set hr and research to 1 replica (needed after every `terraform apply`) |
| `make kill-switch-status` | Show the engaged kills (reads the APIM named value; needs `az login`) |

---

## Deploy to Azure

The order matters: **infrastructure first, then images.** The images read the kill switch state
from the APIM governance API that Terraform creates, and fail closed (every call 503) if they
can't. In short, from the repo root:

```bash
terraform -chdir=infra init
terraform -chdir=infra apply \
  -var="subscription_id=<subscription-id>" \
  -var="tenant_id=<tenant-id>" \
  -var="github_organization=<org>" \
  -var="github_repository=<repo>"
make acr-build rollout min-replicas deploy-frontend
make ingest                                       # first deploy, or after document changes
./scripts/test.sh phase6
AUDIT_ENVELOPE_WAIT=1 ./scripts/test.sh phase8
```

`make tf-apply` runs `terraform -chdir=infra apply` without `-var` flags, so Terraform prompts
for `subscription_id` and `tenant_id` unless they are in `infra/terraform.tfvars`. The steps in
detail:

### 1. Provision infrastructure

```bash
cd infra
terraform init
terraform apply \
  -var="subscription_id=<subscription-id>" \
  -var="tenant_id=<tenant-id>" \
  -var="github_organization=<org>" \
  -var="github_repository=<repo>"
```

- `github_organization`/`github_repository` are optional, but once the GitHub deploy identity
  exists every apply must pass them (they default to empty, which removes it). The deployment's
  own values are in `infra/tf-script.sh` (run from the repo root; it applies with
  `-auto-approve` in the background and logs to `infra/tf-apply.log`).
- Needs Entra rights for the app registrations, app role assignments (`Gateway`, `Agent`,
  `KillSwitch.Read`) and security groups.
- Besides the platform, the apply creates the kill switch (two APIM named values, the
  `igm-kill-switch` fragment, the `governance` API, 3 Sentinel rules, a saved search) and the
  audit envelope (table `IgmTurnEnvelope_CL`, DCE, DCR, three workspace functions, a hunting
  query, the curator job with its identity and roles, and diagnostic settings for the four
  container apps and Azure OpenAI). The kill switch state starts empty; later applies never change
  it.
- On the **first** apply the curator job is created with image
  `crigmpilot.azurecr.io/audit/turn-curator:latest`; its runs fail until step 2 pushes that image.
- Who may use what: copy `infra/terraform.tfvars.example` to `infra/terraform.tfvars` (gitignored)
  and set `agent_user_group_members` (who may use each specialist) and `document_group_members`
  (who may read restricted HR documents). Both are authoritative; members need a new token (sign
  in again) before the group shows up in their claims. The agents app requires assignment, so only
  `agent_user_group_members` can sign in to the chatbot at all (Terraform assigns each of them).
- To run `make ingest` yourself, add your object ID to `ingestion_user_ids` (gives you the `Agent`
  app role for `/openai`), apply, then sign in again (`az login`) so your token carries the role.
- The first apply may fail creating the Key Vault task-token keys with 403: the deployer's
  *Key Vault Crypto Officer* role takes a few minutes to propagate. Run `terraform apply` again.
- Useful variables: `aoai_chat_model`, `aoai_embedding_model`, `delegation_policy`,
  `key_vault_secret_policy` (a secret must exist in Key Vault before it is listed: MCP gets a role
  on each listed secret), `web_search_model` (default `gpt-4.1-mini`), `ingestion_user_ids`,
  `llm_token_budget_per_hour`,
  `preauthorize_azure_cli` (default `true`: lets `az account get-access-token --resource
  api://igm-pilot-agents` return a user token for testing), `cost_alert_emails`,
  `frontend_redirect_uris`, `github_organization`/`github_repository` (GitHub OIDC deploy
  identity, see [CI/CD](#cicd)). See [`infra/README.md`](infra/README.md).
- Terraform gives your account the roles `make ingest` needs (Storage Blob Data Contributor on
  the docs account, Search Service Contributor and Search Index Data Contributor); the `Agent` app
  role for its embeddings comes from `ingestion_user_ids`.
- **Every apply resets the container apps' `min_replicas` to 0** (see step 4).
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

Each container app pulls from ACR (`crigmpilot`) with its user-assigned managed identity, and the
curator job with its own (`id-igmpilot-turn-curator`, AcrPull). `az acr build` builds in Azure
(no local Docker). From the repo root, `make acr-build` builds all five images (tags `latest` and
the git short SHA): the four services with build context `backend/`, and the curator
(`audit/turn-curator`) with context `backend/audit_envelope/curator`. The equivalent by hand for
the four services:

```bash
for spec in \
  "agents/supervisor backend/agents/supervisor/Dockerfile" \
  "agents/hr backend/agents/specialist_hr/Dockerfile" \
  "agents/research backend/agents/specialist_research/Dockerfile" \
  "mcp-server backend/mcp_server/Dockerfile"
do
  set -- ${=spec}            # zsh word split; in bash use: set -- $spec
  az acr build \
    --registry crigmpilot \
    --image "${1}:latest" \
    --file "${2}" \
    backend/
done
```

- `--file` is relative to the **current directory**, not the build context (`backend/`).
- Write the tag as `"${1}:latest"`. In zsh, `$1:latest` is read as the `:l` (lowercase) modifier
  and pushes to a repository named `…atest`.
- Every service image installs the shared library and the kill switch package, so a change under
  `backend/shared` or `backend/kill_switch` needs all four rebuilt. The curator image does not
  include them.
- The curator by hand: `az acr build --registry crigmpilot --image "audit/turn-curator:latest"
  backend/audit_envelope/curator`.
- Confirm the push before rolling out:

```bash
for r in agents/supervisor agents/hr agents/research mcp-server audit/turn-curator; do
  az acr repository show \
    --name crigmpilot \
    --image "${r}:latest" \
    --query "lastUpdateTime" \
    -o tsv
done
```

### 3. Roll out the new images

`make rollout` does this for all four apps and the curator job. By hand:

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
    -n "ca-igmpilot-${1}" \
    -g rg-igm-architecture-design \
    --image "crigmpilot.azurecr.io/${2}:latest" \
    --revision-suffix "${SUF}"
done

# The curator is a scheduled job, not an app: it has no revisions, so no suffix.
az containerapp job update \
  -n caj-igmpilot-turn-curator \
  -g rg-igm-architecture-design \
  --image "crigmpilot.azurecr.io/audit/turn-curator:latest"
```

The image string `…:latest` doesn't change between builds, so without a new **revision suffix**
Azure may not create a revision and the app keeps its old image. The suffix (unique per app;
lowercase letters, digits, hyphens) forces a new revision, named `ca-igmpilot-<app>--<suffix>`,
which pulls whatever `:latest` points to **at that moment**. Build first, then update.

Old images stay in ACR untagged after `:latest` moves; list them with
`az acr manifest list-metadata --registry crigmpilot --name agents/supervisor` and roll back by
digest (`…/agents/supervisor@sha256:<digest>`).

### 4. Keep the specialists running

Specialists **pull** work from Service Bus. With 0 replicas nothing wakes them (their only scale
rule is HTTP, and nothing calls them over HTTP), so tasks wait, the supervisor times out, and the
messages expire to the dead-letter queue. After every `terraform apply`, run `make min-replicas`,
or:

```bash
for a in hr research; do
  az containerapp update \
    -n "ca-igmpilot-${a}" \
    -g rg-igm-architecture-design \
    --min-replicas 1
done
```

The supervisor and MCP can stay at 0: HTTP requests wake them through the ACA ingress. A new
replica reads the kill switch state inline on its first check; if that read fails it refuses the
call (fail closed), so a cold start never bypasses an engaged kill.

### 5. Deploy the frontend

Create `frontend/.env.local` from `frontend/.env.example` with values from `terraform output`:

| Variable | Value |
|---|---|
| `VITE_AAD_TENANT_ID` | Tenant ID |
| `VITE_AAD_CLIENT_ID` | `frontend_app_id` |
| `VITE_API_SCOPE` | `agent_access_scope` (`api://igm-pilot-agents/agent_access`) |
| `VITE_API_BASE_URL` | `/supervisor` |

```bash
make deploy-frontend
```

Uses your Entra login (`--auth-mode login`); Terraform grants the deployer *Storage Blob Data
Contributor* on the static-site account. Use the app through the Front Door URL
(`terraform output frontdoor_url`): the relative `/supervisor` path only reaches APIM there.

### 6. Load the search index and verify

```bash
make ingest                                       # create hr-docs, embed and upload documents

export AGENT_TOKEN=$(az account get-access-token \
  --resource api://igm-pilot-agents \
  --query accessToken -o tsv)
./scripts/test.sh phase6
./scripts/test.sh phase8                          # add AUDIT_ENVELOPE_WAIT=1 to wait ~30 min for the stored envelope
make kill-switch-status                           # expect no kills engaged
```

`make ingest` stores the object IDs of the Terraform-managed document groups
(`document_group_ids` output) in each document's `group_ids`; an unmapped group name stops it.
`test.sh` gets the same Azure CLI token itself when `AGENT_TOKEN` is unset; get a fresh one after
group membership changes.

### CI/CD

- `.github/workflows/ci.yml` — on push/PR to `main`: installs the shared library and the kill
  switch package, Python syntax and lint, frontend type-check and build, `terraform fmt -check`
  and `validate`. It does not run pytest; use `scripts/test.sh`.
- `.github/workflows/deploy.yml` — manual (`workflow_dispatch`, environment `dev`/`staging`/
  `prod`): signs in with **OIDC**, builds each backend image in ACR under the Terraform repository
  names (tags `<git sha>` and `latest`), deploys the commit tag with `az containerapp update` (a
  new image name always creates a new revision), builds the SPA with its `VITE_*` values and
  uploads it, then runs ingestion. It does **not** run Terraform (state is local, so apply it
  yourself first) and does **not** build or update the curator job: use `make acr-build rollout`
  for that.

  One-time setup:
  1. `terraform apply` with `github_organization` and `github_repository` set. This creates the
     deploy identity (`infra/modules/identity/github.tf`): an app registration with a federated
     credential per GitHub environment (default `dev`), Contributor on the resource group, Storage
     Blob Data Contributor on the frontend and docs accounts, Search Service Contributor and Search
     Index Data Contributor, and the `Agent` app role (for embeddings through `/openai`). It
     exists in the current deployment (federated subject `repo:zach-zhao1/IGM_pilot1:environment:dev`);
     every later apply must keep passing both variables, or Terraform plans to destroy it.
  2. In the GitHub environment, set variables `AZURE_CLIENT_ID` (`terraform output
     github_deploy_client_id`), `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `VITE_AAD_TENANT_ID`,
     `VITE_AAD_CLIENT_ID` (`frontend_app_id`), `SEARCH_ENDPOINT`, `APIM_BASE_URL`,
     `STORAGE_DOCS_ENDPOINT`, `DOCUMENT_GROUP_IDS` (`terraform output -raw document_group_ids`),
     optionally `SEARCH_INDEX_NAME` (default `hr-docs`). No secrets: Azure login is OIDC and
     `/openai` accepts the deploy identity's token (`Agent` app role).
  3. After a deploy, the specialists still need `make min-replicas` if Terraform ran since.

Registering the agents in **Agent 365 / AI Foundry** is still a manual, admin-level step
(see `docs/build-scope.md`).

---

## Testing

`scripts/test.sh` runs eight phases; every check is listed with its latest result in
[`test-plan.md`](test-plan.md). Phases 1–5 and 7 run locally without Azure; Phase 6 and most of
Phase 8 run against the deployment.

| Phase | Command | What it runs |
|---|---|---|
| 1 | `./scripts/test.sh phase1` | Python syntax, ruff lint/format, `tsc`, Vite build, `terraform validate`/`fmt` |
| 2 | `./scripts/test.sh phase2` | Shared-library unit tests (109) + pytest warnings as errors |
| 3 | `./scripts/test.sh phase3` | Mocked integration tests (99): AOAI, MCP, Key Vault, Service Bus, task tokens, observability, ingestion ACL group mapping |
| 4 | `./scripts/test.sh phase4` | FastAPI app tests (61), including gateway enforcement, the MCP `key_vault` secret policy, the `ai_search` ACL filter, direct (managed identity) tool calls and the `web_search` Foundry agent |
| 5 | `./scripts/test.sh phase5` | Frontend tests with Vitest (26) |
| 6 | `./scripts/test.sh phase6` | End-to-end against Azure (34 checks): routing and auth through APIM, tool backends not exposed through APIM, `/openai` caller rule (`Agent` role only), an HR question end to end, telemetry arrival, Sentinel rules and log alerts, research routing and Grounding with Bing Search, document ACLs, delegation policy groups, app assignment required, Azure OpenAI reachable only through APIM, MCP data roles narrowly scoped |
| 7 | `./scripts/test.sh phase7` | Kill switch (128 tests, no Azure): state matching and encoding, manifest consistency with the code, enforcer caching/staleness/fail-closed, the controller against a mocked ARM, the CLI, every choke point in the services, the APIM policy files, and killed turns in the audit envelope |
| 8 | `./scripts/test.sh phase8` | Unified Audit Envelope (11 checks): lint and Terraform format (8.1–8.2), curator and schema consistency (8.3, 11 tests), turn context hooks (8.4, 24 tests), envelope KQL on live data (8.5), one real turn through APIM: `X-Turn-Id` echoed, turn events, turn IDs on spans across Service Bus, console lines tagged (8.6–8.9), table/rule/job/functions deployed (8.10), and opt-in 8.11 (`AUDIT_ENVELOPE_WAIT=1`, up to 35 min) for the stored envelope |

`./scripts/test.sh` with no argument runs all phases; `FAIL_FAST=true` stops at the first failure.

**Latest results** ([`test-plan.md`](test-plan.md)): full run on 2026-11-01 right after deploying
the secretless change, kill switch and audit envelope: 59 passed, 3 failed, 4 skipped (opt-in).
The 3 failures (6.14, 6.27, 6.28) had one cause, MCP failing closed on the kill switch
(`invalid_scope`), fixed with the `KillSwitch.Read` role; the Phase 6 rerun on 2026-11-02 passed
30 with 4 opt-in checks skipped. Phase 7: 128 passed. Phase 8: all 11 passed, including 8.11.

Phase 6 environment variables:

| Variable | Needed for | How to get it |
|---|---|---|
| `AGENT_TOKEN` | 6.4 (authenticated), 6.11, 6.12, 6.14, 6.15, 6.22–6.24, 6.26–6.28 | `az account get-access-token --resource api://igm-pilot-agents --query accessToken -o tsv`; `test.sh` gets this itself if unset, and warns if the token lacks the agent user group claims |
| `APP_ONLY_TOKEN` | 6.13 | Client-credentials token for `api://igm-pilot-agents` from a service principal **without** the `Agent` role (expects 403). Since the agents app requires assignment, Entra normally refuses to issue one (`AADSTS501051`) |
| `SENTINEL_DRILL=1` | 6.21 | Sends 25 unauthenticated requests and waits up to 20 min for the brute-force alert. **Creates a real Sentinel alert/incident** |
| `LIMITED_TOKEN` | 6.29 | Token of a second user in `igm-pilot-hr-agent-users` but in no document group (must not see restricted documents) |
| `OUTSIDER_TOKEN` | 6.31 | Token of a user in neither agent user group (expects `delegation_denied`). Such a user normally gets no token (`AADSTS50105`); assign one to the agents app by hand (Enterprise apps > Users and groups) |
| `FRONTEND_URL`, `FRONTDOOR_URL`, `APIM_URL`, `SUPERVISOR_URL`, `RESOURCE_GROUP`, `SERVICEBUS_NAMESPACE`, `SERVICEBUS_TOPIC`, `SEARCH_ENDPOINT`, `EMBEDDING_DEPLOYMENT`, `NAME_PREFIX`, `LOG_ANALYTICS_WORKSPACE`, `AGENT_GROUP_PREFIX` | overrides | Defaults match the current deployment |

6.12 expects 200 if `AGENT_TOKEN` carries the `Agent` role (you are in `ingestion_user_ids`) and 403
otherwise; both pass. 6.32–6.34 read the Entra app and role assignments with `az` (no token
variable needed).

The Log Analytics checks (6.15–6.27) look for data from the last 30 minutes and retry for up to
5 minutes, because Log Analytics ingestion lags.

Phase 8 uses the same defaults as Phase 6 (`APIM_URL`, `RESOURCE_GROUP`, `NAME_PREFIX`,
`LOG_ANALYTICS_WORKSPACE`) and gets `AGENT_TOKEN` from the Azure CLI when unset, so 8.6 sends one
real turn through APIM whenever `az` is signed in.

Run the backend suite directly with `cd backend && python -m pytest -q` (432 tests, including
`tests/kill_switch` and `tests/audit_envelope`); the frontend with `cd frontend && npm test`.

---

## Operations and troubleshooting

**Where to look**

| Question | Where |
|---|---|
| Did a request reach a specialist? | `AppTraces` / console logs: `Published tasks to [...]` (supervisor), `hr: received task …`, `hr: replied to task …`, `Session … done: results from …, errors from …` |
| Why did a specialist fail? | Supervisor warning `Specialist <name> failed (session …, caller …): <error>`; specialist warning `<sub>: task … failed/unauthorized/expired` |
| Live container output | `az containerapp logs show -n ca-igmpilot-<app> -g rg-igm-architecture-design --tail 100` (needs a running replica) |
| History, including scaled-to-zero apps | Log Analytics `ContainerAppConsoleLogs_CL` and `AppTraces` |
| Prompts and answers (redacted) | Saved search "Agent Conversations (redacted)" |
| Security activity | Saved search "Application Security Events", Sentinel incidents, the workbook |
| Token use and LLM latency | Workbook panels, query pack "Token Consumption by Agent" / "LLM Latency and Failures" |
| Queue health | `az servicebus topic subscription list -g rg-igm-architecture-design --namespace-name sb-igmpilot --topic-name agent-tasks` (active and dead-letter counts) |
| Everything about one turn | `IgmTurnTimeline("<X-Turn-Id>")` (live, every service, time-ordered); `IgmTurnEnvelope \| where TurnId == "<id>"` once curated |
| Is a kill engaged? | `make kill-switch-status`; refusals: `AppTraces` with `Properties.event_type == "kill_switch_blocked"`, saved search "Kill switch activity" |
| Curator runs | `az containerapp job execution list -n caj-igmpilot-turn-curator -g rg-igm-architecture-design -o table`; job logs in `ContainerAppConsoleLogs_CL` |

**Common failures**

| Symptom | Cause | Fix |
|---|---|---|
| 6.14 returns "I encountered an issue while processing your request" with `Timed out waiting for specialist response` | Specialist at 0 replicas (reset by `terraform apply`) | `az containerapp update --min-replicas 1` for hr and research |
| Specialist error mentions a Search 404 | Index `hr-docs` not created | `make ingest` |
| Fallback answer with a `delegation_denied` security event | Caller not in the specialist's user group, or a token issued before they were added | Add them to `agent_user_group_members` and apply; sign in again (or `unset AGENT_TOKEN`) for a token with the new groups |
| HR answers miss restricted documents for a group member | Same stale-token issue, or documents ingested before the groups existed | New token; re-run `make ingest` |
| App still runs old code after a rollout | Image not rebuilt, or pushed to the wrong name (zsh `:l`) | Check `lastUpdateTime` of `:latest`; rebuild with `"${1}:latest"`; roll out with a new suffix |
| `/openai` 400 `Unsupported parameter: 'max_tokens'` | GPT-5-family models reject `max_tokens` and non-default `temperature` | Don't pass them (use `max_completion_tokens` only with enough headroom for reasoning tokens) |
| `/openai` 403 for an agent (supervisor or specialist) | Missing `Agent` app role for its managed identity | Re-run `terraform apply` (assignment `agent_role`) |
| `/openai` 403 with a user token (`AGENT_TOKEN`, `curl`) | Expected: only the `Agent` app role is admitted; users reach the LLM through the agents | For `make ingest`, add yourself to `ingestion_user_ids`, apply, `az login` again |
| Sign-in or `az account get-access-token --resource api://igm-pilot-agents` fails with `AADSTS50105` | The agents app requires assignment and the user is not assigned | Add them to `agent_user_group_members` (or `ingestion_user_ids`) and apply |
| Supervisor `/openai` 403 or MCP tool 404s | Images older than the secretless change: the old supervisor calls `/openai` with the user's token, the old MCP calls the removed APIM tool APIs | Rebuild and roll out all four images; sign in again |
| Every HR/research answer is the fallback; MCP `/tools/call` 503; MCP logs `Kill switch state could not be read` with `ManagedIdentityCredential … (invalid_scope)`, then `kill_switch_blocked … (global)`; Sentinel *Kill switch failing closed* | MCP's identity can't get a token for the agents app (it requires assignment) and fails closed | MCP needs the `KillSwitch.Read` app role (`mcp_kill_switch_reader` in `infra/modules/identity/main.tf`): `terraform apply`. Stop-gap only: `KILL_SWITCH_FAIL_MODE=open` on `ca-igmpilot-mcp` |
| 503 with `X-IGM-Kill-Switch: engaged`, or `kill_switch_blocked` events | A kill is engaged (or a service fails closed) | `make kill-switch-status`; release with `python -m igm_kill_switch release …` after approval. No kill engaged → look for `Kill switch state could not be read` in that app's logs |
| All four apps 503 right after a fresh deploy | Images rolled out before `terraform apply` created the governance API | Apply first, then roll out again |
| Curator job's first run fails with `InsufficientAccessError` | Its new Log Analytics Reader role has not propagated | None: later runs succeed and the 2-hour catch-up covers the gap |
| No envelope for a turn in `IgmTurnEnvelope` | Fewer than 15–25 min since the turn ended, or the curator is failing | Use `IgmTurnTimeline`; check the job executions |
| `X-Turn-Id` on the response differs from the one sent | It was malformed (allowed: `[A-Za-z0-9._:-]`, 1–64 characters), so APIM replaced it | Send a UUID |
| 401 `Invalid audience` at the supervisor | Old image | Rebuild and roll out |
| `az account get-access-token --resource api://igm-pilot-agents` fails with `AADSTS65001`/`AADSTS650057` | Azure CLI not pre-authorized on the agents app | `preauthorize_azure_cli = true` (default) and `terraform apply` |
| `make deploy-frontend` permission error | Data-plane role not yet propagated | Wait a few minutes after `terraform apply`, retry |
| Key Vault key creation 403 on first apply | RBAC propagation | Run `terraform apply` again |

---

## Known limitations

- **APIM Consumption** has no VNet integration, so the supervisor's ingress is public (protected by
  the gateway token). APIM Standard v2 would allow private backends. It also has no per-caller
  rate limit without subscription keys, so `/openai` has no gateway rate limit (app-level per-user
  limit, deployment quota and token budget alert instead).
- **Agent app assignment is per user**, not per group (group assignment needs Entra ID P1).
- **Specialists need `min_replicas ≥ 1`** until they get a Service Bus (KEDA) scale rule; Terraform
  sets 0, so each apply needs `make min-replicas` ([Deploy to Azure](#4-keep-the-specialists-running)).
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
- **Terraform state is local**, so the deploy workflow does not run Terraform. It also does not
  build or roll out the curator image.
- **Kill switch:** humans engage kills (Sentinel detects and evidences, no automatic
  containment yet); no fallback model is approved, so a model kill stops that model outright;
  the route source on Service Bus (`<source>:<specialist>`) is taken from the message; Mode 2
  (vendor-hosted agents) is out of scope; manifest `owner` fields are still `TBD`. See
  [`backend/kill_switch/README.md`](backend/kill_switch/README.md#limitations-and-open-items).
- **Audit envelope:** stored 15–25 minutes after a turn ends; platform logs and metrics are
  window-correlated, so concurrent turns share them; a client can still send its own
  `traceparent`, which APIM continues (turn IDs make a reused one detectable); the APIM
  Consumption tier exports no gateway logs and no Front Door logs arrive, so `EdgeRequests` stays
  empty; no manifest or policy version columns yet.
- Registering the agents in Agent 365 / AI Foundry and private networking for APIM are not done
  (the only Foundry agent is the web search agent behind the MCP tool).

## Status

🚧 **Pilot.** The infrastructure is defined end to end in Terraform and deployed, including the
secretless change, the kill switch and the Unified Audit Envelope (applied 2026-11-01; MCP
`KillSwitch.Read` fix applied 2026-11-02). Phases 1–5, 7 and 8 of `scripts/test.sh` pass (432
backend tests in all, 26 frontend tests); the Phase 6 rerun on 2026-11-02 passed 30 of 34 checks
with the 4 opt-in checks skipped. See [`test-plan.md`](test-plan.md) for details and open items.
