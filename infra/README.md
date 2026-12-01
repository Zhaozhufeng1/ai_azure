# Infrastructure (Terraform)

Provisions the **STSS Pilot** environment on Azure: a multi-agent chatbot (supervisor, HR and research specialists, MCP tool server) behind Front Door, WAF and API Management, with Entra ID identity propagation, Service Bus messaging, and full observability (Application Insights, Log Analytics, Azure Monitor alerts, Microsoft Sentinel). Two governance controls sit on top: a **kill switch** (one APIM-held state that stops the whole system, one agent, one route or one model; `modules/kill_switch`, with Sentinel-driven automatic containment in `modules/kill_switch_automation`) and the **Unified Audit Envelope** (one stored, queryable record per conversation turn; `modules/audit_envelope`). Optional: the **eval platform** (Arize Phoenix, `modules/phoenix`, behind `phoenix_enabled`) and the **agent catalog** in Azure API Center (`modules/api_center`, behind `api_center_enabled`); both are on in dev.

Resources are deployed into an **existing resource group** where the operator is **Owner**, so managed-identity role assignments can be created in scope. Entra objects (app registrations, app roles, groups) are created in the tenant.

**Access is secretless:** no APIM subscription keys, no Azure OpenAI API keys (local auth disabled), no storage account keys (shared key access disabled on all three accounts), no App Insights ingestion with the connection string alone (local auth disabled: every sender signs its telemetry with its Entra identity), no client secrets. Every hop is an Entra token: users' delegated tokens, managed-identity tokens, OBO tokens obtained through federated credentials, and GitHub OIDC for CI.

