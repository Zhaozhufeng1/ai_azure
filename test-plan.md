# IGM Pilot 1 — Test Plan

## Summary

Mirrors `scripts/test.sh` (one row per `check`; grouped checks list their files).

**Changed since the last Azure run: asynchronous requests (2026-11-10).** The supervisor no longer answers on the POST: `POST /a2a/tasks` returns `202` with a task ID, and the answer is read by polling `GET /a2a/tasks/{id}` until the task is `completed` or `failed` (the SPA does the same). Every agent gets its work from Service Bus (the supervisor from `supervisor-inbox`), and every outbound HTTP call of the agents and MCP goes through an APIM facade (`/content-safety`, `/keyvault`, `/tables`, `/blob`, `/search`, `/foundry`, `/mcp`). `test.sh` was updated on 2026-11-11 to match: one helper, `ask_supervisor`, submits a question and polls for its answer (6.14, 6.26–6.29, 6.31, 8.6); 6.6 now expects the `/search` facade's 401; new checks 3.12, 3.13 and 6.35. **Local phases 1–5 and 7, and the 37 Phase 8 unit tests, passed on 2026-11-11** (464 backend tests, 30 frontend tests). Phases 6 and 8 have not been run against the new deployment yet: their changed rows are ⏳. The results below from 2026-11-01/02 are for the synchronous design.

