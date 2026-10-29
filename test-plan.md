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

| # | Test | Command | Status |
|---|------|---------|--------|
| 6.1 | Frontend loads | `curl <frontend-url>` | |
| 6.2 | APIM health | `curl <apim-url>/healthz` | |
| 6.3 | Supervisor via APIM | `curl <apim-url>/agents/supervisor` | |
| 6.4 | Service Bus topic | `az servicebus topic show` | |
| 6.5 | Ingestion pipeline | `python backend/ingestion/ingest.py --all` | |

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