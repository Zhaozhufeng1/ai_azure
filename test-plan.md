# IGM Pilot 1 — Test Plan

## Phase 1: Static Analysis & Compilation Checks

| # | Check | Command | Status |
|---|-------|---------|--------|
| 1.1 | Python syntax | `python3 -m py_compile $(find backend -name '*.py')` | ✅ |
| 1.2 | Ruff lint | `ruff check backend` | ✅ |
| 1.3 | Ruff format | `ruff format --check backend` | ✅ |
| 1.4 | TypeScript | `cd frontend && npx tsc --noEmit` | |
| 1.5 | Vite build | `cd frontend && npm run build` | |
| 1.6 | Terraform validate | `terraform -chdir=infra validate` | |
| 1.7 | Terraform fmt | `terraform -chdir=infra fmt -recursive -check` | |
| 1.8 | Pytest warnings | `pytest test_config.py -W error` | ✅ |

## Phase 2: Backend Unit Tests (shared library)

| # | Test | File | Status |
|---|------|------|--------|
| 2.1 | Config loading | `tests/test_config.py` | ✅ |
| 2.2 | TaskMessage serialization | `tests/test_message_bus.py` | ✅ |
| 2.3 | Auth token validation | `tests/test_auth.py` | ✅ |
| 2.4 | CallerContext | `tests/test_auth.py` | ✅ |
| 2.5 | Rate limiter | `tests/test_rate_limiter.py` | ✅ |
| 2.6 | Content safety | `tests/test_content_safety.py` | ✅ |
| 2.7 | A2A models | `tests/test_a2a.py` | ✅ |
| 2.8 | OBO token exchange | `tests/test_obo.py` | ✅ |
| 2.9 | Telemetry setup | `tests/test_telemetry.py` | ✅ |

## Phase 3: Backend Integration Tests (mocked)

| # | Test | File | Status |
|---|------|------|--------|
| 3.1 | AOAI client | `tests/test_aoai_client.py` | ✅ |
| 3.2 | MCP client | `tests/test_mcp_client.py` | ✅ |
| 3.3 | Key Vault client | `tests/test_key_vault.py` | ✅ |
| 3.4 | MessageBusPublisher | `tests/test_message_bus_integration.py` | ✅ |
| 3.5 | SessionConsumer | `tests/test_message_bus_integration.py` | ✅ |
| 3.6 | AgentWorker | `tests/test_message_bus_integration.py` | ✅ |
| 3.7 | WorkflowOrchestrator | `tests/test_message_bus_integration.py` | ✅ |
| 3.8 | Message bus security (tracing, token verification, delegation, no user token published, stale tasks, specialist errors logged) | `tests/test_message_bus_security.py` | ✅ |
| 3.9 | Task token sealing (AES-GCM + Key Vault wrap) | `tests/test_task_token.py` | ✅ |

## Phase 4: Agent App Tests (FastAPI TestClient)

| # | Test | File | Status |
|---|------|------|--------|
| 4.1 | Supervisor `/` | `tests/test_supervisor.py` | ✅ |
| 4.2 | Supervisor `/healthz` | `tests/test_supervisor.py` | ✅ |
| 4.3 | HR specialist `/` | `tests/test_specialist_hr.py` | ✅ |
| 4.4 | HR specialist `/healthz` | `tests/test_specialist_hr.py` | ✅ |
| 4.5 | Research specialist `/` | `tests/test_specialist_research.py` | ✅ |
| 4.6 | Research specialist `/healthz` | `tests/test_specialist_research.py` | ✅ |
| 4.7 | MCP `/tools` | `tests/test_mcp_server.py` | ✅ |
| 4.8 | MCP `/tools/call` | `tests/test_mcp_server.py` | ✅ |
| 4.9 | MCP `/healthz` | `tests/test_mcp_server.py` | ✅ |
| 4.10 | Agent card | `tests/test_agent_app.py` | ✅ |

## Phase 5: Frontend Tests

| # | Test | File | Status |
|---|------|------|--------|
| 5.1 | App renders | `src/__tests__/App.test.tsx` | ✅ |
| 5.2 | Chat input | `src/__tests__/App.test.tsx` | ✅ |
| 5.3 | Send message | `src/__tests__/App.test.tsx` | ✅ |
| 5.4 | Conversation history | `src/__tests__/api.test.ts` | ✅ |
| 5.5 | Auth config | `src/__tests__/authConfig.test.ts` | ✅ |
| 5.6 | Markdown rendering | `src/__tests__/App.test.tsx` | ✅ |