**Request flow is asynchronous:** the supervisor accepts a user request with `202 Accepted`, queues it on Service Bus and the client polls for the answer. Service Bus is in front of every agent (supervisor and specialists), and every outbound HTTP call of the agents and MCP goes through an APIM facade (see [Root resources](#root-resources-apim-facades)).

**Two configurations per stage:** the platform (`infra/`, this README; plan and apply also run in CI/CD) and the access configuration (`infra/access`: people, CI identities, GitHub settings; operators only). See [Access configuration](#access-configuration).

**Deployment state:** the secretless change, the kill switch and the audit envelope were applied on 2026-11-01, the MCP `KillSwitch.Read` fix on 2026-11-02, async intake / APIM outbound facades and keyless storage on 2026-11-10 (the storage migration file was then removed). The move to stages, remote state and `infra/access` is applied in dev; its one-off migration files were deleted on 2026-11-17 (see [One-off migrations](#one-off-migrations)).

---

## Contents

- [Layout](#layout)
- [Providers and state](#providers-and-state)
- [Architecture overview](#architecture-overview): [system](#architecture-overview), [module dependency graph](#module-dependency-graph), [network](#network-topology), [automatic containment](#automatic-containment-flow)
- [Identity and token flow](#identity-and-token-flow) and [Identities and their rights](#identities-and-their-rights)
- [Modules](#modules): [core](#core--foundational-services), [search](#search--ai-search), [ai](#ai--azure-openai-ai-foundry), [apim](#apim--api-management-governance-gateway), [messaging](#messaging--service-bus), [network](#network--virtual-network-and-private-connectivity), [container_apps](#container_apps--agent-runtime), [doc_ingest](#doc_ingest--event-driven-document-ingestion), [identity](#identity--entra-id-and-rbac), [web_search](#web_search--grounding-with-bing-search-foundry-agent), [waf](#waf--front-door-and-web-application-firewall), [monitoring](#monitoring--observability-alerting-and-siem), [cost](#cost--budget), [kill_switch](#kill_switch--kill-switch-apim-side-and-detection), [kill_switch_automation](#kill_switch_automation--automatic-containment), [audit_envelope](#audit_envelope--unified-audit-envelope), [phoenix](#phoenix--eval-platform-arize-phoenix), [api_center](#api_center--agent-catalog)
- [Root resources (APIM facades)](#root-resources-apim-facades)
- [Variables](#variables) and [Outputs](#outputs)
- [Deploying](#deploying) (including [Access configuration](#access-configuration), [People: who may do what](#people-who-may-do-what), [CI/CD](#cicd) and [tf-script.sh](#tf-scriptsh)), [After apply](#after-apply), [Troubleshooting](#troubleshooting)
- [Object-level access control in AI Search](#object-level-access-control-in-ai-search)
- [Limitations and tradeoffs](#limitations-and-tradeoffs)

---

## Layout

| Path | Content |
|---|---|
| `versions.tf` | Terraform and provider version constraints; `backend "azurerm" {}` (configured per stage by `env/<stage>/backend.hcl`) |
| `.terraform.lock.hcl` | Provider lock file, committed (CI must use the provider versions that wrote the state) |
| `providers.tf` | `azurerm` (subscription from `subscription_id`), `azuread` (tenant from `tenant_id`) and `azapi` (both) providers |
| `variables.tf` | Root variables (see [Variables](#variables)) |
| `agents.yaml` | **The agent registry**: every agent (supervisor, specialists, MCP tool server) defined once, with its kind, display name, description, owner, label policy, router hint and (specialists) user group. `main.tf` reads it (`local.registry`) and builds the agent container apps and identities, `AGENT_LABEL_POLICY`, `AGENT_REGISTRY`, the specialists' user groups (hence `DELEGATION_POLICY`), their Service Bus subscriptions, the audit envelope's app list, the `GET /governance/agents` catalog and the API Center entries (`modules/api_center`). A `check` block and `backend/tests/test_agent_registry.py` validate it. Adding a specialist: an entry here, its image variable and `local.agent_images`, its code in `backend/agents/specialist_<name>/` and its image build |
| `main.tf` | Module composition (agent lists and policies from `agents.yaml`), plus the supervisor API facade in APIM (created after `container_apps` to know the ACA domain) |
| `apim_outbound.tf` | The outbound APIM facades (`/content-safety`, `/keyvault`, `/tables`, `/feedback-blob`, `/blob`, `/search`, `/foundry`, `/mcp`) and the output `outbound_api_urls`. See [Root resources](#root-resources-apim-facades) |
| `outputs.tf` | Root outputs (see [Outputs](#outputs)) |
| `apim_platform_access.tf` | The platform access gate: APIM named value `platform-user-groups` and policy fragment `stss-platform-access` (`modules/apim/policies/platform_access_fragment.xml`), included after validate-jwt by `/supervisor` and the governance API. See [apim](#apim--api-management-governance-gateway) |
| `access/` | The access configuration (separate state, operators only): `github.tf`, `github_settings.tf`, `people.tf`, `teams.tf`, `directory_roles.tf`, `kill_switch_automation.tf` (who may switch the platform off automatically), `main.tf`, `variables.tf`, `versions.tf`. See [Access configuration](#access-configuration) |
| `env/<stage>/` | One folder per stage: `stage.tfvars` (platform settings), `backend.hcl` (where its state lives), `access.tfvars` and `access-backend.hcl` (access configuration) and `people/` (who may do what, one YAML file per group, read by the access configuration), committed; `access-review/` (`make access-review` output, gitignored). `dev` is the pilot; `staging` and `prod` are templates. See [Apply](#apply) |
| `bootstrap/state-storage.sh` | Creates the remote state storage (once per state account), outside this configuration. See [Apply](#apply) |
| `env/people.example/` | Template for `env/<stage>/people/` (replaces `env/members.tfvars.example`, deleted; the gitignored `members.tfvars` is retired): `operators.yaml`, `agent-users/`, `documents/`, `app-roles.yaml`, `teams.yaml`, `directory-roles.yaml`. See [People: who may do what](#people-who-may-do-what) |
| `../scripts/tf-script.sh` | Convenience wrapper (moved from `infra/` to `scripts/`): `terraform apply -auto-approve` (optionally after `terraform init`) for one stage (`TF_STAGE`, default `dev`), in the background, logging to `infra/tf-apply.log` (overwritten on every run, not committed). See [tf-script.sh](#tf-scriptsh) |
| `modules/core` | Log Analytics, App Insights (local auth disabled), Key Vault, Storage (docs, frontend, task state; keyless, `azapi`), the `supervisortasks`, `conversations` and `feedback` tables and the `feedback` container (with read/write/delete logs; blob versioning and soft delete), ACR, Content Safety |
| `modules/search` | Azure AI Search |
| `modules/ai` | Azure OpenAI account and model deployments (agents' primary and fallback, eval, Phoenix, embeddings) |
| `modules/web_search` | Web search for the MCP `web_search` tool: Foundry account + project, agent model deployment, Grounding with Bing Search resource and project connection, custom least-privilege role for the MCP identity (`azapi`) |
| `modules/apim` | API Management, the managed-identity App Insights logger, the `/openai` API, policies (`policies/*.xml`, including `agent.xml`, `passthrough.xml` and `platform_access_fragment.xml`, rendered in the root). No subscriptions |
| `modules/messaging` | Service Bus namespace, topic, subscriptions (one per specialist of `agents.yaml`: `hr`, `research`; `supervisor-replies`, `supervisor-inbox`), SQL filters |
| `modules/network` | VNet, subnets, NSGs, private DNS zones, private endpoints (Phoenix adds its own PostgreSQL endpoint and zone) |
| `modules/container_apps` | Container Apps environment, agent and MCP apps, the long-term memory job, user-assigned identities, app settings (including the kill switch's `KILL_SWITCH_STATE_URL`, `KILL_SWITCH_TOKEN_SCOPE`, `AGENT_ROLE`) |
| `modules/doc_ingest` | Event-driven document ingestion: Function identity, runtime storage `st<prefix>func`, Flex Consumption plan and Function App (`azapi`), event queue `doc-events` (pull), Event Grid system topic and subscription on the docs account writing to it (behind `doc_ingest_events_enabled`) |
| `modules/identity` | Entra app registrations, scopes, app roles (`Gateway`, `Agent`, `KillSwitch.Read`), federated credentials, task-token keys, managed-identity RBAC, output `access_targets` (`main.tf`); document ACL groups (`document_groups.tf`); specialist user groups and the (unassigned) `User` app role (`agent_user_groups.tf`); group naming and ownership rules (`group_rules.tf`). Group members, people's role assignments and the GitHub identities are in `infra/access` (`github.tf` was removed from this module) |
| `modules/waf` | Front Door Standard, WAF policy (custom signature and per-IP rate-limit rules; also covers Phoenix's endpoint), routes, Front Door diagnostics |
| `modules/monitoring` | Action group, metric/activity/log alerts, diagnostic settings, Sentinel and rules, saved searches, workbook, dashboard, query pack, availability tests |
| `modules/cost` | Resource-group monthly budget |
| `modules/kill_switch_automation` | Automatic containment: Sentinel detection rule *Web egress blocked across users*, automation rule (behind `kill_switch_automation_enabled`), playbook `la-<prefix>-kill-switch` (Logic App, `azapi`) with its Sentinel connection (managed identity) and its Outlook connection for the approval email (authorized once by an operator), Container Apps job `caj-<prefix>-kill-switch` (manual trigger) and its identity, playbook diagnostics and the *Automatic containment failed* rule. The roles that let it stop the platform are in `infra/access/kill_switch_automation.tf`. See [kill_switch_automation](#kill_switch_automation--automatic-containment) |
| `modules/api_center` | The agent catalog (agent registry step 3), only with `api_center_enabled`: Azure API Center `apic-<prefix>` (Free), custom metadata schemas, and each agent of `agents.yaml` as API `agent-<name>` with version `version-1`. A copy written on apply; nothing on the request path reads it. See [api_center](#api_center--agent-catalog) |
| `modules/kill_switch` | Kill switch, APIM side: named values `kill-switch-state` / `kill-switch-agent-ids`, policy fragment `stss-kill-switch` (`policies/kill_switch_fragment.xml`, included by `agent.xml` and `aoai.xml`), the governance API: `GET /governance/kill-switch` (`policies/governance.xml`) and `GET /governance/agents`, the agent registry with each agent's live kill switch status (`policies/governance_agents.xml`, an operation policy rendered with the registry from `agents.yaml`), three Sentinel rules and a saved search. The CLI and the in-service enforcement are in [`backend/kill_switch/`](../backend/kill_switch/README.md) |
| `modules/audit_envelope` | Unified Audit Envelope (one stored record per conversation turn): custom table `StssTurnEnvelope_CL` (`azapi`), data collection endpoint and rule, workspace functions (`kql/`), Sentinel hunting query, scheduled curator job with its identity, per-app metrics and OpenAI request diagnostics. See [`backend/audit_envelope/README.md`](../backend/audit_envelope/README.md) |
| `modules/phoenix` | Eval platform, only with `phoenix_enabled` (`count`): Phoenix container app and its nginx edge app, Front Door endpoint `afd-<prefix>-phoenix`, Entra sign-in app registration, PostgreSQL flexible server with private endpoint, storage alert, workbook "STSS agent evals". See [phoenix](#phoenix--eval-platform-arize-phoenix) and [`backend/eval/README.md`](../backend/eval/README.md) |

## Providers and state

| Item | Value |
|---|---|
| Terraform | `required_version = ">= 1.6.0"`; `infra/access` requires `>= 1.7.0`. CI/CD pins 1.17.0, the version that writes the state: an older one cannot read it |
| `hashicorp/azurerm` | `~> 3.110` (lock file: 3.117.1) |
| `hashicorp/azuread` | `~> 2.50` (lock file: 2.53.1) |
| `Azure/azapi` | `~> 2.0` (lock file: 2.13.0). What azurerm 3.x does not cover (or cannot manage without account keys): Foundry projects and Bing grounding (`web_search`), the custom Log Analytics table `StssTurnEnvelope_CL` (`audit_envelope`), the keyless storage accounts with their containers, tables and blob service settings (`core`, `doc_ingest`), APIM's managed-identity logger (`apim`), the Flex Consumption plan and Function App (`doc_ingest`), the containment playbook and its API connections (`kill_switch_automation`) and API Center (`api_center`) |
| `hashicorp/random` | `~> 3.6` (lock file: 3.9.1). Phoenix's `PHOENIX_SECRET` and `PHOENIX_ADMIN_SECRET` (`random_password`, `modules/phoenix`) |
| `integrations/github` | `infra/access` only: `~> 6.6` (lock file: 6.13.0). Token from `GITHUB_TOKEN` |
| State | Remote, `backend "azurerm" {}` in `versions.tf`, one blob per stage and configuration, Entra auth only (`use_azuread_auth = true`). Dev: account `ststsstfstate` (`rg-stss-tfstate`), container `tfstate`, keys `dev.tfstate` (platform) and `dev-access.tfstate` (access). Until 2026-11-10 the dev state was local. See [Apply](#apply) |

---

## Architecture overview

**System level:** what the platform configuration creates in the resource group (`<prefix>` =
`name_prefix`, `stsspilot` in dev). Optional parts are marked with the variable that turns them on.

```
Edge        afd-<prefix> (Front Door Standard) + WAF policy waf<prefix> (custom rules, Prevention)
              endpoint afd-<prefix>          /supervisor/* ─► APIM     /* ─► st<prefix>web ($web)
              endpoint afd-<prefix>-phoenix  /* ─► ca-<prefix>-phoenix-edge     [phoenix_enabled]
Gateway     apim-<prefix> (Consumption, outside the VNet): /supervisor, /openai, /governance and
              8 outbound facades; named values kill-switch-state, kill-switch-agent-ids,
              platform-user-groups; fragments stss-kill-switch, stss-platform-access
Compute     cae-<prefix> (Container Apps environment, in snet-<prefix>-aca)
              apps  ca-<prefix>-supervisor, -hr, -research, -mcp
                    ca-<prefix>-phoenix, -phoenix-edge                        [phoenix_enabled]
              jobs  caj-<prefix>-memory-builder, -turn-curator (cron), -kill-switch (manual)
            func-<prefix>-doc-ingest on plan asp-<prefix>-doc-ingest (Flex Consumption, no VNet)
Messaging   sb-<prefix> (Standard): topic agent-tasks, subscriptions supervisor-inbox,
              supervisor-replies, one per specialist; Event Grid system topic egst-<prefix>-docs
Models      aoai-<prefix> (5 deployments), cs-<prefix> (Content Safety F0),
            aif-<prefix> (Foundry) + project web-search + bing-<prefix> (Grounding with Bing)
Data        srch-<prefix>, kv-<prefix>, cr<prefix>, st<prefix>docs, st<prefix>state, st<prefix>web,
            st<prefix>func, st<prefix>evdl (keyless), psql-<prefix>-phoenix   [phoenix_enabled]
Observe     log-<prefix> (+ Sentinel), appi-<prefix>, dce-<prefix>-audit,
            dcr-<prefix>-turn-envelope, alerts, action group <prefix>-monitoring-ag,
            workbooks, dashboard, query pack
Govern      la-<prefix>-kill-switch (+ API connections con-<prefix>-sentinel, -office365),
            apic-<prefix> [api_center_enabled], budget <prefix>-monthly-budget
Network     vnet-<prefix>: snet-<prefix>-pe, snet-<prefix>-aca (see Network topology)
Identities  user-assigned id-<prefix>-supervisor, -hr, -research, -mcp, -memory-builder,
            -doc-ingest, -turn-curator, -kill-switch, -phoenix; system-assigned: APIM,
            Foundry account, Event Grid topic, playbook
Entra       app registrations <prefix>-agents, -frontend, -mcp, -phoenix; groups stss-pilot-*
            (tenant objects, not in the resource group)
```

**Request level:** how a chat turn, its tools and its telemetry move through those resources.

```
Browser (SPA; MSAL sign-in → Entra token for api://stss-pilot-agents, scope agent_access)
   │  HTTPS; may send X-Turn-Id / X-Conversation-Id
   ▼
Azure Front Door (Standard) + WAF policy (Prevention; signature rules, per-IP rate limits)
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
   │                      POST /a2a/tasks → 202 Accepted, Location: tasks/{id}, Retry-After: 2
   │                      GET  /a2a/tasks/{id} → status and answer (owner only, else 404)
   ├── /openai/*      [KS global, model in path or v1 body] → validate-jwt (else 401)
   │                  → Agent app role (else 403) → [KS calling agent: azp → agent_id]
   │                  → APIM MI ──► Azure OpenAI
   │                  (local auth disabled; APIM's MI is the only OpenAI role holder)
   │                  Phoenix MI (aud cognitiveservices, its oid only; phoenix_llm_enabled):
   │                  gpt-6-luna-eval or gpt-5-mini-eval only (else 403); falls back from
   │                  the first to the second when killed or on 429 / 5xx
   ├── outbound facades (apim_outbound.tf, passthrough.xml), called by the agents and MCP:
   │     /content-safety /keyvault /tables /feedback-blob /blob /search /foundry /mcp
   │                  [KS global, route *:<facade>] → validate-jwt for that backend's
   │                  audience (else 401) → caller allow-list on azp/appid (else 403)
   │                  → [KS calling agent] → caller's token forwarded UNCHANGED
   │                  ──► the service's public endpoint (it authorizes the caller itself)
   ├── /governance/kill-switch (GET)  validate-jwt → 200, JSON decoded from the named
   │                  value kill-switch-state (no fragment: readable while all is killed)
   └── /governance/agents (GET)  operation policy (skips the API policy) → validate-jwt
                      → 200, the registry embedded from agents.yaml + each agent's status
                      (active / restricted / blocked) from kill-switch-state (no fragment)

   [KS] = <include-fragment stss-kill-switch>: killed → 503, X-STSS-Kill-Switch: engaged

Operator: python -m stss_kill_switch engage|release ...  (az login; APIM Service Contributor)
   └── ARM PATCH (If-Match ETag) ──► APIM named value kill-switch-state
       APIM reads it on every request; every service polls /governance/kill-switch
       (default every 5 s, own MI token) and fails closed when it cannot read it

Container Apps environment (VNet-injected; the three agents min 1 replica, MCP min 0;
also the memory job, the turn curator, the kill-switch job and Phoenix, not drawn here)
   Supervisor (external ingress)
      │  POST /a2a/tasks: requires APIM's gateway token + a delegated user token;
      │  rate limit, turn start, kill switch, input moderation (400 on block), then
      │  OBO: user token → MCP token (federated MI, no secret), sealed with the
      │  supervisor's own key (task-token-supervisor); task "submitted" in table
      │  supervisortasks (st<prefix>state, via APIM /tables); TaskMessage published
      │  (target = supervisor, message_type = request, session = task ID) → 202
      ▼
   Service Bus topic agent-tasks (Standard, public endpoint, RBAC per identity)
      ├── sub: supervisor-inbox    (target = 'supervisor' AND message_type = 'request')
      │                                                       ──► Supervisor inbox worker
      ├── sub: hr                  (target = 'hr')           ──► HR specialist
      ├── sub: research            (target = 'research')     ──► Research specialist
      └── sub: supervisor-replies  (message_type = 'reply')  ──► Supervisor (fan-out replies)
      ▼
   Supervisor inbox worker
      │  drop requests older than TASK_MAX_AGE_SECONDS (task failed)
      │  kill switch: agent supervisor, route gateway:supervisor (task failed, killed)
      │  unseal the MCP token, mark the task "working"
      │  kill switch checks: fan-out per target, LLM client
      │  LLM routing/aggregation via APIM /openai/* with its own MI token (Agent app role)
      │  delegation policy; one task per specialist: the same MCP token (no second OBO)
      │  sealed with that specialist's Key Vault key + W3C traceparent + turn baggage
      │  (the user's own token is never published)
      │  answer moderated, task stored completed / failed, turn_completed logged
      ▼
   HR / Research specialists (internal ingress: /healthz and agent card only; no HTTP
   task endpoint; pull tasks from their subscription)
      │  drop tasks older than TASK_MAX_AGE_SECONDS; unseal with own Key Vault key
      │  verify the MCP token (delegated); caller identity and groups come from it
      │  delegation policy checked again; kill switch (agent, route <source>:<this>)
      │  MCP called with that token through APIM /mcp
      │  LLM via APIM /openai/* with the specialist's own MI token (Agent app role)
      ▼
   MCP server (external ingress, reached through APIM /mcp; accepts only MCP-audience tokens)
      │  kill switch: agent mcp, route *:<tool>, web search model (KillSwitch.Read token)
      │  tools call each service through its APIM facade with the MCP MI token (no key)
      ├── ai_search    ──► /search   → AI Search, index hr-docs only
      │                                  (filtered by the caller's group_ids)
      ├── key_vault    ──► /keyvault → Key Vault, policy secrets only
      │                                  (filtered by KEY_VAULT_SECRET_POLICY)
      ├── storage_docs ──► /blob     → Blob Storage, hr-docs container
      │                                  (filtered by the caller's group_ids)
      └── web_search   ──► /foundry  → Foundry project web-search (aif-<prefix>; MCP MI,
                                       custom agent-runner role), agent stss-pilot-web-search
                                       ──► Grounding with Bing Search (bing-<prefix>) ──► internet

SPA: POST, then polls GET /supervisor/a2a/tasks/{id} (Retry-After, backoff ×1.5 capped
at 5 s, gives up after 6 minutes). A task still pending after TASK_RESULT_TIMEOUT_SECONDS
(default 600) is reported failed.

Content Safety (custom subdomain cs-<prefix>): the supervisor (prompt, answer), MCP (tool
input) and the memory job (distilled facts) call it through APIM /content-safety with their
managed identities; moderation fails closed if auth fails. The specialists hold the role and
are on the caller list, but do not call it.
Task-token keys: through APIM /keyvault. Not through APIM: Service Bus (AMQP), Entra token
requests, telemetry (Application Insights, Phoenix), and the turn curator (calls Log
Analytics, the DCE and its feedback table/container directly).

Telemetry: every app exports traces, logs and metrics to Application Insights
(workspace-based → Log Analytics; local auth disabled, so each sender signs in with its
managed identity, which holds Monitoring Metrics Publisher on it), where Azure Monitor
alerts, the workbook and Sentinel analytics rules read them. Spans and logs carry the turn
ID; console lines are tagged [turn=<id> trace=<id>]; APIM logs X-Turn-Id /
X-Conversation-Id. With phoenix_export_enabled the agents also export their redacted
workflow traces to Phoenix's internal ingress (PHOENIX_COLLECTOR_ENDPOINT).

Audit envelope (ACA job caj-<prefix>-turn-curator, cron */10, identity id-<prefix>-turn-curator)
   │  runs StssTurnEnvelopes(start, end) over turns that ended ≥ 15 min ago
   │  (catch-up window 120 min; Log Analytics Reader on the workspace)
   │  Logs Ingestion API (Monitoring Metrics Publisher on the DCR)
   ▼
   dce-<prefix>-audit ──► dcr-<prefix>-turn-envelope ──► table StssTurnEnvelope_CL
                          (stream Custom-StssTurnEnvelope_CL)   read by StssTurnEnvelope,
                                                               the Sentinel hunting query
   StssTurnTimeline(turn_id) and StssRecentTurns(caller_oid) read the source tables directly
   (no curator lag)
   Rated turns: the curator copies their stored envelope to st<prefix>state/feedback
   (<oid>/<turn>.trace.json) and, with phoenix_export_enabled, the rating to Phoenix
```

### Module dependency graph

Module wiring exactly as in `main.tf` and the other root files: first who reads whom, then
what each consumer reads (*consumer ◄── producer (what)*). "root" means `infra/*.tf` locals
(mostly from `agents.yaml`).

```
Rows read outputs of columns (● = at least one input). core, search, ai, messaging and cost
read no other module; nothing reads cost, audit_envelope or api_center.

                        core srch ai   msg  net  apim ca   id   ws   doc  waf  mon  ks   ksa  phx
network                 ●    ●    ●    ·    ·    ·    ·    ·    ·    ·    ·    ·    ·    ·    ·
apim                    ●    ·    ●    ·    ·    ·    ·    ●    ·    ·    ·    ·    ●    ·    ●
container_apps          ●    ·    ●    ●    ●    ●    ·    ●    ●    ·    ·    ·    ·    ·    ●
doc_ingest              ●    ·    ·    ·    ·    ●    ·    ·    ·    ·    ·    ·    ·    ·    ·
web_search              ·    ·    ·    ·    ·    ·    ●    ·    ·    ·    ·    ·    ·    ·    ·
identity                ●    ●    ●    ●    ·    ●    ●    ·    ·    ●    ●    ·    ·    ●    ·
waf                     ●    ·    ·    ·    ·    ●    ·    ·    ·    ·    ·    ·    ·    ·    ●
monitoring              ●    ●    ●    ●    ·    ●    ●    ·    ·    ·    ●    ·    ·    ·    ·
kill_switch             ·    ·    ·    ·    ·    ●    ●    ·    ·    ·    ·    ●    ·    ·    ●
kill_switch_automation  ●    ·    ·    ·    ·    ●    ●    ·    ·    ·    ·    ●    ·    ·    ·
audit_envelope          ●    ·    ●    ·    ·    ·    ●    ·    ·    ·    ·    ·    ·    ·    ●
phoenix                 ●    ·    ·    ·    ●    ●    ●    ·    ·    ·    ●    ●    ·    ·    ·
api_center              ·    ·    ·    ·    ·    ●    ·    ·    ·    ·    ·    ·    ·    ·    ·
root apim_outbound.tf   ●    ●    ·    ·    ·    ●    ●    ●    ●    ●    ·    ·    ●    ·    ·
root supervisor API     ·    ·    ·    ·    ·    ●    ●    ·    ·    ·    ·    ·    ●    ·    ·
root platform gate      ·    ·    ·    ·    ·    ●    ·    ●    ·    ·    ·    ·    ·    ·    ·
root access_targets     ●    ●    ·    ·    ·    ·    ·    ●    ·    ·    ·    ●    ●    ●    ●

srch = search, msg = messaging, net = network, ca = container_apps, id = identity,
ws = web_search, doc = doc_ingest, mon = monitoring, ks = kill_switch,
ksa = kill_switch_automation, phx = phoenix (count 0 unless phoenix_enabled)
```

```
network          ◄── core (Key Vault, docs storage, ACR IDs), ai (OpenAI account ID),
                     search (service ID)
messaging        ◄── root (the specialists of agents.yaml)
apim             ◄── ai (endpoint; eval and Phoenix deployment names), core (App Insights ID
                     and connection string for the managed-identity logger), identity (agents
                     app client ID), kill_switch (fragment name), phoenix (principal ID, only
                     with phoenix_llm_enabled)
container_apps   ◄── core (workspace, App Insights connection string, task/conversation/
                     feedback table and container names, Key Vault ID and URI), ai (chat and
                     fallback deployment names), apim (gateway URL: APIM_BASE_URL, every facade
                     URL, KILL_SWITCH_STATE_URL), network (VNet, ACA subnet), messaging
                     (namespace, topic, inbox name), identity (agents/MCP app IDs, MCP scope,
                     Gateway role, task-token key names, document group sensitivity, agent user
                     group IDs → DELEGATION_POLICY), web_search (project endpoint rewritten to
                     <gateway>/foundry/..., Bing connection ID, model), phoenix (internal URL),
                     root (agent names and images, label policy, AGENT_REGISTRY)
doc_ingest       ◄── core (docs storage ID, App Insights connection string), apim (gateway URL)
web_search       ◄── container_apps (MCP principal ID)
identity         ◄── container_apps (agent, MCP and memory job principal IDs), doc_ingest
                     (principal ID), kill_switch_automation (job principal ID), core (App
                     Insights, Key Vault, docs/state storage, table and container names, ACR,
                     Content Safety, static website URL), ai (OpenAI account ID), search (service
                     ID), messaging (topic, subscription and inbox IDs), apim (principal ID),
                     waf (Front Door URL for SPA redirect URIs), root (agents.yaml calls and
                     user groups)
waf              ◄── apim (gateway URL), core (static website host, workspace), phoenix (its
                     Front Door endpoint ID, put under the same WAF policy)
monitoring       ◄── core (workspace, App Insights, Key Vault, ACR, storage, Content Safety IDs,
                     static website URL), apim (ID, gateway status URL), container_apps
                     (environment ID), ai (OpenAI account ID), search (service ID), waf
                     (profile ID), messaging (namespace ID)
cost             ◄── root (resource group ID)
kill_switch      ◄── apim (name, ID, gateway URL), monitoring (sentinel_workspace_id: rules
                     created after onboarding), container_apps (agent and MCP client IDs),
                     phoenix (client ID, with phoenix_llm_enabled), root (agent_catalog,
                     stss-platform-access fragment name)
kill_switch_     ◄── container_apps (environment ID), core (ACR ID, login server), apim (name,
  automation         gateway URL), monitoring (sentinel_workspace_id)
audit_envelope   ◄── core (workspace ID and GUID, ACR, state storage ID, table/blob endpoints,
                     feedback table/container, Key Vault ID and URI), container_apps
                     (environment ID; also depends_on, since its per-app diagnostic settings
                     name ca-<prefix>-<app> directly), ai (OpenAI account ID), phoenix (internal
                     and public URLs), root (agents and tools of agents.yaml)
phoenix          ◄── container_apps (environment ID, default domain), core (ACR, workspace),
                     network (VNet, private endpoint subnet), monitoring (action group), waf
                     (profile ID and GUID), apim (gateway URL as LLM endpoint, with
                     phoenix_llm_enabled)
api_center       ◄── root (agents.yaml), apim (gateway URL for the /governance/agents link)

root main.tf (supervisor API)  ◄── apim, container_apps (ACA domain), kill_switch (fragment),
                                   apim_platform_access.tf (fragment)
root apim_outbound.tf          ◄── core, search, web_search (backends), container_apps,
                                   doc_ingest, identity (callers, MCP audience), kill_switch
                                   (fragment), apim (name)
root apim_platform_access.tf   ◄── identity (platform_user_group_ids), apim (name, ID)
root output access_targets     ◄── identity, core, search, kill_switch (state named value ID),
                                   kill_switch_automation (job, playbook), monitoring
                                   (Sentinel workspace), phoenix (app roles)
                                   ──► infra/access (terraform_remote_state)
```

Terraform resolves cross-references per resource, so the two-way module links (apim ↔ identity, apim ↔ kill_switch, apim ↔ phoenix, container_apps ↔ identity, container_apps ↔ web_search, container_apps ↔ phoenix, waf ↔ phoenix) do not form cycles. `KILL_SWITCH_STATE_URL` is built in the root from `module.apim.gateway_url` (`<gateway>/governance/kill-switch`, the same value as the `kill_switch` output `state_url`), so `container_apps` and `doc_ingest` do not wait for the kill switch module. The facade URLs passed to `container_apps` (`<gateway>/keyvault`, `<gateway>/mcp`, ...) are built the same way, from the gateway URL, not from the facade resources. Every input a module declares is read (the unread `network.log_analytics_id`, `identity.apim_gateway_url`, `identity.frontend_storage_id` and `cost.subscription_id` were removed on 2026-11-24).

### Network topology

What `modules/network` (and `modules/phoenix` for PostgreSQL) defines, and what stays public.
The apps' HTTP calls do not use the private endpoints: they go through APIM Consumption, which
is outside the VNet and reaches every facade backend on its public endpoint.

```
vnet-<prefix>  10.0.0.0/16
├── snet-<prefix>-pe   10.0.1.0/24   NSG nsg-<prefix>-pe (Azure default rules only)
│     private endpoint         target (subresource)          private DNS zone
│     pe-<prefix>-openai       aoai-<prefix> (account)       privatelink.cognitiveservices.azure.com
│     pe-<prefix>-search       srch-<prefix> (searchService) privatelink.search.windows.net
│     pe-<prefix>-kv           kv-<prefix> (vault)           privatelink.vaultcore.azure.net
│     pe-<prefix>-stdocs       st<prefix>docs (blob)         privatelink.blob.core.windows.net
│     pe-<prefix>-acr          cr<prefix> (registry)         privatelink.azurecr.io
│     pe-<prefix>-psql-phoenix psql-<prefix>-phoenix         privatelink.postgres.database.azure.com
│                              (postgresqlServer; phoenix_enabled; the server may be in another
│                              region, phoenix_postgres_location)
└── snet-<prefix>-aca  10.0.2.0/23   NSG nsg-<prefix>-aca; delegated to Microsoft.App/environments
      cae-<prefix> (infrastructure subnet; Consumption workload profile)
        external ingress: ca-<prefix>-supervisor, ca-<prefix>-mcp, ca-<prefix>-phoenix-edge
        internal ingress: ca-<prefix>-hr, ca-<prefix>-research, ca-<prefix>-phoenix
        no ingress:       caj-<prefix>-memory-builder, -turn-curator, -kill-switch (jobs)

Every DNS zone is linked to the VNet (no auto-registration). No flow logs (see network).

Public endpoints (public network access enabled):
  Front Door afd-<prefix>, afd-<prefix>-phoenix (WAF)   APIM apim-<prefix> (token-only APIs)
  st<prefix>web static website (the SPA's files; Front Door's origin)
  no private endpoint:     sb-<prefix> (Standard), cs-<prefix> (keys still enabled),
                           aif-<prefix>, st<prefix>state, st<prefix>func, st<prefix>evdl
  private endpoint, not on the apps' request path (they go through APIM): aoai-<prefix>,
                           srch-<prefix> (keys still enabled), kv-<prefix>, st<prefix>docs
  private endpoint, resolved through the linked zone from the VNet: cr<prefix>
  func-<prefix>-doc-ingest (deployment only: queue-pulled, no HTTP trigger)
```

### Automatic containment flow

`modules/kill_switch_automation`, with its roles in `infra/access/kill_switch_automation.tf`:

```
MCP outbound check blocks web queries ──► AppTraces outbound_blocked (security event)
   ▼
Sentinel rule <prefix>-auto-web-egress (every 5 min over 15 min:
   ≥ kill_switch_auto_web_egress_min_blocks blocks from ≥ ..._min_users users)
   ▼ incident
Automation rule "STSS: Automatic containment (kill switch)"    [kill_switch_automation_enabled]
   ▼ runs (Sentinel: Microsoft Sentinel Automation Contributor on the resource group)
Playbook la-<prefix>-kill-switch (Logic App, system identity)
   │  kill_map: analytics rule → one kill (route *:web_search)
   │  approval email to kill_switch_approvers via con-<prefix>-office365
   │  (kill_switch_auto_approval; no answer in kill_switch_approval_timeout = nothing engaged)
   │  starts the job through ARM ("<prefix> Kill switch job starter" on the job),
   │  comments on the incident (Microsoft Sentinel Responder, con-<prefix>-sentinel)
   ▼
Job caj-<prefix>-kill-switch (manual trigger, identity id-<prefix>-kill-switch, no retry)
   │  python -m stss_kill_switch engage route '*:web_search' --incident ... --verify
   │  KILL_SWITCH_AUTOMATION_ALLOWED = the kill_map kills; at most
   │  kill_switch_auto_max_per_hour per hour; never global, never release
   ▼ ARM PATCH ("<prefix> Kill switch writer" on the named value only)
APIM named value kill-switch-state ──► every service (as for a manual kill)

Playbook runs that do not succeed ──► WorkflowRuntime logs ──► Sentinel rule
<prefix>-kill-switch-automation-failed ("STSS: Automatic containment failed")
```

---

## Identity and token flow

```
 1. SPA signs the user in (MSAL) and gets a delegated token:
    aud = agents app (api://stss-pilot-agents or its client ID; v2 tokens carry the client ID),
    scp = agent_access, with the user's oid and security-group IDs (groups claim).
    The agents app does not require assignment (Entra ID Free cannot assign an app to a
    group): any tenant user gets this token. Who may use it is decided by APIM (step 3).
 2. SPA → Front Door → APIM /supervisor/a2a/tasks with Authorization: Bearer <user token>.
 3. APIM (agent.xml) validate-jwt (issuer, audience, expiry), then the platform access gate
    (fragment stss-platform-access): admitted are tokens with an app role of the agents app
    other than User (Agent, Gateway, KillSwitch.Read), or users whose groups claim contains
    a group of the named value platform-user-groups (agent user groups and env groups;
    transitive, so members of a nested team group count). Others get 403 with a JSON
    detail (shown by the chatbot), also a user whose token has no groups claim (overage,
    more than 200 groups). Sets X-User-Id from oid and
    X-Gateway-Authorization: Bearer <APIM managed identity token for the agents app>.
 4. Supervisor accepts POST /a2a/tasks only with both tokens: the gateway token must carry
    the Gateway app role; the Authorization token must be a delegated user token (scp).
    Identity comes from the token, never from the request body. GET /a2a/tasks/{id} needs
    the same tokens and returns the task only to the user who submitted it (others: 404).
 5. Intake: the supervisor exchanges the user token (OBO) for an MCP token; its managed
    identity signs in as the agents app through a federated identity credential (no
    secret). A failed exchange is an error. It seals the MCP token with its own key
    (task-token-supervisor), records the task in the task table (its MI token for
    storage, through APIM /tables) and publishes it to supervisor-inbox, then answers 202.
 6. Inbox worker (supervisor): unseals with its own key, checks the delegation policy and,
    for each specialist, seals the same MCP token again (AES-256-GCM; the AES key wrapped
    with that specialist's Key Vault RSA key, task-token-<name>, through APIM /keyvault)
    and publishes it with the traceparent. No second OBO. The user's agents token is never
    published. Its own LLM calls go to APIM /openai/* with its managed identity token
    (Agent app role), not the user's token.
 7. Specialist drops tasks older than TASK_MAX_AGE_SECONDS, unseals the token with its own
    key, verifies it (MCP audience, delegated), takes caller identity and groups from its
    claims and re-checks the delegation policy. Rejected tasks get an "Unauthorized" reply
    and are dead-lettered (the token stays sealed there).
 8. Specialist calls MCP with that token through APIM /mcp (the facade admits only tokens
    for the MCP audience whose azp is the agents app), and APIM /openai/* with its own
    managed identity token (Agent app role), not a user token.
 9. MCP validates the MCP-audience token and filters search/storage results (and key_vault
    secrets, via KEY_VAULT_SECRET_POLICY) by the groups claim in that token. Group values in
    request bodies are ignored. Every tool calls its service (AI Search, Key Vault, Blob
    Storage, the web search Foundry project) through its APIM facade with MCP's own managed
    identity token (no user token, no key). APIM forwards that token unchanged, so each
    service authorizes the MCP identity itself; APIM's own identity is not used.
10. APIM /openai/* admits only tokens carrying the Agent app role (the agent MIs whose calls
    list openai, the memory job and doc ingestion MIs, the GitHub deploy identity, users
    under ingestion in people/app-roles.yaml). A plain user token gets 403: users reach the
    LLM only through the agents. The User role is no longer assigned and grants nothing.
    Phoenix's MI is the one exception: its Azure OpenAI token (audience
    https://cognitiveservices.azure.com) is admitted for its own oid and its two
    deployments only (phoenix_llm_enabled).
11. Kill switch reads: every service gets a token for KILL_SWITCH_TOKEN_SCOPE
    (api://stss-pilot-agents/.default) with its own MI and calls
    GET <gateway>/governance/kill-switch. The platform access gate admits an app token only
    with an app role, so each MI holds one: every agent holds KillSwitch.Read whatever its
    calls (plus Agent when it calls openai); MCP and the kill-switch job hold KillSwitch.Read
    only (so their tokens get 403 on /openai); the memory job and doc ingestion hold Agent.
    Operators read it with an Azure CLI token and need an agent user group or env group
    membership to pass the gate.
12. Turn IDs (X-Turn-Id, X-Conversation-Id) are correlation IDs, not credentials: APIM
    validates their format, the supervisor puts them in OpenTelemetry baggage, and they
    travel with the trace context through Service Bus to the inbox worker, the specialists
    and MCP. The turn is deferred: turn_completed is logged by the inbox worker when the
    answer is stored, not when the POST returns.
```

### Identities and their rights

Every workload identity the platform configuration creates, with every role it holds, wherever
the role is defined (`modules/identity` unless a module is named in brackets). `[openai]`,
`[mcp]`, `[content_safety]`: only for an agent whose `calls` in `agents.yaml` list it (today the
supervisor lists all three; hr and research list only `openai`: they use the sealed MCP token
and never moderate). People and the CI identities: see
[identity](#identity--entra-id-and-rbac) (the `infra/access` table) and
[Access configuration](#access-configuration).

```
Identity                      Azure role (scope)                                Entra (agents app)
────────────────────────────  ────────────────────────────────────────────────  ─────────────────
id-<prefix>-supervisor        SB Data Sender (topic agent-tasks)                Agent [openai]
  (container_apps)            SB Data Receiver (supervisor-replies, -inbox)     KillSwitch.Read
                              Table Data Contributor (supervisortasks,          OBO credential
                                conversations, feedback tables)                 [mcp]
                              Blob Data Contributor (feedback container)
                              Search Index Data Contributor (memory index)
                              Crypto Service Encryption User (all 3 task keys)
                              Cognitive Services User [content_safety]
                              AcrPull; Monitoring Metrics Publisher (appi)
                              KV Secrets User (phoenix-ingest-key, with the
                                Phoenix export) [container_apps]
id-<prefix>-hr, -research     SB Data Sender (topic)                            Agent [openai]
                              SB Data Receiver (own subscription)               KillSwitch.Read
                              Crypto Service Encryption User (own task key)     OBO credential
                              Cognitive Services User [content_safety]          [mcp]
                              AcrPull; Monitoring Metrics Publisher
                              KV Secrets User (Phoenix key, with the export)
id-<prefix>-mcp               Search Index Data Reader (search_index_name)      KillSwitch.Read
                              Blob Data Reader (hr-docs container)
                              KV Secrets User (each listed secret only)
                              Cognitive Services User; AcrPull; Monitoring
                                Metrics Publisher
                              "<prefix> Foundry agent runner" (project
                                web-search) [web_search]
id-<prefix>-memory-builder    Table Data Contributor (conversations table)      Agent
                              Search Index Data Contributor (memory index)
                              Cognitive Services User; AcrPull; Monitoring
                                Metrics Publisher
id-<prefix>-doc-ingest        Blob Data Owner, Queue Data Contributor           Agent
  doc_ingest                    (st<prefix>func) [doc_ingest]
                              Blob Data Reader (hr-docs container)
                              Search Index Data Contributor (search_index_name)
                              Monitoring Metrics Publisher
id-<prefix>-turn-curator      Log Analytics Reader (log-<prefix>)               none
  audit_envelope              Monitoring Metrics Publisher (the DCR only)
                              AcrPull; Table Data Contributor (feedback table);
                              Blob Data Contributor (feedback container);
                              KV Secrets User (Phoenix key, with the export)
id-<prefix>-kill-switch       AcrPull [kill_switch_automation]                  KillSwitch.Read
  kill_switch_automation      "<prefix> Kill switch writer" (named value
                                kill-switch-state only) [infra/access]
id-<prefix>-phoenix           AcrPull; PostgreSQL Entra admin of                none on the agents
  phoenix                       psql-<prefix>-phoenix [phoenix]                 app; federated
                                                                                credential on
                                                                                <prefix>-phoenix
APIM (system)                 Cognitive Services OpenAI User (aoai-<prefix>)    Gateway
                              Monitoring Metrics Publisher (appi) [apim]
Event Grid topic (system)     Queue Data Message Sender (st<prefix>func),       none
  doc_ingest                  Blob Data Contributor (st<prefix>evdl)
Playbook (system)             "<prefix> Kill switch job starter" (the job),     none
  kill_switch_automation      Microsoft Sentinel Responder (workspace)
                                [both infra/access]
Azure Security Insights SP    Microsoft Sentinel Automation Contributor (RG)    none
  (Sentinel)                    [infra/access]
Foundry account (system)      none                                              none
```

Which APIM facades each identity may call is the caller allow-list in
[Outbound facades](#outbound-facades-apim_outboundtf). Not through APIM: the turn curator (Log
Analytics, the DCE, its feedback table and container), the kill-switch job's state write (ARM)
and Phoenix's database. No workload identity holds an Azure OpenAI role except APIM's, and none
holds a vault-wide Key Vault role.

---

## Modules

### `core` — Foundational services

| Resource | Terraform address | Name | Notes | Consumed by |
|---|---|---|---|---|
| Log Analytics workspace | `azurerm_log_analytics_workspace.law` | `log-<prefix>` | `PerGB2018`, 30-day retention (the custom table `StssTurnEnvelope_CL` overrides it: 90 days interactive, 365 total). Destination for all diagnostics, App Insights data and Sentinel | `monitoring`, `waf`, `container_apps`, `audit_envelope`, `phoenix` (workbook) |
| Application Insights | `azurerm_application_insights.appi` | `appi-<prefix>` | Workspace-based (`workspace_id` = the workspace above), `web` type, `local_authentication_disabled = true`: ingestion needs an Entra token from an identity with Monitoring Metrics Publisher on it; the connection string is only the address | `apim` (logger), `container_apps` and `doc_ingest` (connection string), `identity` (Monitoring Metrics Publisher for the senders), `monitoring` |
| Key Vault | `azurerm_key_vault.kv` | `kv-<prefix>` | Standard, **RBAC authorization** (no access policies). Holds the task-token keys (one per agent), any secrets for the MCP `key_vault` tool, the outbound check's term list (`outbound_terms_secret`) and, with the eval platform, `phoenix-ingest-key` (read through Key Vault references by the agents and the curator). The apps reach it through APIM `/keyvault` | `network` (PE), `identity` (RBAC, keys), root (`/keyvault` facade backend), `monitoring` |
| Storage (docs) | `azapi_resource.docs` + container `azapi_resource.hrdocs` (`hr-docs`, `publicAccess = None`) | `st<prefix>docs` | Keyless (see below). HR documents for ingestion and the `storage_docs` tool (through APIM `/blob`) | `network` (PE), `identity` (RBAC), root (`/blob` facade backend), `monitoring` |
| Storage (frontend) | `azapi_resource.frontend` + `terraform_data.frontend_static_website` | `st<prefix>web` | Keyless. **Static website** (`index.html` for index and 404, so SPA routes work), set by the `terraform_data` step (below) | `waf` (origin), `identity` (redirect URI), `infra/access` (deploy roles), `monitoring` |
| Storage (task state, history, answer ratings) | `azapi_resource.state` + tables `azapi_resource.supervisor_tasks` (`supervisortasks`) and `azapi_resource.conversations` (`conversations`), table `azapi_resource.feedback_table` (`feedback`), blob service settings `azapi_update_resource.state_blob_service` (the account's existing `default` blob service) (versioning on; blob and container soft delete `feedback_soft_delete_days`, 365) and container `azapi_resource.feedback_container` (`feedback`), diagnostic settings `state_tables` and `state_blobs` (`StorageRead`/`Write`/`Delete` to Log Analytics) | `st<prefix>state` | Keyless. `supervisortasks`: state of asynchronous user requests (POST `/a2a/tasks` records the task, the inbox worker writes the answer, GET reads it). `conversations`: each user's history, one partition per user (Entra object ID), written by the inbox worker, read and deleted through the supervisor's owner-only `/conversations`, purged after 90 days. `feedback` (table and container): the kept answer ratings with the user, the turn's redacted question, answer and agent workflow, and its audit envelope (`stss_shared/feedback_store.py`); nothing deletes them. Tables reached through APIM `/tables`, the container through APIM `/feedback-blob` (supervisor) and directly (turn curator). No private endpoint | `identity` (supervisor table and container roles), `audit_envelope` (curator roles), root (`/tables`, `/feedback-blob` facade backends) |
| Container Registry | `azurerm_container_registry.acr` | `cr<prefix>` | **Premium** (private endpoint support), admin user disabled. Repositories: `agents/supervisor`, `agents/hr`, `agents/research`, `mcp-server`, `audit/turn-curator`, `jobs/memory-builder`, `jobs/kill-switch`, `eval/phoenix` | `network` (PE), `identity` (AcrPull), `audit_envelope`, `kill_switch_automation`, `phoenix` (their own AcrPull, login server), `monitoring` |
| Content Safety | `azurerm_cognitive_account.content_safety` | `cs-<prefix>` | `ContentSafety`, **F0** (one free account per subscription). `custom_subdomain_name = cs-<prefix>`: required for Entra (managed identity) auth and gives endpoint `https://cs-<prefix>.cognitiveservices.azure.com/`. Reached through APIM `/content-safety` | root (`/content-safety` facade backend), `identity` (RBAC), `monitoring` |

**Keyless storage:** the three accounts are `azapi_resource` (`Microsoft.Storage/storageAccounts@2023-01-01`) with one shared body (`local.secretless_storage_body`): `StorageV2`, `Standard_LRS`, Hot, `allowSharedKeyAccess = false`, `defaultToOAuthAuthentication = true`, `allowBlobPublicAccess = false`, `allowCrossTenantReplication = false`, TLS 1.2, HTTPS only, `publicNetworkAccess = Enabled` (APIM Consumption reaches them publicly). Why `azapi`: azurerm 3.x reads the blob/queue data plane with the account key on create and on every refresh, which fails with `KeyBasedAuthenticationNotPermitted` once shared keys are disabled. Every client (agents, MCP, ingestion, the GitHub deploy identity, operators) signs in with Entra and is authorized by data-plane roles; account keys and SAS no longer work (Storage Explorer must sign in with Entra). The move from `azurerm_storage_account` was done with `removed`/`import` blocks (nothing recreated) and is finished; the migration file was deleted.

**Static website:** a data-plane setting with no ARM property, so `terraform_data.frontend_static_website` runs `az storage blob service-properties update --account-name st<prefix>web --auth-mode login --static-website --index-document index.html --404-document index.html` (`local-exec`). It needs the Azure CLI signed in on the machine or identity applying, with a data-plane role on the account; it reruns only when the account is replaced (`triggers_replace`).

**Outputs:** `log_analytics_id`, `log_analytics_workspace_guid`, `app_insights_id`, `app_insights_connection_string` (sensitive), `key_vault_id`, `key_vault_url`, `storage_docs_id`, `storage_docs_primary_blob_endpoint`, `state_storage_id`, `state_table_endpoint`, `state_blob_endpoint`, `task_table_name`, `conversation_table_name`, `feedback_table_name`, `feedback_container_name`, `acr_id`, `acr_login_server`, `frontend_storage_id`, `frontend_storage_primary_web_endpoint` (the endpoints from `response_export_values`), `content_safety_endpoint` (the account's real `endpoint` attribute), `content_safety_id`. There is no key output: nothing consumes the Content Safety key (the old `content_safety_key` output is gone).

> Adding `custom_subdomain_name` to an existing Content Safety account **forces replacement** (new keys; its role assignments and diagnostic setting are recreated). Before it was set, the endpoint was a generated name (`cs-<prefix>-xxxxx`) and the hard-coded URL did not resolve.

---

### `search` — AI Search

| Resource | Name | Notes |
|---|---|---|
| `azurerm_search_service.search` | `srch-<prefix>` | Basic SKU. `local_authentication_enabled = true` with `authentication_failure_mode = "http403"`: both API keys and Entra RBAC are accepted on the data plane |

**Outputs:** `search_endpoint`, `search_service_id`, `search_service_name`.

**Connections:** `network` adds a private endpoint; `identity` grants the MCP MI `Search Index Data Reader` on the `search_index_name` index only, and the supervisor MI `Search Index Data Contributor` on the long-term memory index `var.memory_index_name` only (no default; `user-lt-memory` in every `stage.tfvars`); the root `/search` facade forwards to it; `container_apps` passes `SEARCH_ENDPOINT` (`<gateway>/search`) and `SEARCH_INDEX_NAME` (`search_index_name`, default `hr-docs`) to MCP, and `SEARCH_ENDPOINT` and `MEMORY_INDEX_NAME` to the supervisor and the memory job (both empty for the specialists); `monitoring` sends `OperationLogs`.

**Data flow:** MCP → APIM `/search` → AI Search on its public endpoint (MCP managed identity token, forwarded unchanged; no key), filtered on `group_ids` from the caller's token. Long-term memory, index `memory_index_name` (`user-lt-memory`): the **memory job** (`caj-<prefix>-memory-builder`) writes it through APIM `/search` with its own identity, once a day; the supervisor reads it at each turn (filtered on the caller's object ID and current groups) and deletes from it with a user's history. The facade admits the MCP, supervisor and memory job identities. Indexes are created by operators or CI, not Terraform (a Search index is a data-plane object), each from its own copy of its template, on the service directly (root output `search_endpoint`): the documents index by `make ingest_local` or the CD ingest job (`backend/ingestion_local/ingest_local.py --all` / `--create-index`, or `make doc-index DOC_INDEX=<name>`; one definition, `stss_shared.doc_index`); the memory index by `make memory-index MEMORY_INDEX_NAME=<name>` (`backend/memory_job/memory_job.py create-index`; no default name; never by the job, whose identity has no Search service role). Create the memory index **before** the apply that grants the supervisor and the job their roles on it.

---

### `ai` — Azure OpenAI (AI Foundry)

| Resource | Name | Notes |
|---|---|---|
| `azurerm_cognitive_account.openai` | `aoai-<prefix>` | `OpenAI`, S0, `custom_subdomain_name = aoai-<prefix>`, **`local_auth_enabled = false`** (Entra only, no API keys) |
| `azurerm_cognitive_deployment.chat_primary` | `aoai_chat_model` (default `gpt-6-luna`) | The agents' model. Version `2026-09-22`, **GlobalStandard**, capacity 100 (100K tokens per minute; one chatbot question is a supervisor call plus up to two specialist calls), `Microsoft.DefaultV2` content filter |
| `azurerm_cognitive_deployment.chat_fallback` | `aoai_fallback_model` (default `gpt-5-mini`) | The agents' fallback (`AoaiClient.chat` switches to it when the primary is killed or unavailable). Version `2025-08-07`, GlobalStandard, capacity 100. Was `.chat` before `gpt-6-luna`; a `moved` block keeps the deployment |
| `azurerm_cognitive_deployment.eval` | `aoai_eval_deployment` (default `gpt-5-mini-eval`) | The eval platform's own deployment of `aoai_eval_model` (default `gpt-5-mini`; not the agents' `gpt-6-luna`): the LLM judge (`make eval-*`, `JUDGE_DEPLOYMENT` from output `aoai_eval_deployment`) and Phoenix's fallback. Version `aoai_eval_model_version` (`2025-08-07`), GlobalStandard, `Microsoft.DefaultV2` content filter, capacity `aoai_eval_capacity` (500: 500K tokens per minute; Phoenix's assistant sends about 10K tokens per request, so 10 returned 429). Its own quota, so evals never take the agents' tokens, and its own model kill (`engage model gpt-5-mini-eval`) |
| `azurerm_cognitive_deployment.phoenix` | `aoai_phoenix_deployment` (default `gpt-6-luna-eval`) | Phoenix's default model (playground, assistant, LLM evaluators): `aoai_phoenix_model` (default `gpt-6-luna`), version `2026-09-22`, GlobalStandard, capacity `aoai_phoenix_capacity` (500, the same as the eval deployment, so a fallback doesn't 429 at once), `Microsoft.DefaultV2` content filter. APIM falls back from it to `aoai_eval_deployment` when it is killed or answers 429 / 5xx (`policies/aoai.xml`). Not the LLM judge's, so judge scores stay comparable across releases |
| `azurerm_cognitive_deployment.embedding` | `aoai_embedding_model` (default `text-embedding-3-small`) | Version `1`, Standard, capacity 1 |

**Outputs:** `openai_endpoint`, `openai_account_id`, `chat_deployment`, `fallback_deployment`, `eval_deployment`, `phoenix_deployment`.

**Connections:** `apim` proxies `/openai/*` to it; `network` adds a private endpoint; `identity` grants `Cognitive Services OpenAI User` to APIM's MI **only**, so with API keys disabled APIM is the only way in (agents, MCP and people have no OpenAI role); `container_apps` passes `AOAI_CHAT_DEPLOYMENT` and `AOAI_CHAT_FALLBACK_DEPLOYMENT` (from this module's `chat_deployment` / `fallback_deployment`), `AOAI_EMBEDDING_DEPLOYMENT` (root `aoai_embedding_model`) and `AOAI_API_VERSION`; `apim` renders `aoai.xml` with `eval_deployment` and `phoenix_deployment`; `monitoring` sends `Audit` logs and `AllMetrics`; `audit_envelope` adds a second diagnostic setting with the per-request `RequestResponse` log. The deployment name in `/openai/deployments/<name>/...` is what a **model** kill (`engage model gpt-6-luna`) matches in APIM. APIM does not reroute a killed agent model (the agents' fallback to `gpt-5-mini` is in `AoaiClient.chat`); it reroutes only Phoenix's `gpt-6-luna-eval` to `gpt-5-mini-eval` (see `aoai.xml` below).

> `gpt-5-mini` (the fallback) is a reasoning model: it rejects `max_tokens` and non-default `temperature` with HTTP 400, and `max_completion_tokens` also counts hidden reasoning tokens. The app code must not send those parameters, so the same request works on `gpt-6-luna` and on its fallback.

---

### `apim` — API Management (governance gateway)

**Purpose:** security boundary and routing layer for user traffic (`/supervisor`), for LLM calls to Azure OpenAI (`/openai`) and for every other outbound HTTP call of the agents and MCP (the facades in the root `apim_outbound.tf`), and the home of the kill switch (state in a named value, inline check in every API except `/governance`, state served on `/governance`, all from `modules/kill_switch`). All APIs are token-only: no subscription keys exist. The facades forward the caller's own token; only `/openai` and the gateway token on `/supervisor` use APIM's managed identity.

| Resource | Terraform address | Notes |
|---|---|---|
| APIM instance | `azurerm_api_management.apim` (`apim-<prefix>`) | **Consumption_0**, system-assigned identity, publisher "STSS Pilot". `security` block disables SSL 3.0, TLS 1.0 and TLS 1.1 on frontend and backend (TLS 1.2+ only) |
| Named values | `tenant_id` (`tenant-id`), `agents_app_client_id` (`agents-app-client-id`) | Used by policies (`{{tenant-id}}`, `{{agents-app-client-id}}`). Both non-secret. The kill switch adds `kill-switch-state` and `kill-switch-agent-ids` (`modules/kill_switch`); the root adds `platform-user-groups` (`apim_platform_access.tf`, below). No secret named values: the Content Safety endpoint/key ones were unused and are removed |
| Logger + diagnostic | `azapi_resource.appi_logger` (`appi-mi-<prefix>`), `azurerm_api_management_diagnostic.appi` | The logger signs in with APIM's system-assigned identity (`credentials.identityClientId = SystemAssigned`, in `sensitive_body`: written on create, not compared), which holds Monitoring Metrics Publisher on App Insights (`apim_telemetry_publisher`, this module); azapi because the azurerm 3.x logger takes only a key or connection string. It replaced the key-based `azurerm_api_management_logger.appi` (`appi-<prefix>`). Gateway requests to Application Insights: `verbosity = information`, `always_log_errors`, `log_client_ip`, W3C correlation, operation name = URL. `backend_request` logs the headers **`X-Turn-Id`** and **`X-Conversation-Id`** (after `agent.xml` validated them), so APIM's own request records join the turn's audit envelope. No `backend_response` / `frontend_*` blocks: empty ones log nothing and Azure does not return them, so every plan re-added them. App Insights masks IPs, so `ClientIP` shows `0.0.0.0` |
| Global policy | `azurerm_api_management_policy.global` (`policies/global.xml`) | Applies to all APIs through `<base />` |
| AOAI API | `azurerm_api_management_api.aoai` + policy + release `release-aoai-<prefix>` | Path `openai`, HTTPS only, **`subscription_required = false`** (the Entra token is the only credential), `service_url = <aoai endpoint>/openai`. Policy `policies/aoai.xml` rendered with `templatefile()` (`kill_switch_fragment` = the fragment ID from `modules/kill_switch`; `phoenix_principal_id`, empty unless `phoenix_llm_enabled`; `eval_deployment`; `phoenix_deployment`); depends on both named values |
| Pass-through operations | `azurerm_api_management_api_operation.passthrough` | One `/*` operation per verb for `aoai` × `GET POST PUT PATCH DELETE HEAD` = 6. The gateway does not match `method = "*"`, and an API without operations returns 404 |

APIs on the gateway: `/supervisor` (root `main.tf`), `/openai` (this module), `/governance` (`modules/kill_switch`) and the eight outbound facades `/content-safety`, `/keyvault`, `/tables`, `/feedback-blob`, `/blob`, `/search`, `/foundry`, `/mcp` (root `apim_outbound.tf`). No subscriptions or `mi_auth` policy. The old subscription-key tool APIs (`/search` with key injection, `/secrets`, `/storage`) were removed on 2026-11-01; `/secrets` and `/storage` still return 404, while `/search` is now the token-only facade (validate-jwt: a request without a valid token gets 401, not 404). Phase 6 check 6.6 (`scripts/test.sh`) expects that 401 on `<gateway>/search/...`, 6.7 and 6.8 the 404s, and 6.35 a 401 from every facade.

The **supervisor API** and the **outbound facades** are created in the root (see [Root resources](#root-resources-apim-facades)).

**Inputs:** `aoai_endpoint`, `eval_deployment`, `phoenix_deployment` (from `ai`), `app_insights_id`, `app_insights_connection_string` (from `core`, for the logger), `tenant_id`, `agents_app_client_id` (from `identity`), `kill_switch_fragment` (from `kill_switch`), `phoenix_principal_id` (from `phoenix`, when `phoenix_llm_enabled`; default empty), plus the common `name_prefix` / `location` / `resource_group_name` / `tags`. The module also grants APIM's identity Monitoring Metrics Publisher on App Insights (`apim_telemetry_publisher`).

**Policies (`modules/apim/policies/`):**

| File | Applies to | Behaviour |
|---|---|---|
| `global.xml` | All APIs | Outbound: deletes `Server`, `X-Powered-By`, `X-AspNet-Version`, `X-AspNetMvc-Version`, `x-ms-region`, `x-ms-client-request-id`, `apim-request-id`, `azureml-model-session`. On error: keeps the status code, replaces the body with `{"error": "Unauthorized|Forbidden|Not found|...", "requestId": ...}` and reduces `WWW-Authenticate` to `Bearer` (no `error_description`). Details stay in Application Insights |
| `aoai.xml` | `/openai` | See the step order below. No gateway rate limit: on Consumption `rate-limit` counts per subscription key and `rate-limit-by-key` is unavailable. Limits are the per-user app rate limit (supervisor, MCP), the Azure OpenAI deployment quota and the `llm-token-budget` alert |
| `platform_access_fragment.xml` (fragment `stss-platform-access`, created in root `apim_platform_access.tf`) | Included right after `validate-jwt` by `agent.xml`, `governance.xml` and `governance_agents.xml` (each sets `output-token-variable-name="jwt"`) | **The platform access gate** (replaces app assignment: the agents app has `app_role_assignment_required = false`). Admits a token holding any app role of the agents app other than `User` (`Agent`, `Gateway`, `KillSwitch.Read`), or a token whose `groups` claim contains a group listed in the named value `platform-user-groups`. Anything else → 403 with a JSON `detail` (the chatbot shows it) and a trace (`source stss-platform-access`, message `platform_access_denied oid=<oid>`). A token without a `groups` claim (overage: more than 200 groups) is refused (fail closed). Not used by `/openai` (the `Agent` role already gates it) |
| `agent.xml` (rendered in root `main.tf`) | `/supervisor` | See the step order below. No per-user limit in APIM (not available in Consumption); the supervisor rate-limits on `X-User-Id` |
| `governance.xml` (`modules/kill_switch`) | `/governance` | `validate-jwt`, the platform access gate, then `return-response` with the kill switch state. Never forwards to a backend; see [kill_switch](#kill_switch--kill-switch-apim-side-and-detection) |
| `passthrough.xml` (rendered in root `apim_outbound.tf`) | The eight outbound facades | Kill switch (global, route `*:<facade>`), `validate-jwt` for that backend's audience, caller allow-list, kill switch (calling agent), caller's token forwarded unchanged. See [Root resources](#root-resources-apim-facades) |

**`aoai.xml` inbound, in order** (both policy files are templates: `${kill_switch_fragment}` is the fragment ID, `{{...}}` are named values):

1. `<base />`: the global policy (nothing inbound; it only adds outbound/on-error handling).
2. `set-variable ksModel`: the deployment name taken from `/deployments/<name>/` in the path, or for a `POST` to the v1 API (`/openai/v1/responses`, `/chat/completions`, `/embeddings`; Phoenix uses it) from the JSON body's `model` (empty if absent).
3. **Phoenix's fallback, killed primary** (only rendered when `phoenix_principal_id` is set): for a v1 `responses` / `chat/completions` call to `phoenix_deployment` (`gpt-6-luna-eval`), `aoaiFallback` = `eval_deployment` unless that one has a `model` kill. If `phoenix_deployment` itself has a `model` kill, the body's `model` is rewritten to `eval_deployment` and `ksModel` follows, so the next step checks the fallback (no 503).
4. `include-fragment stss-kill-switch` (**before authentication**): a `global` kill or a `model` kill on `ksModel` → 503. No token is needed to be refused, so a kill also stops callers whose tokens would fail.
5. **Phoenix's token** (only rendered when `phoenix_principal_id` is set): a token whose audience contains `cognitiveservices.azure.com` (what Phoenix's keyless Azure OpenAI client requests from its managed identity) goes to its own `validate-jwt`: audiences `https://cognitiveservices.azure.com` (with and without the trailing slash), issuers `https://sts.windows.net/{{tenant-id}}/` (v1) and the v2 one, and `oid` = Phoenix's managed identity, else 401. Then `ksModel` must be `phoenix_deployment` or `eval_deployment`, else 403. Steps 6 and 7 apply to every other token.
6. `validate-jwt` against `https://login.microsoftonline.com/{{tenant-id}}/v2.0` OpenID metadata; audiences `api://stss-pilot-agents` and `{{agents-app-client-id}}` (v2 tokens carry the client ID); token kept in variable `jwt`. Failure → 401.
7. **Caller rule:** the token's `roles` claim must contain `Agent` (agent MIs whose `calls` list `openai`, the memory job and doc ingestion MIs, the GitHub deploy identity, users under `ingestion` in `people/app-roles.yaml`), else 403. Plain user tokens (`scp` only) and `KillSwitch.Read`-only tokens (MCP, the kill-switch job) are refused here.
8. `include-fragment stss-kill-switch` (**after authentication**): no `ksAgent` is set, so the fragment reads `azp` (or `appid`) from `jwt` and maps it through `kill-switch-agent-ids` to `supervisor` / `hr` / `research` / `mcp` / `phoenix`; an `agent` kill on that agent → 503. Global and model are evaluated again. (The memory job, doc ingestion and CI identities are not in `kill-switch-agent-ids`, so only global and model kills apply to them.)
9. `authentication-managed-identity` for `https://cognitiveservices.azure.com`: APIM's system MI token replaces the caller's `Authorization` towards Azure OpenAI.

**`aoai.xml` backend and outbound** (Phoenix only; otherwise `<base />`, the global plain forward): a `retry` (one retry, no delay) forwards the buffered request and, when the answer is 429 or 5xx and `aoaiFallback` is set, resends it with `model` = `eval_deployment`. When either fallback happened, the response carries `X-STSS-Model-Fallback: <eval_deployment>` and APIM writes an `information` trace (`source stss-model-fallback`, metadata `model_fallback_reason`: `killed` or `unavailable (<status>)`).

**`agent.xml` inbound, in order:**

1. `<base />`.
2. `set-variable ksAgent = "supervisor"`, then `include-fragment stss-kill-switch` (**before authentication**): a `global` kill or an `agent` kill on `supervisor` → 503.
3. `validate-jwt` (same metadata and audiences as above; token kept in `jwt`). Failure → 401. No role is required: the user token carries `scp = agent_access`; the supervisor checks the rest.
3a. `include-fragment stss-platform-access` (`${platform_access_fragment}`): an app role other than `User`, or a group of `platform-user-groups` in the `groups` claim, else 403 with a JSON `detail`.
4. `authentication-managed-identity` for `api://stss-pilot-agents` → `X-Gateway-Authorization: Bearer <APIM MI token>` (carries the `Gateway` role; the supervisor requires it, so its public ingress cannot be used to bypass APIM).
5. `X-User-Id` = the token's `oid` (`anonymous` if missing).
6. `X-Turn-Id`: the client's value if it matches `^[A-Za-z0-9._:-]{1,64}$`, else a new GUID. `X-Conversation-Id`: the client's value if it matches the same pattern, else empty. Same rule as `stss_shared.turn_context.valid_id`.
7. The client's `baggage` header is deleted: the supervisor sets the turn's baggage itself, so a client cannot inject IDs into downstream telemetry.

Every `set-header` uses `exists-action="override"`, so client-supplied `X-Gateway-Authorization`, `X-User-Id` and turn headers are always replaced. The user's `Authorization` header is forwarded unchanged.

**Kill switch responses:** a killed request returns `503 Service Unavailable` with `X-STSS-Kill-Switch: engaged`, `Retry-After: 300` and the body `{"error": "Service disabled", "requestId": ...}` (no scope or reason), and writes an `error` trace (`source stss-kill-switch`, message `Kill switch blocked <method> <path>: <scope>`, metadata `kill_switch_scope`) to Application Insights. If the named value cannot be decoded the policy expression throws and APIM returns an error for every request (fail closed); the global `on-error` turns it into a generic JSON body.

**Outputs:** `gateway_url`, `apim_name`, `apim_id`, `apim_principal_id`, `agents_app_client_id_named_value`.

**Authentication summary:** no API takes a subscription key. Any tenant user can get an agents-app token (`app_role_assignment_required = false`: Entra ID Free cannot assign an app to a group, and per-user assignment does not scale or reach members of nested team groups). `/supervisor` and `/governance` need an agents-app JWT that passes the platform access gate (an app role other than `User`, or membership of an agent user group or env group); `/openai` needs an agents-app JWT carrying the `Agent` app role. The outbound facades need a token for their backend's audience from a listed caller (table in [Root resources](#root-resources-apim-facades)).

| Caller | `/supervisor` | `/openai` | `/governance/kill-switch` |
|---|---|---|---|
| Member of an agent user group (`people/agent-users/`, directly or through a team) or env group (`people/env/`) | yes | 403 | yes |
| User under `ingestion` in `people/app-roles.yaml` (`Agent` role) | yes | yes (`Agent`) | yes |
| Agent MIs (supervisor, hr, research) | not used | yes (`Agent`, when `calls` lists `openai`) | yes (`KillSwitch.Read`) |
| Memory job MI, doc ingestion MI | not used | yes (`Agent`) | yes |
| MCP MI, kill-switch job MI | not used | 403 (`KillSwitch.Read` only) | yes |
| Phoenix MI | not used | its two deployments only (Azure OpenAI token, `phoenix_llm_enabled`) | not used |
| GitHub deploy identity | not used | yes (`Agent`) | yes |
| Any other tenant user (gets a token) | 403 (gate) | 403 | 403 (gate) |

---

### `messaging` — Service Bus

| Resource | Name | Settings |
|---|---|---|
| `azurerm_servicebus_namespace.main` | `sb-<prefix>` | Standard SKU. No SAS authorization rule or connection string: managed identities only |
| `azurerm_servicebus_topic.agent_tasks` | `agent-tasks` | `default_message_ttl = PT5M`, `support_ordering = true`, 1024 MB, no duplicate detection |
| `azurerm_servicebus_subscription.specialist` + rule `specialist_filter` (for_each specialist of `agents.yaml`) | `hr`, `research` | Rule `<name>-filter`, SQL filter `target = '<name>'`, `requires_session = true`, `max_delivery_count = 3`, TTL `PT5M` |
| `azurerm_servicebus_subscription.supervisor_replies` + rule `supervisor-replies-filter` | `supervisor-replies` | SQL filter `message_type = 'reply'`, same settings |
| `azurerm_servicebus_subscription.supervisor_inbox` + rule `supervisor-inbox-filter` | `supervisor-inbox` | SQL filter `target = 'supervisor' AND message_type = 'request'`, same settings (sessions, max delivery 3, TTL `PT5M`). User requests accepted by POST `/a2a/tasks`; session ID = task ID |

No `auto_delete_on_idle`: it deletes the subscription itself while the agents are idle. Expired or rejected messages end up in each subscription's dead-letter queue (sealed tokens stay encrypted there). Service Bus is in front of every agent: no agent answers a task over HTTP.

**Outputs:** `servicebus_namespace_id`, `servicebus_namespace_endpoint`, `servicebus_topic_name`, `servicebus_topic_id`, `servicebus_subscription_ids` (map: `supervisor`→`supervisor-replies`, `hr`, `research`), `servicebus_supervisor_inbox_id`, `servicebus_supervisor_inbox_name`, `servicebus_fully_qualified_namespace`.

**Connections:** `container_apps` gets `SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE`, `SERVICE_BUS_TOPIC_NAME` and `SUPERVISOR_INBOX_SUBSCRIPTION`; `identity` grants each agent `Azure Service Bus Data Sender` on the topic and `Azure Service Bus Data Receiver` on its own subscription only, plus the supervisor Receiver on `supervisor-inbox` (MCP has no Service Bus access); `monitoring` adds a diagnostic setting and dead-letter/backlog alerts.

**Session handling (app side):** sessions correlate request and reply. The supervisor locks its reply session for up to ~2 minutes and the specialists hold sessions while calling the LLM, both longer than the default 1-minute lock, so the app renews locks (`AutoLockRenewer`). Every agent **pulls** from its subscription; nothing wakes a replica at 0, so Terraform keeps each agent at `min_replicas = 1` (see [container_apps](#container_apps--agent-runtime)). A request not picked up within the 5-minute TTL expires in `supervisor-inbox`; its task stays `submitted` and GET reports it failed (timed out) after `TASK_RESULT_TIMEOUT_SECONDS`.

> Standard SKU does not support private endpoints (Premium required). Agents connect over the public endpoint with Entra (RBAC) auth.

---

### `network` — Virtual network and private connectivity

| Resource | Name | Notes |
|---|---|---|
| `azurerm_virtual_network.main` | `vnet-<prefix>` | `10.0.0.0/16` |
| `azurerm_subnet.private_endpoints` | `snet-<prefix>-pe` | `10.0.1.0/24`, all private endpoints |
| `azurerm_subnet.container_apps` | `snet-<prefix>-aca` | `10.0.2.0/23`, delegated to `Microsoft.App/environments` (the Container Apps environment `cae-<prefix>`) |
| NSGs + associations | `nsg-<prefix>-pe`, `nsg-<prefix>-aca` | No custom rules (Azure defaults). Flow logs are not configured: NSG flow logs were retired (June 2025) and VNet flow logs need azurerm >= 4.0 |
| Private DNS zones (5) + VNet links | `privatelink.blob.core.windows.net`, `privatelink.cognitiveservices.azure.com`, `privatelink.search.windows.net`, `privatelink.vaultcore.azure.net`, `privatelink.azurecr.io` | Linked to the VNet |
| Private endpoints (5) | `pe-<prefix>-openai`, `-search`, `-kv`, `-stdocs`, `-acr` | With DNS zone groups |

**Inputs:** `openai_account_id` (`ai`), `search_service_id` (`search`), `key_vault_id`, `storage_docs_id`, `acr_id` (`core`).

**Outputs:** `vnet_id`, `subnet_private_endpoints_id`, `subnet_container_apps_id` (used by `container_apps` and `phoenix`).

`modules/phoenix` adds a sixth private endpoint, `pe-<prefix>-psql-phoenix` in `snet-<prefix>-pe`, with its own zone `privatelink.postgres.database.azure.com` linked to this VNet: Phoenix's PostgreSQL server has no public access, so that endpoint is on Phoenix's request path. Diagram: [Network topology](#network-topology).

**Data flow:** the apps' HTTP calls to Search, Key Vault, docs Storage, Content Safety, the task table and Foundry now go through APIM, and APIM Consumption is outside the VNet, so all of that traffic (and AOAI) reaches the services on their **public endpoints**; the private endpoints for OpenAI, Search, Key Vault and docs Storage are no longer on the apps' request path. Public network access must stay enabled on every facade backend (and for `make ingest_local` from an operator's machine). Content Safety, Service Bus, the task-state account and the web search Foundry account (`aif-<prefix>`) have no private endpoint. MCP has external ingress for the same reason. Moving APIM to Standard v2 with VNet integration would route its traffic through the private endpoints and allow internal MCP ingress again.

---

### `container_apps` — Agent runtime

| Resource | Name | Notes |
|---|---|---|
| `azurerm_container_app_environment.env` | `cae-<prefix>` | VNet-injected (`infrastructure_subnet_id` = ACA subnet), logs to Log Analytics (`ContainerAppConsoleLogs_CL`). `infrastructure_resource_group_name` ignored after creation |
| `azurerm_user_assigned_identity.agent` (for_each supervisor and specialist of `agents.yaml`: `supervisor`, `research`, `hr`) | `id-<prefix>-<agent>` | One identity per agent; used for ACR pull, Entra tokens, RBAC |
| `azurerm_user_assigned_identity.mcp` | `id-<prefix>-mcp` | MCP's identity |
| `azurerm_container_app.agent` (for_each) | `ca-<prefix>-supervisor`, `-research`, `-hr` | Single revision mode, `workload_profile_name = "Consumption"`, 0.5 vCPU / 1 GiB, **`min_replicas = 1`, `max_replicas = 3`**, HTTP scale rule (50 concurrent requests), ingress port 8080. **External ingress only for the supervisor**; specialists internal (only `/healthz` and the agent card; no HTTP task endpoint) |
| `azurerm_container_app.mcp` | `ca-<prefix>-mcp` | Single revision mode, `workload_profile_name = "Consumption"`, 0.5 vCPU / 1 GiB, 0–3 replicas (default HTTP scaling; it is called over HTTP, so it wakes), **external ingress** on 8080: APIM Consumption is not VNet-integrated and reaches it publicly through `/mcp`. MCP still validates the OBO token itself |
| `azurerm_user_assigned_identity.memory_job` | `id-<prefix>-memory-builder` | The memory job's identity (roles in `identity`) |
| `azurerm_container_app_job.memory` | `caj-<prefix>-memory-builder` | Scheduled job (`memory_job_schedule`, default `30 2 * * *` UTC), 0.5 vCPU / 1 GiB, timeout 1 h, 1 retry, image `memory_job_image` (`jobs/memory-builder`, `backend/memory_job`), command `build`: builds users' long-term memory (`stss_shared.memory_builder`). Env: `MEMORY_INDEX_NAME` (no default), `SEARCH_ENDPOINT`, `TASK_STORE_ENDPOINT` + `CONVERSATION_STORE_TABLE`, `CONTENT_SAFETY_ENDPOINT` (all APIM facades), `/openai` and kill switch settings, `AGENT_LABEL_POLICY`, `DOCUMENT_GROUP_SENSITIVITY`. Image ignored by Terraform after creation (deploy.yml rolls it) |

`workload_profile_name = "Consumption"` is what Azure reports for the environment's built-in profile; left unset, every plan tried to clear it (same on the curator job in `audit_envelope`).

Images come from `supervisor_image`, `research_image`, `hr_image`, `mcp_image`, `memory_job_image` (default `crstsspilot.azurecr.io/...:latest`), pulled with each app's own identity (AcrPull). Terraform sets them only on create: every app and the memory job have `ignore_changes` on the container image, because `deploy.yml` (and `make rollout`) set the commit's tag; without it every plan after a deploy would roll back to `:latest`.

**Environment variables — agents (supervisor, research, hr):**

| Variable | Value | Purpose |
|---|---|---|
| `AGENT_ROLE` | `supervisor` / `research` / `hr` | Agent type; also the process's `agent_id` for the kill switch |
| `APIM_BASE_URL` | APIM gateway URL | AOAI calls through APIM (MI token with the `Agent` role; no subscription key) |
| `MCP_SERVER_URL` | `<APIM gateway>/mcp` | MCP through the APIM facade (specialists → tools) |
| `AZURE_CLIENT_ID` / `AZURE_TENANT_ID` | Agent MI client ID / tenant | Managed identity auth |
| `API_AUDIENCE` / `API_CLIENT_ID` | `api://stss-pilot-agents` / agents app client ID | Accepted JWT audiences (v1 / v2 form) |
| `AGENTS_APP_CLIENT_ID` | Agents app client ID | OBO client (MI signs in via federated credential) |
| `MCP_API_SCOPE` | `api://stss-pilot-mcp/tool_access` | OBO target scope |
| `MCP_API_AUDIENCE` / `MCP_API_CLIENT_ID` | MCP app ID URI / client ID | Specialists verify the MCP token in each bus task |
| `TASK_TOKEN_KEYS` | JSON `{agent: "<APIM gateway>/keyvault/keys/task-token-<agent>"}` for all three agents (root, from `identity` output `task_token_key_names`) | Sealing / unsealing task tokens through APIM `/keyvault`: the supervisor seals with each specialist's key and with its own (inbox); each agent unseals with its own |
| `DELEGATION_POLICY` | `local.delegation_policy` (from the specialists' user groups in `agents.yaml`, or `delegation_policy` override) | Which groups may use which specialist |
| `REQUIRE_GATEWAY_TOKEN` | `true` for supervisor, else `false` | Require APIM's gateway token on `/a2a/tasks` |
| `GATEWAY_APP_ROLE` | `Gateway` | App role the gateway token must carry |
| `AOAI_CHAT_DEPLOYMENT` / `AOAI_CHAT_FALLBACK_DEPLOYMENT` / `AOAI_EMBEDDING_DEPLOYMENT` / `AOAI_API_VERSION` | Model deployment names (chat, its fallback, embeddings), API version | LLM calls |
| `SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE` / `SERVICE_BUS_TOPIC_NAME` | From `messaging` | Async messaging |
| `SUPERVISOR_INBOX_SUBSCRIPTION` | `supervisor-inbox` (from `messaging`) | Subscription the supervisor's inbox worker receives user requests from |
| `TASK_STORE_ENDPOINT` / `TASK_STORE_TABLE` | `<APIM gateway>/tables` / `supervisortasks` | Task state table (supervisor), through APIM `/tables`. Empty endpoint = in-process store (local dev, tests) |
| `CONVERSATION_STORE_TABLE` | `conversations` | Conversation history (supervisor), same endpoint |
| `FEEDBACK_STORE_TABLE` / `FEEDBACK_BLOB_ENDPOINT` / `FEEDBACK_CONTAINER` | `feedback` / `<APIM gateway>/feedback-blob` / `feedback` | Kept answer ratings (supervisor): the table (same endpoint as the task store) and the turn records' container. Empty blob endpoint = in-process (tests) |
| `DOCUMENT_GROUP_SENSITIVITY` / `AGENT_LABEL_POLICY` | from `document_groups[*].sensitivity` / `local.agent_label_policy` (the `labels` of `agents.yaml`) | Labels on stored history pieces, and each agent's label policy for short-term context (`stss_shared/labels.py`): `default`/`max` sensitivity, `group`, `accepts` and `egress` (hr internal, research external) |
| `AGENT_REGISTRY` | `local.agent_registry` (from `agents.yaml`) | The registry's runtime view (`stss_shared/registry.py`): each agent's kind, display name, description and, for specialists, the router hint. The supervisor routes to the specialists listed here |
| `APP_INSIGHTS_CONNECTION_STRING` | From `core` | Traces, logs, metrics export (direct, not through APIM) |
| `KEY_VAULT_URL` | `<APIM gateway>/keyvault` | Key Vault through APIM (the agents read no secrets; task-token keys come from `TASK_TOKEN_KEYS`) |
| `CONTENT_SAFETY_ENDPOINT` | `<APIM gateway>/content-safety` | Moderation with managed identity, through APIM |
| `KILL_SWITCH_STATE_URL` | `<APIM gateway>/governance/kill-switch` (built in root `main.tf`) | Kill switch state, polled by the in-process enforcer (`backend/kill_switch`) |
| `KILL_SWITCH_TOKEN_SCOPE` | `api://stss-pilot-agents/.default` | Scope of the MI token for that call (every agent holds `KillSwitch.Read` on this app) |
| `SEARCH_ENDPOINT` / `MEMORY_INDEX_NAME` | `<APIM gateway>/search` / `memory_index_name` for the supervisor; empty for the specialists | Long-term memory (supervisor only; the specialists search through MCP) |
| `CONTEXT_SHORT_MEMORY_TOKENS` / `CONTEXT_LONG_MEMORY_TOKENS` | `context_short_memory_tokens` (default `0`, off) / `context_long_memory_tokens` (default `30000`) | Supervisor only: context budgets for the summaries of the user's other conversations and for long-term memories |
| `PHOENIX_COLLECTOR_ENDPOINT` / `PHOENIX_PROJECT_NAME` / `PHOENIX_API_KEY` | Phoenix's internal URL / `phoenix_project_name` / container app secret `phoenix-api-key` (Key Vault reference to `phoenix-ingest-key`, read with the agent's identity) | Only with `phoenix_enabled` and `phoenix_export_enabled`: the redacted workflow trace export. Each agent then holds Key Vault Secrets User on that secret only (`agent_phoenix_key`, this module) |

Kill switch tuning (`KILL_SWITCH_REFRESH_SECONDS`, default 5; `KILL_SWITCH_MAX_STALE_SECONDS`, default 60) and `TASK_RESULT_TIMEOUT_SECONDS` (default 600) are not set by Terraform: the code defaults apply.

**Environment variables — MCP** (no `APIM_BASE_URL`; the service URLs are APIM facades): `SEARCH_ENDPOINT` (`<gateway>/search`), `SEARCH_INDEX_NAME`, `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `API_AUDIENCE` (`api://stss-pilot-mcp`), `API_CLIENT_ID` (MCP app client ID), `FOUNDRY_PROJECT_ENDPOINT` (the project endpoint with its host replaced: `<gateway>/foundry/api/projects/web-search`), `BING_CONNECTION_ID`, `WEB_SEARCH_AGENT_MODEL` (from `modules/web_search`), `APP_INSIGHTS_CONNECTION_STRING`, `KEY_VAULT_URL` (`<gateway>/keyvault`), `CONTENT_SAFETY_ENDPOINT` (`<gateway>/content-safety`), `STORAGE_DOCS_ENDPOINT` (`<gateway>/blob`), `KEY_VAULT_SECRET_POLICY` (from `key_vault_secret_policy`: secret name → allowed Entra group object IDs for the MCP `key_vault` tool; default `{}` denies all), `OUTBOUND_TERMS_SECRET` (from `outbound_terms_secret`: the restricted-term list of the outbound check on `web_search`; empty by default), `AGENT_ROLE = mcp` (its kill switch `agent_id`), `KILL_SWITCH_STATE_URL` and `KILL_SWITCH_TOKEN_SCOPE` (same values as the agents; the MCP MI holds `KillSwitch.Read` on the agents app for this token).

**Registry:** every app's `registry` block uses `crstsspilot.azurecr.io` (hard-coded, not derived from `name_prefix` or `acr_login_server`) with the app's own identity, which holds AcrPull. A different prefix needs this and the `*_image` defaults changed together. The memory job takes its registry server from `memory_job_image`; the curator, the kill-switch job and Phoenix use `acr_login_server`.

**Module inputs** (all set in the root `main.tf`): `agents` and `agent_images` (from `agents.yaml`), the images and memory job schedule, `apim_base_url`, the APIM facade URLs (`search_endpoint`, `key_vault_url`, `content_safety_endpoint`, `storage_docs_endpoint`, `mcp_server_url`, `task_store_endpoint`, `feedback_blob_endpoint`, `kill_switch_state_url`, `foundry_project_endpoint` with its host replaced, `task_token_keys` as `<gateway>/keyvault/keys/<name>`), the table and container names, `search_index_name`, `memory_index_name`, the context budgets, the deployment names, the Entra app IDs and scope, `gateway_app_role`, Service Bus names, `delegation_policy`, `key_vault_secret_policy`, `outbound_terms_secret`, `document_group_sensitivity`, `agent_label_policy`, `agent_registry`, the VNet and ACA subnet, and for Phoenix `phoenix_url`, `phoenix_api_key_secret`, `phoenix_project_name`, `key_vault_id`, `key_vault_uri`.

**Outputs:** `aca_environment_id`, `agent_fqdns`, `mcp_fqdn` (now a public FQDN; the `/mcp` facade's backend), `agent_identity_ids` (principal IDs), `agent_identity_client_ids`, `mcp_identity_principal_id`, `mcp_identity_client_id`, `memory_job_name`, `memory_job_principal_id`, `memory_job_client_id`, `aca_env_default_domain`.

> **Replicas:** Terraform sets `min_replicas = 1` on the three agents: their work arrives on Service Bus, and the HTTP scale rule would never wake a replica scaled to zero. An apply no longer resets them to 0, so `make min-replicas` (still in the Makefile, hr and research only) is not needed. MCP stays at `min_replicas = 0`: it is called over HTTP and scales up on demand (the first call after idle pays a cold start).

---

### `doc_ingest` — Event-driven document ingestion

Indexes each document uploaded to (or deleted from) the `hr-docs` container, one blob event at a time. Code: [`backend/ingest_docs`](../backend/ingest_docs/README.md). Independent of `backend/ingestion_local` (operators, the sample corpus) and of the memory job: its only shared piece is the documents index definition, `stss_shared.doc_index`.

```
st<prefix>docs / hr-docs
   │ BlobCreated, BlobDeleted (suffix in doc_ingest_blob_suffixes)
   ▼
Event Grid system topic egst-<prefix>-docs (system identity)
   │ subscription docs-to-doc-ingest [doc_ingest_events_enabled]
   ├──► queue st<prefix>func / doc-events ◄── pulled by func-<prefix>-doc-ingest
   │                                            (id-<prefix>-doc-ingest; poison queue
   │                                             doc-events-poison)
   └──► undeliverable after 24 h ──► st<prefix>evdl / deadletter

func-<prefix>-doc-ingest ──► APIM /blob    (read the blob and its metadata)
                         ──► APIM /openai  (embeddings; Agent app role, kill switch)
                         ──► APIM /search  (upsert / delete in index search_index_name)
```

| Resource | Name | Notes |
|---|---|---|
| `azurerm_user_assigned_identity.doc_ingest` | `id-<prefix>-doc-ingest` | The Function's identity (data roles in `identity`; runtime storage role here) |
| `azapi_resource.runtime` + `azapi_resource.package` | `st<prefix>func`, container `app-package` | Keyless, as `core`. Host state (`AzureWebJobsStorage`, identity-based) and the deployed zip (Flex deployment storage, read with the Function's identity) |
| `azapi_resource.deadletter_account` + `azapi_resource.deadletter` | `st<prefix>evdl`, container `deadletter` | Keyless, as `core`. Only Event Grid's dead-lettered events. An account of its own: Event Grid accepts only an account-scoped dead-letter role, which must not reach `st<prefix>func` (the Function's code package) |
| `azapi_resource.queue` | `doc-events`, `doc-events-poison` | On `st<prefix>func`. Event Grid writes one blob event per message; the Function pulls them. Messages that fail `maxDequeueCount` times (`host.json`) move to the poison queue |
| `azurerm_role_assignment.runtime_blob_owner` | — | Storage Blob Data Owner on `st<prefix>func` for the Function identity |
| `azurerm_role_assignment.runtime_queue_contributor` | — | Storage Queue Data Contributor on `st<prefix>func` for the Function identity (the queue trigger and the poison queue) |
| `azapi_resource.plan` | `asp-<prefix>-doc-ingest` | Flex Consumption (`FC1`, Linux). `azapi`: not in azurerm 3.x |
| `azapi_resource.function_app` | `func-<prefix>-doc-ingest` | Python 3.11, 2,048 MB instances, at most `doc_ingest_max_instances`. App settings point every call at the APIM facades; no keys. The host's telemetry is signed with the Function's identity (`APPLICATIONINSIGHTS_AUTHENTICATION_STRING = Authorization=AAD;ClientId=<client id>`). Basic publishing credentials (SCM, FTP) disabled (`azapi_update_resource.no_basic_auth`): `deploy.yml` publishes with its Entra identity |
| `azurerm_eventgrid_system_topic.docs` | `egst-<prefix>-docs` | System topic on `st<prefix>docs`, always created. Its system-assigned identity has Storage Queue Data Message Sender on the `st<prefix>func` account (`eventgrid_queue_sender`; Event Grid refuses a queue-scoped assignment) and Storage Blob Data Contributor on the `st<prefix>evdl` account (`eventgrid_deadletter`; a container-scoped one is refused too) |
| `azurerm_eventgrid_system_topic_event_subscription.docs_to_queue` | `docs-to-doc-ingest` | Only with `doc_ingest_events_enabled`. `BlobCreated` / `BlobDeleted` under `hr-docs` with a suffix in `doc_ingest_blob_suffixes` (case-insensitive) to the queue `doc-events`, written with the topic's identity (`delivery_identity`, no account key), message time-to-live 7 days. Events it cannot write within 24 hours are dead-lettered to `st<prefix>evdl/deadletter` |

**Outputs:** `function_app_name`, `principal_id`, `client_id`, `events_queue`, `deadletter_container_url`.

**Pull, not push:** nothing calls the Function. Its host polls `doc-events` with the Function's identity (back-off up to `maxPollingInterval`, 10 s), so there is no trigger endpoint and no function key (a push subscription needs the `eventgrid_extension` system key). The queue absorbs bursts; `host.json` caps the work per instance (4 messages) and `doc_ingest_max_instances` the instances.

**Rollout:** a queue needs no endpoint validation, so `doc_ingest_events_enabled = true` works on the first apply: events wait in the queue (7 days) until the code is deployed. Re-ingest once (`deploy.yml` with `ingest`) so documents loaded before the Function existed get `source_blob`. `scripts/doc-ingest-rollout.sh` runs these steps and an end-to-end check.

**Uploading documents:** blob metadata is the ACL. `group_ids` (comma-separated Entra group object IDs, or `public`) is required; `document_id` and `title` (percent-encoded) are optional. A blob without valid `group_ids` is not indexed, and any earlier document from it is removed. Uploaders need Storage Blob Data Contributor on `st<prefix>docs` (operators and the deploy identity get it from `infra/access`).

---

### `identity` — Entra ID and RBAC

**Entra objects:**

| Resource | Notes |
|---|---|
| `azuread_application_registration.agents` (`<prefix>-agents`) + service principal + identifier URI `api://stss-pilot-agents` | Shared API registration for supervisor, research and hr. v2 tokens, `groups` claim (security groups). Service principal has **`app_role_assignment_required = false`** (was `true`): any tenant user can get a token, because Entra ID Free cannot assign an app to a group and per-user assignment does not scale (nor reach members of nested team groups). APIM decides who may use the APIs instead: the platform access gate (fragment `stss-platform-access`, root `apim_platform_access.tf`). Service principal owners = `entra_owner_ids` (also on the frontend and MCP service principals); app registration owners are set by `infra/access` |
| `azuread_application_app_role.user` (`User`, User only) — `agent_user_groups.tf` | Former chatbot sign-in role, **no longer assigned** (`chatbot_user` was removed from `infra/access`: the app does not require assignment). Kept because an app role must be disabled before it can be deleted. Grants nothing: the platform access gate ignores it (any *other* app role admits the caller), `/openai` requires `Agent`, delegation is decided by the agent user groups. Role ID generated once (`uuid()`, `ignore_changes = [role_id]`) |
| `azuread_application_permission_scope.agent_access` | Delegated scope `agent_access` (admin consent type) |
| `azuread_application_app_role.gateway` (`Gateway`, Application) + `azuread_app_role_assignment.apim_gateway` | Assigned only to APIM's MI; the supervisor requires it on the gateway token |
| `azuread_application_app_role.kill_switch_reader` (`KillSwitch.Read`, Application) + `azuread_app_role_assignment.mcp_kill_switch_reader`, `.agent_kill_switch_reader` (for_each every agent, whatever its `calls`), `.kill_switch_job_reader` | Every agent holds it, so its kill switch polls pass the gate even without `openai` in its `calls`. The MCP MI needs a token for the agents app (`KILL_SWITCH_TOKEN_SCOPE`) to poll the kill switch. The platform access gate admits an app token only with an app role (when the app still required assignment, Entra refused the token without one, seen as `invalid_scope`). A default-access assignment (role ID `00000000-…`, the earlier `mcp_default_access` attempt) is refused for a service principal on an app that declares roles (`Request_BadRequest: Permission being assigned was not found on application`). The role grants nothing else: `/openai` still answers 403 because it is not `Agent` |
| `azuread_application_app_role.agent` (`Agent`, Application and User) + `azuread_app_role_assignment.agent_role` (for_each the agents whose `calls` in `agents.yaml` list `openai`; all 3 today; `moved` from `specialist_agent`), `.memory_job_agent_role`, `.doc_ingest_agent_role` | APIM `/openai` admits only tokens with this role. The agents read the kill switch with `KillSwitch.Read` (`agent_kill_switch_reader`), not with this role. Any app role other than `User` also passes the platform access gate. The GitHub deploy identity and the users under `ingestion` in `people/app-roles.yaml` (to run `make ingest_local`; sign in again after the assignment) get it from `infra/access` (`github_deploy_agent`, `ingestion_user`). App role IDs are generated once (`uuid()` with `ignore_changes = [role_id]`), so they stay stable across applies |
| `azuread_application_registration.frontend` (`<prefix>-frontend`) + service principal + `azuread_application_redirect_uris.frontend_spa` | SPA redirect URIs = `frontend_redirect_uris` + Front Door URL + static website URL |
| `azuread_application_pre_authorized.frontend_obo` | Frontend pre-authorized for `agent_access` (no consent prompt) |
| `azuread_application_pre_authorized.azure_cli` (count: `preauthorize_azure_cli`) | Azure CLI (`04b07795-8ddb-461a-bbee-02f9e1bf7b46`) pre-authorized for `agent_access`, so `az account get-access-token --resource api://stss-pilot-agents` works (operators, Phase 6 `AGENT_TOKEN`). Without it the CLI gets `AADSTS65001`/`AADSTS650057` |
| `azuread_application_registration.mcp` (`<prefix>-mcp`) + identifier URI `api://stss-pilot-mcp` + service principal + scope `tool_access` | MCP API; v2 tokens, `groups` claim |
| `azuread_application_pre_authorized.agents_mcp` | Agents app pre-authorized for `tool_access` (OBO without consent) |
| `azuread_application_federated_identity_credential.agent_obo` (for_each the agents whose `calls` list `mcp`; the supervisor today; at most 20 per app registration, validated on `agent_calls`) | Issuer `https://login.microsoftonline.com/<tenant>/v2.0`, subject = agent MI principal ID, audience `api://AzureADTokenExchange`: each agent MI signs in as the agents app with no secret (supervisor: OBO at intake, before queuing the request; the specialists' credentials remain, but they receive the MCP token already exchanged by the supervisor) |
| `azuread_group.env` (for_each `azure_ad_groups`: developers, operators, admins) | Security groups `stss-pilot-developers/operators/admins`, owners = `entra_owner_ids`; members set by `infra/access` from `people/env/<group>.yaml` (none in dev; the `members` attribute of `azure_ad_groups` was removed). Members also pass the platform access gate (their IDs are in `platform_user_group_ids`) |
| `azuread_group.agent_users` (for_each `agent_user_groups`, from the specialists' `user_group` in `agents.yaml`) — `agent_user_groups.tf` (members: `infra/access`) | Specialist user groups `stss-pilot-hr-agent-users` / `stss-pilot-research-agent-users`: same settings as the document groups, owners = `entra_owner_ids`, members set by `infra/access` from `people/agent-users/<agent>.yaml` (authoritative; users or nested team groups). Output `agent_user_group_ids`; the root builds `DELEGATION_POLICY` from them (output `delegation_policy`). People only: agents use their managed identities, never group membership. Members (transitively) pass the platform access gate, which is how they reach the chatbot; a user in no agent user group and no env group gets 403 from APIM |
| `terraform_data.group_rules` — `group_rules.tf` | Entra ID Free has no group naming policy, so plan-time preconditions: every group this module creates is named `^<group_name_prefix>[a-z0-9]+(-[a-z0-9]+)*$` (input `group_name_prefix`, root default `stss-pilot-`), has a non-empty description, no two share a name, and `entra_owner_ids` is non-empty (every group has an owner). Team groups in `infra/access` follow the same rules. Outputs `group_name_prefix` and `platform_user_group_ids` (agent user groups + env groups, sorted: the root's named value `platform-user-groups`) |
| `azuread_group.documents` (for_each `document_groups`) — `document_groups.tf` | HR document ACL groups `stss-pilot-hr-admins` / `stss-pilot-people-managers`: security-enabled, not mail-enabled, not role-assignable, owners = `entra_owner_ids`, members set by `infra/access` from `people/documents/<group>.yaml` (authoritative). No Azure RBAC. Output `document_group_ids` (name → object ID JSON) feeds `make ingest_local` |

The GitHub OIDC identities (formerly `github.tf` in this module) and every assignment for people are in `infra/access` (see [Access configuration](#access-configuration)). CI may create and change the groups here but never their membership.

**Task-token keys:** `azurerm_key_vault_key.task_token` (for_each all three agents: `supervisor`, `hr`, `research`): `task-token-<name>`, RSA 3072, `key_opts = [wrapKey, unwrapKey]`. The supervisor's own key seals the MCP token in its inbox messages. Whoever applies needs Key Vault Crypto Officer to create them (data plane; the vault uses RBAC): granted by `infra/access` to the operators and the CI apply identity, no longer by this module (`deployer_kv_crypto` and its `depends_on` were removed). Outputs `task_token_keys` (JSON map of versionless key IDs) and `task_token_key_names` (agent → key name; the root builds `TASK_TOKEN_KEYS` from it as `<gateway>/keyvault/keys/<name>`).

**RBAC assignments:**

| Identity | Role | Scope | Terraform address |
|---|---|---|---|
| Agent MIs (×3) | Azure Service Bus Data Sender | `agent-tasks` topic | `agent_servicebus_send` |
| Agent MIs (×3) | Azure Service Bus Data Receiver | Own subscription only | `agent_servicebus_receive` |
| Supervisor MI | Azure Service Bus Data Receiver | `supervisor-inbox` subscription | `supervisor_inbox_receive` |
| Supervisor MI | Storage Table Data Contributor | Table `supervisortasks` only (`st<prefix>state`) | `supervisor_task_table` |
| Supervisor MI | Storage Table Data Contributor | Table `conversations` only (`st<prefix>state`) | `supervisor_conversation_table` |
| Supervisor MI | Storage Table Data Contributor | Table `feedback` only (`st<prefix>state`) | `supervisor_feedback_table` |
| Supervisor MI | Storage Blob Data Contributor | Container `feedback` only (`st<prefix>state`) | `supervisor_feedback_container` |
| Supervisor MI | Search Index Data Contributor | Index `memory_index_name` (`<search>/indexes/user-lt-memory`) only (long-term memory: reads at each turn, deletes with history) | `supervisor_memory_index` |
| Memory job MI | Storage Table Data Contributor | Table `conversations` only (`st<prefix>state`) | `memory_job_conversation_table` |
| Memory job MI | Search Index Data Contributor | Index `memory_index_name` only (writes memory items; no Search service role) | `memory_job_memory_index` |
| Memory job MI | Cognitive Services User | Content Safety | `memory_job_content_safety` |
| Memory job MI | AcrPull | ACR | `memory_job_acr` |
| Memory job MI | `Agent` app role (Entra) | Agents app (APIM `/openai`; kill switch global and model kills apply) | `memory_job_agent_role` |
| Doc ingestion MI | Storage Blob Data Reader | Container `hr-docs` only (`st<prefix>docs`) | `doc_ingest_storage_docs` |
| Doc ingestion MI | Search Index Data Contributor | Index `search_index_name` only (upsert, find by `source_blob`, delete; no Search service role) | `doc_ingest_search_index` |
| Doc ingestion MI | `Agent` app role (Entra) | Agents app (APIM `/openai` embeddings; kill switch) | `doc_ingest_agent_role` |
| Agent MIs (×3), MCP MI, memory job MI, doc ingestion MI | Monitoring Metrics Publisher | Application Insights `appi-<prefix>` (local auth disabled: the exporters sign in with these identities; the role covers all telemetry, not only metrics) | `telemetry_publisher["agent-<name>" \| "mcp" \| "memory_job" \| "doc_ingest"]` |
| Agent MIs whose `calls` list `content_safety` (the supervisor today) | Cognitive Services User | Content Safety | `agent_content_safety` |
| Agent MIs (×3) | AcrPull | ACR | `agent_acr` |
| Agent MIs whose `calls` list `openai` (×3) | `Agent` app role (Entra) | Agents app (APIM `/openai`) | `agent_role` |
| Agent MIs (×3, always) | `KillSwitch.Read` app role (Entra) | Agents app (token for the kill switch state, through the platform access gate) | `agent_kill_switch_reader` |
| Supervisor MI | Key Vault Crypto Service Encryption User | `task-token-hr`, `task-token-research` (wrap) | `supervisor_task_token` |
| Each agent MI (×3) | Key Vault Crypto Service Encryption User | Own `task-token-<agent>` key only (unwrap; the supervisor also wraps its inbox tokens with its own). Address unchanged since only specialists had keys, so existing assignments were kept | `specialist_task_token` |
| MCP MI | Search Index Data Reader | Index `search_index_name` (`<search>/indexes/hr-docs`) only | `mcp_search_index` |
| MCP MI | Storage Blob Data Reader | Container `hr-docs` (docs account) only | `mcp_storage_docs` |
| MCP MI | Key Vault Secrets User | Each secret named in `key_vault_secret_policy` (none by default), and `outbound_terms_secret` when set; no vault-wide access | `mcp_kv_secret` |
| MCP MI | Cognitive Services User | Content Safety | `mcp_content_safety` |
| MCP MI | AcrPull | ACR | `mcp_acr` |
| MCP MI | `<prefix> Foundry agent runner` (custom) | Foundry project `web-search` | `mcp_agent_runner` (in `web_search`) |
| MCP MI | `KillSwitch.Read` app role (Entra) | Agents app (token for the kill switch state; not `Agent`, so `/openai` answers 403) | `mcp_kill_switch_reader` |
| Kill-switch job MI (`id-<prefix>-kill-switch`, `kill_switch_automation`) | `KillSwitch.Read` app role (Entra) | Agents app (`--verify` reads the state it engaged) | `kill_switch_job_reader` |
| APIM MI | Cognitive Services OpenAI User | AOAI account (`/openai` policy); the **only** OpenAI role assignment | `apim_aoai` |
| APIM MI | `Gateway` app role (Entra) | Agents app | `apim_gateway` |
| Entra groups (`azure_ad_groups`) | Contributor | Resource group | `env_group` |

Assignments for people and CI identities are in `infra/access`, not here:

| Identity | Role | Scope | `infra/access` address |
|---|---|---|---|
| Users under `ingestion` in `people/app-roles.yaml` | `Agent` app role (Entra) | Agents app (`make ingest_local` embeddings via `/openai`) | `ingestion_user` (`people.tf`) |
| Users under `phoenix` in `people/app-roles.yaml` (with the eval platform) | Phoenix `admin` / `member` / `viewer` app role | Phoenix app | `phoenix` (`people.tf`) |
| Operators (`people/operators.yaml`) | Key Vault Crypto Officer | Key Vault (create task-token keys when applying locally) | `operator["kv_crypto:<id>"]` (was `deployer_kv_crypto`) |
| Operators | Storage Blob Data Contributor | Storage (docs): blob upload by `make ingest_local` | `operator["docs_blob:<id>"]` (was `ingestion_storage`) |
| Operators | Search Service Contributor | Search service: create/update the index | `operator["search_service:<id>"]` (was `ingestion_search_service`) |
| Operators | Search Index Data Contributor | Search service: upload documents | `operator["search_data:<id>"]` (was `ingestion_search_data`) |
| Operators | Storage Blob Data Contributor | Storage (frontend, `$web`) for `make deploy-frontend` | `operator["frontend_blob:<id>"]` (was `deployer_frontend_storage`) |
| Operators (with the eval platform) | Monitoring Metrics Publisher | Application Insights: the eval report of `make eval-*` (signed with `az login`) | `operator["appi_publish:<id>"]` |
| Operators (with the eval platform) | Key Vault Secrets Officer | Key Vault: `make phoenix-ingest-key` writes `phoenix-ingest-key` | `operator["kv_secrets:<id>"]` |
| All users (with the eval platform) | Admin consent for `openid`, `profile`, `email` on Microsoft Graph | Phoenix app's sign-in (who signs in is still decided by the Phoenix role assignments) | `azuread_service_principal_delegated_permission_grant.phoenix_signin` (`people.tf`) |
| Kill-switch job MI, containment playbook, Sentinel | `<prefix> Kill switch writer`, `<prefix> Kill switch job starter`, Microsoft Sentinel Responder, Microsoft Sentinel Automation Contributor | See [kill_switch_automation](#kill_switch_automation--automatic-containment) | `kill_switch_automation.tf` |
| Users in `people/directory-roles.yaml` | Built-in Entra admin roles (allow list) | Tenant | `azuread_directory_role_assignment.people` (`directory_roles.tf`) |
| GitHub deploy / plan / apply (and review) identities | See [Access configuration](#access-configuration) | | `github`, `github_custom`, `github_graph`, `github_deploy_agent` (`github.tf`) |

(The former `chatbot_user`, the `User` role for every agent user, was removed: the agents app no longer requires assignment.)

**Module inputs:** the principal IDs of the agent, MCP and memory job identities (`container_apps`), the doc ingestion identity (`doc_ingest`) and the kill-switch job identity (`kill_switch_automation`); `agent_calls` (validated: only `openai`, `mcp`, `content_safety`; at most 20 agents calling `mcp`) and `agent_user_groups` from `agents.yaml`; `document_groups`, `azure_ad_groups`, `group_name_prefix` (the group naming rule, `group_rules.tf`), `entra_owner_ids` (owners of the groups and service principals: the operators and the CI apply identity, explicit so a CI run never makes itself the only owner), `preauthorize_azure_cli`, `frontend_redirect_uris` and `frontend_public_urls` (Front Door and static website URLs); the resource IDs it assigns roles on (App Insights, OpenAI, Search with `search_index_name` and `memory_index_name`, Key Vault with `key_vault_secret_names`, docs and state storage with the table and container names, ACR, Content Safety, the Service Bus topic, subscriptions and inbox) and `apim_principal_id`. Removed: `apim_gateway_url`, `frontend_storage_id` (never read), and earlier `ingestion_user_ids`, `agent_user_group_members`, `document_group_members`, `github_organization`, `github_repository`, `github_federated_identities`.

**Outputs:** `agents_app_id`, `agents_app_id_uri` (`api://stss-pilot-agents`; hard-coded, not from `name_prefix`), `frontend_app_id`, `agent_access_scope` (`api://stss-pilot-agents/agent_access`), `gateway_app_role`, `task_token_keys`, `task_token_key_names`, `mcp_app_id`, `mcp_app_id_uri`, `mcp_api_scope` (`api://stss-pilot-mcp/tool_access`), `document_group_ids` (JSON), `document_group_sensitivity` (JSON group object ID → sensitivity: the supervisor's `DOCUMENT_GROUP_SENSITIVITY`), `agent_user_group_ids` (map), `group_name_prefix`, `platform_user_group_ids` (list: agent user groups + env groups), `access_targets` (the agents service principal object ID, the `User` and `Agent` role IDs, the three app registration IDs, `group_name_prefix`, and the group IDs by kind: read by `infra/access`; the root adds `log_analytics_id` and `log_analytics_workspace_guid` for the access review). `github_deploy_client_id` was removed.

No agent, MCP or human identity has an Azure OpenAI role, and the agents have no Key Vault secret access (only their task-token keys). APIM's MI no longer holds Search, Key Vault or Storage roles; it holds Monitoring Metrics Publisher on App Insights for its logger (`apim_telemetry_publisher`, in `modules/apim`). Roles defined outside this module: the MCP MI's custom Foundry role (`modules/web_search`), the agents' Key Vault Secrets User on the Phoenix key (`modules/container_apps`), the doc ingestion identity's and the Event Grid topic's storage roles (`modules/doc_ingest`), the turn curator's (`modules/audit_envelope`), the kill-switch job's AcrPull (`modules/kill_switch_automation`), Phoenix's AcrPull and PostgreSQL admin (`modules/phoenix`), and the automatic containment roles (`infra/access/kill_switch_automation.tf`). All of them: [Identities and their rights](#identities-and-their-rights). The kill switch module creates no role assignments: an operator writing the state by hand needs API Management Service Contributor (or higher, e.g. resource-group Owner/Contributor) on `apim-<prefix>`, granted outside Terraform.

**Why each managed-identity role exists:**

- **Service Bus Sender / Receiver:** the supervisor publishes tasks and the specialists publish replies to the one topic; each receives only from its own subscription, so the hr identity cannot read research tasks and vice versa.
- **Content Safety Cognitive Services User:** keyless moderation calls from the agents whose `calls` list `content_safety`, MCP and the memory job (fail closed if the token or call fails).
- **AcrPull:** each app pulls its own image with its own identity (no registry admin user).
- **Supervisor inbox Receiver and table role:** the supervisor alone reads queued user requests and writes their state; the table role is scoped to the one table.
- **Crypto Service Encryption User on task-token keys:** wrap (supervisor, every specialist key and its own) and unwrap (each agent, its own key) of the per-task AES key that seals the MCP token in Service Bus.
- **MCP data roles (index, container, per-secret):** the tools call the services (through the APIM facades, which forward MCP's own token); the roles bound what even a buggy tool could read, on top of the group filters in code.
- **APIM OpenAI User:** the only path to Azure OpenAI. Removing it stops every LLM call.
- **Entra app roles:** `Gateway` proves a request came through APIM; `Agent` opens `/openai`; `KillSwitch.Read` exists only so the services' tokens (every agent, MCP, the kill-switch job) pass the platform access gate on the governance API; `User` is no longer assigned (kept until it is disabled and deleted).

The outbound facades do not change these roles: APIM forwards each caller's own token, so the backend still authorizes that identity, and APIM's managed identity holds no Search, Key Vault, Storage or Content Safety role.

**Identity model:** the three agents share one API registration; MCP has its own so it only accepts tokens minted for it (OBO). Authorization is layered: the APIM platform access gate (who may use `/supervisor` and `/governance`: an app role other than `User`, or an agent user group or env group in the `groups` claim; replaces app assignment), app roles (`Gateway` for APIM → supervisor, `Agent` for `/openai`, `KillSwitch.Read` for the services' state reads), delegation policy (groups → specialists), document ACLs (`group_ids` filters in Search and Storage using the token's groups), `KEY_VAULT_SECRET_POLICY`, and per-identity Azure RBAC scoped to the index, container or secret each tool reads. The kill switch sits across all of them: it can refuse any of these paths regardless of the caller's rights.

**Limitations:**
- No app assignment: assigning a group to an app needs Entra ID P1 and per-user assignment does not scale, so any tenant user gets an agents-app token and the APIM gate (group membership) decides. The named value `platform-user-groups` holds at most 4,096 characters, about 110 groups (precondition in `apim_platform_access.tf`).
- Users in more than 200 groups receive a groups-overage claim instead of a list; they are treated as having no groups (checks fail closed; the platform access gate refuses them).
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

The agent itself (`stss-pilot-web-search`) is a data-plane object, created by the MCP tool on first
use. Outputs `project_endpoint`, `bing_connection_id`, `model_deployment` feed the MCP container's
environment. Queries leave Azure for Bing under the Grounding with Bing Search terms; it is billed
per query.

---

### `waf` — Front Door and Web Application Firewall

| Resource | Name | Notes |
|---|---|---|
| `azurerm_cdn_frontdoor_firewall_policy.waf` | `waf<prefix>` | `Standard_AzureFrontDoor`, enabled, **Prevention** mode, block status 403. No managed rule sets (the Default Rule Set and Bot Manager need Premium), so custom rules only (below) |
| `azurerm_cdn_frontdoor_profile.afd` | `afd-<prefix>` | Standard |
| `azurerm_cdn_frontdoor_endpoint.afd` | `afd-<prefix>` | `https://afd-<prefix>-<hash>.<zone>.azurefd.net` |
| Origin group + origin `apim` | `afd-<prefix>-apim-origin` | APIM gateway host; HEAD `/` probe every 120 s over HTTPS; certificate name check |
| Origin group + origin `web` | `afd-<prefix>-web-origin` | Static website host; same probe |
| Route `default` | `afd-<prefix>-default-route` | `/supervisor/*` → APIM, HTTPS only to origin, HTTP→HTTPS redirect |
| Route `web` | `afd-<prefix>-web-route` | `/*` → static website. The more specific `/supervisor/*` wins, so SPA and API share one origin (no CORS) |
| `azurerm_cdn_frontdoor_security_policy.waf` | `waf-<prefix>-security-policy` | WAF policy on the endpoint for `/*`, plus the domains in `extra_waf_domain_ids` (Phoenix's endpoint `afd-<prefix>-phoenix`, created in `modules/phoenix`: a policy attaches to a profile only once) |
| `azurerm_monitor_diagnostic_setting.frontdoor` | `ds-<prefix>-frontdoor` | `FrontDoorAccessLog`, `FrontDoorWebApplicationFirewallLog`, `AllMetrics` → Log Analytics |

**Custom rules** (lowest priority first; a block ends evaluation):

| Priority | Rule | Matches |
|---|---|---|
| 100 | `BlockScannerPaths` | URI contains `/.env`, `/.git/`, `/.aws/`, `/wp-admin`, `/wp-login`, `/xmlrpc.php`, `/phpmyadmin`, `/cgi-bin/`, `/server-status`, `/actuator` |
| 110 | `BlockScannerAgents` | `User-Agent` contains `sqlmap`, `nikto`, `nmap`, `masscan`, `zgrab`, `nuclei`, `acunetix`, `wpscan`, `dirbuster`, `gobuster` |
| 120 | `BlockPathTraversal` | URI contains `../`, `..\`, `/etc/passwd`, `/etc/shadow`, `/proc/self/`, `win.ini` |
| 130 | `BlockSqlInjection` | Query string contains common SQL injection fragments (`union select`, `' or 1=1`, `xp_cmdshell`, `sleep(`, ...). Bodies are not inspected (Standard) |
| 140 | `BlockXss` | Query string contains `<script`, `javascript:`, `onerror=`, `<iframe`, `document.cookie`, ... |
| 150 | `BlockUnusedMethods` | Any method other than `GET HEAD POST PUT PATCH DELETE OPTIONS` |
| 200 | `RateLimitSupervisorApi` | Chatbot host and URI containing `/supervisor/`: more than `supervisor_rate_limit_per_minute` (module default 600) per client IP per minute |
| 210 | `RateLimitChatbot` | Chatbot host: more than `chatbot_rate_limit_per_minute` (2000) per client IP per minute |
| 220 | `RateLimitPhoenix` | Any other host (Phoenix's endpoint): more than `phoenix_rate_limit_per_minute` (3000) per client IP per minute |

The three rate limits are module variables with defaults, not root variables (generous on purpose: corporate users can share one egress IP).

**Outputs:** `frontdoor_endpoint`, `frontdoor_profile_id`, `frontdoor_profile_guid` (what Front Door sends in `X-Azure-FDID`; Phoenix's edge app accepts only it), `waf_policy_id`.

**Data flow:** Internet → Front Door → WAF → `/supervisor/*` to APIM, everything else to the static website; Phoenix's endpoint → its edge app. The APIM and static-website hostnames are also publicly reachable without the WAF; the supervisor still only accepts requests with APIM's gateway token.

**Limitations:** Standard SKU: no managed rule sets, bot manager, body inspection or private link origins; the custom rules are lightweight stand-ins. As of 2026-10-31 no Front Door access/WAF log rows had arrived in Log Analytics despite traffic; check the diagnostic setting in the portal.

---

### `monitoring` — Observability, alerting and SIEM

**Inputs:** Log Analytics and App Insights IDs and connection string, APIM, ACA environment, AOAI, Search, Content Safety, ACR, Key Vault, both storage accounts, Front Door profile, **Service Bus namespace** (`servicebus_namespace_id`), frontend URL and APIM health URL for web tests, `contact_emails`, **`llm_token_budget_per_hour`**.

| Resource type | Count | Details |
|---|---|---|
| Action group `<prefix>-monitoring-ag` | 1 | Email to `cost_alert_emails[0]`; target of all Azure Monitor alerts |
| Metric alerts | 11 | See table below. `phoenix` adds `alert-<prefix>-phoenix-storage` (PostgreSQL storage ≥ 80%, same action group) |
| Activity log alerts | 3 | `<prefix>-resource-deletion-alert` (APIM `delete` only, despite the description "deleted or modified"), `<prefix>-kv-access-change-alert` (`Microsoft.KeyVault/vaults/write`), `<prefix>-security-policy-alert` (`Microsoft.Cdn/profiles/write`). Kill switch writes (named value updates) are not alerted here; Sentinel's "Kill switch engaged" rule covers them once a service enforces the new state |
| App Insights smart detection rules | 5 | Exception volume, server response time, dependency duration, trace severity ratio, memory leak (all enabled) |
| Log search alerts (`azurerm_monitor_scheduled_query_rules_alert_v2.app`, for_each) | 6 | On app telemetry; see table below |
| Diagnostic settings | 10 | Plus Front Door's in `waf`, 5 in `audit_envelope`, the state account's table and blob services in `core` (`ds-<prefix>-state-tables`, `-state-blobs`: `StorageRead`/`Write`/`Delete`) and the playbook's in `kill_switch_automation` (`WorkflowRuntime`): 19 in all; see table below |
| Sentinel onboarding | 1 | `azurerm_sentinel_log_analytics_workspace_onboarding.sentinel`; its `workspace_id` is the output `sentinel_workspace_id`, which `kill_switch` uses so its rules are created after onboarding |
| Sentinel scheduled analytics rules | 11 | 2 infra rules + 9 app rules (`azurerm_sentinel_alert_rule_scheduled.app`, for_each). `kill_switch` adds 3 and `kill_switch_automation` 2 more (16 total) |
| Saved searches (category "STSS Pilot") | 10 | See below. `kill_switch` adds "Kill switch activity" (same category); `audit_envelope` adds 4 functions (category "STSS Audit") and 1 hunting query |
| Workbook "STSS Pilot Operations Dashboard" | 1 | 9 KQL panels on the workspace |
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
| `<prefix>-app-exceptions` | `AppExceptions` from `stss-pilot.*` | > 10 | 15 min / 5 min | 3 |
| `<prefix>-security-event-spike` | `AppTraces` security events | > 50 | 15 min / 5 min | 3 |

**Diagnostic settings:**

| Resource | Logs | Metrics |
|---|---|---|
| Key Vault | `AuditEvent` | `AllMetrics` |
| Storage (docs), Storage (frontend) | — | `Transaction` (`Capacity` stated as disabled) |
| Storage (task state) table and blob services (`core`, `ds-<prefix>-state-tables`, `ds-<prefix>-state-blobs`) | `StorageRead`, `StorageWrite`, `StorageDelete` | — (`Capacity`, `Transaction` stated as disabled) |
| ACR | `ContainerRegistryRepositoryEvents`, `ContainerRegistryLoginEvents` | `AllMetrics` |
| APIM | `GatewayLogs` | `AllMetrics` |
| AOAI | `Audit` | `AllMetrics` |
| Search | `OperationLogs` | `AllMetrics` |
| Content Safety | `Audit` | `AllMetrics` |
| ACA environment | `ContainerAppConsoleLogs` | `AllMetrics` |
| Service Bus | `OperationalLogs` (no message bodies) | `AllMetrics` |
| Front Door (`waf` module) | `FrontDoorAccessLog`, `FrontDoorWebApplicationFirewallLog` | `AllMetrics` |
| Container apps `ca-<prefix>-supervisor`, `-hr`, `-research`, `-mcp` (`audit_envelope`, `ds-<prefix>-<app>-metrics`) | — | `AllMetrics` (per-app CPU, memory, replicas, restarts → `AzureMetrics`; the environment's setting has environment-level metrics only) |
| AOAI, second setting (`audit_envelope`, `ds-<prefix>-openai-requests`) | `RequestResponse` (per-request log) | — (`AllMetrics` stated as disabled) |
| Playbook `la-<prefix>-kill-switch` (`kill_switch_automation`, `ds-<prefix>-kill-switch-playbook`) | `WorkflowRuntime` | — (`AllMetrics` stated as disabled) |

All settings send to the Log Analytics workspace (`log-<prefix>`). AOAI therefore has two diagnostic settings (Azure allows up to five per resource). Azure returns every metric category of a setting, so a category left out of the configuration showed up as a removal in every plan; the unused ones are now declared with `enabled = false`.

The two availability tests set only `var.tags`: the provider adds the `hidden-link:<App Insights ID>` tag itself from `application_insights_id`, and the explicit one caused a diff on every plan.

The outbound facades are APIs on the same APIM instance, so their traffic is in the APIM metrics, `GatewayLogs` and App Insights requests (operation name = URL) like the other APIs; there are no facade-specific alerts.

**Sentinel analytics rules** (all enabled, trigger when the query returns rows):

| Rule (`<prefix>-...`) | Display name | Severity | Frequency / period | Source and logic | Tactics |
|---|---|---|---|---|---|
| `apim-brute-force` | APIM Brute Force Detection | High | 5 min / 5 min | `AppRequests` APIM `401` > 20 per 5 min | — |
| `waf-blocked-spike` | WAF Blocked Requests Spike | Medium | 5 min / 5 min | `AzureDiagnostics` WAF log > 50 per 5 min | — |
| `task-token-tampering` | STSS: Task token tampering | High | 5 min / 5 min | Any `task_token_invalid` event | CredentialAccess, DefenseEvasion |
| `gateway-bypass` | STSS: Supervisor called around APIM | Medium | 5 min / 15 min | `gateway_bypass` ≥ 3 per IP | DefenseEvasion, InitialAccess |
| `token-rejections` | STSS: Burst of rejected tokens | Medium | 5 min / 15 min | `token_rejected`/`app_token_as_user`/`task_token_rejected` > 10 per IP | CredentialAccess |
| `delegation-denials` | STSS: Repeated delegation denials | Medium | 15 min / 1 h | `delegation_denied` ≥ 5 per caller | PrivilegeEscalation, Discovery |
| `outbound-blocked` | STSS: Query to the web blocked | Medium | 15 min / 1 h | Any `outbound_blocked` (MCP outbound check on `web_search`) or `context_withheld` (supervisor: a rewrite over a specialist's maximum) per caller, with the rules | Exfiltration |
| `harmful-content` | STSS: Repeated harmful content from a user | Medium | 15 min / 1 h | `content_blocked` (input/tool input) ≥ 3 per caller | Execution |
| `rate-limit-abuse` | STSS: Sustained rate limiting of a user | Low | 15 min / 1 h | `rate_limited` > 20 per caller | Impact |
| `secret-access-denied` | STSS: Repeated Key Vault secret access denials | Medium | 15 min / 1 h | `secret_access_denied` ≥ 3 per caller | CredentialAccess, Discovery |
| `openai-unauthorized` | STSS: Unauthorized Azure OpenAI callers | Medium | 5 min / 15 min | APIM `/openai/` `403` > 10 per 5 min | Impact, CredentialAccess |
| `kill-switch-engaged` (`kill_switch`) | STSS: Kill switch engaged | High | 5 min / 10 min | `kill_switch_state_changed` with non-empty `kills`, one row per state version (replicas and services that enforce it) | Impact |
| `kill-switch-fail-closed` (`kill_switch`) | STSS: Kill switch failing closed (state unavailable) | Medium | 5 min / 10 min | `kill_switch_blocked` whose `kill_reason` has "unavailable": a service cannot read the state and refuses all work | Impact |
| `kill-switch-blocked-traffic` (`kill_switch`) | STSS: Calls blocked by the kill switch | Low | 15 min / 15 min | `kill_switch_blocked` ≥ 10 per killed scope and agent (with the enforcement points) | Impact |
| `auto-web-egress` (`kill_switch_automation`) | STSS: Web egress blocked across users (automatic containment) | High | 5 min / 15 min | `outbound_blocked` ≥ `kill_switch_auto_web_egress_min_blocks` (5) from ≥ `kill_switch_auto_web_egress_min_users` (2) callers; its incidents may run the containment playbook | Exfiltration |
| `kill-switch-automation-failed` (`kill_switch_automation`) | STSS: Automatic containment failed | High | 5 min / 15 min | A run of `la-<prefix>-kill-switch` that did not succeed (`AzureDiagnostics` `WorkflowRuntime`) | Impact |

The 9 app rules map entities: **Account** (`AadUserId` ← `CallerOid`) and **IP** (`Address` ← `ClientIp`). The 2 infra rules, the 3 kill switch rules and the 2 automatic containment rules have no entity mapping (and the infra rules no tactics). The kill switch rules read the service events only (`AppTraces` from `stss-pilot.*`, `event_category = security`); refusals by the APIM fragment appear in the "Kill switch activity" saved search (APIM trace `Kill switch blocked ...`).

**Sentinel hunting query** (`audit_envelope`, saved search in category "Hunting Queries", so it shows under Sentinel > Hunting): "STSS: conversation turns with security events, failures or blocked content". Reads `StssTurnEnvelope` and returns turns with `SecurityEventCount`, `ExceptionCount` or `FailedSpanCount` > 0, or `Outcome` in `blocked_input`, `censored_output`, `error`, `incomplete`.

**Saved searches:** Agent Logs, Agent Conversations (redacted), Application Security Events, Token Consumption by Agent, WAF Blocked & Rate Limited Requests, Front Door Traffic Overview, APIM Errors (4xx & 5xx), APIM Slow Requests (>3s), APIM Traffic by API, APIM Auth Failures (401/403). Elsewhere: Kill switch activity (`kill_switch`, union of service events and APIM fragment traces) and the audit envelope functions (`audit_envelope`, below).

**Workbook panels:** requests by app, failed requests by app, LLM tokens by agent, LLM average latency by agent, specialist task outcomes, supervisor results per specialist, security events by type, latest security events, Sentinel incidents.

**Query pack queries:** Agent Performance Summary, Token Consumption by Agent, LLM Latency and Failures, Specialist Task Outcomes, Security Events Summary (app + APIM + WAF), Content Safety Moderation Events, Rate Limiting Events.

The workbook and query-pack queries have stable GUID names (`uuidv5`); previously they used `uuid()` and were recreated on every apply. The first apply after that change replaced them once. Front Door/WAF queries use `column_ifexists()` so they run before the first Front Door row arrives (Log Analytics creates `AzureDiagnostics` columns on first data).

**Application telemetry contract** (`backend/shared/stss_shared/telemetry.py`; keep names in sync with this module):

| Signal | Table | Content |
|---|---|---|
| Traces | `AppRequests`, `AppDependencies` | FastAPI and HTTPX calls, custom spans; one trace across supervisor → Service Bus → specialist → MCP |
| Logs | `AppTraces` | App logs (INFO+; Azure SDK and httpx at WARNING). `Properties.event_category` = `conversation` (redacted prompt/answer) or `security` |
| Metrics | `AppMetrics` | `llm.tokens.total`, `llm.tokens.prompt`, `llm.tokens.completion`, `llm.request.duration`, `agent.tasks`, `agent.task.duration`, `agent.fanout.results`, `security.events` |

- `AppRoleName` is `stss-pilot.<service>` (e.g. `stss-pilot.supervisor`, `stss-pilot.specialist-hr`, `stss-pilot.mcp-server`); APIM is `apim-<prefix> <region>`.
- Security events (`Properties.event_type`): `token_rejected`, `gateway_bypass`, `app_token_as_user`, `delegation_denied`, `task_token_invalid`, `task_token_rejected`, `content_blocked`, `rate_limited`, `secret_access_denied`, and from the kill switch `kill_switch_state_changed` (`version`, `kills`, `incident_ids`) and `kill_switch_blocked` (`scope`, `target`, `enforcement_point`, `kill_reason`), with `reason`, `caller_oid`, `client_ip`, `agent` and event details.
- Turn events (`Properties.event_category = turn`, `event_type` `turn_started` / `turn_completed`, with `turn_id`, `conversation_id`, `outcome`, `duration_ms`): the anchor of the audit envelope and of `StssTurnTimeline`.
- Prompts and answers are logged only after `stss_shared.redaction.redact()` (tokens/JWTs, emails, SSNs, card and phone numbers masked; truncated to 8000 characters). Names and free-text personal details are not detected, so anyone with Log Analytics or Sentinel read access may still see them.

**Outputs:** `action_group_id`, `sentinel_workspace_id` (the workspace ID, available only after Sentinel onboarding), `workbook_id`, `dashboard_id`, `query_pack_id`.

---

### `cost` — Budget

| Resource | Notes |
|---|---|
| `azurerm_consumption_budget_resource_group.monthly` (`<prefix>-monthly-budget`) | Resource-group budget of `monthly_budget_amount` USD (default 500), monthly grain, `start_date = 2026-12-01T00:00:00Z`. Emails `cost_alert_emails` when actual cost is > 80% and ≥ 100% |

**Output:** `budget_id`. No separate action group (emails are set on the notifications). The start date is hard-coded; it must be the first of a month and not in the past when the budget is created.

---

### `kill_switch` — Kill switch (APIM side and detection)

**Purpose:** one switch, held in APIM, that stops the whole system (`global`), one agent (`agent`: `supervisor`, `hr`, `research`, `mcp`, and `phoenix` when its LLM features are on), one path (`route`: `<source>:<target>`, e.g. `supervisor:hr`, `*:web_search`) or one model deployment (`model`). APIM enforces it inline on every request (no propagation delay); the services enforce it in-process from a cached copy. The CLI (`python -m stss_kill_switch`), the in-service enforcer, the agent manifest and the scope rules are in [`backend/kill_switch/README.md`](../backend/kill_switch/README.md).

**Inputs:** `name_prefix`, `resource_group_name`, `apim_name`, `apim_id`, `apim_gateway_url` (from `apim`), `sentinel_workspace_id` (from `monitoring`), `platform_access_fragment` (root: the `stss-platform-access` fragment name, included by both governance policies), `agent_client_ids` (root: `container_apps.agent_identity_client_ids` merged with `{ mcp = mcp_identity_client_id }` and, with `phoenix_llm_enabled`, `{ phoenix = <Phoenix MI client ID> }`).

| Resource | Name | Notes |
|---|---|---|
| `azurerm_api_management_named_value.state` | `kill-switch-state` | Base64 of the state JSON `{version, updated_at, kills[]}`; each kill has `scope`, `target` (plus `reason`, `incident_id`, `engaged_by`, `engaged_at` written by the CLI). Terraform creates it empty (`{"version": 0, "updated_at": "", "kills": []}`) and then **ignores `value`** (`lifecycle.ignore_changes`), so `terraform apply` never releases an engaged kill. Not secret |
| `azurerm_api_management_named_value.agent_ids` | `kill-switch-agent-ids` | `"<MI client ID>=<agent_id>;..."` for supervisor, hr, research, mcp (and phoenix with `phoenix_llm_enabled`). Managed by Terraform (updated when an identity is recreated). Lets the fragment name the agent behind an `/openai` token |
| `azurerm_api_management_policy_fragment.kill_switch` | `stss-kill-switch` | `policies/kill_switch_fragment.xml`, XML format, depends on both named values. Included by `aoai.xml` (twice), `agent.xml` (once) and `passthrough.xml` (twice, on each outbound facade) |
| `azurerm_api_management_api.governance` + operation `get-kill-switch` + policy + release `release-governance-<prefix>` | API `governance`, display name "STSS Governance", path `governance` | HTTPS only, `subscription_required = false`, no `service_url` (the policy answers itself). Operations: `GET /kill-switch` (API policy `policies/governance.xml`, rendered with `templatefile()`: `platform_access_fragment`), and `GET /agents` (operation `get-agents`) |
| `azurerm_api_management_api_operation_policy.agents` | Operation policy of `GET /governance/agents` | `templatefile("policies/governance_agents.xml", { registry_b64, platform_access_fragment })`: the registry as `agent_catalog` (root `local.agent_catalog` from `agents.yaml`: kind, display name, description, owner, labels, user group; no router hints) embedded as base64, merged at request time with `kill-switch-state`. Each agent gets `status` (`blocked`: global or agent kill; `restricted`: a route kill with the agent on either side; `active`), and its matching kills (scope, target, reason, incident ID, time; no `engaged_by`); `kill_switch` summarizes version, global and killed models. No `<base />` in inbound, because the API policy answers every request with the kill switch state; it validates the same token itself (`validate-jwt` into `jwt`, then the platform access gate). No kill switch fragment. Changes to the registry need an apply; the status is live |
| `azurerm_sentinel_alert_rule_scheduled.kill_switch` (for_each `engaged`, `fail_closed`, `blocked_traffic`) | `<prefix>-kill-switch-engaged`, `-fail-closed`, `-blocked-traffic` | See the [Sentinel table](#monitoring--observability-alerting-and-siem) |
| `azurerm_log_analytics_saved_search.kill_switch` | `<prefix>-kill-switch-activity` ("Kill switch activity", category "STSS Pilot") | Union of the services' `kill_switch_*` events and APIM's `Kill switch blocked ...` traces, newest first |

**What the fragment does** (variables set by the including policy: `ksAgent`, `ksModel`, `ksRoute`; all optional):

1. If `ksAgent` is empty and a validated token is in `jwt`, take its `azp` (else `appid`) and look it up in `{{kill-switch-agent-ids}}`.
2. Decode `{{kill-switch-state}}` (base64 → JSON). A decode/parse failure throws: APIM fails the request (fail closed).
3. Walk `kills`: `global` matches at once; `agent` and `model` match by equality; `route` `s:t` matches `S:T` when `s` is `*` or `S`, and `t` is `*` or `T`. Same rules as `KillState.find()` in `backend/kill_switch/stss_kill_switch/state.py`; keep the two identical.
4. On a match: trace to Application Insights and `return-response` 503 (see [apim](#apim--api-management-governance-gateway)).

Only `passthrough.xml` sets `ksRoute`, to `*:<facade>` (`*:keyvault`, `*:mcp`, ...), so a route kill whose target is a facade name is refused in APIM for every caller. The agent manifest lists every facade (`facades`; `mcp` as an agent), so the CLI engages `route '*:keyvault'`, `*:content-safety`, `*:tables`, `*:feedback-blob`, `*:blob`, `*:search`, `*:foundry` and `*:mcp`, refuses a facade route with any other source (APIM would never match it), and `verify` probes `GET /<facade>/` anonymously (503 when killed). `backend/tests/kill_switch/test_manifest.py` fails if a facade is added to `outbound_apis` without a manifest entry. Other route kills (`supervisor:hr`, `*:web_search`, ...) are enforced by the services (fan-out, specialist worker, MCP client, MCP `tools/call`), not by APIM. On `/mcp` the post-authentication check finds no agent (the token's `azp` is the agents app, not a managed identity), so an `agent` kill of `hr` or `research` is enforced by the services there.

**`governance.xml`, in order:** `<base />` → `validate-jwt` (tenant v2 metadata; audiences `api://stss-pilot-agents` and `{{agents-app-client-id}}`; token kept in `jwt`; no role check: the state names scopes and incidents, nothing secret) → `include-fragment stss-platform-access` (the agents app does not require assignment, so not every tenant user may read it: the services pass with their app roles, operators and users as members of an agent user group or env group; else 403) → `return-response` 200 with `Content-Type: application/json`, `Cache-Control: no-store` and the decoded state as the body. It deliberately does **not** include the fragment: the state must stay readable while everything is killed, or the services could never see a release.

**How state changes flow:** the operator runs the CLI (`az login`; needs API Management Service Contributor on `apim-<prefix>`), which PATCHes the named value through ARM with `If-Match` (ETag concurrency). APIM evaluates the new value on the next request. Each service polls `KILL_SWITCH_STATE_URL` every `KILL_SWITCH_REFRESH_SECONDS` (default 5 s) with its MI token; if it cannot read the state for `KILL_SWITCH_MAX_STALE_SECONDS` (default 60 s), or never could, it behaves as if a global kill were engaged. `make kill-switch-status` shows the engaged kills.

**Inputs (registry):** `agent_catalog` (root `local.agent_catalog`).

**Outputs:** `fragment_name` (`stss-kill-switch`; used by `apim` for `aoai.xml` and by the root for `agent.xml` and `passthrough.xml`), `state_named_value_id` (the scope of the kill switch writer role in `infra/access`, through `access_targets.kill_switch_automation`), `state_url` (`<gateway>/governance/kill-switch`; the root builds the same string for `KILL_SWITCH_STATE_URL` instead of using this output).

> The header comment in `modules/kill_switch/main.tf` says the fragment is included by "tool API policies": the old tool APIs are gone, but the outbound facades (`passthrough.xml`) include it now, so `/supervisor`, `/openai` and the eight facades do.

---

### `kill_switch_automation` — Automatic containment

**Purpose:** engage one pre-approved kill without an operator at the keyboard, when Sentinel sees a component (not one user) misbehave: today `route *:web_search` when the MCP outbound check blocks web queries from several users within 15 minutes. The job runs the same CLI as operators (`python -m stss_kill_switch engage ... --verify`): manifest validation, ETag concurrency and versioning are not re-implemented. Flow diagram: [Automatic containment flow](#automatic-containment-flow); the CLI's automation mode is in [`backend/kill_switch/README.md`](../backend/kill_switch/README.md#automatic-containment).

**Inputs:** `name_prefix`, `location`, `resource_group_name`, `subscription_id`, `tags`, `aca_environment_id` (`container_apps`), `acr_id`, `acr_login_server` (`core`), `image` (`kill_switch_job_image`), `apim_name`, `apim_gateway_url` (`apim`), `sentinel_workspace_id` (`monitoring`), `enabled` (`kill_switch_automation_enabled`), `web_egress_min_blocks`, `web_egress_min_users`, `max_automatic_kills_per_hour`, `approval_required`, `approvers`, `approval_timeout` (the `kill_switch_*` root variables).

| Resource | Name | Notes |
|---|---|---|
| `azurerm_sentinel_alert_rule_scheduled.web_egress` | `<prefix>-auto-web-egress` | "STSS: Web egress blocked across users (automatic containment)": `outbound_blocked` events, at least `web_egress_min_blocks` from `web_egress_min_users` distinct callers in 15 minutes (every 5 minutes); custom details `Tool`, `Blocks`, `Users` |
| `azurerm_user_assigned_identity.job` + `azurerm_role_assignment.job_pull` | `id-<prefix>-kill-switch` | The job's identity; AcrPull here, `KillSwitch.Read` in `modules/identity` (`kill_switch_job_reader`), the state write in `infra/access` |
| `azurerm_container_app_job.kill_switch` | `caj-<prefix>-kill-switch` | Manual trigger, parallelism 1, 0.25 vCPU / 0.5 GiB, 600 s timeout, **no retry** (a failed engage is decided by a person). Command `python -m stss_kill_switch`, default args `status` (the playbook overrides them per execution). Env: `AZURE_CLIENT_ID`, `AZURE_SUBSCRIPTION_ID`, `RESOURCE_GROUP`, `APIM_NAME`, `APIM_BASE_URL`, `KILL_SWITCH_TOKEN_SCOPE`, `KILL_SWITCH_AUTOMATION_ALLOWED` (the kills of `kill_map`: `route:*:web_search`), `KILL_SWITCH_AUTOMATION_MAX_PER_HOUR`. Image ignored after creation (`deploy.yml` / `make rollout` set it). No ingress |
| `azapi_resource.sentinel_connection` | `con-<prefix>-sentinel` | Logic Apps API connection to Microsoft Sentinel, authenticated with the playbook's managed identity (no stored credential) |
| `azapi_resource.office365_connection` | `con-<prefix>-office365` | Office 365 Outlook connection for the approval email. No managed identity option: an operator authorizes it once in the portal with the sending mailbox; unauthorized or expired, approval fails and nothing is engaged |
| `azapi_resource.playbook` | `la-<prefix>-kill-switch` | Logic App (Consumption), system identity. Trigger: Sentinel incident. Maps the incident's analytics rule through `killMap` to one kill, emails `approvers` (Approve / Reject, `approval_timeout`; only listed approvers' answers count) when `approval_required`, starts the job through ARM with its managed identity, waits for it, and comments on the incident |
| `azurerm_sentinel_automation_rule.containment` (count: `enabled`) | "STSS: Automatic containment (kill switch)" (GUID name, stable per prefix) | Runs the playbook for incidents of the rules in `kill_map`. Precondition: `approvers` not empty while `approval_required` |
| `azurerm_monitor_diagnostic_setting.playbook` | `ds-<prefix>-kill-switch-playbook` | `WorkflowRuntime` → the Sentinel workspace |
| `azurerm_sentinel_alert_rule_scheduled.containment_failed` | `<prefix>-kill-switch-automation-failed` | "STSS: Automatic containment failed": a playbook run that did not succeed (no approval in time, approval email failed, unknown approver, job failed, timed out or never started) |

**Roles in `infra/access/kill_switch_automation.tf`** (an operator grants them, never CI: whoever holds them can switch the platform off; skipped until the platform state has `access_targets.kill_switch_automation`):

| Identity | Role | Scope |
|---|---|---|
| Kill-switch job MI | `<prefix> Kill switch writer` (custom: `namedValues/read`, `write`, `listValue/action`) | The named value `kill-switch-state` only (not API Management Service Contributor) |
| Playbook MI | `<prefix> Kill switch job starter` (custom: `jobs/read`, `jobs/start/action`, `jobs/executions/read`) | The job only (cannot change its image, identity or allowlist) |
| Playbook MI | Microsoft Sentinel Responder | The Sentinel workspace (read and comment on the incident) |
| Azure Security Insights (Sentinel's service principal, app ID `98785600-...`) | Microsoft Sentinel Automation Contributor | The resource group (lets the automation rule run the playbook) |

**Outputs:** `job_id`, `job_name` (root output `kill_switch_job_name`), `job_principal_id`, `playbook_id`, `playbook_principal_id`, `detection_rule_id`. The root puts the job, its identity, the playbook identity, the named value and the Sentinel workspace into `access_targets.kill_switch_automation`.

**Rollout, three steps:** apply (resources; the automation rule stays off), then `make access-apply` (the roles) and authorize `con-<prefix>-office365` in the portal, then set `kill_switch_automation_enabled = true` (and `kill_switch_approvers`) and apply again. Dev sets `kill_switch_automation_enabled = true` and one approver.

---

### `audit_envelope` — Unified Audit Envelope

**Purpose:** one stored record per conversation turn, assembled from every table that saw it (App Insights requests, dependencies, traces, exceptions and metrics; APIM request records; container console lines; platform logs and metrics of Key Vault, Search, OpenAI, Service Bus, the container apps; Front Door access logs). Correlation is **exact** for the turn's trace (`OperationId`) and console lines tagged `[turn=<id> ...]`, and **by time window** (turn start − 1 min to end + 1 min) for platform logs and metrics, which concurrent turns share. The application side and the envelope schema are in [`backend/audit_envelope/README.md`](../backend/audit_envelope/README.md).

**Inputs:** `name_prefix`, `location`, `resource_group_name`, `subscription_id`, `tags`; from `core`: `log_analytics_id`, `log_analytics_workspace_guid`, `acr_id`, `acr_login_server`, `state_storage_id`, `state_table_endpoint`, `state_blob_endpoint`, `feedback_table_name`, `feedback_container_name`, `key_vault_id`, `key_vault_uri`; `aca_environment_id` (from `container_apps`), `openai_account_id` (from `ai`), `container_apps` (root: the supervisor, specialists and tools of `agents.yaml`, so `supervisor`, `hr`, `research`, `mcp`: the apps that get a metrics diagnostic setting), and for Phoenix `phoenix_url` (internal), `phoenix_public_url`, `phoenix_api_key_secret` (all empty without Phoenix). Module variables with defaults, not exposed as root variables:

| Variable | Default | Meaning |
|---|---|---|
| `curator_image` | `crstsspilot.azurecr.io/audit/turn-curator:latest` | Curator image (`make acr-build` builds it from `backend/audit_envelope/curator`) |
| `curator_schedule` | `*/10 * * * *` | Cron (UTC) of the curator job |
| `curator_lag_minutes` | `15` | A turn is curated only this long after it ended (platform logs and metrics arrive last) → `LAG_MINUTES` |
| `curator_catchup_minutes` | `120` | Window each run covers; turns already stored are skipped, so missed runs inside it are caught up → `CATCHUP_MINUTES` |
| `envelope_retention_days` | `90` | Interactive retention of `StssTurnEnvelope_CL` |
| `envelope_total_retention_days` | `365` | Total retention, including long-term retention |

| Resource | Name | Notes |
|---|---|---|
| `azapi_resource.envelope_table` | `StssTurnEnvelope_CL` | Custom table (`Microsoft.OperationalInsights/workspaces/tables@2022-10-01`) with 39 typed columns (`TimeGenerated` = turn end, `TurnId`, `ConversationId`, `TraceId`, `CallerOid`, `Outcome`, token counts, redacted prompt/answer, `Spans`, `GatewayCalls`, `PlatformLogs`, `CuratedAt`, ...); retention from the variables above. In the Sentinel workspace, so Sentinel reads it in place |
| `azurerm_monitor_data_collection_endpoint.envelope` | `dce-<prefix>-audit` | Logs Ingestion API endpoint for the curator |
| `azurerm_monitor_data_collection_rule.envelope` | `dcr-<prefix>-turn-envelope` | Stream `Custom-StssTurnEnvelope_CL` (same columns), `transform_kql = "source"` (no transformation), destination the workspace, output stream into the table |
| `azurerm_log_analytics_saved_search.turn_envelopes` | function `StssTurnEnvelopes(start:datetime, end:datetime)` | `kql/turn_envelopes.kql`: assembles one envelope per turn that **ended** in `[start, end)`; a turn that started but never completed is reported once its 10-minute lookback passed, with `Outcome = incomplete`. The curator runs it |
| `azurerm_log_analytics_saved_search.turn_envelope` | function `StssTurnEnvelope` | `kql/turn_envelope_latest.kql`: the stored rows, latest curation per `TurnId` (`arg_max(CuratedAt, *)`: a turn may be written twice when ingestion lags) |
| `azurerm_log_analytics_saved_search.turn_timeline` | function `StssTurnTimeline(turn_id:string, lookback:timespan = 1d)` | `kql/turn_timeline.kql`: live drill-down for one turn straight from the source tables (requests, dependencies, logs, exceptions, tagged console lines) in time order; no curator lag, exact correlation only. The turn ID is the `X-Turn-Id` response header |
| `azurerm_log_analytics_saved_search.recent_turns` | function `StssRecentTurns(caller_oid:string, lookback:timespan = 3h)` | `kql/turn_recent.kql`: recent turns, newest first, each with its redacted prompt (the entry agent's `Task from` log, same `OperationId` as `turn_started`), outcome and duration (`turn_completed`, empty while running) and trace ID; live from `AppTraces`. Finds a turn ID by what was asked, since the chatbot does not show it. `caller_oid = ""` lists every caller |
| `azurerm_log_analytics_saved_search.hunt_flagged_turns` | `<prefix>-hunt-flagged-turns` | Sentinel hunting query (category "Hunting Queries"), see [monitoring](#monitoring--observability-alerting-and-siem) |
| `azurerm_user_assigned_identity.curator` | `id-<prefix>-turn-curator` | The curator's identity |
| `azurerm_container_app_job.curator` | `caj-<prefix>-turn-curator` | Scheduled job in `cae-<prefix>` (`workload_profile_name = "Consumption"`, as Azure reports it): parallelism 1, one completion, 0.25 vCPU / 0.5 GiB, 600 s timeout, 1 retry; image pulled from `acr_login_server` with the curator identity. Env: `AZURE_CLIENT_ID`, `LOG_ANALYTICS_WORKSPACE_ID` (workspace GUID), `LOGS_INGESTION_ENDPOINT`, `DCR_IMMUTABLE_ID`, `DCR_STREAM_NAME`, `LAG_MINUTES`, `CATCHUP_MINUTES`, `FEEDBACK_TABLE_ENDPOINT`, `FEEDBACK_BLOB_ENDPOINT` (the state account's own endpoints: the curator is not an agent and does not use APIM), `FEEDBACK_TABLE`, `FEEDBACK_CONTAINER`, and with the Phoenix export `PHOENIX_URL`, `PHOENIX_PUBLIC_URL`, `PHOENIX_API_KEY` (secret `phoenix-api-key`, a Key Vault reference read with the curator identity). Created after its role assignments and the `StssTurnEnvelopes` function, so the first run can pull, query and ingest. Image ignored after creation |
| `azurerm_monitor_diagnostic_setting.container_app` (for_each `container_apps`) | `ds-<prefix>-<app>-metrics` | Per-app `AllMetrics` → `AzureMetrics`. Targets the apps by ID built from their names, hence the root's `depends_on = [module.container_apps]` |
| `azurerm_monitor_diagnostic_setting.openai_requests` | `ds-<prefix>-openai-requests` | AOAI `RequestResponse` log (the `monitoring` setting exports `Audit` only); `AllMetrics` declared disabled so plans stay clean |

**Curator roles:**

| Identity | Role | Scope | Terraform address | Why |
|---|---|---|---|---|
| Curator MI | Log Analytics Reader | Workspace `log-<prefix>` | `curator_query` | Run `StssTurnEnvelopes` and read which turns are already stored |
| Curator MI | Monitoring Metrics Publisher | DCR `dcr-<prefix>-turn-envelope` only | `curator_ingest` | Post rows through the Logs Ingestion API (the role name is Azure's; it covers logs ingestion through a DCR) |
| Curator MI | AcrPull | ACR | `curator_pull` | Pull `audit/turn-curator` |
| Curator MI | Storage Table Data Contributor | Table `feedback` only (`st<prefix>state`) | `curator_feedback_table` | Find rated turns still waiting for their envelope; mark them `complete` / `missing` |
| Curator MI | Storage Blob Data Contributor | Container `feedback` only (`st<prefix>state`) | `curator_feedback_container` | Write each rated turn's envelope (`<oid>/<turn>.trace.json`) |
| Curator MI (count: Phoenix export) | Key Vault Secrets User | Secret `phoenix-ingest-key` only | `curator_phoenix_key` | Copy ratings to Phoenix |

**Data flow:** services log turn events and tag telemetry with the turn ID → App Insights / Log Analytics → every 10 minutes the curator queries `StssTurnEnvelopes` for turns that ended in `[now − LAG − CATCHUP, now − LAG)` (15 to 135 minutes ago by default), skips turns already stored, trims list columns that would exceed the Log Analytics column size limit (recorded in `TruncatedColumns`), and posts the rest to `dce-<prefix>-audit` with the DCR's immutable ID → `StssTurnEnvelope_CL`. Then it copies the stored envelopes of rated turns (answer ratings with `trace_status = pending` in the `feedback` table) to `<oid>/<turn>.trace.json` in the `feedback` container. A turn becomes visible in `StssTurnEnvelope` about 15–30 minutes after it ends; use `StssTurnTimeline` for anything newer.

**Outputs:** `table_name`, `logs_ingestion_endpoint`, `dcr_immutable_id`, `curator_job_name`, `curator_identity_client_id` (not exported by the root module; read one with `echo 'module.audit_envelope.dcr_immutable_id' | terraform -chdir=infra console -var=subscription_id=... -var=tenant_id=...`, or in the portal). Backfill beyond the catch-up window (up to 2 days back) is a manual `curator.py --start ... --end ...` run, see the backend README.

The KQL functions `StssRecentTurns`, `StssTurnTimeline` and `StssTurnEnvelope` add
`PhoenixTraceUrl` (the turn's trace in Phoenix) when Phoenix is deployed. With
`phoenix_export_enabled`, the curator also copies ratings to Phoenix. It reads the
Key Vault secret `phoenix-ingest-key` with its identity (Key Vault Secrets User on
that secret only).

---

### `phoenix` — Eval platform (Arize Phoenix)

Deployed when `phoenix_enabled` is set (`count`). It contains:

- **Container app** `ca-<prefix>-phoenix`: one replica, on port 6006, from the image
  `eval/phoenix` (pinned Phoenix, rolled out by `deploy.yml` with `phoenix`, which CD sets only
  when `backend/eval/phoenix/` changed, or by `make phoenix-rollout`; not by `make rollout`).
  - Ingress is internal only: the agents' exporter and the curator call it inside the
    environment (`internal_url`).
- **Front Door** (in the `waf` module's profile, under the same WAF policy as the chatbot):
  endpoint `afd-<prefix>-phoenix` → container app `ca-<prefix>-phoenix-edge`, nginx from the same
  image (`backend/eval/phoenix/edge/`), which forwards to Phoenix's internal ingress.
  - The edge app answers only requests whose `X-Azure-FDID` is this profile's ID (Front Door
    sets it and overwrites what a client sent); anything else gets 403. Its own address is
    public but useless without Front Door.
  - `terraform output phoenix_url` is the Front Door URL: `PHOENIX_ROOT_URL`, the sign-in
    redirect URI, the workbook link and the `PhoenixTraceUrl` links all use it. People open it
    from any network; only users with a Phoenix role sign in.
  - The WAF policy is Front Door Standard: no managed rule sets (they need Premium); the
    signature rules and the per-IP `RateLimitPhoenix` rule apply (see [waf](#waf--front-door-and-web-application-firewall)).
  - Origin group `afd-<prefix>-phoenix-origin` probes `HEAD /edge-healthz`; route
    `afd-<prefix>-phoenix-route` sends `/*` (no caching). The edge app runs 1–2 replicas.
  - Sign-in is Entra ID only, through app registration `<prefix>-phoenix` (single tenant, Web
    redirect URI `<phoenix_url>/oauth2/entra/tokens`, Graph `openid`, `profile`, `email`) with
    app roles `Phoenix.Admin`, `Phoenix.Member` and `Phoenix.Viewer`. Its service principal
    requires assignment (unlike the agents app), so unassigned users get `AADSTS50105`. People
    are assigned in `infra/access` (`phoenix` in `env/<stage>/people/app-roles.yaml`), which
    also grants the admin consent for the three Graph scopes; the role is enforced strictly.
  - There is no client secret: the `entra-assertion` sidecar writes the token of Phoenix's
    identity `id-<prefix>-phoenix` for the app's federated credential (`<prefix>-phoenix-mi`).
    The same identity pulls the image (AcrPull) and is the PostgreSQL Entra admin.
  - `PHOENIX_SECRET` and `PHOENIX_ADMIN_SECRET` come from `random_password`, as container app
    secrets.
  - LLM features (`phoenix_llm_enabled`, on in dev): the playground (`PHOENIX_ALLOWED_PROVIDERS=AZURE_OPENAI`),
    the assistant and LLM evaluators call Azure OpenAI through APIM `/openai`
    (`AZURE_OPENAI_ENDPOINT` = the gateway). There is no key: Phoenix gets a token from its
    managed identity, and APIM accepts it for two deployments only: `gpt-6-luna-eval`
    (`aoai_phoenix_deployment`, the default) and `gpt-5-mini-eval` (`aoai_eval_deployment`).
    APIM falls back from the first to the second when it is killed or answers 429 / 5xx
    (response header `X-STSS-Model-Fallback`). Phoenix keeps the model choice per browser:
    pick Azure OpenAI with `gpt-6-luna-eval` (`backend/eval/README.md`, Phoenix's model). Kill switch agent `phoenix` stops it.
    Every Admin and Member can spend tokens on it; only the deployment quota and the token
    budget alert limit them.
  - Disabled: the assistant's web, shell and GitHub tools, and MCP code mode; sandboxes, the
    OAuth authorization server and telemetry. Without `phoenix_llm_enabled`, also the
    playground and the assistant.
- **PostgreSQL flexible server** `psql-<prefix>-phoenix` (v16, `phoenix_postgres_sku`): Entra
  auth only (Phoenix's managed identity is its admin), no public access (private endpoint
  `pe-<prefix>-psql-phoenix` in `snet-<prefix>-pe`, plus the zone
  `privatelink.postgres.database.azure.com` linked to the VNet), storage auto-grow, 35-day backups. The server can
  run in another region than the rest (`phoenix_postgres_location`, `eastus2` in dev, where the
  subscription may not create flexible servers in `eastus`); its private endpoint stays in the VNet.
  `prevent_destroy` is set on the server and its database, because traces are kept forever
  (`PHOENIX_DEFAULT_RETENTION_POLICY_DAYS=0`).
- **Alert** `alert-<prefix>-phoenix-storage` at 80% storage use, sent to the monitoring action
  group.
- **Workbook** "STSS agent evals": experiment scores over time, the latest experiment per dataset
  with its gates, online eval scores and user ratings. It reads AppTraces
  `event_category = eval | feedback`.

The agents' export key is a Phoenix system API key that Phoenix mints itself
(`make phoenix-ingest-key`), stored in Key Vault as `phoenix-ingest-key`. With
`phoenix_export_enabled`, `container_apps` and `audit_envelope` reference it with each app's
identity, and grant Key Vault Secrets User on that secret only.

**Inputs:** from `container_apps` the environment ID and default domain, from `core` the ACR and
the workspace, from `network` the VNet and the private endpoint subnet, from `monitoring` the
action group, from `waf` the profile ID and GUID, `llm_endpoint` (the APIM gateway with
`phoenix_llm_enabled`, else empty), `entra_owner_ids`, `image` (`phoenix_image`),
`postgres_sku`, `postgres_location`.

**Module outputs:** `url` (Front Door), `internal_url`, `app_name`, `edge_app_name`,
`frontdoor_endpoint_id` (put under the WAF policy by `waf`), `principal_id` (allowed by
`aoai.xml`), `client_id` (kill switch agent `phoenix`), `postgres_server_name`, `workbook_id`,
`access_targets` (service principal, app role IDs, app registration).

**Outputs (root):** `phoenix_url`, `phoenix_app_name`, `phoenix_project_name`, `key_vault_name`,
`app_insights_connection_string` (sensitive, used by the eval runner), and
`access_targets.phoenix`.

---

### `api_center` — Agent catalog

Deployed when `api_center_enabled` is set (`count`; on in dev). Registers every agent of `agents.yaml` in Azure API Center: a **copy** written on apply, for people browsing the catalog; `agents.yaml` stays the source of truth, and nothing on the request path reads API Center. The live status is `GET /governance/agents`, which every entry links to. Needs `az provider register -n Microsoft.ApiCenter` once per subscription. All `azapi`, API version `2024-03-01`.

| Resource | Name | Notes |
|---|---|---|
| `azapi_resource.service` | `apic-<prefix>` | Free plan (the default for a new service on `2024-03-01`, which has no SKU): up to 200 assets, no SLA |
| `azapi_resource.metadata` (for_each) | `agent-kind`, `owner`, `sensitivity-default`, `sensitivity-max`, `egress`, `agent-group`, `user-group` | Custom metadata schemas, assigned to APIs, optional; fixed choices as `oneOf` / `const` (API Center rejects `enum`) |
| `azapi_resource.agent` (for_each agent) | `agent-<name>` in workspace `default` | Kind `rest` (the Agent asset type exists only in the portal; ARM up to `2024-06-01-preview` and `az apic` have no agent kind). Title = display name, summary = description, contact = owner, custom properties from `kind`, `owner`, `labels` and `user_group`, external documentation link "Live status (kill switch)" to `<gateway>/governance/agents` |
| `azapi_resource.agent_version` (for_each agent) | `version-1` (title `v1`) | Lifecycle stage `api_center_lifecycle_stage` (validated against API Center's stages) |

**Inputs:** `name_prefix`, `location`, `resource_group_id`, `tags`, `agents` (the decoded `agents.yaml`), `governance_agents_url` (root: `<gateway>/governance/agents`), `lifecycle_stage`. **Outputs:** `service_name`, `service_id` (not read by the root).

---

## Root resources (APIM facades)

### Supervisor API (`main.tf`)

Created after `container_apps`, because the backend URL needs the ACA environment's default domain:

| Resource | Notes |
|---|---|
| `azurerm_api_management_api.agent_facade` (for_each `supervisor`) | Display name "STSS Supervisor", path `supervisor`, HTTPS, **`subscription_required = false`**, `service_url = https://ca-<prefix>-supervisor.<aca domain>` |
| `azurerm_api_management_api_operation.agent_facade_catch_all` | `/*` per verb: `GET POST PUT PATCH DELETE` (5 operations, `catch-all-<verb>`; no `HEAD`, unlike `/openai`) |
| `azurerm_api_management_api_policy.agent_facade` | `modules/apim/policies/agent.xml`, rendered with `templatefile()` (`kill_switch_fragment = module.kill_switch.fragment_name`, `platform_access_fragment = azurerm_api_management_policy_fragment.platform_access.name`); `depends_on = [module.apim]` for its named values. Step order in [apim](#apim--api-management-governance-gateway) |
| `azurerm_api_management_api_release.agent_facade` | `release-supervisor-<prefix>`: makes the API online |

Only the supervisor is exposed to users, and it only accepts and queues requests (POST `/a2a/tasks` → 202) and serves their status (GET `/a2a/tasks/{id}`): every agent receives its work from Service Bus. The specialists have no HTTP task endpoint.

### Platform access gate (`apim_platform_access.tf`)

The agents app does not require assignment (`modules/identity`), so APIM decides who may use the APIs that accept an agents-app token:

| Resource | Notes |
|---|---|
| `azurerm_api_management_named_value.platform_user_groups` | `platform-user-groups`, not secret: comma-separated object IDs of `module.identity.platform_user_group_ids` (agent user groups + env groups), or `none` when there are none (a named value cannot be empty). Precondition: at most 4,096 characters (the named value limit, about 110 groups) |
| `azurerm_api_management_policy_fragment.platform_access` | `stss-platform-access`, XML, from `modules/apim/policies/platform_access_fragment.xml`; depends on the named value. Included right after `validate-jwt` by `agent.xml` (`/supervisor`), `governance.xml` and `governance_agents.xml` (passed to `modules/kill_switch` as `platform_access_fragment`). Behaviour in [apim](#apim--api-management-governance-gateway). `/openai` does not include it (the `Agent` role already gates it) |

**Apply order** when switching from app assignment to the gate: the platform first (`make tf-apply`: the gate, and `app_role_assignment_required = false`), then the access configuration (`make access-apply`: removes the `User` role assignments, `chatbot_user`). The other way round, users are locked out in between.

### Outbound facades (`apim_outbound.tf`)

Every outbound HTTP call of the agents and MCP goes through APIM, except Service Bus (AMQP), Entra token requests and telemetry (Application Insights). `/openai` (module `apim`) was already in this path; `apim_outbound.tf` adds one API per other backend:

| Resource | Notes |
|---|---|
| `azurerm_api_management_api.outbound` (for_each facade) | Name `out-<facade>`, path `<facade>`, HTTPS, **`subscription_required = false`**, `service_url` = the backend |
| `azurerm_api_management_api_operation.outbound_catch_all` | `/*` per verb: `GET POST PUT PATCH DELETE HEAD` (6 per facade, 42 in all, `catch-all-<verb>`) |
| `azurerm_api_management_api_policy.outbound` | `modules/apim/policies/passthrough.xml`, rendered with `templatefile()` (`route`, `audiences`, `allowed_client_ids`, `kill_switch_fragment`); `depends_on = [module.apim]` for `{{tenant-id}}` |
| `azurerm_api_management_api_release.outbound` | `release-out-<facade>-<prefix>` |

| Facade | Backend | Token audience (`validate-jwt`) | Allowed callers (`azp` / `appid`) |
|---|---|---|---|
| `/content-safety` | `https://cs-<prefix>.cognitiveservices.azure.com` | `https://cognitiveservices.azure.com` | The agent MIs whose `calls` list `content_safety` (the supervisor today), the MCP MI and the memory job MI |
| `/keyvault` | Key Vault URI | `https://vault.azure.net` | The three agent MIs (task-token keys) and the MCP MI (secrets in `KEY_VAULT_SECRET_POLICY`) |
| `/tables` | `st<prefix>state` table endpoint | `https://storage.azure.com` | Supervisor MI and memory job MI |
| `/feedback-blob` | `st<prefix>state` blob endpoint | `https://storage.azure.com` | Supervisor MI (the `feedback` container, by RBAC) |
| `/blob` | `st<prefix>docs` blob endpoint | `https://storage.azure.com` | MCP MI and doc ingestion MI |
| `/search` | AI Search endpoint | `https://search.azure.com` | MCP MI, supervisor MI, memory job MI and doc ingestion MI (each scoped to its index by RBAC) |
| `/foundry` | Host of the Foundry project endpoint (`https://aif-<prefix>.services.ai.azure.com`) | `https://ai.azure.com` | MCP MI |
| `/mcp` | `https://<mcp_fqdn>` (MCP external ingress) | `api://stss-pilot-mcp` and the MCP app client ID | The agents app (the OBO client of the user's MCP token) |

Each Azure audience is accepted with and without the trailing slash and as the service's well-known first-party app ID (Key Vault tokens, for one, carry `cfa8b339-...` as `aud`; with the URL alone every wrapkey call failed with 401); issuers are the tenant's v1 (`https://sts.windows.net/<tenant>/`, managed-identity tokens for Azure services) and v2 endpoints.

**`passthrough.xml` inbound, in order:**

1. `<base />`.
2. `set-variable ksRoute = "*:<facade>"`, then `include-fragment stss-kill-switch` (**before authentication**): a `global` kill or a route kill on `*:<facade>` → 503 (see [kill_switch](#kill_switch--kill-switch-apim-side-and-detection) for which route targets the CLI accepts).
3. `validate-jwt` for the facade's audiences (token kept in `jwt`). Failure → 401.
4. `azp` (else `appid`) must be one of the facade's allowed client IDs, else 403.
5. `include-fragment stss-kill-switch` (**after authentication**): the calling agent, from `azp` through `kill-switch-agent-ids`.
6. The `Authorization` header is forwarded **unchanged**: no `authentication-managed-identity`, so the backend authorizes the caller's own identity (each agent's Key Vault key, the one table, the docs container, the search index) and least privilege is unchanged.

APIM is the Consumption tier (not VNet-integrated), so every facade backend is reached on its public endpoint and must keep public network access enabled (storage accounts: `publicNetworkAccess = Enabled`; MCP: external ingress).

**Output:** `outbound_api_urls` (facade → `<gateway>/<facade>`). `container_apps` does not use it: the root builds the same URLs from `module.apim.gateway_url`.

### Locals and module calls

The root also defines `local.delegation_policy` (from `module.identity.agent_user_group_ids`, or `var.delegation_policy` when set), `local.platform_user_groups` (`apim_platform_access.tf`), the `identity` module call (with `group_name_prefix`), the `kill_switch` module call (with `agent_client_ids` = the three agent MI client IDs plus `mcp`, plus `phoenix` with `phoenix_llm_enabled`, and `platform_access_fragment`), the `audit_envelope` module call (`depends_on = [module.container_apps]`), the Phoenix locals (`phoenix_url` = internal URL, `phoenix_public_url`, `phoenix_api_key_secret` = `phoenix-ingest-key` only with `phoenix_export_enabled`, `phoenix_llm`), and the registry locals from `agents.yaml` (`agent_names`, `specialists`, `tools`, `agent_label_policy`, `agent_registry`, `agent_catalog`, `agent_user_groups`, `agent_calls`, `agent_images`) with the `check "agent_registry"` block (one supervisor, valid kinds, specialists with labels, route and user group, an image per agent, no `calls` on a tool).

---

## Variables

Every stage sets them in `env/<stage>/stage.tfvars` (the only input of the platform plan, locally and in CI/CD); the defaults below apply when a stage file leaves a variable out.

| Variable | Type | Default | Description |
|---|---|---|---|
| `subscription_id` | string | — (required) | Target Azure subscription ID |
| `tenant_id` | string | — (required) | Entra ID tenant ID |
| `location` | string | `eastus` | Azure region for all resources |
| `resource_group_name` | string | `rg-stss-architecture-design` | Existing resource group (deployer is Owner) |
| `name_prefix` | string | `stsspilot` | Prefix for resource names (storage names must be globally unique) |
| `tags` | map(string) | `costCenter`, `project` = `stss-pilot1`, `env = pilot`, `owner = zach.zhao` | Tags on all resources |
| `aoai_chat_model` / `aoai_chat_model_version` | string | `gpt-6-luna` / `2026-09-22` | The agents' chat model (and deployment name) |
| `aoai_fallback_model` / `aoai_fallback_model_version` | string, validated | `gpt-5-mini` / `2025-08-07` | The agents' fallback chat model (and deployment name); must differ from `aoai_chat_model` |
| `aoai_eval_model` / `aoai_eval_model_version` | string | `gpt-5-mini` / `2025-08-07` | Model of the eval deployment (`aoai_eval_deployment`) |
| `aoai_eval_deployment` | string | `gpt-5-mini-eval` | The eval platform's deployment: the LLM judge (output `aoai_eval_deployment`) and Phoenix's fallback. Own quota and model kill target |
| `aoai_eval_capacity` | number | `500` | Capacity of `aoai_eval_deployment` (GlobalStandard, thousands of tokens per minute) |
| `aoai_phoenix_deployment` | string, validated | `gpt-6-luna-eval` | Phoenix's default deployment; APIM falls back to `aoai_eval_deployment`. Must differ from it |
| `aoai_phoenix_model` / `aoai_phoenix_model_version` | string | `gpt-6-luna` / `2026-09-22` | Model of `aoai_phoenix_deployment` |
| `aoai_phoenix_capacity` | number | `500` | Capacity of `aoai_phoenix_deployment` (thousands of tokens per minute) |
| `aoai_embedding_model` | string | `text-embedding-3-small` | Embedding model (and deployment name) |
| `aoai_api_version` | string | `2024-06-01` | Azure OpenAI API version used by the agents |
| `supervisor_image` | string | `crstsspilot.azurecr.io/agents/supervisor:latest` | Supervisor image |
| `research_image` | string | `crstsspilot.azurecr.io/agents/research:latest` | Research specialist image |
| `hr_image` | string | `crstsspilot.azurecr.io/agents/hr:latest` | HR specialist image |
| `mcp_image` | string | `crstsspilot.azurecr.io/mcp-server:latest` | MCP server image |
| `api_center_enabled` | bool | `false` (dev: `true`) | Register the agents of `agents.yaml` in Azure API Center (`modules/api_center`). Needs the resource provider: `az provider register -n Microsoft.ApiCenter` (subscription scope) |
| `api_center_lifecycle_stage` | string | `development` | Lifecycle stage of the agents' versions in API Center |
| `delegation_policy` | string (JSON object or empty, validated) | `""` | Override for `DELEGATION_POLICY` (specialist → allowed group IDs; `[]` = any authenticated caller; unlisted specialists denied). Empty = built from the specialists' user groups (`user_group` in `agents.yaml`) |
| `frontend_redirect_uris` | list(string) | `["http://localhost:5173", "http://localhost:3000"]` | Local-dev SPA redirect URIs (Front Door and static-site URLs are added automatically) |
| `preauthorize_azure_cli` | bool | `true` | Pre-authorize the Azure CLI for `agent_access` (operators, Phase 6). Set `false` in production if not needed |
| `search_index_name` | string | `hr-docs` | AI Search index name (also the scope of MCP's Search Index Data Reader role) |
| `memory_index_name` | string | **none (required)**; `user-lt-memory` in every `stage.tfvars` | Users' long-term memory index: `MEMORY_INDEX_NAME` of the supervisor and the memory job, and the scope of their Search Index Data Contributor roles. Validated as an Azure index name, different from `search_index_name`. Output `memory_index_name` (read by `test.sh` 6.41–6.42). Create the index (`make memory-index MEMORY_INDEX_NAME=<name>`) before the apply that grants the role |
| `memory_job_image` | string | `crstsspilot.azurecr.io/jobs/memory-builder:latest` (per stage in `stage.tfvars`) | Image of the long-term memory job; its registry is the job's registry server |
| `context_short_memory_tokens` | number, validated (whole, ≥ 0) | `0` (off) | Supervisor's `CONTEXT_SHORT_MEMORY_TOKENS`: budget (about 4 characters per token) for summaries of the user's other conversations of the last `SHORT_TERM_DAYS`, newest first. `0` = off (the default): summaries are neither read nor written. No `stage.tfvars` sets it. The current conversation (`CONTEXT_CURRENT_TURNS`) is separate |
| `context_long_memory_tokens` | number, validated (whole, ≥ 0) | `30000` | Supervisor's `CONTEXT_LONG_MEMORY_TOKENS`: budget for long-term memories (opted-in users only). `0` = off. Also capped by `MEMORY_ITEMS` (5) items of at most 300 characters, about 400 tokens in all |
| `memory_job_schedule` | string | `30 2 * * *` | Cron (UTC) of the long-term memory job: one build per run. Validated as 5 fields |
| `doc_ingest_events_enabled` | bool | `false` | Create the Event Grid subscription that writes `hr-docs` blob events to the queue the doc ingestion Function reads (see [doc_ingest](#doc_ingest--event-driven-document-ingestion)). Can be `true` before the code is deployed: events wait in the queue |
| `doc_ingest_max_instances` | number | `2` | Most Function instances at once (Flex Consumption, 1–1000): bounds the embedding calls a burst of uploads makes |
| `doc_ingest_blob_suffixes` | list(string) | `[".md", ".txt"]` | Blob name suffixes the Function receives events for |
| `web_search_model` | string | `gpt-4.1-mini` | Model the web search agent runs on (deployed in `aif-<prefix>`) |
| `web_search_model_version` | string | `2025-04-14` | Version of `web_search_model` |
| `web_search_model_capacity` | number | `10` | GlobalStandard capacity (K tokens/min) of that deployment |
| `llm_token_budget_per_hour` | number | `500000` | Hourly LLM token budget; the `llm-token-budget` alert fires above it |
| `cost_alert_emails` | list(string) | `["zach.zhao@atos.net"]` | Budget alert emails; the first is also the monitoring action group's email |
| `monthly_budget_amount` | number | `500` | Monthly budget in USD |
| `azure_ad_groups` | map(object) | developers / operators / admins (`stss-pilot-*`) | Entra security groups created and granted Contributor on the resource group. No `members` attribute any more: members come from `env/<stage>/people/env/<key>.yaml` in `infra/access`. Members also pass the APIM platform access gate |
| `group_name_prefix` | string, validated (lower-case words joined by hyphens, ending with a hyphen) | `stss-pilot-` | Prefix of every Entra group's display name. Passed to `identity`, whose `group_rules.tf` checks every group against it; `infra/access` names team groups `<prefix>team-<key>`; the access review finds the platform's groups by it |
| `document_groups` | map(object) | `hr-admins`, `people-managers` (`stss-pilot-*`) | Entra groups for HR document ACLs; keys are the group names in the ingestion manifest. Document access only |
| `content_safety_endpoint` | string | `""` | **Unused** (Content Safety comes from `core`) |
| `content_safety_key` | string, sensitive | `""` | **Unused** |
| `outbound_terms_secret` | string | `""` | Key Vault secret with the restricted-term list for the outbound check on web search (JSON list of strings, owned by HR). Not managed by Terraform, so the value is never in git or state: create it first (`az keyvault secret set --vault-name <kv> --name outbound-blocked-terms --file terms.json`, by someone with Key Vault Secrets Officer), then set this variable; MCP gets read on that secret only. Empty = no term list (personal data and amounts are still blocked) |
| `key_vault_secret_policy` | string (JSON object, validated) | `"{}"` | MCP `key_vault` tool: secret name → Entra group object IDs allowed to read it (`[]` = any authenticated user); unlisted secrets denied; `{}` denies all. MCP gets Key Vault Secrets User on each listed secret, so a secret must exist before it is listed |
| `entra_owner_ids` | list(string) | — (required) | Owners of the Entra groups and service principals this configuration creates: the operators and the CI apply identity (object IDs). Explicit, so a CI run never makes itself the only owner. Set in `env/<stage>/stage.tfvars`; the apply identity's ID is the `infra/access` output `github_object_ids.apply` |
| `kill_switch_job_image` | string | `crstsspilot.azurecr.io/jobs/kill-switch:latest` | Image of the kill-switch job (`backend/kill_switch/Dockerfile`) |
| `kill_switch_automation_enabled` | bool | `false` (dev: `true`) | Create the Sentinel automation rule that runs the containment playbook. Set after `make access-apply` granted its roles |
| `kill_switch_auto_web_egress_min_blocks` | number | `5` | Outbound-check blocks within 15 minutes that trigger automatic containment of web search |
| `kill_switch_auto_web_egress_min_users` | number | `2` | Distinct users among those blocks |
| `kill_switch_auto_max_per_hour` | number | `3` | Most automatic kills the job engages per hour |
| `kill_switch_auto_approval` | bool | `true` | Ask the approvers (Outlook approval email) before an automatic kill |
| `kill_switch_approvers` | list(string) | `[]` (dev: one address) | Individual email addresses of the approvers (not a distribution list: only their answers count). Required before `kill_switch_automation_enabled` while approval is on (precondition) |
| `kill_switch_approval_timeout` | string, validated (ISO 8601 hours/minutes) | `PT15M` | How long the playbook waits for an approval; no answer = nothing engaged |
| `phoenix_enabled` | bool | `false` (dev: `true`) | Deploy Phoenix (`modules/phoenix`). Its database is never destroyed (`prevent_destroy`) |
| `phoenix_export_enabled` | bool | `false` (dev: `true`) | Agents export their workflow traces to Phoenix and the curator copies ratings to it. Only after `make phoenix-ingest-key` stored the key in Key Vault |
| `phoenix_image` | string | `crstsspilot.azurecr.io/eval/phoenix:latest` | Phoenix image (`backend/eval/phoenix`); also the edge app's |
| `phoenix_project_name` | string | `stss-agents` | Phoenix project the agents' traces go to |
| `phoenix_postgres_sku` | string | `B_Standard_B2ms` | PostgreSQL flexible server SKU of the trace store |
| `phoenix_postgres_location` | string | `""` (= `location`; dev: `eastus2`) | Region of the PostgreSQL server; its private endpoint stays in the VNet. Cannot change after creation |
| `phoenix_llm_enabled` | bool | `false` (dev: `true`) | Phoenix's playground, assistant and LLM evaluators through APIM `/openai` as Phoenix's managed identity: on `aoai_phoenix_deployment`, falling back to `aoai_eval_deployment` (the variable's description in `variables.tf` still names only the eval deployment). Also adds `phoenix` to the kill switch agents |

**Removed root variables** (2026-11-10): `agent_user_group_members`, `document_group_members`, `ingestion_user_ids` (moved to `infra/access`; since then no longer variables at all, but the committed files under `env/<stage>/people/`), `github_organization`, `github_repository` (now in `env/<stage>/access.tfvars`) and `github_federated_identities` (replaced by `github_environments` in `infra/access`). A leftover value for one of them in a `-var-file` only produces an undeclared-variable warning. The variables of `infra/access` are listed under [Access configuration](#access-configuration).

The kill switch and the audit envelope add no root variables: the kill switch state is owned by its CLI, not Terraform, and the curator settings are module defaults (see [audit_envelope](#audit_envelope--unified-audit-envelope)); change them in the `module "audit_envelope"` block of `main.tf`. The same holds for the WAF rate limits (`modules/waf`). Automatic containment, Phoenix and API Center have the root variables above.

## Outputs

| Output | Source | Notes |
|---|---|---|
| `resource_group` | data source | Resource group name |
| `search_endpoint` | `search` | AI Search URL |
| `openai_endpoint` | `ai` | AOAI endpoint |
| `apim_gateway_url` | `apim` | `https://apim-<prefix>.azure-api.net` |
| `agent_urls` | `container_apps` | Map agent → ingress FQDN |
| `mcp_server_url` | `container_apps` | MCP ingress FQDN (external since the `/mcp` facade; the apps use `<gateway>/mcp`) |
| `acr_login_server` | `core` | `cr<prefix>.azurecr.io` |
| `frontend_storage_primary_web_endpoint` | `core` | Static website URL |
| `storage_docs_primary_blob_endpoint` | `core` | Docs blob endpoint |
| `agent_identity_client_ids` | `container_apps` | Map agent → MI client ID |
| `mcp_identity_client_id` | `container_apps` | MCP MI client ID |
| `agents_app_id` | `identity` | Agents app client ID (`VITE_*`, JWT audience) |
| `agents_app_id_uri` | `identity` | `api://stss-pilot-agents` |
| `frontend_app_id` | `identity` | `VITE_AAD_CLIENT_ID` |
| `agent_access_scope` | `identity` | `VITE_API_SCOPE` (`api://stss-pilot-agents/agent_access`) |
| `mcp_app_id` | `identity` | MCP app client ID |
| `mcp_api_scope` | `identity` | `api://stss-pilot-mcp/tool_access` |
| `budget_id` | `cost` | Budget resource ID |
| `frontdoor_url` | `waf` | Front Door endpoint URL (use this for the SPA) |
| `servicebus_namespace` | `messaging` | Fully qualified namespace |
| `servicebus_topic_name` | `messaging` | `agent-tasks` |
| `agent_user_group_ids` | `identity` | Specialist → user group object ID |
| `delegation_policy` | root | `DELEGATION_POLICY` as deployed |
| `web_search_project_endpoint` | `web_search` | Foundry project of the web search agent |
| `document_group_ids` | `identity` | JSON map of manifest group name → Entra group object ID; `make ingest_local` passes it as `DOCUMENT_GROUP_IDS` (GitHub variable of the same name for CI, set by `infra/access/github_settings.tf` from this output) |
| `outbound_api_urls` | root (`apim_outbound.tf`) | Facade → `<gateway>/<facade>` for the eight outbound facades |
| `doc_ingest_function_name` | `doc_ingest` | `func-<prefix>-doc-ingest` (deploy.yml publishes to it) |
| `doc_ingest_deadletter_url` | `doc_ingest` | Container of blob events Event Grid could not deliver within 24 hours |
| `access_targets` | `identity` + root | Read by `infra/access` through the remote state: the agents service principal object ID, the `User` / `Agent` role IDs, the app registration IDs, the group IDs, `group_name_prefix`, and `resource_group_id`, `key_vault_id`, `storage_docs_id`, `frontend_storage_id`, `search_service_id`, `app_insights_id` (operators' eval report), `log_analytics_id`, `log_analytics_workspace_guid` (the access review), `phoenix` (Phoenix's service principal and app roles; `null` without Phoenix) and `kill_switch_automation` (`named_value_id`, `job_id`, `job_principal_id`, `playbook_principal_id`, `sentinel_workspace_id`). No secrets |
| `log_analytics_workspace_guid` | `core` | Log Analytics workspace ID (GUID) for queries: `make access-review` |
| `memory_job_name` | `container_apps` | `caj-<prefix>-memory-builder` |
| `memory_index_name` | root variable | The long-term memory index (`test.sh` 6.41–6.42) |
| `aoai_eval_deployment` | `ai` | The LLM judge's deployment (`make eval-*`: `JUDGE_DEPLOYMENT`) |
| `aoai_phoenix_deployment` | `ai` | Phoenix's default deployment |
| `kill_switch_job_name` | `kill_switch_automation` | `caj-<prefix>-kill-switch` |
| `phoenix_url` | `phoenix` | Front Door URL of Phoenix; empty without `phoenix_enabled` |
| `phoenix_app_name` | `phoenix` | `ca-<prefix>-phoenix` (`make phoenix-ingest-key` reads its admin secret); empty without Phoenix |
| `phoenix_project_name` | root variable | Phoenix project of the agents' traces |
| `key_vault_name` | `core` | `kv-<prefix>` (where `make phoenix-ingest-key` stores the key) |
| `app_insights_connection_string` | `core` | Sensitive: the eval runner's summaries for the evals workbook (`make eval-*`) |

`github_deploy_client_id` was removed: the workflows' `AZURE_CLIENT_ID` values are the `infra/access` output `github_client_ids` (keys `deploy`, `plan`, `apply`), which `github_settings.tf` writes into the GitHub environments.

No root outputs for `kill_switch` or `audit_envelope` (the kill switch's named value ID reaches `infra/access` only inside `access_targets`). Their fixed names: governance URL `<apim_gateway_url>/governance/kill-switch`, APIM named value `kill-switch-state`, curator job `caj-<prefix>-turn-curator`, DCR `dcr-<prefix>-turn-envelope`, table `StssTurnEnvelope_CL`.

---

## Deploying

### Prerequisites

- Terraform 1.17.0 (the version CI/CD pins; the state must not be written by a newer one), Azure CLI, `az login` to the target tenant and subscription. The CLI session is also used by the `terraform_data.frontend_static_website` step (`az storage blob service-properties update --auth-mode login`).
- **Azure:** Owner on the resource group (role assignments), Storage Blob Data Contributor on the state container, and the data-plane roles `infra/access` grants to the operators (`people/operators.yaml`; Key Vault Crypto Officer for the task-token keys; Storage Blob Data Contributor on `st<prefix>web` for the static website step). Owner alone does not give Key Vault or storage data-plane rights.
- **Entra:** rights to create app registrations, service principals, app roles, app role assignments (including the `Gateway` and `Agent` roles to managed identities) and security groups, and to be listed in `entra_owner_ids`.
- One free (F0) Content Safety account per subscription: delete any other F0 Content Safety account first.
- `web_search` registers the `Microsoft.Bing` resource provider on the subscription, which needs subscription-level register rights unless it is already registered.
- For `infra/access`: the committed `infra/env/<stage>/people/` (copy `env/people.example/`), with at least one operator in `operators.yaml`, the agent users in `agent-users/<agent>.yaml` (without them APIM refuses everyone on the chatbot), and whoever runs `make ingest_local` under `ingestion` in `app-roles.yaml`; merged into main before `make access-plan` (see [People: who may do what](#people-who-may-do-what)). Also `GITHUB_TOKEN` with admin rights on the repository (`export GITHUB_TOKEN=$(gh auth token)`).
- `audit/turn-curator:latest`, `jobs/memory-builder:latest` and `jobs/kill-switch:latest` in ACR before the jobs' first runs (`make acr-build` builds them); the jobs are created regardless, but their runs fail to pull until the image exists. Phoenix's image is built separately (`make phoenix-image`) before `phoenix_enabled = true`.

### Apply

```bash
# Once per stage, and after adding a module or provider (kill_switch and
# audit_envelope are local modules: init registers them; without it plan fails
# with "Module not installed"). Connects to the stage's remote state.
make tf-init                 # STAGE defaults to dev

make tf-plan                 # saved to infra/env/dev/dev.tfplan (TF_TARGET=<address>: only that)
make tf-apply                # applies exactly that plan

# The same without make:
export TF_DATA_DIR=.terraform-dev
terraform -chdir=infra init -backend-config=env/dev/backend.hcl
terraform -chdir=infra plan \
  -var-file=env/dev/stage.tfvars \
  -out=env/dev/dev.tfplan
terraform -chdir=infra apply env/dev/dev.tfplan

# then images, rollout and the SPA, together (see After apply)
make acr-build rollout deploy-frontend
```

The platform plan reads only `stage.tfvars`: `people/` belongs to the access configuration.

**Each stage is a folder**, `infra/env/<stage>/`:

| File | Committed | Holds |
|---|---|---|
| `stage.tfvars` | yes | The stage's platform settings (the only input of the platform plan) |
| `backend.hcl` | yes | Where the stage's platform state lives |
| `access.tfvars` | yes | Settings of the access configuration |
| `access-backend.hcl` | yes | Where the stage's access state lives |
| `people/` | yes | Who may do what: one YAML file per group or list, read by the access configuration only (see [People: who may do what](#people-who-may-do-what)) |
| `access-review/` | no (gitignored) | `make access-review` output (names and activity of the stage's users) |
| `<stage>.tfplan`, `<stage>-access.tfplan` | no (gitignored) | The last `make tf-plan` / `make access-plan`; short-lived, may hold sensitive values |

**State is remote**, one blob per stage and configuration, in Azure Storage with Entra auth only (no account keys), ZRS, blob versioning, 30-day soft delete for blobs and containers, a `CanNotDelete` lock and, when `STATE_LOG_WORKSPACE_ID` is set, read/write/delete logs to Log Analytics: `ststsstfstate` (`rg-stss-tfstate`, container `tfstate`) holds `dev.tfstate`, `dev-access.tfstate` and `staging.tfstate` / `staging-access.tfstate`; prod gets its own account (`ststsstfstateprd` in `rg-stss-tfstate-prd`, not created yet). The storage is created by `infra/bootstrap/state-storage.sh`, outside this configuration, so a destroy can never delete it. Readers and writers need **Storage Blob Data Contributor** on the `tfstate` container (the script grants it to `STATE_PRINCIPALS`, default the signed-in user; `infra/access` grants it to the CI plan and apply identities). Until 2026-11-10 the dev state was local (`infra/terraform.tfstate`).

**One data directory per stage:** Terraform remembers the backend in its data directory, so each stage has its own, `infra/.terraform-<stage>` (dev too: `infra/.terraform-dev`). The Makefile (`export TF_DATA_DIR := .terraform-$(STAGE)`, also for `make ingest_local`), `scripts/tf-script.sh`, `scripts/test.sh` and the CI/CD jobs set `TF_DATA_DIR` from the stage (`infra/access/.terraform-<stage>` for the access configuration), so a stage can never plan against another stage's state. When running `terraform` by hand, set it first, or Terraform uses `infra/.terraform`, which belongs to no stage:

```bash
export TF_DATA_DIR=.terraform-dev
terraform -chdir=infra output
```

**Stage settings** live in `infra/env/<stage>/stage.tfvars` (`dev`, `staging`, `prod`), committed and reviewed like code: subscription, tenant, location, resource group, `name_prefix`, tags, `entra_owner_ids`, images, models, frontend redirect URIs, sizes and budgets. Pass the stage's file on every plan. It no longer holds anything GitHub-related (the GitHub repository is in `access.tfvars`) or any user object ID other than the owners. `env/staging/stage.tfvars` and `env/prod/stage.tfvars` are templates (`scripts/tf-script.sh` refuses a stage whose files still contain `<...>` placeholders): their placeholders, and the Entra identifier URIs and group names fixed in the modules, must be dealt with before they can be applied.

**People** are committed, one folder per stage: `infra/env/<stage>/people/` (copy `env/people.example/`), one YAML file per group or list. Only the access configuration reads it, from its `stage` variable (see [People: who may do what](#people-who-may-do-what)); the platform plan and CI/CD apply never use it. The gitignored `members.tfvars` is retired: a leftover copy is ignored by every target. `make access-plan` refuses to run without `people/operators.yaml`, and Terraform refuses an empty operator list, because every list is authoritative.

### Access configuration

Who and what may do what is a **separate Terraform configuration**, `infra/access`, with its own state per stage (`<stage>-access.tfstate`). It is applied by an **operator only** (a Global Administrator or Privileged Role Administrator, for the Microsoft Graph grants), never by CI:

| `infra/access` manages | Why not in the platform configuration |
|---|---|
| The GitHub OIDC identities: `deploy`, `plan`, `apply`, and `review` when `github_environments.review` is set (`github.tf`): apps, federated credentials, Azure roles, Graph permissions, state access, two custom roles | The CI apply identity must not be able to change any CI identity: a federated credential added to one would make it usable from anywhere |
| The GitHub side (`github_settings.tf`): the environments `<stage>-plan`, `<stage>-infra`, `<stage>`, their variables (`AZURE_CLIENT_ID`, tenant, subscription, and the deploy settings read from the platform state), the main-only branch policy on `-infra`, the deploy environment and the review environment, and repository variables such as `TF_PLAN_ENABLED` and `ACCESS_REVIEW_ENABLED` | Changing who may deploy needs GitHub admin rights, which CI never has. Run with `export GITHUB_TOKEN=$(gh auth token)`, or `scripts/github-setup.sh <stage>` |
| People (`people.tf`, from `env/<stage>/people/`): group memberships, the users' `Agent` (`make ingest_local`) and Phoenix role assignments, operators' data-plane roles; team groups (`teams.tf`); built-in Entra admin roles (`directory_roles.tf`) | Membership changes need tenant-wide Graph rights (`GroupMember.ReadWrite.All`), app role assignments need `AppRoleAssignment.ReadWrite.All` (it can grant any permission, Graph included), directory roles need Privileged Role Administrator. None is given to CI |
| Owners of the platform's app registrations (`azuread_application_owner.platform`: each operator; `.platform_apply`: the apply identity) | Ownership is what the apply identity's owner-only Graph permission works on |
| Automatic containment (`kill_switch_automation.tf`): the kill switch writer role for the job, the job starter role and Sentinel Responder for the playbook, Sentinel Automation Contributor for Sentinel | Whoever holds them can switch the platform off; the apply identity must not be able to grant that to itself or to what it creates |

**The CI identities** (`github.tf`), one app registration and service principal per job kind, each with one federated credential (issuer `https://token.actions.githubusercontent.com`, subject `repo:<org>/<repo>:environment:<env>`, audience `api://AzureADTokenExchange`):

| Identity | Name | GitHub environment (dev) | Azure roles | Entra / Graph |
|---|---|---|---|---|
| `deploy` | `<prefix>-github-deploy` | `dev` (`deploy.yml`; main only) | Contributor on the resource group (`az acr build`, `az containerapp update`), Storage Blob Data Contributor on `st<prefix>web` and `st<prefix>docs`, Search Service Contributor and Search Index Data Contributor | `Agent` app role on the agents app (ingestion embeds through `/openai`) |
| `plan` | `<prefix>-github-plan` | `dev-plan` (`ci.yml`, `cd.yml`; any branch) | Reader on the resource group, Key Vault Reader, custom `<prefix> Terraform plan reader` (read calls that list keys or secrets during refresh), Storage Blob Data Contributor on the state container (lock) | Graph `Application.Read.All`, `Group.Read.All`, `User.Read.All` |
| `apply` | `<prefix>-github-terraform` | `dev-infra` (`cd.yml`; main only) | Contributor and Role Based Access Control Administrator on the resource group, custom `<prefix> Terraform role definition writer` (the custom role in `web_search`), Key Vault Crypto Officer, Storage Blob Data Contributor on the state container | Graph `Application.ReadWrite.OwnedBy`, `Group.Create`, `Group.Read.All`, `User.Read.All`; owner of the platform's app registrations |
| `review` (only when `github_environments.review` is set) | `<prefix>-github-access-review` | `dev-access-review` (`access-review.yml`; main only) | Log Analytics Reader on the workspace (once the platform state has `access_targets.log_analytics_id`) | Graph `Group.Read.All`, `User.Read.All` (read-only); operators own it |

**The CI apply identity's Entra rights are owner-only:** Graph `Application.ReadWrite.OwnedBy` (the platform's apps and service principals, which it owns), `Group.Create` (the platform's groups, which it owns through `entra_owner_ids`), and read rights. It cannot change apps or groups it doesn't own, group memberships, or anyone's role assignments (no `AppRoleAssignment` or `GroupMember` permission).

**People** (`people.tf`, all authoritative: a membership or assignment not listed is removed on apply): `azuread_group_member.agent_users`, `.documents`, `.env` (from `people/agent-users/`, `people/documents/`, `people/env/`; a member is a user or a team group); `azuread_app_role_assignment.ingestion_user` (the `Agent` role for `ingestion` in `people/app-roles.yaml`); `azuread_app_role_assignment.phoenix` (`phoenix` in `people/app-roles.yaml`, with the eval platform); `azurerm_role_assignment.operator` (for each operator of `people/operators.yaml`: Key Vault Crypto Officer, Storage Blob Data Contributor on docs and on the frontend account, Search Service Contributor, Search Index Data Contributor, and with the eval platform Key Vault Secrets Officer and Monitoring Metrics Publisher on App Insights); `azuread_service_principal_delegated_permission_grant.phoenix_signin` (with the eval platform: admin consent for Phoenix's `openid`, `profile`, `email`); `terraform_data.people_rules` (the checks). `azuread_app_role_assignment.chatbot_user` (the `User` role for every agent user) was removed: the agents app no longer requires assignment (dev plan: 5 destroyed). Team groups (`teams.tf`) and directory roles (`directory_roles.tf`): see [People: who may do what](#people-who-may-do-what).

**GitHub side** (`github_settings.tf`, provider `integrations/github`): the three environments (four with `review`); the variables each workflow reads as `vars.*` (all: `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`; deploy also `VITE_AAD_TENANT_ID`, `VITE_AAD_CLIENT_ID`, `SEARCH_ENDPOINT`, `APIM_BASE_URL`, `STORAGE_DOCS_ENDPOINT`, `DOCUMENT_GROUP_IDS`, from the platform state; review also `GROUP_NAME_PREFIX` and `LAW_WORKSPACE_ID`, `none` until the platform state has it); a custom branch policy `main` on the apply, deploy and review environments (the plan environment is open to every branch and PR); required reviewers on the apply environment when `github_apply_reviewers` is set (GitHub offers them on private repositories only with GitHub Enterprise); repository variables from `github_repository_variables` (dev sets `TF_PLAN_ENABLED = "true"` and `ACCESS_REVIEW_ENABLED = "true"`; set them in one stage only). A value edited on github.com is put back by the next `make access-apply`. No secrets.

| File (`infra/env/<stage>/`) | Committed | Holds |
|---|---|---|
| `access.tfvars` | yes | `stage`, subscription, tenant, `name_prefix`, where the platform state is (`main_state`), the GitHub repository and environments, reviewers, repository variables |
| `access-backend.hcl` | yes | Where the access state lives (dev: `dev-access.tfstate` in the dev state account) |
| `people/` | yes | Who may do what (see [People: who may do what](#people-who-may-do-what)); replaces the gitignored `members.tfvars` |

**Variables of `infra/access`:**

| Variable | Type | Default | Set in | Description |
|---|---|---|---|---|
| `stage` | string, validated (`^[a-z0-9-]+$`) | — (required) | `access.tfvars` | Stage name: people are read from `env/<stage>/people/` (`local.people_dir`) |
| `subscription_id`, `tenant_id`, `name_prefix` | string | — (required) | `access.tfvars` | Same values as the stage's platform configuration (`name_prefix` names the GitHub identities and custom roles) |
| `main_state` | object (`resource_group_name`, `storage_account_name`, `container_name`, `key`) | — (required) | `access.tfvars` | The platform state (same values as `backend.hcl`), read for `access_targets`; the CI identities also get access to this container |
| `github_organization`, `github_repository` | string | — (required) | `access.tfvars` | Repository the CI identities trust (dev: `zach-zhao1/STSS_pilot1`) |
| `github_environments` | object (`deploy`, `plan`, `apply`, optional `review`) | — (required) | `access.tfvars` | GitHub environment each identity trusts (dev: `dev`, `dev-plan`, `dev-infra`, `dev-access-review`). Without `review`, no review identity is created |
| `github_apply_reviewers` | list(number) | `[]` | `access.tfvars` | GitHub user IDs required to approve each apply (GitHub Enterprise on private repositories) |
| `github_repository_variables` | map(string) | `{}` | `access.tfvars` | Repository-wide Actions variables (e.g. `TF_PLAN_ENABLED`, `ACCESS_REVIEW_ENABLED`) |

The people variables `operator_ids`, `agent_user_group_members`, `document_group_members`, `env_group_members`, `ingestion_user_ids` and `phoenix_members` were removed: Terraform reads the people files directly (next section), so every change to who may do what is a reviewed commit.

**Outputs of `infra/access`:** `github_client_ids` (`AZURE_CLIENT_ID` per identity: keys `deploy`, `plan`, `apply`, and `review` when set), `github_object_ids` (service principal object IDs; the `apply` one goes into `entra_owner_ids`).

```bash
make access-init                 # once per stage (STAGE defaults to dev)
export GITHUB_TOKEN=$(gh auth token)
make access-plan                 # saved to infra/env/dev/dev-access.tfplan
make access-apply

# or, all three with a confirmation prompt:
bash scripts/github-setup.sh dev
```

`make access-plan` stops when `access.tfvars`, `people/operators.yaml` or `GITHUB_TOKEN` is missing, and when `infra/env/<stage>/people` differs from `origin/main` or has untracked files (it runs `git fetch origin main` first): who may do what is what main says. `ALLOW_UNMERGED_PEOPLE=1` skips that check (an urgent removal, or a plan of a branch to review it; say so in the pull request).

It reads the platform's `access_targets` output (group IDs, the agents app and its roles, resource IDs) through the remote state, so **a new stage is applied in this order**:

0. The search service and its indexes first: the platform grants roles scoped to the documents
   and memory indexes (`search_index_name`, `memory_index_name`), and Terraform does not create
   indexes. `make tf-plan TF_TARGET=module.search && make tf-apply` creates only the search
   service; then `make doc-index DOC_INDEX=hr-docs` and
   `make memory-index MEMORY_INDEX_NAME=user-lt-memory` (your `az login`; Search Service
   Contributor, which Owner on the resource group includes).
1. `make tf-plan && make tf-apply` with `entra_owner_ids` = the operators: creates the platform, its apps and groups.
2. `make access-apply`: the CI identities, their rights, and people.
3. Add the apply identity (`terraform -chdir=infra/access output github_object_ids`, key `apply`) to `entra_owner_ids` in `stage.tfvars`, then `make tf-apply` again: from then on CI can manage the platform's Entra objects.

Step 1 also creates the task-token keys and sets the static website, which need Key Vault Crypto Officer and a blob data role that only step 2 grants (Owner on the resource group is not enough). On a brand-new stage expect step 1 to stop there with 403; complete step 2 (it needs `access_targets` in the platform state) and re-run `make tf-apply`. Not verified on a new stage: dev already had these roles when the split was made.

Graph grants are app role assignments on Microsoft Graph's service principal: applying them **is** the admin consent.

### People: who may do what

Who may do what is committed, in `infra/env/<stage>/people/`, one YAML file per group or list. `infra/access` reads the folder of its `stage` variable directly (`local.people_dir = "${path.module}/../env/${var.stage}/people"`); there are no people variables. Git keeps the history Entra ID Free does not (its audit log keeps 7 days). Every list is authoritative: a member missing from its file is removed on apply. The template is `infra/env/people.example/` (it replaced `env/members.tfvars.example`).

| File | Was (`members.tfvars`) | Applied as |
|---|---|---|
| `operators.yaml` (`operators:`) | `operator_ids` | Owners of the platform's app registrations, the CI identities and the team groups; Key Vault Crypto Officer and the data-plane roles for `make ingest_local` and `make deploy-frontend`, plus Key Vault Secrets Officer and Monitoring Metrics Publisher with the eval platform (`azurerm_role_assignment.operator`). At least one (precondition) |
| `agent-users/<agent>.yaml` (`members:`) | `agent_user_group_members` | `azuread_group_member.agent_users["<agent>:<id>"]` in `<group_name_prefix><agent>-agent-users`: who may use each specialist (`DELEGATION_POLICY`) and, through the APIM platform access gate, the chatbot |
| `documents/<group>.yaml` (`members:`) | `document_group_members` | `azuread_group_member.documents`: who may read restricted HR documents |
| `env/<group>.yaml` (`members:`) | `env_group_members` | `azuread_group_member.env`: Contributor on the resource group; members also pass the platform access gate. No files in dev today |
| `app-roles.yaml` `ingestion:` | `ingestion_user_ids` | `azuread_app_role_assignment.ingestion_user`: the `Agent` role, to call APIM `/openai` with one's own token (`make ingest_local`, `make eval-experiment`'s judge) |
| `app-roles.yaml` `phoenix: {admin, member, viewer}` | `phoenix_members` | `azuread_app_role_assignment.phoenix` (with the eval platform). Only these three role names are accepted |
| `teams.yaml` | (new) | `azuread_group.team` (`teams.tf`), see below |
| `directory-roles.yaml` | (new) | `azuread_directory_role` + `azuread_directory_role_assignment.people` (`directory_roles.tf`), see below |

A group file must match a group the platform creates (`agents.yaml` user groups, `document_groups`, `azure_ad_groups`); an unknown file fails the plan. The membership resource keys are those of the former `members.tfvars` (`azuread_group_member.agent_users["hr:<id>"]` and so on), so moving dev to the files planned 0 membership changes; `ingestion_user`, `phoenix` and `operator` keep their keys.

**Entries:** a user is `{id, name}`: the object ID and the display name, for reviewers (no email addresses). `az ad user show --id <upn> --query "{id: id, name: displayName}"`. In a group file (`agent-users/`, `documents/`, `env/`) an entry may instead be `{team: <key of teams.yaml>}`, which nests that team group into the platform group. App roles and directory roles go to users only: on Entra ID Free neither can be given to a group.

```yaml
# agent-users/hr.yaml
members:
  - id: 00000000-0000-0000-0000-000000000000
    name: First HR user
  - team: hr-london
```

**Checks:** `terraform_data.people_rules` (`people.tf`) fails the plan before anything changes when: `operators.yaml` is empty; an entry is not a valid object ID, has no name, has both `id` and `team`, names a team that is not in `teams.yaml`, or is a team where only users may stand; someone is listed twice in one list; a group file has no matching group; a `phoenix` role is not `admin`, `member` or `viewer`; a team breaks the team rules; a directory role is not on the allow list. `backend/tests/test_people_access.py` (unit check 2.12 of `scripts/test.sh`) checks the same rules on every pull request, for every `infra/env/*/people/` and the template.

**Process:**

1. A pull request changes the files. GitHub requests a review from the file's owner in `.github/CODEOWNERS` (one file per group, so each domain can get its own approver). Enforcing that approval needs a paid GitHub plan for a private repository; until then the operator checks it.
2. Merge into main.
3. `make access-plan` (refuses people files that differ from `origin/main` or are untracked, unless `ALLOW_UNMERGED_PEOPLE=1`), then `make access-apply`.
4. The affected users sign in again for the new groups or roles to appear in their tokens.

**Teams** (`teams.yaml`, `teams.tf`): `azuread_group.team` creates one security group per key, named `<group_name_prefix>team-<key>` (e.g. `stss-pilot-team-hr-london`), with a description and owners = the file's owners plus the operators (authoritative, so a team is never left without an owner). Terraform ignores its members (`ignore_changes = [members]`): the team's owners add and remove people themselves in the Azure portal or My Groups, with no pull request and no apply. Listing `- team: <key>` in a group file nests the team into that platform group; its members get the group's access because the `groups` claim is transitive (the APIM gate and the document filters see them). Team rules: key in lower-case words joined by hyphens, group name at most 120 characters, a description and at least one owner.

**Directory roles** (`directory-roles.yaml`, `directory_roles.tf`): role name → users. Only least-privilege built-in roles are allowed: Application Administrator, Cloud Application Administrator, Directory Readers, Global Reader, Groups Administrator, Guest Inviter, Helpdesk Administrator, Reports Reader, Security Reader, User Administrator. Global Administrator, Privileged Role Administrator and the other privileged roles stay out of Terraform (assigned by hand, to break-glass accounts). `azuread_directory_role` activates a listed role in the tenant if needed; the assignments are authoritative for what the file lists (holders assigned by hand are not touched). Applying a non-empty change needs Privileged Role Administrator (or Global Administrator) on the operator's own account. Dev lists none. Prefer a team's ownership to a tenant-wide role.

**Access review** (Entra ID Free has no access reviews): `scripts/access_review.py` (standard library and `az rest`, read-only) finds every group named `<group_name_prefix>*`, lists its owners, direct members (users and nested teams) and every user who gets access through it (transitive), takes each user's last chatbot turn from the `turn_started` records in `AppTraces` (`caller_oid`; window at most 30 days, the workspace retention), and flags disabled accounts, inactive users, guests and groups without owners. It writes `report.md` and `snapshot.json` and never changes anything: removals go through the people files.

- `make access-review`: as the operator (`az login`), output in the gitignored `infra/env/<stage>/access-review/`; the workspace comes from the platform output `log_analytics_workspace_guid`.
- `.github/workflows/access-review.yml`: Mondays 06:00 UTC and on demand, in environment `dev-access-review` (main only), skipped unless the repository variable `ACCESS_REVIEW_ENABLED` is `'true'`; the report goes to the job summary and an artifact kept 90 days (the membership history Entra ID Free does not keep). Its identity is the `review` CI identity above (`github_environments.review`).

### One-off migrations

- `modules/messaging/moved.tf` (agent registry): `moved` blocks from `azurerm_servicebus_subscription.hr` / `.research` and their rules to `azurerm_servicebus_subscription.specialist["hr"]` / `["research"]` and `specialist_filter[...]`. Nothing is recreated (dev plan: 4 moved, 0 destroyed). Delete the file once every stage has applied it.

Put a future one here while it exists; import files with object IDs go in `infra/access/imports_*.tf` (gitignored).

**History (kept for reference):** on 2026-11-22 `infra/apim_logger_migration.tf` retired APIM's key-based App Insights logger `appi-<prefix>` after the diagnostic moved to the managed-identity logger `appi-mi-<prefix>`: it forgot the old logger (`removed`, `destroy = false`) and deleted it with an `azapi_resource_action` (`DELETE`, `depends_on = [module.apim]`), because a plain destroy raced the diagnostic's update and APIM refused it (logger still attached). Applied in dev, then deleted. The move of people and CI identities from the platform to `infra/access` (2026-11-10) adopted the existing objects; nothing was destroyed or recreated, so sign-in, group access and CI kept working. `infra/access_migration.tf` (platform, `removed { lifecycle { destroy = false } }`) forgot the GitHub deploy identity (`azuread_application_registration.github_deploy`, its service principal, `github` federated credentials, `github_deploy` role assignments, `github_deploy_agent`), the people's app role assignments (`agent_app_user`, `ingestion_user_agent`) and the operators' data-plane roles (`deployer_kv_crypto`, `ingestion_storage`, `ingestion_search_service`, `ingestion_search_data`, `deployer_frontend_storage`). The gitignored `infra/access/imports_migration.tf` (`import`, generated from the platform state) adopted them at their new addresses: the deploy identity (`azuread_application_registration.github["deploy"]`, its service principal and federated credential, `azurerm_role_assignment.github["deploy:*"]`, `github_deploy_agent`), `chatbot_user`, `ingestion_user`, `azurerm_role_assignment.operator`, `azuread_application_owner.platform` and the group memberships (`azuread_group_member.agent_users`, `.documents`). The platform's groups stopped setting `members` (and `owners` moved from "whoever runs Terraform" to `entra_owner_ids`). Dev, the only stage deployed, applied both; both files were deleted on 2026-11-17, once the platform state held none of the removed addresses and the access state all 27 imported ones. Staging and prod start directly with `infra/access` and need neither.

### CI/CD

The platform configuration also runs in GitHub Actions (Terraform 1.17.0, `TF_DATA_DIR=.terraform-dev`, `-lock-timeout=5m`, OIDC sign-in, no secrets); `infra/access` never does.

| Workflow | Terraform jobs |
|---|---|
| `ci.yml` (push to any branch but `main`, PRs to `main`, `workflow_call` from `cd.yml`) | `terraform`: `fmt -recursive -check`, `init -backend=false`, `validate`. `plan`: dev, plan identity, environment `dev-plan`, only when the repository variable `TF_PLAN_ENABLED == 'true'` (and not for forks); plan text in the job summary |
| `cd.yml` (push to `main`, or by hand) | `checks` (`ci.yml` with `skip_plan`) → `plan` (`dev-plan`, `-detailed-exitcode`, plan saved as an artifact for 1 day) → `apply` (`dev-infra`, only in a manual run with the `apply` input ticked and a plan with changes) → `deploy` (`deploy.yml`, `ingest: false`, `phoenix` only when `backend/eval/phoenix/` changed or the `phoenix` input is ticked). A push whose plan has changes stops before deploy. `skip_terraform` skips plan and apply (Terraform applied by an operator). Concurrency group `tfstate-dev` |

Both plan jobs fail if the initialized backend is not `azurerm`, so CI never plans against an empty local state.

`access-review.yml` runs no Terraform: the weekly read-only access review (Mondays 06:00 UTC and by hand; environment `dev-access-review`, main only; only when `ACCESS_REVIEW_ENABLED == 'true'`). See [People: who may do what](#people-who-may-do-what).

### tf-script.sh

`scripts/tf-script.sh` (moved from `infra/tf-script.sh`) is the operator's unattended apply of the platform configuration for one stage. Run it with `bash scripts/tf-script.sh` (from any directory: it changes into `infra/` itself). Platform only: people and CI identities are `make access-plan` / `make access-apply`.

| Step | What it does |
|---|---|
| Strict mode | `set -euo pipefail`; unknown arguments exit 2; `--help` prints the usage header |
| Stage | `TF_STAGE` (default `dev`); exports `TF_DATA_DIR=.terraform-<stage>`. Needs `env/<stage>/stage.tfvars` and `env/<stage>/backend.hcl`, exits if either is missing or still contains `<...>` placeholders. Optional overrides `TF_SUBSCRIPTION_ID`, `TF_TENANT_ID` (passed as `-var`, so they win over the stage file) |
| PATH | Prepends `~/bin` (where terraform is installed on the operator's machine); exits if `terraform` is not found |
| `--init` | Runs `terraform init -input=false -backend-config=env/<stage>/backend.hcl` first (new stage, module or provider) |
| Apply | `terraform apply -input=false -auto-approve -var-file=env/<stage>/stage.tfvars` (plus any overrides). **No plan review and no confirmation**: run `make tf-plan` first |
| Background (default) | `nohup ... > tf-apply.log 2>&1 &` in `infra/`, prints the PID and returns at once; the apply survives closing the terminal |
| `--foreground` | Waits, prints the last 5 log lines and exits with terraform's exit code |

Follow it with `tail -f infra/tf-apply.log`; the run ends with `Apply complete! Resources: …` or an `Error:` block. The log is overwritten on every run and is not committed (the old `infra/tf-apply.log` and the root `tf-apply.log` were deleted from the repository). After the apply, roll out with `make acr-build rollout deploy-frontend` (the header no longer mentions `make min-replicas`, which is not needed: see [container_apps](#container_apps--agent-runtime)). Terraform's state lock (a lease on the stage's state blob) stops a second concurrent run, from this machine or from CI/CD. Before 2026-11-02 the script ended in a dangling `&&` (a bash syntax error when run as a file) and only worked when pasted into a shell.

### Things to know on apply

| Situation | What happens / what to do |
|---|---|
| First apply creating the task-token keys | Whoever applies needs `Key Vault Crypto Officer`, now granted by `infra/access` (operators, CI apply identity), not by the platform. On a new stage, or right after `make access-apply`, key creation may fail with 403 (missing role or propagation); re-run `make tf-apply`. The apply after the async change created `task-token-supervisor` and its `specialist_task_token["supervisor"]` assignment |
| Content Safety gains `custom_subdomain_name` | Account is **replaced** (new keys, endpoint `https://cs-<prefix>.cognitiveservices.azure.com/`); moderation is unavailable for a few minutes |
| Workbook / query-pack queries | Stable `uuidv5` names; one-time replacement when moving from `uuid()` |
| Container apps | Any env change creates a new revision with the image currently deployed (Terraform ignores the image after creation; `deploy.yml` / `make rollout` set it). The agents stay at `min_replicas = 1` (Terraform's value); MCP at 0 |
| Images | Terraform does not build images; `*_image` must exist in ACR before the apps can start |
| Async intake (deploy together) | The facade URLs, `TASK_STORE_*`, `SUPERVISOR_INBOX_SUBSCRIPTION` and `TASK_TOKEN_KEYS` through `/keyvault` create new revisions; old images do not understand them. Roll out new images **and** the new SPA together with the apply (`make acr-build rollout deploy-frontend`): the old SPA expects the answer in the POST response and cannot handle 202 + polling |
| MCP ingress internal → external | Changes the MCP FQDN (`ca-<prefix>-mcp.<env domain>`, no `.internal.`); the `/mcp` facade's backend follows from `mcp_fqdn` in the same apply |
| Doc ingestion Function (first time) | One apply: `doc_ingest_events_enabled = true` can go with it, since events wait in the queue `doc-events` until the code is deployed (CD does). Re-ingest once so earlier documents get `source_blob`. Moving a stage from the old push subscription replaces `docs-to-doc-ingest` (its endpoint type changes): events raised during that apply are not delivered, so re-upload anything changed then |
| Keyless storage | All five accounts (docs, web, state, the Function's `st<prefix>func` and the dead-letter `st<prefix>evdl`) have shared keys disabled: anything still using an account key or SAS (old scripts, Storage Explorer with keys, `az storage ... --auth-mode key`) fails with `KeyBasedAuthenticationNotPermitted`. Use `--auth-mode login` and a data-plane role |
| Static website step | `terraform_data.frontend_static_website` runs `az storage blob service-properties update --auth-mode login` on the applying machine: it needs the Azure CLI signed in and Storage Blob Data Contributor on `st<prefix>web` (operators get it from `infra/access`). It reruns only when the account is replaced |
| Data-plane roles for people and CI | Granted by `infra/access` and take a few minutes to propagate before `make ingest_local`, `make deploy-frontend` or the workflows can use them |
| MCP Key Vault secrets | `key_vault_secret_policy` drives one `mcp_kv_secret` role assignment per listed secret; create the secret in Key Vault first, or the assignment fails |
| MCP `KEY_VAULT_SECRET_POLICY` | New env var on the MCP app (new revision); the default `{}` denies every `key_vault` secret until you set `key_vault_secret_policy` |
| `web_search` module (`azapi`) | Run `terraform init` first (new provider). Writes to the Foundry account are serialized and retried on `RequestConflict`; the Bing resource retries until the `Microsoft.Bing` registration completes. The Bing key is stored in state |
| Entra group members | The files under `people/agent-users/`, `people/documents/` and `people/env/` are authoritative in `infra/access` (portal-added members are removed on `make access-apply`; to let people manage members themselves, use a team group from `people/teams.yaml`, whose members Terraform ignores). Users need a new token (sign in again) before new groups appear in their claims; re-run `make ingest_local` if the document groups were just created |
| Platform access gate instead of app assignment | The agents app has `app_role_assignment_required = false`, and APIM admits users by their groups (`apim_platform_access.tf`). Apply the platform first (gate on, assignment off), then `make access-apply` (removes the `chatbot_user` `User` role assignments; dev plan: 5 destroyed); the other order locks users out in between. Group and `Agent` role changes need the affected users to **sign in again** (chatbot, `az login` for `make ingest_local` and `AGENT_TOKEN`). A user in no agent user group and no env group gets 403 from APIM |
| Group naming rules | `terraform_data.group_rules` (`modules/identity/group_rules.tf`) fails the plan when a group name does not match `<group_name_prefix>[a-z0-9]+(-[a-z0-9]+)*`, a description is empty, two groups share a name or `entra_owner_ids` is empty |
| `platform-user-groups` | Rebuilt from the agent user groups and env groups on every apply; a new specialist's group is admitted by the gate after the apply that creates it. At most 4,096 characters (about 110 groups), else the plan fails |
| GitHub OIDC identities | `<prefix>-github-deploy`, `-github-plan`, `-github-terraform` (and `-github-access-review` when `github_environments.review` is set), created by `infra/access` (the deploy identity moved there from `modules/identity/github.tf` on 2026-11-10, adopted with import blocks, nothing recreated). The workflows sign in with OIDC and need no secrets; `infra/access/github_settings.tf` sets each GitHub environment's `AZURE_CLIENT_ID` and the other variables |
| `entra_owner_ids` | Required root variable. Changing it updates the owners of the groups and the agents, frontend and MCP service principals in place. Leaving the CI apply identity out means CI can no longer manage those objects (`Application.ReadWrite.OwnedBy` works only on what it owns) |
| Plans after the plan-noise fixes | `workload_profile_name = "Consumption"` (container apps, curator job), disabled metric categories on diagnostic settings, no explicit `hidden-link` tag on web tests and no empty APIM diagnostic blocks remove the diffs that every plan used to show for these resources |
| Kill switch state on apply | `kill-switch-state` has `ignore_changes = [value]`: an apply never resets or releases an engaged kill. The first apply created it empty. Destroying the module (or recreating APIM) does lose the state |
| `kill-switch-agent-ids` | Rebuilt from the MI client IDs on every apply; recreating an identity (`id-<prefix>-<agent>`) updates it automatically |
| Kill switch rules | Created against `sentinel_workspace_id`, so after `azurerm_sentinel_log_analytics_workspace_onboarding.sentinel` |
| MCP kill switch token | Needs `mcp_kill_switch_reader` (`KillSwitch.Read`). The first attempt used a default-access assignment (`mcp_default_access`), which Entra refused with `Request_BadRequest: Permission being assigned was not found on application` (seen in the `tf-apply.log` of that run, no longer in the repository); replaced by the app role on 2026-11-02. Until MCP has a token it fails closed: every tool call returns 503 |
| Audit envelope table | `StssTurnEnvelope_CL` is an `azapi` resource; a column change in `envelope_columns` must also change the DCR stream, `kql/turn_envelopes.kql` and `backend/audit_envelope/schema/envelope.schema.json` (Phase 8.3 checks they match) |
| Curator job | Created with `:latest`, then its image is ignored by Terraform (`ignore_changes`, as the memory job and the kill-switch job): `deploy.yml` (`agents`) and `make rollout` run `az containerapp job update --image` for it. A run with no image in ACR fails and is retried once |
| Automatic containment | Three steps: apply (job, playbook, connections, rules; no automation rule), `make access-apply` (writer, starter, Responder and Sentinel roles) and authorize `con-<prefix>-office365` once in the portal, then `kill_switch_automation_enabled = true` with `kill_switch_approvers` and apply again. The automation rule's precondition fails the plan while approval is on and no approver is listed |
| Phoenix | `prevent_destroy` on the PostgreSQL server and database: a plan that would replace them fails. Turn on `phoenix_export_enabled` only after `make phoenix-ingest-key` stored `phoenix-ingest-key` (the Key Vault references and secret roles point at it). Phoenix's image is rolled out by `make phoenix-rollout` / `deploy.yml` with `phoenix`, not by `make rollout` |
| New container app settings | `KILL_SWITCH_STATE_URL`, `KILL_SWITCH_TOKEN_SCOPE` (all four apps) and `AGENT_ROLE = mcp` create new revisions; roll out images that contain `stss_kill_switch` (`make acr-build rollout`), since old images ignore the settings |

**History (kept for reference):** on 2026-11-10 the storage accounts moved from `azurerm_storage_account` / `azurerm_storage_container` to `azapi_resource` (`module.core.azapi_resource.docs`, `.hrdocs`, `.frontend`, `.state`, `.supervisor_tasks`) through a one-off `state_storage_migration.tf` (`removed` blocks that skipped destroy and refresh, plus `import` blocks); nothing was recreated and the file was deleted after the apply. On 2026-11-01 the secretless change planned **14 to add, 14 to change, 46 to destroy**. The 46 destroys were expected: the three tool APIs (`search`, `key_vault`, `storage`) with their policies, releases and 18 pass-through operations, the four subscriptions (3 tool + shared), five named values (`search-endpoint`, `key-vault-url`, `storage-docs-endpoint`, and the unused `content-safety-endpoint` / `content-safety-key`) and ten role assignments (`agent_aoai` ×3, `mcp_aoai`, `agent_kv` ×3, `apim_search`, `apim_kv`, `apim_storage_docs`). `specialist_agent` was moved to `agent_role`, not recreated. New images had to be rolled out right after (old images called the removed APIs and used the user's token for `/openai`).

---

## After apply

1. **Build and push images** (no local Docker needed): `make acr-build` builds the four service
   images (from `backend/`), the curator (`audit/turn-curator`, from
   `backend/audit_envelope/curator`), the memory job (`jobs/memory-builder`) and the kill-switch
   job (`jobs/kill-switch`) in ACR, tagged `TAG` (default `latest`) and the git short SHA.
   Phoenix's image: `make phoenix-image`. One by hand (quote `"${1}:latest"` in zsh:
   `"$1:latest"` applies zsh's `:l` modifier and pushes to the wrong repository):

   ```bash
   az acr build \
     --registry crstsspilot \
     --image "agents/supervisor:latest" \
     --file backend/agents/supervisor/Dockerfile \
     backend/
   # repeat for agents/hr (specialist_hr), agents/research (specialist_research),
   # mcp-server (backend/mcp_server/Dockerfile); the curator builds from its own folder:
   az acr build \
     --registry crstsspilot \
     --image "audit/turn-curator:latest" \
     backend/audit_envelope/curator
   ```

   Check `az acr repository show --name crstsspilot --image agents/supervisor:latest --query lastUpdateTime -o tsv` before rolling out.

2. **Roll out:** `make rollout` updates the four apps to `REGISTRY/<repo>:TAG` with a fresh
   revision suffix (`r<MMDDHHMM>`; the suffix forces a pull of a moved tag) and points the
   curator, the memory job and (if it exists) the kill-switch job at their images
   (`az containerapp job update`; the next run uses it). Phoenix: `make phoenix-rollout`.
   One by hand:

   ```bash
   az containerapp update \
     -n ca-stsspilot-supervisor \
     -g rg-stss-architecture-design \
     --image "crstsspilot.azurecr.io/agents/supervisor:latest" \
     --revision-suffix "rel$(date +%m%d%H%M)"
   ```

3. **Deploy the SPA** in the same change as the backend images (the SPA posts, gets `202` and polls `GET /a2a/tasks/{id}`; the old SPA expects the answer in the POST response and fails against the new supervisor, and the new SPA fails against the old one): create `frontend/.env.local` with `VITE_AAD_TENANT_ID`, `VITE_AAD_CLIENT_ID` (`frontend_app_id`), `VITE_API_SCOPE` (`agent_access_scope`), `VITE_API_BASE_URL=/supervisor`, then `make deploy-frontend` (needs you in `people/operators.yaml`: Storage Blob Data Contributor on `st<prefix>web`, from `infra/access`). Use the app through `frontdoor_url` (on the raw static-site URL, `/supervisor` calls 404).

   Replicas need no step any more: Terraform keeps every agent at `min_replicas = 1`, and an apply no longer resets them. `make min-replicas` still exists (hr and research, `--min-replicas 1`) but is a no-op against this configuration.

4. **Create the search index and load documents:** `make ingest_local` (settings from the Terraform outputs of `STAGE`; runs as you, with the operator data-plane roles that `infra/access` grants to the operators; embeddings through `/openai` need you under `ingestion` in `people/app-roles.yaml` and a fresh `az login`; fails if any document cannot be embedded). Blob uploads use your Entra credential (`DefaultAzureCredential`): the docs account has no keys.
5. **Access:** in a pull request, edit `infra/env/dev/people/` (see [People: who may do what](#people-who-may-do-what)): `agent-users/<agent>.yaml` (who may use each specialist, and so the chatbot through the APIM gate), `documents/<group>.yaml` (who may read restricted HR documents), `env/<group>.yaml` (Contributor on the resource group), `app-roles.yaml` (`ingestion`: who may run `make ingest_local`; `phoenix`), `operators.yaml`, `teams.yaml`, `directory-roles.yaml`. After the CODEOWNERS approval and the merge, `make access-plan` and `make access-apply` (the access configuration, not the platform; `GITHUB_TOKEN` must be set). Users get the new groups and roles at their next sign-in. `make access-review` reports who has access and who has not used it.
6. **Smoke test:** `AGENT_TOKEN=$(az account get-access-token --resource api://stss-pilot-agents --query accessToken -o tsv) ./scripts/test.sh phase6`. Checks 6.15–6.25 query Log Analytics and Sentinel (need Log Analytics Reader and the `log-analytics` CLI extension); 6.12 expects 200 or 403 depending on whether `AGENT_TOKEN` carries the `Agent` role; 6.32–6.34 check the APIM platform access gate (no app assignment, `platform-user-groups` lists the agent user groups, the fragment exists), that only APIM can reach Azure OpenAI, and MCP's scoped roles with `az`; `OUTSIDER_TOKEN` (a user in no agent user group and no env group) enables 6.31 (APIM answers 403); 6.46 runs the access review; `APP_ONLY_TOKEN` enables 6.13 (any tenant service principal can get one now that the app does not require assignment); `SENTINEL_DRILL=1` runs the 6.21 brute-force drill (creates a real Sentinel alert). `./scripts/test.sh phase7` runs the kill switch suite (state, manifest, enforcement, controller, the APIM policy files, every choke point); `./scripts/test.sh phase8` the audit envelope (KQL on live data, the module and curator deployed; `AUDIT_ENVELOPE_WAIT=1` waits about 30 minutes for a stored envelope, 8.11).
7. **Kill switch check:** `make kill-switch-status` (should list no kills). A live drill (`engage ... --verify`, then `release-all` and `verify --released`) is described in [`backend/kill_switch/README.md`](../backend/kill_switch/README.md); it really stops traffic.
8. **Audit envelope check:** after a chat turn, `StssTurnTimeline("<X-Turn-Id>")` in Log Analytics shows it at once; `StssTurnEnvelope | where TurnId == "<id>"` after the curator's next run past the 15-minute lag. Check job runs with `az containerapp job execution list -n caj-stsspilot-turn-curator -g rg-stss-architecture-design -o table`.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `az account get-access-token --resource api://stss-pilot-agents` → `AADSTS65001` / `AADSTS650057` | Azure CLI not pre-authorized for the agents API | `preauthorize_azure_cli = true` and apply |
| Key Vault key creation 403 on apply | The applying identity lacks `Key Vault Crypto Officer` (granted by `infra/access` to the operators in `people/operators.yaml` and the CI apply identity), or it is still propagating | `make access-apply` if missing; re-run `make tf-apply` |
| Supervisor 500 `Name or service not known` (Content Safety) | Endpoint without custom subdomain | Content Safety needs `custom_subdomain_name` (present) |
| The task fails with "I encountered an issue…" and the supervisor logs `Timed out waiting for specialist response` | Specialist not receiving from Service Bus (replica down, scaled to 0 by hand, or failing to unseal / reach APIM) | Check the replica count (Terraform sets 1), specialist logs (`hr: received task …`) and the subscription's active/dead-letter counts |
| Task stays `submitted`, then GET reports it failed (timed out) | Supervisor inbox worker not receiving from `supervisor-inbox` (replica down, missing `supervisor_inbox_receive`, old image without the inbox worker), or the message expired (5-minute TTL) | Check the supervisor logs and the `supervisor-inbox` active/dead-letter counts; `make rollout` with the current image |
| Chat shows an error right after the POST, or never polls | Old SPA against the new supervisor (it expects the answer in the POST response) | `make deploy-frontend` with the current frontend |
| `GET /a2a/tasks/{id}` → 404 | The task belongs to another user (reported as missing), or the ID is wrong | Poll with the token of the user who submitted it |
| Supervisor 503 on `GET /a2a/tasks/{id}` (log `Task <id> status unavailable`), or POST failing | The supervisor cannot reach the table: `/tables` facade 401/403, missing `supervisor_task_table`, or `TASK_STORE_ENDPOINT` wrong | Check the supervisor logs; `az role assignment list --assignee <supervisor MI> --scope <table ID>` |
| 401 from an outbound facade (`/keyvault`, `/content-safety`, `/tables`, `/feedback-blob`, `/blob`, `/search`, `/foundry`, `/mcp`) | Token for the wrong audience, or no token | The app must request a token for the backend's own audience (e.g. `https://vault.azure.net`); APIM forwards it unchanged |
| 403 from an outbound facade | The caller's `azp` / `appid` is not in that facade's allow-list (`apim_outbound.tf`), e.g. a specialist calling `/search`, or an identity recreated with a new client ID before the policy was re-applied | Re-apply (the allow-lists are built from the current client IDs); call only the facades the identity is listed for |
| 403 from the backend behind a facade | The caller passed APIM but lacks its own data-plane role | Check that identity's role assignments (the facade does not use APIM's identity) |
| `KeyBasedAuthenticationNotPermitted` | A client used an account key or SAS on a keyless storage account | Use Entra (`--auth-mode login`, `DefaultAzureCredential`, Storage Explorer signed in with Entra) and a data-plane role |
| Apply fails in `terraform_data.frontend_static_website` | Azure CLI not signed in on the applying machine, or no blob data role on `st<prefix>web` | `az login`; be in `people/operators.yaml` (or the CI identity's roles); re-run |
| `/openai` 403 from APIM for an agent | Its MI lacks the `Agent` role | `openai` missing from its `calls` in `infra/agents.yaml` (`agent_role` is granted only to agents that list it); add it and apply |
| `/openai` 403 from APIM with a user token | Expected: only the `Agent` role is admitted, users reach the LLM through the agents | For `make ingest_local`: add yourself under `ingestion` in `people/app-roles.yaml` (pull request, merge), `make access-plan access-apply`, `az login` again |
| 403 with `"detail": "You do not have access to the STSS assistant yet..."` on `/supervisor` (the chatbot shows it) or `/governance` | The platform access gate: the token has no app role other than `User` and its `groups` claim has no group of `platform-user-groups` (not in an agent user group or env group, directly or through a team; token issued before the membership change; or more than 200 groups, so no `groups` claim). APIM traces `platform_access_denied oid=<oid>` (source `stss-platform-access`) | Add the user to `people/agent-users/<agent>.yaml` (or to a team listed there), merge, `make access-plan access-apply`; the user signs in again. Operators using the kill switch CLI need an agent user group or env group too |
| `AADSTS50105` at sign-in | The agents app still requires assignment (platform not applied with the gate) | `make tf-apply` (gate and `app_role_assignment_required = false`) before `make access-apply` |
| MCP tool 403 from Search / Storage / Key Vault | Role missing or still propagating; Key Vault secret not in `key_vault_secret_policy`; or the facade's allow-list (see above) | Check `mcp_search_index` / `mcp_storage_docs` / `mcp_kv_secret`; wait a few minutes after apply |
| `/openai` 400 `Unsupported parameter: 'max_tokens'` | Reasoning model parameters | Don't send `max_tokens` / non-default `temperature` |
| Apps run old code after a rollout | `:latest` not rebuilt, or pushed to a wrong repository | Check `lastUpdateTime`; rebuild; new revision suffix |
| `make deploy-frontend` permission error | Missing data-plane role | Be in `people/operators.yaml` (`infra/access` grants Storage Blob Data Contributor on `st<prefix>web`); `make access-apply`, wait for propagation |
| No `FrontDoor*` rows in `AzureDiagnostics` | Front Door logs not arriving (seen 2026-10-31) | Check `ds-<prefix>-frontdoor` in the portal |
| Fallback answer and a `delegation_denied` event right after adding a user to a group | Token issued before the membership change | Sign in again (`unset AGENT_TOKEN` for `test.sh`) |
| 409 `RequestConflict` on the Foundry project or model deployment | Parallel writes to the `aif-<prefix>` account | Handled by the module's retry; re-run apply if it still fails |
| `web_search` error "web search is not configured" | `FOUNDRY_PROJECT_ENDPOINT` / `BING_CONNECTION_ID` empty on the MCP app | Apply the `web_search` module, then roll out MCP |
| 503 with `X-STSS-Kill-Switch: engaged` from APIM | A kill is engaged (global, agent `supervisor`, the model, or the calling agent) | `make kill-switch-status`; release with the CLI if approved. Not fixed by `terraform apply` (the value is ignored) |
| Every request fails (503 from the services, `kill_switch_blocked` with an "unavailable" reason; Sentinel "Kill switch failing closed") | A service cannot read `/governance/kill-switch` for 60 s: token error, APIM down, wrong `KILL_SWITCH_STATE_URL` | Check the app logs for the token/HTTP error; `az account get-access-token --resource api://stss-pilot-agents` and `curl -H "Authorization: Bearer …" <gateway>/governance/kill-switch` should return the JSON |
| MCP token error `invalid_scope` / AADSTS for `api://stss-pilot-agents/.default`; all tools 503 | MCP MI has no app role on the agents app (the platform access gate admits app tokens only with one) | `mcp_kill_switch_reader` must exist; apply, then restart MCP (`make rollout`) so it gets a fresh token |
| `Request_BadRequest: Permission being assigned was not found on application` on apply | A default-access (`00000000-…`) assignment, for a service principal or a user, on an app that declares roles | Assign an app role instead (as `mcp_kill_switch_reader` does) |
| `make access-plan` stops: `people/ not found` or `GITHUB_TOKEN not set` | Guard in the Makefile: every list is authoritative, and the GitHub provider needs a token | Copy `infra/env/people.example/` to `infra/env/<stage>/people/` and commit it; `export GITHUB_TOKEN=$(gh auth token)` |
| `make access-plan` stops: `infra/env/<stage>/people differs from origin/main` | The people files have unmerged or untracked changes: who may do what is what main says | Merge the pull request first and pull main; `ALLOW_UNMERGED_PEOPLE=1` only for an urgent removal or to review a branch's plan (say so in the pull request) |
| `infra/access` plan fails in `terraform_data.people_rules` | A people file breaks a rule: no operator, an entry without a valid object ID or name, a team where only users may stand, someone listed twice, a group file with no matching group, a bad `phoenix` role, a team without description or owner, a directory role not on the allow list | Fix the file as the error says; `python3 -m pytest backend/tests/test_people_access.py` (check 2.12) shows the same problems before the plan |
| `infra/access` apply fails on `azuread_directory_role_assignment` | The operator lacks Privileged Role Administrator (or Global Administrator) | Apply with an account holding it, or leave `directory-roles.yaml` unchanged |
| `infra/access` plan fails reading `access_targets` | The platform state has no `access_targets` output yet (platform not applied with the current code) | `make tf-apply` first |
| Plan against the wrong state, or `Backend initialization required` | `TF_DATA_DIR` not set (Terraform uses `infra/.terraform`) or set to another stage | Use the make targets, or `export TF_DATA_DIR=.terraform-<stage>`; `make tf-init STAGE=<stage>` |
| APIM 500 / generic `Request failed` on every API call after editing the state by hand | `kill-switch-state` is not valid base64 JSON; the fragment throws (fail closed) | Write the state only with `python -m stss_kill_switch`; `release-all` rewrites a valid state |
| `StssTurnEnvelope` empty or stale | Curator job failing (image missing, role propagation) or the lag not passed yet | `az containerapp job execution list -n caj-<prefix>-turn-curator …`; job logs in `ContainerAppConsoleLogs_CL`; check `curator_query` / `curator_ingest` / `curator_pull`; use `StssTurnTimeline` meanwhile |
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
The manifest tags documents with group names (`hr-admins`, `people-managers`) or `public`. `make ingest_local` maps each name to the object ID of the Terraform-managed group (`document_group_ids` output → `DOCUMENT_GROUP_IDS`) and stores the IDs; an unmapped name stops ingestion. `public` documents are visible to everyone. Documents uploaded to `hr-docs` are indexed by the doc ingestion Function instead (see [doc_ingest](#doc_ingest--event-driven-document-ingestion)): there the blob's `group_ids` metadata (object IDs or `public`) is the ACL, and a blob without valid `group_ids` is not indexed.

### 3. MCP query filtering
MCP takes the caller's groups from the `groups` claim of the validated OBO token (never from headers or the body) and filters:
```
$filter=group_ids/any(g: search.in(g, '{group1},{group2},public'))
```
A caller with no groups (or a groups-overage claim) sees only `public` documents.

### 4. Identity propagation
```
Frontend (user token) → APIM (validate-jwt, platform access gate)
  → Supervisor intake (user + gateway tokens, OBO)
  → Service Bus supervisor-inbox (MCP token sealed with the supervisor's key)
  → Supervisor inbox worker → Service Bus (MCP token sealed per specialist)
  → Specialist (unseal, verify, delegation policy) → APIM /mcp
  → MCP (MCP-audience token, groups claim) → APIM /search (MCP MI token)
  → AI Search (filtered by group_ids)
```

---

## Limitations and tradeoffs

| Area | Limitation | Impact |
|---|---|---|
| APIM SKU | Consumption | No VNet integration (backends, including every facade backend, over public endpoints with public network access enabled; supervisor and MCP need external ingress), no zone redundancy, no static outbound IP, 60 s timeout, no `rate-limit-by-key`/`quota-by-key` (per-user limits done by the supervisor and MCP); without subscription keys `/openai` has no gateway rate limit (deployment quota and token budget alert instead) |
| Agent scaling | `min_replicas = 1`, HTTP scale rule only | Every agent pulls from Service Bus and nothing wakes a replica at 0, so one replica per agent always runs (and is billed). Scaling above 1 follows HTTP concurrency, not queue length; a KEDA `azure-servicebus` scale rule would allow scale-to-zero and queue-based scaling |
| Asynchronous requests | 202 + polling | The client polls (Retry-After 2 s, backoff to 5 s, gives up after 6 minutes); a request the inbox worker never picks up expires after 5 minutes on Service Bus and is reported failed after `TASK_RESULT_TIMEOUT_SECONDS` (600 s). Task state is kept in `supervisortasks`; Terraform sets no retention or cleanup for it |
| Outbound through APIM | Every HTTP call of the agents and MCP passes the gateway | Adds a hop and the Consumption limits (60 s timeout, cold start) to Key Vault, Content Safety, Search, Blob, Foundry and MCP calls; an APIM outage or a global kill stops them all. MCP has a public ingress (it still validates the OBO token, and `/mcp` admits only the agents app's tokens) |
| WAF SKU | Standard | No managed rule sets, bot manager or body inspection: custom signature rules (scanner paths and agents, path traversal, SQL injection and XSS in the query string, unused methods) and per-IP rate limits only. The two "WAF" metric alerts count total Front Door requests |
| Front Door logs | Not arriving as of 2026-10-31 | WAF Sentinel rule and WAF/Front Door saved searches have no data until fixed |
| Service Bus SKU | Standard | No private endpoint; public endpoint with Entra auth |
| Token in Service Bus | Specialists need a user-derived token for MCP | MCP-only token sealed per specialist (AES-GCM + Key Vault RSA wrap); readers and the dead-letter queue see ciphertext; 5-minute TTL; supervisor's role also allows unwrap |
| Identity model | One API registration for three agents, one for MCP | No per-agent audience; document access enforced in code via group filters |
| Search SKU | Basic | Up to 3 replicas, no semantic ranker; local (key) auth still enabled alongside RBAC (no service uses the keys; `SEARCH_API_KEY` is local dev only) |
| Remaining keys | Bing key (Foundry connection) | In Terraform state (as are the account keys of Content Safety and Search); Content Safety and Search still have keys enabled, unused by the services. The storage accounts have shared keys disabled |
| Platform access | No app assignment (group assignment needs Entra ID P1); APIM gate on group membership (`stss-platform-access`) | Any tenant user gets an agents-app token; the gate refuses those outside the agent user and env groups on `/supervisor` and `/governance`. `platform-user-groups` holds about 110 groups at most; users in more than 200 groups (no `groups` claim) are refused |
| People and access review on Entra ID Free | Membership in committed YAML (`infra/env/<stage>/people/`), CODEOWNERS approval checked by the operator (enforcement needs a paid GitHub plan for a private repository), weekly `access_review.py` | No Entra access reviews, naming policy, PIM or last sign-in data: inactivity comes from chatbot turns in Log Analytics (30 days at most); directory roles are standing assignments |
| AOAI | GlobalStandard chat deployment | Data may be processed in any Azure region; reasoning model rejects `max_tokens`/`temperature` |
| Content Safety | F0 | One free account per subscription; rate-limited; replaced when its subdomain changes |
| Web search | Grounding with Bing Search via a Foundry agent | Queries leave Azure for Bing (its terms), billed per query; Bing key in Terraform state; Foundry account on a public endpoint, no diagnostic setting |
| Network | NSGs without custom rules, no flow logs | Flow logs need azurerm ≥ 4.0 (VNet flow logs) |
| Availability tests | APIM test targets the gateway status endpoint `<gateway>/internal-status-0123456789abcdef` | Checks the gateway, not the backends; the end-to-end path is covered by Phase 6 |
| Sentinel / Log Analytics | Pay per GB | App logs (INFO) add volume; noisy SDK loggers are kept at WARNING |
| Telemetry privacy | Regex redaction | Names and free-text personal data in prompts/answers are not masked |
| Storage | LRS | No geo-redundancy |
| State | Remote, one account for dev and staging | Prod's own state account is not created yet; anyone with Storage Blob Data Contributor on the container can read every dev/staging state, which holds the Bing key and other sensitive values |
| Budget | Hard-coded `start_date` | Update before it is in the past |
| Unused settings | `content_safety_*` variables | Can be removed in a cleanup |
| Access split | Two configurations, applied in order | A new stage needs platform → access → platform (see [Access configuration](#access-configuration)); people and CI identities change only when an operator runs `make access-apply` |
| Kill switch, APIM | Checked in APIM: global, agent `supervisor` (on `/supervisor`), model and calling agent (on `/openai` and the facades), route `*:<facade>` (facades). The agent manifest lists no facade names except `mcp`, so the CLI cannot engage `*:keyvault` and the like | Other route kills, and kills of `hr` / `research` traffic on `/mcp` (whose token names the agents app, not the agent), are enforced in the services, up to `KILL_SWITCH_REFRESH_SECONDS` (5 s) late |
| Kill switch, services | Fail closed after 60 s without a readable state | An APIM or Entra outage stops the agents as if globally killed (by design) |
| Kill switch, state | Plain (non-secret) named value; any principal passing the platform access gate can read it through `/governance` | Reveals engaged scopes and incident IDs to the services, agent user group and env group members; writes need ARM rights on APIM, audited in the Activity Log but not alerted by Azure Monitor |
| Kill switch, triggering | Manual (CLI), plus one automatic kill: `route *:web_search` from *Web egress blocked across users*, after an email approval ([kill_switch_automation](#kill_switch_automation--automatic-containment)) | Every other kill and every release is manual. The approval email depends on one delegated Outlook token (`con-<prefix>-office365`): if it expires, automatic kills fail closed (nothing engaged, *Automatic containment failed*). The rule has no suppression, so one burst can send up to three approval emails |
| Audit envelope | Curated 15+ minutes after a turn; window correlation for platform data | Not real time (use `StssTurnTimeline`); concurrent turns share window-correlated platform logs and metrics; the Logs Ingestion API accepts `TimeGenerated` only up to 2 days back |
| Audit envelope, cost | Extra ingestion: per-app metrics, OpenAI `RequestResponse`, the envelope table (90 days interactive, 365 total) | More Log Analytics / Sentinel GB; the envelope repeats data already in the source tables |