**Last full run: 2026-11-01 ~04:13–04:43 UTC** (`AUDIT_ENVELOPE_WAIT=1 ./scripts/test.sh all`), right after deploying everything on 2026-11-01: `terraform apply` of the [secretless change](#secretless-change-deployed-2026-11-01), the [kill switch](#phase-7-kill-switch) and the [Unified Audit Envelope](#unified-audit-envelope-deployed-2026-11-01) modules (03:5x UTC), then `make acr-build` (04:01–04:07 UTC, including the curator) and `make rollout` (04:10 UTC). **59 passed, 3 failed, 4 skipped** (all four opt-in). The 3 failures (6.14, 6.27, 6.28) have one cause: the MCP server's kill switch fails closed because its identity cannot get a token to read the kill switch state ([open issues](#open-issues-from-the-2026-11-01-run)).

**Phase 6 rerun: 2026-11-02**, after the fix for that issue (`terraform apply` adding the `KillSwitch.Read` app role for the MCP identity, then `make min-replicas`; no image change): **30 passed, 0 failed, 4 skipped** (all four opt-in). 6.14, 6.27 and 6.28 pass again.

Previous Phase 6 run: 2026-10-31 20:12 UTC, before the secretless change (27 passed, 4 skipped of 31 checks).

| Phase | Checks | Result |
|---|---|---|
| 1. Static analysis | 7 | ✅ 7 passed (2026-11-11) |
| 2. Backend unit tests | 2 (109 tests) | ✅ 2 passed (2026-11-11) |
| 3. Backend integration tests (mocked) | 10 (125 tests) | ✅ 10 passed (2026-11-13) |
| 4. Agent app tests | 3 (218 tests) | ✅ 3 passed (2026-11-13) |
| 5. Frontend tests | 1 (51 tests) | ✅ 1 passed (2026-11-13) |
| 6. End-to-end smoke tests | 43 | ⏳ not yet run since the asynchronous change. Last run 2026-11-02 (34 checks, synchronous design): ✅ 30 passed, ⏭️ 4 skipped (opt-in: 6.13, 6.21, 6.29, 6.31) |
| 7. Kill switch | 1 (129 tests) | ✅ 1 passed (2026-11-11) |
| 8. Unified Audit Envelope | 11 (37 tests) | ⏳ 8.3–8.4 unit tests pass (2026-11-11); the phase has not been run since the asynchronous change. Last run 2026-11-01: ✅ 11 passed (8.11 opt-in, run with `AUDIT_ENVELOPE_WAIT=1`) |

Run one phase with `./scripts/test.sh phase<N>`; `FAIL_FAST=true` stops at the first failure. Status: ✅ pass, ❌ fail, ⏭️ skipped, ⏳ changed or new, not yet run. "❌ expected" marks a check that fails only because its component is not deployed yet.

## Phase 1: Static Analysis & Compilation Checks

| # | Check | Command | Status |
|---|-------|---------|--------|
| 1.1 | Python syntax | `python3 -m py_compile <all backend .py>` | ✅ |
| 1.2 | Ruff lint | `python3 -m ruff check backend` | ✅ |
| 1.3 | Ruff format | `python3 -m ruff format --check backend` | ✅ |
| 1.4 | TypeScript compilation | `cd frontend && npx tsc --noEmit` | ✅ |
| 1.5 | Vite build | `npm --prefix frontend run build` | ✅ |
| 1.6 | Terraform validate | `terraform -chdir=infra validate` (providers from `make tf-init`: `TF_DATA_DIR=.terraform-<stage>`, default `dev`) | ✅ |
| 1.7 | Terraform format | `terraform -chdir=infra fmt -recursive -check` | ✅ |

## Phase 2: Backend Unit Tests (shared library)

`test.sh` runs 2.1–2.9 as one pytest check (109 tests) and 2.10 separately.

| # | Test | File | Tests | Status |
|---|------|------|-------|--------|
| 2.1 | Config loading | `tests/test_config.py` | 15 | ✅ |
| 2.2 | TaskMessage serialization | `tests/test_message_bus.py` | 10 | ✅ |
| 2.3 | Auth token validation and CallerContext | `tests/test_auth.py` | 12 | ✅ |
| 2.4 | Rate limiter | `tests/test_rate_limiter.py` | 14 | ✅ |
| 2.5 | Content safety | `tests/test_content_safety.py` | 13 | ✅ |
| 2.6 | A2A models and client | `tests/test_a2a.py` | 17 | ✅ |
| 2.7 | OBO token exchange | `tests/test_obo.py` | 15 | ✅ |
| 2.8 | Telemetry setup (traces, logs, metrics exporters) | `tests/test_telemetry.py` | 7 | ✅ |
| 2.9 | Delegation policy | `tests/test_delegation.py` | 6 | ✅ |
| 2.10 | Pytest warnings as errors | `pytest tests/test_config.py -W error::DeprecationWarning -W error::UserWarning -W error::FutureWarning` | — | ✅ |

## Phase 3: Backend Integration Tests (mocked)

| # | Test | File | Tests | Status |
|---|------|------|-------|--------|
| 3.1 | AoaiClient (chat, embed, managed identity, no subscription key header) | `tests/test_aoai_client.py` | 8 | ✅ |
| 3.2 | McpClient (tools, OBO, no user-token fallback) | `tests/test_mcp_client.py` | 9 | ✅ |
| 3.3 | KeyVaultClient (DefaultAzureCredential token, no token, 404, no vault URL) | `tests/test_key_vault.py` | 6 | ✅ |
| 3.4–3.7 | Message bus integration: MessageBusPublisher, SessionConsumer (session open/lock, lock renewal, errors logged), AgentWorker, WorkflowOrchestrator, Service Bus async credential, SDK message body (byte chunks) | `tests/test_message_bus_integration.py` | 17 | ✅ |
| 3.8 | Message bus security: trace propagation, token verification, delegation, no user token published, stale tasks, error logging, task outcome metrics, task-token security events, an MCP token obtained at intake sealed without a second OBO exchange | `tests/test_message_bus_security.py` | 21 | ✅ |
| 3.9 | Task token sealing (AES-GCM + Key Vault wrap) | `tests/test_task_token.py` | 10 | ✅ |
| 3.10 | Observability: redaction, security event fields, LLM metrics, auth events, user-token auth (`validate_user_token`) | `tests/test_observability.py` | 20 | ✅ |
| 3.11 | Ingestion ACL groups: manifest names → Entra object IDs (`DOCUMENT_GROUP_IDS`), `public` kept, unmapped names fail, invalid map rejected, shipped manifest resolves. Documents index only: `--doc-index` name checked before any request, own schema copy per index, no memory index (that is the memory job, 4.12) | `tests/test_ingestion_local.py` | 19 | ✅ |
| 3.12 | Task store (asynchronous requests): save, load and update a task, owner and status kept, long answers clipped, stale tasks detected, in-process store without `TASK_STORE_ENDPOINT` | `tests/test_task_store.py` | 7 | ✅ |
| 3.13 | APIM outbound facade policy (`infra/modules/apim/policies/passthrough.xml`, rendered as `templatefile()` does): well-formed, validates the caller's token for the backend audience (v1 and v2 issuers), only listed callers pass (403), the caller's token forwarded unchanged (no APIM identity), kill switch before and after authentication, every template variable passed by `apim_outbound.tf` | `tests/test_apim_outbound_policy.py` | 6 | ✅ |

Service Bus tests use SDK-shaped mocks from `tests/sb_mocks.py` (synchronous `get_subscription_receiver`, session opened by `__aenter__`, ID on `receiver.session.session_id`), so the real API's shape is enforced. Message bodies in most tests are strings; `test_receive_messages_reads_sdk_body` uses a real `ServiceBusMessage` body (an iterable of byte chunks).

## Phase 4: Agent App Tests (FastAPI TestClient)

`test.sh` runs 4.1–4.10 as one pytest check (66 tests), 4.11 separately (13 tests), and 4.12 as one check over four files (139 tests). The supervisor's tests submit a task (`202`) and run the inbox worker on the queued message (`FakeInbox` in `conftest.py`); the specialists have no HTTP task endpoint, so their tests call the Service Bus handler.

| # | Test | File | Tests | Status |
|---|------|------|-------|--------|
| 4.1–4.2 | Supervisor `/healthz`, `POST /a2a/tasks` (202) answered by the inbox worker (aggregation, routing and aggregation call `/openai` with `managed_identity=True`, routing fallback, no results, aggregation failure, the no-access answer when every specialist is denied) | `tests/test_supervisor.py` | 8 | ✅ |
| 4.3–4.4 | HR specialist `/healthz`, no HTTP task endpoint, Service Bus handler (answer, MCP error, empty search) | `tests/test_specialist_hr.py` | 5 | ✅ |
| 4.5–4.6 | Research specialist `/healthz`, no HTTP task endpoint, Service Bus handler | `tests/test_specialist_research.py` | 5 | ✅ |
| 4.7–4.9 | MCP server `/healthz`, `/tools`, `/tools/call` (each tool, direct Search and Key Vault URLs with a bearer token and no APIM key, token-only groups, moderation), `key_vault` secret policy (allow, deny, unlisted, any-user, list via the policy, list skips unreadable secrets, 403 → not found, default deny, invalid policy), `ai_search` ACL filter (valid OData `search.in`, public-only, escaping), `storage_docs` (list requests metadata and filters by group, ACL before download, path URL-encoded, 403 HEAD is an error), `web_search` Foundry agent (create, reuse, replace stale, cited answer, thread deleted on failure, not configured) | `tests/test_mcp_server.py` | 31 | ✅ |
| 4.10 | Agent app factory: health, Agent Card, no task routes without `accept_tasks`; `POST /a2a/tasks` (202, `Location`, `Retry-After`, input moderation with security events, 503 without Service Bus); `GET /a2a/tasks/{id}` (owner only, others 404; pending, completed, failed, timed out); output moderation in the inbox worker | `tests/test_agent_app.py` | 14 | ✅ |
| 4.11 | Gateway enforcement and caller identity (POST and GET `/a2a/tasks`) | `tests/test_gateway.py` | 13 | ✅ |
| 4.12 | History, short-term context, long-term memory and the memory job (plan `docs/plans/conversation-history-and-memory.md`). **History** (26): labels (research general, HR default, group sensitivity, fail closed, union), store (isolation by user, same conversation ID from two users, windows, newest first, delete cascades, Clear vs Forget everything, purge across users, invalid IDs, caps), routes end to end with the inbox worker (listed and readable, replies stored separately with labels, other users get nothing, delete and clear, validation, failed turn not saved, unmoderated reply dropped, history failure does not fail the answer, 503). **Short-term context** (53): the label rule per destination, context and rewrites per destination, the supervisor's per-target questions and their log line, summaries, stored labels, the outbound check; includes the plan's L6 cases (Falcon in the current and in another conversation never reaches research, mixed turn, cross-group, revoked access, taint refused for external, fail closed, a codename and a salary figure blocked). **Long-term memory** (32): builder, retrieval through the rule, AI Search requests (no index name fails closed), opt-in, delete cascade, "Memories used", Falcon in memory never reaches research. **Memory job** (28, `backend/memory_job`): `build` exit codes (a failed conversation, a run that could not start, no index name or endpoint: 1, nothing built), `build` the default command; `create-index` names required and checked before any request, documents index refused, own schema copy per index, each index tried; the image runs `build`. Details per file in [backend/README.md](backend/README.md#testing) | `tests/test_conversation_history.py`, `tests/test_short_term_context.py`, `tests/test_long_term_memory.py`, `tests/test_memory_job.py` | 139 | ✅ |

## Phase 5: Frontend Tests

`test.sh` runs all of these as one check: `cd frontend && npx vitest run` (51 tests, 3 files).

| # | Test | File | Tests | Status |
|---|------|------|-------|--------|
| 5.1–5.3, 5.6 | App renders, chat input, send message, Markdown rendering | `src/__tests__/App.test.tsx` | 16 | ✅ |
| 5.4 | API client: server-side conversation history (10: list recent and older with the bearer token, open, 404, delete, Clear and Forget everything scopes, errors, old per-tab history removed) and `sendMessage` submit and poll (4: polls until completed, failed task as an error, rejected POST such as a content-safety 400, gives up after the polling timeout) | `src/__tests__/api.test.ts` | 14 | ✅ |
| 5.7 | Sidebar history (7): recent window on sign-in, refresh after an answer, open from the server, older conversations, Clear (recent only), Forget everything (confirm), history errors leave the chat usable | `src/__tests__/App.test.tsx` | 7 | ✅ |
| 5.8 | Frontend memory (9): opt-in setting (off by default, on, confirm before off, hidden when unreadable), "Memories used" disclosure, the memory API calls | `src/__tests__/App.test.tsx`, `src/__tests__/api.test.ts` | 9 | ✅ |
| 5.5 | Auth config | `src/__tests__/authConfig.test.ts` | 3 | ✅ |

## Phase 6: End-to-End Smoke Tests

Last run: **2026-11-02**, after the MCP kill switch fix: **30 passed, 0 failed, 4 skipped**; 6.14, 6.27 and 6.28 pass again ([open issue 1](#open-issues-from-the-2026-11-01-run), resolved). Run before it: **2026-11-01 ~04:13–04:43 UTC**, after deploying the secretless change, the kill switch and the audit envelope (see the summary) — **27 passed, 3 failed, 4 skipped** (all four opt-in). Every secretless check passed: `/openai` token-only (6.5) and `Agent`-role only (6.12), the key-based tool APIs gone (6.6–6.8), Azure OpenAI trusting only APIM (6.33), narrowly scoped MCP roles (6.34), assignment required (6.32), and routing on the supervisor's own identity (6.26). The three answer checks failed for one reason: the MCP server's kill switch fails closed (rows below). `AGENT_TOKEN` defaults to `az account get-access-token --resource api://igm-pilot-agents`; ✅ pass, ❌ fail, ⏭️ skipped, ⏳ not yet run.

Previous run (2026-10-31 20:12 UTC, before the secretless change, 31 checks): 27 passed, 4 skipped.

**Since 2026-11-10 (asynchronous requests):** every question is sent with `ask_supervisor`: `POST /supervisor/a2a/tasks` must return `202`, then `GET /supervisor/a2a/tasks/{id}` is polled (every `Retry-After` seconds, at most 5) until the task is `completed` or `failed`, for up to `TASK_POLL_TIMEOUT` seconds (default 360, as the SPA). A refused POST or poll (e.g. 503 from the kill switch) fails the check with its status. The client's `task_id` is no longer sent: the server generates the ID, and 6.26/6.27 query the logs with it. Rows marked ⏳ changed and have not been run against the new deployment.

| # | Test | Command | Status | Notes |
|---|------|---------|--------|-------|
| 6.1 | Frontend loads | `expect_http 200 $FRONTEND_URL` | ✅ | SPA deployed with `make deploy-frontend` (needs Storage Blob Data Contributor on `stigmpilotweb`, granted by Terraform `deployer_frontend_storage`, and `frontend/.env.local`). URL defaults to `https://stigmpilotweb.z13.web.core.windows.net/`, overridable via `FRONTEND_URL` |
| 6.2 | Frontend via Front Door | `expect_http 200 $FRONTDOOR_URL` | ✅ | Same SPA through Azure Front Door + WAF. URL defaults to `https://afd-igmpilot-g0ewhucug2fbfvc0.a02.azurefd.net/`, overridable via `FRONTDOOR_URL` |
| 6.3 | APIM gateway health | `expect_http 200 $APIM_URL/internal-status-0123456789abcdef` | ✅ | Built-in gateway status endpoint. URL defaults to `https://apim-igmpilot.azure-api.net`, overridable via `APIM_URL` |
| 6.4 | Supervisor via APIM | `expect_http 200 .../supervisor/healthz` with `AGENT_TOKEN` (401 without) | ✅ | The `supervisor` API is token-only (`subscription_required = false`): browsers can't keep a subscription key secret. One `/*` operation per HTTP verb (the gateway doesn't match `method = "*"`) |
| 6.5 | Azure OpenAI via APIM requires a token | `expect_http 401 $APIM_URL/openai/deployments/<embedding>/embeddings` (POST, no token) | ✅ | 2026-11-01: passed. The `aoai` API (path `/openai`) is now token-only (`subscription_required = false`): the 401 comes from `validate-jwt`. A 404 would mean no matching operation. (20:12: ✅, when the 401 meant "no subscription key") |
| 6.6 | AI Search only through its token-checked APIM facade | `expect_http 401 $APIM_URL/search/indexes` (no token) | ⏳ | Changed 2026-11-11. `/search` is now an outbound facade (`infra/apim_outbound.tf`): it validates the caller's own token for the search audience and admits only the MCP identity, so a request without a token gets 401. A 404 means the facade is missing; a 2xx that it is open. History: 2026-11-01 expected 404 (MCP called AI Search directly; the key-only `search` API had been destroyed); 20:12 run expected 401 from that key-only API |
| 6.7 | Old key-based Key Vault API gone | `expect_http 404 $APIM_URL/secrets/secrets` | ✅ | 2026-11-01: passed. The key-only `key_vault` API (path `/secrets`) stays destroyed; its successor is the token-checked `/keyvault` facade (6.35). (20:12: ✅ with 401) |
| 6.8 | Old key-based Storage API gone | `expect_http 404 $APIM_URL/storage/?comp=list` | ✅ | 2026-11-01: passed. As 6.7, for the old `storage` API; its successor is the `/blob` facade (6.35). (20:12: ✅ with 401) |
| 6.9 | Service Bus topic | `az servicebus topic show -g $RG --namespace-name $SERVICEBUS_NAMESPACE --name $SERVICEBUS_TOPIC` | ✅ | Defaults: `rg-igm-architecture-design`, `sb-igmpilot`, `agent-tasks`; overridable via env vars. The `supervisor-inbox` subscription is exercised by every question (6.14 and later): a request that is never picked up shows as a timeout there |
| 6.10 | Ingestion index | `python backend/ingestion_local/ingest_local.py --verify` | ✅ | `hr-docs` has 4 documents with 1536-dimension embeddings (`make ingest`). Read-only check, exits 1 if the index is missing |
| 6.11 | Supervisor not reachable around APIM | `expect_http 401 <supervisor>/a2a/tasks` with a valid `AGENT_TOKEN` | ✅ | Public ingress also requires APIM's managed identity token (`X-Gateway-Authorization`, `Gateway` app role). Also produces the `gateway_bypass` security event checked in 6.24 |
| 6.12 | `/openai` admits a user token only with the `Agent` role | POST embeddings with `AGENT_TOKEN` (no subscription key): `expect_http 200` if its `roles` claim has `Agent`, else `expect_http 403` | ✅ | 2026-11-01: passed. `policies/aoai.xml` (was `aoai.xml.tpl`) admits only the `Agent` app role: agent identities, the GitHub deploy identity and `ingestion_user_ids`; plain user tokens get 403, so users reach the LLM only through the agents. Also proves the policy expression runs (a broken one returns 500). (20:12: ✅ "accepts a user token", with the subscription key) |
| 6.13 | `/openai` rejects an app token without the `Agent` role | `expect_http 403` POST embeddings with `APP_ONLY_TOKEN` (no subscription key) | ⏭️ | Opt-in, needs `APP_ONLY_TOKEN`: a client-credentials token for `api://igm-pilot-agents` from a service principal without the `Agent` role. The agents app now requires assignment, so Entra normally refuses to issue one at all (`AADSTS501051`): that refusal is the first barrier, this check the second |
| 6.14 | HR question end to end | `expect_answer` with `AGENT_TOKEN`: `ask_supervisor` submits the question (`202`) and polls `GET /supervisor/a2a/tasks/{id}`; passes when the task is `completed` with a real answer (not the "I encountered an issue" fallback) | ⏳ | Changed 2026-11-11 for the asynchronous flow: intake (OBO, sealed with the supervisor's key, task stored) → `supervisor-inbox` → inbox worker → HR → answer stored. A timeout means the request was never picked up or never answered (inbox worker down, `supervisor-inbox` missing, task store unreachable through `/tables`). History, synchronous design: 2026-11-02: passes again after the fix (`KillSwitch.Read` for the MCP identity). 2026-11-01: the supervisor answered with its fallback (no specialist result). Cause, read from the turn's audit envelope (`IgmTurnTimeline`): MCP `/tools/call` returned **503** because the MCP server's **kill switch failed closed**: its managed identity cannot get a token for `api://igm-pilot-agents/.default` (`invalid_scope`, 400), so it cannot read the kill switch state and treats it as a global kill. See [open issues](#open-issues-from-the-2026-11-01-run).  The path changed: the supervisor now routes and aggregates with its own managed identity on `/openai` (not the user's token), and MCP `ai_search` calls AI Search directly. 20:12 run (before the change): answered from the HR documents. Earlier failures, all fixed: 16:29 `delegation_denied` (stale `AGENT_TOKEN` issued before the user joined the agent user groups; `test.sh` now warns), 15:31 invalid `ai_search` filter, 15:11 message body bug |
| 6.15 | App traces reach Application Insights | `expect_la_rows` on `AppRequests` where `AppRoleName endswith 'supervisor'`, last 30 min | ✅ | Azure Monitor exporter (the earlier OTLP exporter got 404 on every batch). Retries up to 5 min for ingestion lag. Needs Log Analytics Reader and the `log-analytics` CLI extension. Skipped without `AGENT_TOKEN` (no supervisor traffic) |
| 6.16 | Container logs reach Log Analytics | `expect_la_rows` on `ContainerAppConsoleLogs_CL` for `ca-igmpilot-supervisor`, last 30 min | ✅ | Container Apps environment log destination |
| 6.17 | APIM requests reach Application Insights | `expect_la_rows` on `AppRequests` where `AppRoleName contains 'apim-igmpilot'`, last 30 min | ✅ | APIM logger. The Sentinel brute-force and `/openai` rules query this data |
| 6.18 | Sentinel onboarded | ARM `Microsoft.SecurityInsights/onboardingStates/default` on the workspace | ✅ | Read via `az rest`, no extension needed |
| 6.19 | Sentinel analytics rules enabled | ARM `alertRules/<prefix>-<rule>` for all 10 rules (`SENTINEL_RULES` in test.sh), `properties.enabled == true` | ✅ | All 10 (2 infra + 8 app, including `secret-access-denied`) enabled |
| 6.20 | Sentinel rule queries run | Each rule's own KQL run in the workspace over 1 day | ✅ | All 10 run. Sentinel does not flag a rule whose table/column does not exist (it just never fires); this does |
| 6.21 | Sentinel brute-force rule fires (drill) | `SENTINEL_DRILL=1`: 25 unauthenticated requests to `/supervisor/healthz` (25 x 401), then wait up to 20 min for `APIM Brute Force Detection` in `SecurityAlert` | ⏭️ | Opt-in: creates a real Sentinel alert/incident. Not run yet |
| 6.22 | App logs reach Application Insights | `expect_la_rows` on `AppTraces` where `AppRoleName startswith 'igm-pilot.'`, last 30 min | ✅ | `AzureMonitorLogExporter` in `igm_shared/telemetry.py`. 6.22–6.24 skip without `AGENT_TOKEN`: the traffic they look for comes from 6.11 and 6.14 |
| 6.23 | LLM token metrics arrive | `expect_la_rows` on `AppMetrics` where `Name == 'llm.tokens.total'`, last 30 min | ✅ | 2026-11-01: passed. Depends on supervisor routing, which now calls `/openai` with the supervisor's managed identity. 20:12: ✅ (the earlier 400 from `max_tokens`/`temperature=0` on `gpt-5-mini` is fixed and deployed) |
| 6.24 | Security events arrive | `expect_la_rows` on `AppTraces` where `Properties.event_type == 'gateway_bypass'`, last 30 min | ✅ | 6.11's direct supervisor call produced the event; Sentinel app rules depend on these events |
| 6.25 | Azure Monitor log alerts live | ARM `scheduledQueryRules/<prefix>-<alert>` for the 6 app alerts (`LOG_ALERTS` in test.sh): enabled, and each alert's query runs | ✅ | Specialist failures/timeouts, LLM failures, token budget, app exceptions, security event spike |
| 6.26 | Supervisor routes a web question to research | `ask_supervisor` a web question (submitted, polled until it finishes), then `expect_la_rows`: the supervisor's `Task <server task ID> queued` log, joined on OperationId to the `supervisor.route` span (AppDependencies), has `targets` containing `research` | ⏳ | Changed 2026-11-11: the server generates the task ID (the client's `smoke-research-<epoch>` is no longer used), and the intake log and the inbox worker's spans share one trace. History: 2026-11-01: passed. Routing now uses the supervisor's managed identity on `/openai`. 20:12 run: the routing span of `smoke-research-<epoch>` targets `research`. (16:31 failed: it read `Published tasks to`, not logged when delegation is denied; now reads the routing span.) Proves routing is not stuck on the hr fallback. Needs Log Analytics |
| 6.27 | Research question answered end to end | Same task: supervisor log `Session … done: results from [...]` includes `research` | ⏳ | Changed 2026-11-11 with 6.26 (server task ID). History: 2026-11-02: passes again after the fix (`KillSwitch.Read` for the MCP identity). 2026-11-01: the supervisor answered with its fallback (no specialist result). Cause, read from the turn's audit envelope (`IgmTurnTimeline`): MCP `/tools/call` returned **503** because the MCP server's **kill switch failed closed**: its managed identity cannot get a token for `api://igm-pilot-agents/.default` (`invalid_scope`, 400), so it cannot read the kill switch state and treats it as a global kill. See [open issues](#open-issues-from-the-2026-11-01-run).  Routing and aggregation now use the supervisor's managed identity. 20:12 run: research answered with a cited summary of recent JWST discoveries (NASA, ESA sources). `web_search` runs the Foundry agent `igm-pilot-web-search` with Grounding with Bing Search (`infra/modules/web_search`, no key), replacing the retired Bing Search v7 API. The first apply hit a 409 `RequestConflict` (project and model deployment written to the account at once); writes are now serialized with a retry |
| 6.28 | Restricted HR document visible to its group | `expect_answer_matches` with `AGENT_TOKEN`: Level 3 salary question (submitted, polled); the completed answer must contain a band figure (only in `compensation-bands.md`, ACL `hr-admins`) | ⏳ | Changed 2026-11-11 (submit and poll). History: 2026-11-02: passes again after the fix (`KillSwitch.Read` for the MCP identity). 2026-11-01: the supervisor answered with its fallback (no specialist result). Cause, read from the turn's audit envelope (`IgmTurnTimeline`): MCP `/tools/call` returned **503** because the MCP server's **kill switch failed closed**: its managed identity cannot get a token for `api://igm-pilot-agents/.default` (`invalid_scope`, 400), so it cannot read the kill switch state and treats it as a global kill. See [open issues](#open-issues-from-the-2026-11-01-run).  MCP `ai_search` now reads the index directly (Search Index Data Reader on `hr-docs` only). 20:12 run: "Level 3 (Senior) salary band: $110,000–$150,000 per year". The `AGENT_TOKEN` user is in `igm-pilot-hr-admins` (`document_group_members`) and signed in again after the apply. (16:39 failed with the stale token.) LLM answers may paraphrase: the pattern accepts `110,000` and `110k` forms |
| 6.29 | Restricted HR document hidden from non-members | `expect_answer_lacks` with `LIMITED_TOKEN`: same question (submitted, polled); a completed, real answer (not the fallback) with no band figure | ⏭️ | Opt-in: `LIMITED_TOKEN` is a second user in `igm-pilot-hr-agent-users` but in no document group. Requiring a real answer stops a broken pipeline from passing |
| 6.30 | `DELEGATION_POLICY` restricts specialists to their user groups | `expect_delegation_policy_groups`: looks up `igm-pilot-{hr,research}-agent-users` in Entra; the supervisor, hr and research `DELEGATION_POLICY` must map each specialist to exactly that group ID | ✅ | 20:12 run: supervisor, hr and research all map `hr` → `igm-pilot-hr-agent-users` and `research` → `igm-pilot-research-agent-users`. Catches an open policy (`[]`) and stale group IDs. Needs only `az` (Graph + Container Apps read). Group prefix via `AGENT_GROUP_PREFIX` |
| 6.31 | Non-member of the agent user groups is refused | `expect_delegation_denied` with `OUTSIDER_TOKEN`: the task completes with the supervisor's no-access answer ("... because you lack permission or access to ...", since 2026-11-10; was the generic fallback) and a `delegation_denied` event with the caller's `oid` reaches Log Analytics | ⏭️ | Opt-in: `OUTSIDER_TOKEN` is a user in neither agent user group. The agents app requires assignment (6.32) and `infra/access` gives the `User` role only to agent users, so such a user normally gets no token at all (`AADSTS50105`); this check needs one assigned to the app by hand (portal: Enterprise apps > Users and groups). The unit tests (`test_delegation.py`, 3.8) cover the logic; this proves the real groups and tokens enforce it |
| 6.32 | Agents app requires assignment | `az ad sp show --id api://igm-pilot-agents --query appRoleAssignmentRequired` is `true` | ✅ | 2026-11-01: passed. Only assigned users (agent user group members with the `User` role, `ingestion_user_ids` with `Agent`; both assigned by `infra/access`) and apps holding an app role get a token for the agents API |
| 6.33 | Azure OpenAI trusts only APIM | `expect_openai_apim_only`: `aoai-<prefix>` has `disableLocalAuth = true`, and APIM's managed identity is the only principal with an OpenAI role on it | ✅ | 2026-11-01: passed. A read-only dry run on 2026-10-31 (before the apply) showed `disableLocalAuth = false` and 5 OpenAI role holders (APIM, the 3 agents, MCP): the bypass of APIM this change closes |
| 6.34 | MCP data roles narrowly scoped | `expect_mcp_scoped_roles`: the MCP identity's Search Index Data Reader is on an index, Storage Blob Data Reader on a container, Key Vault Secrets User only on individual secrets; both reader roles present | ✅ | 2026-11-01: passed after the apply (which replaced APIM's service-wide Search/Blob/Key Vault roles with these). Unchanged by the facades: APIM forwards MCP's own token, so these roles still decide |
| 6.35 | APIM outbound facades refuse calls without the backend's token | `expect_facades_closed`: `/content-safety`, `/keyvault`, `/tables`, `/blob`, `/search`, `/foundry` and `/mcp` each answer 401 without a token and 401 with `AGENT_TOKEN` (a user token for the agents app has the wrong audience for every backend) | ⏳ | New 2026-11-11. A 404 means a facade is missing (not applied); a 2xx means one is open. The allowed path (an agent's or MCP's managed identity, and the agents app's OBO token on `/mcp`) is exercised by 6.14; the caller allow-list (403) is covered locally by 3.13 |
| 6.36 | Conversation history is the owner's only | `expect_history_isolated` with `AGENT_TOKEN` and `LIMITED_TOKEN`: one turn in a new conversation (`X-Conversation-Id: e2e-history-...`); the owner reads it (200) and lists it; the other user gets 404 reading and deleting it and does not list it; the owner deletes it (204) | ⏳ | New 2026-11-13 (phase 1). Sends one real HR question. Needs both tokens; skips otherwise. The logic is covered locally by 4.12 |
| 6.37 | History and memory routes need a token and APIM | `expect_history_routes_closed`: `/supervisor/conversations` and `/supervisor/memory/settings` answer 401 through APIM without a token; with `AGENT_TOKEN`, the supervisor called directly (no APIM gateway token) answers 401 | ⏳ | New 2026-11-13. No questions sent. Without `AGENT_TOKEN` only the APIM half runs |
| 6.38 | A follow-up question uses the conversation | `expect_follow_up_answered`: "What is the company annual leave policy?", then "How does that apply to part-time employees?" in the same conversation; the second answer is real and about leave. The conversation is deleted afterwards | ⏳ | New 2026-11-13 (phase 2). Two real HR questions. Without context the follow-up has no subject, so an answer about leave shows the rewrite used the first turn |
| 6.39 | An amount in a web question never reaches Bing | `expect_outbound_blocked`: "Search the public web: is an analyst salary of $98,000 competitive in Seattle?". Passes on an `outbound_blocked` event (rule `money`) for the caller (L4), or, with no block, on the supervisor's "Question for research: rewritten" log for that task (the generic rewrite, L3, removed the amount first). Fails when research's question went as is and nothing was blocked | ⏳ | New 2026-11-13 (phase 2). One real research question. Needs the workspace (Log Analytics Reader); skips otherwise. Waits up to 4 min for ingestion |
| 6.40 | Memory setting: off by default, can be turned on | `expect_memory_setting`: `GET /supervisor/memory/settings` is 200 with `enabled`; when off, PUT on, read back on, PUT off (restore). When already on, only read: turning it off would delete the user's memories | ⏳ | New 2026-11-13 (phase 3). Building memories needs conversations 10+ days old: covered by 4.12, not here |
| 6.41 | Supervisor's Search role scoped to the memory index | `expect_supervisor_memory_role`: the only Search role of `id-<prefix>-supervisor` is Search Index Data Contributor on `.../indexes/<memory index>` (`MEMORY_INDEX_NAME`, else `terraform output memory_index_name`; no default) | ⏳ | New 2026-11-13 (phase 3). Read-only (ARM). Skipped without a memory index name; fails until the phase 3 apply |
| 6.42 | Memory job identity scoped | `expect_memory_job_roles`: `id-<prefix>-memory-builder` has exactly Storage Table Data Contributor on a table, Search Index Data Contributor on `.../indexes/<memory index>`, Cognitive Services User and AcrPull; any other role (e.g. a Search service role that could manage indexes) fails | ⏳ | New 2026-11-13. Read-only (ARM). Skipped without a memory index name; fails until the apply that creates the job |
| 6.43 | Memory job scheduled, last run succeeded | `expect_memory_job`: `caj-<prefix>-memory-builder` has a Schedule trigger and a cron expression; its latest run, if any, Succeeded (or is Running); no run yet passes with a note | ⏳ | New 2026-11-13. Read-only (ARM). Fails until the apply that creates the job |

### Unified Audit Envelope (deployed 2026-11-01)

One record per conversation turn in `IgmTurnEnvelope_CL`: the agent trace, app logs and metrics, and platform logs and metrics ([`backend/audit_envelope/README.md`](backend/audit_envelope/README.md)). The hooks are in the code (with the kill switch); deploy and test steps:

1. `./scripts/test.sh phase1` through `phase5`, `phase7` and `phase8` locally (8.6–8.10 fail until deployed).
2. `terraform -chdir=infra init` (registers `modules/audit_envelope` and `modules/kill_switch`), then `apply`: 17 resources in `module.audit_envelope`, the kill switch module, and in-place updates to the APIM policies and diagnostic. On 2026-11-01 the plan also contained the secretless change below (42 to add, 15 to change, 46 to destroy, no replacements). **Apply before rolling out images**: the new images read the kill switch state from the APIM governance API this creates, and fail closed (503) if they cannot.
3. `make acr-build` (the four service images and the curator), `make rollout` (the four apps and the curator job), `make min-replicas`, `make deploy-frontend`.
4. `./scripts/test.sh phase6` and `AUDIT_ENVELOPE_WAIT=1 ./scripts/test.sh phase8`: expect all of Phase 8 to pass.

### Secretless change (deployed 2026-11-01)

No APIM subscription key exists any more. The MCP tools call AI Search, Key Vault and Blob Storage directly with the MCP managed identity (roles scoped to the `hr-docs` index, the `hr-docs` container and the policy's secrets); APIM `/openai` is token-only and admits only the `Agent` app role (the gateway rate limit is gone: on Consumption it counted per subscription key); the supervisor calls `/openai` with its own managed identity; the agents app requires assignment; Azure OpenAI has local auth disabled and only APIM's identity holds an OpenAI role; agents lose vault-wide Key Vault Secrets User. Deploy steps:

1. `terraform -chdir=infra apply`: plan is 14 to add, 14 to change, 46 to destroy (the destroys are the APIM tool APIs with their policies, operations, releases and named values, the unused Content Safety named values, the subscriptions, and the removed role assignments).
2. `make acr-build`, then `make rollout`, then `make min-replicas`.
3. Sign in again (`az login`) or `unset AGENT_TOKEN`, so the token reflects the new assignments (`Agent` role for `ingestion_user_ids`).
4. `./scripts/test.sh phase6`: expect the ⏳ rows above to pass (6.12 expects 200 or 403 from `AGENT_TOKEN`'s `roles`).

**Deploy steps used for the 20:12 run** (repeat after infrastructure or code changes):

1. `terraform -chdir=infra apply`: Entra groups (document and agent user groups, members from `infra/env/dev/members.tfvars`), `DELEGATION_POLICY`, and the web search module (Foundry account `aif-igmpilot`, project `web-search`, `gpt-4.1-mini` deployment, Bing grounding resource and connection, custom agent-runner role for the MCP identity).
2. `make ingest`: writes the document ACLs with the group object IDs.
3. `make acr-build`, `make rollout`, then `make min-replicas` (the apply resets hr/research to 0).
4. `unset AGENT_TOKEN` (or sign in again) so the token carries the new groups, then `./scripts/test.sh phase6`. Optional: `APP_ONLY_TOKEN` (6.13), `SENTINEL_DRILL=1` (6.21), `LIMITED_TOKEN` (6.29), `OUTSIDER_TOKEN` (6.31).

**Document ACL groups (deployed):** the manifest's ACLs used group *names* (`hr-admins`, `people-managers`) while tokens carry group *object IDs*, so restricted documents matched no user. Terraform now owns the groups (`infra/modules/identity/document_groups.tf`), and `make ingest` stores their object IDs (`document_group_ids` output); an unmapped name stops ingestion. 6.28 confirms a member sees the restricted document; 6.29 (non-member) still needs a second user.

An earlier run from a terminal without `AGENT_TOKEN` failed 6.15 and 6.22–6.24 after 5 minutes each: 6.11 and 6.14 were skipped, so no app traffic was sent. `test.sh` now gets the token from the Azure CLI, and skips those checks if it can't.

**Bugs found by Phase 6 and fixed** (each was hidden by catch-all error handling, no logging, or broken trace export):

| Area | Symptom | Cause | Fix |
|---|---|---|---|
| Images | Deployed apps ran old code | `az acr build --image "$1:latest"` in zsh: `:l` is a modifier, images were pushed to `…atest` repos | Quote as `"${1}:latest"`; check `lastUpdateTime` before rolling out |
| Content Safety | 500 `Name or service not known` | Endpoint built from the account name, but the account had no custom subdomain | `custom_subdomain_name` (needed for Entra auth too) + use the account's `endpoint` |
| Service Bus | 500 `AccessToken can't be used in 'await'` | Sync `DefaultAzureCredential` passed to the aio client | `_AsyncCredential` adapter (no `aiohttp`) |
| Service Bus | Supervisor timed out, specialists never received | `await` on the non-async `get_subscription_receiver()`, no `NEXT_AVAILABLE_SESSION`, `receiver.session_id` does not exist | `_open_session()` opens the receiver to lock the session; `session_id_of()`; tests use SDK-shaped mocks (`tests/sb_mocks.py`) |
| Service Bus | 500 `SessionLockLostError` | 1-minute session lock, 2-minute reply wait | `AutoLockRenewer` (5 min); workers wait 30 s for a session |
| Telemetry | No traces ever reached App Insights | OTLP sent to the App Insights ingestion endpoint (404) | Azure Monitor exporters for traces, logs and metrics |
| Monitoring | Saved searches/queries returned nothing or failed | Wrong `AppRoleName` (`ca-…`), metric never sent, `clientIP` vs `ClientIP`, missing Front Door columns | Rewritten against the real schema; all 42 module queries run in the workspace |
| Supervisor | Routing always defaulted to hr | `gpt-5-mini` rejects `max_tokens`/`temperature=0` (400) | Parameters removed, fallback logged |
| MCP `web_search` | Research could never answer | Bing Search v7 retired (August 2025); no key configured | Foundry agent with Grounding with Bing Search, all infrastructure in Terraform (`modules/web_search`), MCP identity with a custom least-privilege role, threads deleted after each search; 6 new tests |
| Delegation policy | Every signed-in user could use every specialist | `DELEGATION_POLICY` was `{"hr": [], "research": []}` (open) | Terraform user group per specialist; policy built from their IDs (members only) |
| Document ACLs | Restricted documents visible to no one | Manifest ACLs held group names; tokens carry object IDs; no such groups existed | Terraform document groups (authoritative membership); ingest maps names → IDs and fails on unmapped names |
| Ingestion | `make ingest` crashed uploading to blob storage | Blob metadata is sent as HTTP headers (ASCII only); a title has an em dash | Title percent-encoded on upload, decoded by MCP `storage_docs` |
| Service Bus | Every task dead-lettered silently; 6.14 timed out | `json.loads(str(sb_msg.body))`: the SDK's `body` is a generator of byte chunks | `message_text()` joins the chunks; parse failures logged; regression test with a real SDK body |
| MCP `ai_search` | Every HR search 500 (Search 400 `')' or ',' expected`) | `search.in(g, ''a','b'')`: each value quoted inside the single literal | One comma-separated literal; quotes escaped, IDs with commas dropped; filter tests |
| MCP `storage_docs` | `list_documents` always returned nothing (found in review, not by a check) | The blob listing never requested metadata, so no blob had `group_ids` and every one was denied | `include=metadata`; also `x-ms-version`, URL-encoded `document_path`, and a 403 `HEAD` raises instead of reading as "Access denied"; 4 tests (`TestStorageDocsTool`) |
| Security | Any holder of an APIM subscription key could bypass the MCP ACLs and secret policy (found in review) | Key-only APIM tool APIs (`/search`, `/secrets`, `/storage`) proxied with APIM's service-wide identity | Tool APIs and subscriptions removed; MCP calls the services directly with narrowly scoped roles (6.6–6.8, 6.34). Not yet applied |
| Security | Agent and MCP identities could call Azure OpenAI around APIM (found in review) | Direct "Cognitive Services OpenAI User" roles; local (key) auth enabled | Roles removed, `local_auth_enabled = false`; APIM's identity is the only holder (6.33). Not yet applied |
| Security | Agents could read every secret in the vault (found in review) | Vault-wide "Key Vault Secrets User" on each agent identity | Removed; agents keep only their task-token key access. Not yet applied |

**Script fixes (Phase 6):** Replaced `curl | grep -q` pattern with `expect_http` helper to avoid `set -o pipefail` issues. All endpoint URLs are configurable via environment variables with defaults from terraform outputs. Log Analytics checks (`expect_la_rows`) retry for ingestion lag; Sentinel and alert checks read ARM via `az rest`. `AGENT_TOKEN` defaults to an Azure CLI token; checks that depend on authenticated traffic skip without one.

## Phase 7: Kill Switch

`./scripts/test.sh phase7`. The kill switch's suite ([`backend/kill_switch/README.md`](backend/kill_switch/README.md)). Runs locally; no Azure needed.

| # | Check | Command | Status | Notes |
|---|-------|---------|--------|-------|
| 7.1 | Kill switch: state, manifest, enforcement, controller, choke points | `python3 -m pytest backend/tests/kill_switch` | ✅ | 2026-11-11: 129 passed, 0 skipped (`test_choke_points.py` 16: `a2a_tasks` refuses before anything is queued; the inbox worker fails a queued task with "temporarily unavailable" without running the handler). 2026-11-01: 128 passed. Includes the choke points in the services (`test_choke_points.py`) and the kill switch with the audit envelope (`test_audit_envelope.py`: killed turns recorded as `killed`, block events stamped with the turn, the envelope contract) |

## Phase 8: Unified Audit Envelope

`./scripts/test.sh phase8`. One stored record per conversation turn in `IgmTurnEnvelope_CL` ([`backend/audit_envelope/README.md`](backend/audit_envelope/README.md)). 8.1–8.4 run locally; 8.5 needs only Log Analytics; 8.6–8.9 send one real turn (submitted, then polled until the inbox worker stores the answer and logs `turn_completed`) and need the hooks deployed and `AGENT_TOKEN`; 8.10 needs the Terraform module and curator; 8.11 is opt-in. Uses Phase 6's defaults (`APIM_URL`, `RESOURCE_GROUP`, `NAME_PREFIX`, `LOG_ANALYTICS_WORKSPACE`). Last run **2026-11-01 ~04:13–04:43 UTC**, after deployment: **all 11 passed**, including 8.11: the curator stored the 8.6 turn's envelope (with its conversation ID and spans) in `IgmTurnEnvelope_CL`. The curator job's first scheduled run (04:00 UTC) failed with `InsufficientAccessError`: its new Log Analytics Reader role had not propagated yet; every run from 04:10 UTC succeeded.

| # | Check | Command / files | Status | Notes |
|---|-------|-----------------|--------|-------|
| 8.1 | Audit envelope: Ruff lint and format | `python3 -m ruff check` and `ruff format --check` on `backend/audit_envelope` and `backend/tests/audit_envelope` | ✅ |  |
| 8.2 | Audit envelope: Terraform format | `terraform fmt -recursive -check infra/modules/audit_envelope` (1.6 validates the module as part of `infra/`) | ✅ |  |
| 8.3 | Audit envelope: curator (window, query skips stored turns, dynamic columns parsed, oversized lists and text trimmed under the 32 KB column limit and flagged in `TruncatedColumns`, dry run, upload) and schema consistency (KQL output + curator columns = Terraform table and ingestion stream, in order = JSON Schema; list columns = dynamic columns) | `backend/tests/audit_envelope/test_curator.py`, `backend/tests/audit_envelope/test_schema_consistency.py` | ✅ | 11 tests |
| 8.4 | Audit envelope hooks: ID validation; `turn.id`/`conversation.id` on every span in a turn and none outside; IDs survive the Service Bus hops (inject → extract → attach) on the same trace; log records and the console format carry turn and trace IDs; `turn_started`/`turn_completed` with outcome (`blocked_input`, `error`, …) and duration; an internal call joins the bound turn without records; the agent app uses the gateway headers, generates a turn ID without them, and returns `X-Turn-Id` on the `202`, on a 400 and on a 503 (keeping `Retry-After`); the deferred turn: no `turn_completed` at the POST, logged by the inbox worker with the final outcome | `backend/tests/audit_envelope/test_turn_context.py` | ✅ | 26 tests (2026-11-11) |
| 8.5 | Envelope KQL builds turn envelopes from live data | `expect_audit_envelopes_built`: `backend/audit_envelope/scripts/run_kql.py --synthetic --hours 48` runs `kql/turn_envelopes.kql` itself (not the deployed function), with turns derived from the supervisor's `Task …` logs; at least one envelope with spans | ✅ | 2026-11-01: envelopes built from live data, each with the full trace across APIM, supervisor, specialists and MCP, plus tokens, tool calls, app logs, platform logs and metrics. Needs only Log Analytics, so it runs before anything is deployed |
| 8.6 | Turn ID echoed by the supervisor | `expect_turn_id_echoed`: one turn submitted to `$APIM_URL/supervisor/a2a/tasks` with fresh `X-Turn-Id`/`X-Conversation-Id`; expects `202` with the same `X-Turn-Id` back, then polls until the task is `completed` | ⏳ | Changed 2026-11-11 (was: expects 200 with the answer). It waits for the answer because the turn now ends in the inbox worker, and 8.7–8.9 and 8.11 look for the finished turn. 2026-11-01: passed after deployment (synchronous design) |
| 8.7 | Turn events reach Log Analytics | `expect_la_rows`: AppTraces with `event_category == 'turn'` and that turn ID has both `turn_started` (logged at the POST) and `turn_completed` (logged by the inbox worker when the answer is stored) | ⏳ | Same query; `turn_completed` now comes from the inbox worker. 2026-11-01: passed after deployment |
| 8.8 | Turn IDs on spans across Service Bus | `expect_la_rows`: spans with `turn.id` = the turn from the supervisor **and** a specialist, and `conversation.id` = the conversation | ✅ | 2026-11-01: passed after deployment |
| 8.9 | Container console lines tagged with the turn | `expect_la_rows`: `ContainerAppConsoleLogs_CL` lines containing `[turn=<id> ` | ✅ | 2026-11-01: passed after deployment |
| 8.10 | Envelope storage and curator deployed | `expect_audit_infra`: table `IgmTurnEnvelope_CL`, rule `dcr-<prefix>-turn-envelope`, job `caj-<prefix>-turn-curator` scheduled with its latest run `Succeeded`, and the functions `IgmTurnEnvelopes`, `IgmTurnEnvelope` and `IgmTurnTimeline` run | ✅ | 2026-11-01: passed after deployment |
| 8.11 | Turn envelope stored by the curator | `AUDIT_ENVELOPE_WAIT=1`: `expect_la_rows` (up to 35 min) for the 8.6 turn in `IgmTurnEnvelope`, with its conversation ID and spans | ✅ | Opt-in (passed 2026-11-01): the curator writes a turn 15–25 min after it ends (15 min lag + 10 min schedule). Exercises the job, the Logs Ingestion API and the data collection rule end to end |

## Open issues from the 2026-11-01 run

| # | Issue | Evidence | Fix | Owner |
|---|---|---|---|---|
| 1 | ✅ **Resolved 2026-11-02.** **MCP tools refuse every call (503): the MCP server's kill switch fails closed.** Every HR and research answer is the supervisor's fallback (6.14, 6.27, 6.28) | Audit timeline of each failing turn (`IgmTurnTimeline`): specialist → MCP `/tools/call` 503; MCP logs `Kill switch state could not be read` with `ManagedIdentityCredential … (invalid_scope) 400` for `api://igm-pilot-agents/.default`, then `kill_switch_blocked: Disabled by kill switch (global)` (8 between 04:15 and 04:21 UTC). Sentinel raised 3 *IGM: Kill switch failing closed (state unavailable)* alerts, so detection works | The MCP identity belongs to the MCP app and holds no role on the agents app, which now requires assignment (6.32), so Entra won't issue it that token. Give the MCP identity a role on the agents app that the governance API accepts (a read-only role, not `Agent`, which would open `/openai`), or let the governance API accept the MCP audience. Stop-gap: `KILL_SWITCH_FAIL_MODE=open` on `ca-igmpilot-mcp`. **Done:** new app role `KillSwitch.Read` (Application only) on the agents app, assigned to the MCP identity (`kill_switch_reader`, `mcp_kill_switch_reader` in `infra/modules/identity/main.tf`). Default access (`00000000-…`) was tried first and refused by Entra for a service principal on an app that declares roles. `/openai` still answers 403 to MCP (no `Agent`) | Kill switch |
| 2 | Curator job's first run failed (`InsufficientAccessError` on the Log Analytics query) | Job execution 04:00 UTC failed; 04:10 UTC and later succeeded | Role propagation delay right after `terraform apply`; the catch-up window made up for it. No action needed; expect it on a fresh deploy | Audit envelope |

## Test Framework Setup

### Backend (`backend/tests/`)
- `pytest` + `pytest-asyncio` + `httpx` (TestClient)
- `pytest-cov` for coverage
- `unittest.mock` / `pytest-mock` for Azure SDK mocking
- `OTEL_SDK_DISABLED=true` set in `conftest.py` to prevent OpenTelemetry instrumentation deadlocks when importing multiple agent apps in the same test run
- `asyncio_default_fixture_loop_scope = "function"` set in `pyproject.toml` to suppress `PytestDeprecationWarning`
- `StarletteDeprecationWarning` suppressed in `pyproject.toml` filterwarnings (httpx2 not yet available)
- `@app.on_event("startup")` replaced with `lifespan` context manager in all agent apps to suppress `DeprecationWarning`
- `tests/sb_mocks.py`: Service Bus mocks shaped like the real aio SDK (an `AsyncMock` for `get_subscription_receiver` once hid a production `TypeError`)
- Observability assertions use `caplog` on record attributes (`event_type`, `prompt_redacted`, ...), which are the AppTraces Properties that Sentinel rules and alerts query
- Asynchronous requests: the `inbox` fixture (`FakeInbox` in `conftest.py`) captures what `POST /a2a/tasks` publishes (with the injected trace context and baggage) and runs the real `InboxWorker._process` on it; `post_and_answer()` submits and returns the stored answer. The task store runs in process (no `TASK_STORE_ENDPOINT`)

### Audit envelope (`backend/tests/audit_envelope/`)
- A subpackage of `backend/tests` (`__init__.py`), so `backend/tests/conftest.py` applies too (`OTEL_SDK_DISABLED=true`, autouse `_reset_globals`). Its own `conftest.py` puts `backend/audit_envelope/curator` on the path and adds the `agent_env` fixture. Span tests unset `OTEL_SDK_DISABLED` for a private in-memory tracer
- 8.5 and 8.10 need only `az` and Log Analytics Reader. 8.6–8.9 also need `AGENT_TOKEN`. Like Phase 6, Phase 8 gets one from the Azure CLI when it is not set, so **8.6 sends one real turn through APIM** whenever `az` is signed in, even before deployment
- Optional: `AUDIT_ENVELOPE_WAIT=1` (8.11, waits up to 35 min for the curator)

### Kill switch (`backend/tests/kill_switch/`)
- Same pytest setup; runs locally with no Azure access (Phase 7)
- Every test runs; none skip. `test_audit_envelope.py` reads the audit envelope's schema (`backend/audit_envelope/schema/`) and KQL (`infra/modules/audit_envelope/kql/`)

### End-to-end (Phase 6)
- Needs `az login` (`AGENT_TOKEN` defaults to an Azure CLI token for `api://igm-pilot-agents`), Log Analytics Reader on `log-igmpilot`, and the `log-analytics` CLI extension
- 6.12 expects 200 only if `AGENT_TOKEN` carries the `Agent` role (your user in `ingestion_user_ids`, signed in again), else 403; 6.32–6.34 read Entra and Azure RBAC with `az`
- Optional: `APP_ONLY_TOKEN` (6.13), `SENTINEL_DRILL=1` (6.21, creates a real Sentinel alert), `LIMITED_TOKEN` (6.29: user in `igm-pilot-hr-agent-users`, no document group), `OUTSIDER_TOKEN` (6.31: user in no agent user group, assigned to the agents app by hand). Get extra users' tokens in a separate CLI profile: `AZURE_CONFIG_DIR=$(mktemp -d) sh -c 'az login && az account get-access-token --resource api://igm-pilot-agents --query accessToken -o tsv'`
- Every question is submitted and then polled (`ask_supervisor`; `TASK_POLL_TIMEOUT`, default 360 s): one answer takes as long as in the SPA, and a stuck request fails as a timeout instead of hanging
- Not covered end to end: the MCP `storage_docs` and `key_vault` tools. No specialist calls them, and the Azure CLI cannot get a token for the MCP API (APIM `/mcp` also admits only the agents app's OBO token), so they are tested only with mocks (4.7–4.9)
- Every agent keeps at least 1 replica (Terraform sets `min_replicas = 1`): they pull work from Service Bus and have no queue-based scale rule

### Frontend (`frontend/src/__tests__/`)
- `vitest` + `@testing-library/react` + `@testing-library/jest-dom`
- `jsdom` environment for DOM simulation
- Run with: `cd frontend && npm test` (or `npx vitest run`)