## Phase 6: End-to-End Smoke Tests

| # | Test | Command | Status | Notes |
|---|------|---------|--------|-------|










| 6.1 | Frontend loads | `expect_http 200 $FRONTEND_URL` | ❌ | Static website is enabled but `$web` is empty (404). Fix: `make deploy-frontend` (needs Storage Blob Data Contributor on `stigmpilotweb` and `VITE_*` vars in `frontend/.env`). URL defaults to `https://stigmpilotweb.z13.web.core.windows.net/`, overridable via `FRONTEND_URL` env var |
| 6.2 | Frontend via Front Door | `expect_http 200 $FRONTDOOR_URL` | ❌ | Same root cause as 6.1 — AFD origin is the empty static site. URL defaults to `https://afd-igmpilot-g0ewhucug2fbfvc0.a02.azurefd.net/`, overridable via `FRONTDOOR_URL` env var |
| 6.3 | APIM gateway health | `expect_http 200 $APIM_URL/internal-status-0123456789abcdef` | ✅ | Built-in gateway status endpoint. URL defaults to `https://apim-igmpilot.azure-api.net`, overridable via `APIM_URL` env var |
| 6.4 | Supervisor via APIM | `expect_http 401 .../supervisor/healthz` (or 200 with `AGENT_TOKEN`) | ✅ | Anonymous request gets 401 from `validate-jwt`. The `supervisor` API is token-only (`subscription_required = false`): browsers can't keep a subscription key secret. Set `AGENT_TOKEN` to test end to end. Routing fix: one `/*` operation per HTTP verb (the gateway doesn't match `method = "*"`). Supervisor ingress is external so APIM (Consumption, outside the VNet) can reach it |
| 6.5 | Azure OpenAI via APIM | `expect_http 401 $APIM_URL/openai/deployments/<embedding>/embeddings` (POST) | ⬜ | Returns 401 when no subscription key is provided. Tests that the `aoai` API (path `/openai`) routes correctly through APIM |
| 6.6 | AI Search via APIM | `expect_http 401 $APIM_URL/search/indexes` | ⬜ | Returns 401 when no subscription key is provided. Tests that the `search` API (path `/search`) routes correctly through APIM |
| 6.7 | Key Vault via APIM | `expect_http 401 $APIM_URL/secrets/secrets` | ⬜ | Returns 401 when no subscription key is provided. Tests that the `key_vault` API (path `/secrets`) routes correctly through APIM |
| 6.8 | Storage via APIM | `expect_http 401 $APIM_URL/storage/?comp=list` | ⬜ | Returns 401 when no subscription key is provided. Tests that the `storage` API (path `/storage`) routes correctly through APIM |
| 6.9 | Service Bus topic | `az servicebus topic show -g $RG --namespace-name $SERVICEBUS_NAMESPACE --name $SERVICEBUS_TOPIC` | ✅ | Topic exists and is configured. Resource group defaults to `rg-igm-architecture-design`, namespace to `sb-igmpilot`, topic to `agent-tasks`. All overridable via env vars |
| 6.10 | Ingestion index | `python backend/ingestion/ingest.py --verify` | ❌ | Index `hr-docs` not created yet. `--verify` is read-only and exits 1 if index is missing. Fix: `make ingest` with `az login`. Search endpoint defaults to `https://srch-igmpilot.search.windows.net`, overridable via `SEARCH_ENDPOINT` env var |
| 6.11 | Supervisor not reachable around APIM | `expect_http 401 <supervisor>/a2a/tasks` with a valid `AGENT_TOKEN` | ⬜ | Supervisor ingress is public, so `/a2a/tasks` also requires APIM's managed identity token (`X-Gateway-Authorization`, `Gateway` app role, `REQUIRE_GATEWAY_TOKEN=true`). Skipped without `AGENT_TOKEN` |
| 6.12 | `/openai` accepts a user token | `expect_http 200` POST embeddings with `AGENT_TOKEN` + subscription key | ⬜ | Proves the caller-rule expression in `aoai.xml.tpl` runs (a broken expression returns 500) and lets user tokens (`scp`) through. Subscription key from `APIM_SUBSCRIPTION_KEY` or `terraform output -raw apim_subscription_key`. Skipped without both |
| 6.13 | `/openai` rejects an app token without the `Agent` role | `expect_http 403` POST embeddings with `APP_ONLY_TOKEN` + subscription key | ⬜ | `APP_ONLY_TOKEN` is a client-credentials token for `api://igm-pilot-agents` from any service principal not assigned the `Agent` role. Skipped without it |
| 6.14 | HR question end to end | `expect_answer` POST `$APIM_URL/supervisor/a2a/tasks` with `AGENT_TOKEN` | ⬜ | Full path: supervisor OBO + sealed token, Service Bus, HR unseal, MCP search, `/openai` with HR's managed identity (`Agent` role). Fails on non-200 or the supervisor's "I encountered an issue" fallback (every specialist failed); HR container logs show which step |
| 6.15 | App traces reach Application Insights | `expect_la_rows` on `AppRequests` where `AppRoleName endswith 'supervisor'`, last 30 min | ✅ | Proves the Azure Monitor exporter works (the earlier OTLP exporter got 404 on every batch and no test noticed). Retries up to 5 min for ingestion lag. Needs Log Analytics Reader and the `log-analytics` CLI extension |
| 6.16 | Container logs reach Log Analytics | `expect_la_rows` on `ContainerAppConsoleLogs_CL` for `ca-igmpilot-supervisor`, last 30 min | ✅ | Container Apps environment log destination |
| 6.17 | APIM requests reach Application Insights | `expect_la_rows` on `AppRequests` where `AppRoleName contains 'apim-igmpilot'`, last 30 min | ✅ | APIM logger/diagnostic. The Sentinel brute-force rule queries exactly this data |
| 6.18 | Sentinel onboarded | ARM `Microsoft.SecurityInsights/onboardingStates/default` on the workspace | ✅ | Read via `az rest`, no extension needed |
| 6.19 | Sentinel analytics rules enabled | ARM `alertRules/igmpilot-apim-brute-force` and `igmpilot-waf-blocked-spike`, `properties.enabled == true` | ✅ | Both rules from `infra/modules/monitoring` |
| 6.20 | Sentinel rule queries run | Each rule's own KQL run in the workspace over 1 day | ✅ | Sentinel does not flag a rule whose table does not exist (it just never fires); this does |
| 6.21 | Sentinel brute-force rule fires (drill) | `SENTINEL_DRILL=1`: 25 unauthenticated requests to `/supervisor/healthz` (25 x 401), then wait up to 20 min for `APIM Brute Force Detection` in `SecurityAlert` | ⬜ | Opt-in: creates a real Sentinel alert/incident. Skipped by default |


**Script fixes (Phase 6):** Replaced `curl | grep -q` pattern with `expect_http` helper to avoid `set -o pipefail` issues. Added checks for all 8 APIM APIs (6.4–6.8). All endpoint URLs are configurable via environment variables with sensible defaults from terraform outputs. Removed `activate_apim_subscriptions` workaround since Terraform now sets `state = "active"` directly.

## Test Framework Setup

### Backend (`backend/tests/`)
- `pytest` + `pytest-asyncio` + `httpx` (TestClient)
- `pytest-cov` for coverage
- `unittest.mock` / `pytest-mock` for Azure SDK mocking
- `OTEL_SDK_DISABLED=true` set in `conftest.py` to prevent OpenTelemetry instrumentation deadlocks when importing multiple agent apps in the same test run
- `asyncio_default_fixture_loop_scope = "function"` set in `pyproject.toml` to suppress `PytestDeprecationWarning`
- `StarletteDeprecationWarning` suppressed in `pyproject.toml` filterwarnings (httpx2 not yet available)
- `@app.on_event("startup")` replaced with `lifespan` context manager in all agent apps to suppress `DeprecationWarning`

### Frontend (`frontend/src/__tests__/`)
- `vitest` + `@testing-library/react` + `@testing-library/jest-dom`
- `jsdom` environment for DOM simulation
- Run with: `cd frontend && npm test` (or `npx vitest run`)