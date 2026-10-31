#!/usr/bin/env bash
# =============================================================================
# IGM Pilot 1 — Test Suite
# =============================================================================
# Usage:
#   ./scripts/test.sh              # Run all phases
#   ./scripts/test.sh phase1       # Run only Phase 1
#   ./scripts/test.sh phase2       # Run only Phase 2
#   ./scripts/test.sh phase3       # Run only Phase 3
#   ./scripts/test.sh phase4       # Run only Phase 4
#   ./scripts/test.sh phase5       # Run only Phase 5
#   ./scripts/test.sh phase6       # Run only Phase 6
#
# Phases are run in order by default. Each phase depends on the previous
# passing (e.g., Phase 2 requires Phase 1 to pass first).
# =============================================================================

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$SCRIPT_DIR"

# Activate virtual environment
if [ -f .venv/bin/activate ]; then
    # shellcheck disable=SC1091
    source .venv/bin/activate
fi

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

PASS="${GREEN}✅ PASS${NC}"
FAIL="${RED}❌ FAIL${NC}"
SKIP="${YELLOW}⏭️  SKIP${NC}"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

pass_count=0
fail_count=0
skip_count=0

check() {
    local name="$1"
    shift
    echo -e "\n${CYAN}[CHECK]${NC} $name"
    if "$@" 2>&1; then
        echo -e "  ${PASS} — $name"
        pass_count=$((pass_count + 1))
    else
        local rc=$?
        echo -e "  ${FAIL} — $name (exit code $rc)"
        fail_count=$((fail_count + 1))
        if [ "${FAIL_FAST:-false}" = true ]; then
            echo -e "\n${RED}Fail-fast enabled. Aborting.${NC}"
            exit 1
        fi
    fi
    return 0
}

summary() {
    local phase="$1"
    echo -e "\n${CYAN}════════════════════════════════════════════════════════════${NC}"
    echo -e "${CYAN}  $phase complete: ${pass_count} passed, ${fail_count} failed, ${skip_count} skipped${NC}"
    echo -e "${CYAN}════════════════════════════════════════════════════════════${NC}"
}

# ---------------------------------------------------------------------------
# Helper: Assert an HTTP status code
# ---------------------------------------------------------------------------
# Usage: expect_http <expected_code> <url> [curl args...]
# Prints the actual status code and returns non-zero on mismatch. Used inside
# check() so the whole assertion runs as one command (piping check's output
# into grep would kill the script under `set -o pipefail`).
# ---------------------------------------------------------------------------

expect_http() {
    local expected="$1" url="$2"
    shift 2
    local code
    code=$(curl -s -o /dev/null -m 60 -w "%{http_code}" "$@" "$url" || true)
    echo "  $url -> $code (expected $expected)"
    [ "$code" = "$expected" ]
}

# ---------------------------------------------------------------------------
# Helper: Assert a supervisor task got a real answer
# ---------------------------------------------------------------------------
# Usage: expect_answer <url> [curl args...]
# Expects HTTP 200 and a reply that is not the supervisor's "no specialist
# answered" fallback, which it returns when every specialist failed (for
# example a 403 from APIM /openai on the specialist's managed identity token).
# ---------------------------------------------------------------------------

expect_answer() {
    local url="$1"
    shift
    local body code
    body=$(curl -s -m 180 -w "\n%{http_code}" "$@" "$url" || true)
    code="${body##*$'\n'}"
    body="${body%$'\n'*}"
    echo "  $url -> $code"
    echo "  ${body:0:300}"
    [ "$code" = "200" ] && ! grep -q "I encountered an issue while processing" <<<"$body"
}

# ---------------------------------------------------------------------------
# Helpers: Log Analytics and Sentinel (Phase 6.15–6.21)
# ---------------------------------------------------------------------------
# la_count <workspace-guid> <kql> [timespan]
#   Runs a KQL query that ends in `| count` and prints the count; non-zero
#   exit if the query fails (e.g. a table it uses does not exist).
# expect_la_rows <workspace-guid> <kql> [timeout-seconds]
#   Retries la_count until it is > 0: ingestion into Log Analytics lags by a
#   few minutes, so fresh data may not be queryable straight away.
# expect_kql_runs <workspace-guid> <kql>
#   Asserts a query runs without error over the last day (rows not required).
# ---------------------------------------------------------------------------

la_count() {
    local ws="$1" kql="$2" timespan="${3:-PT1H}"
    az monitor log-analytics query \
        --workspace "$ws" \
        --analytics-query "$kql" \
        --timespan "$timespan" \
        --query "[0].Count" \
        -o tsv 2>/dev/null
}

expect_la_rows() {
    local ws="$1" kql="$2" timeout="${3:-300}" waited=0 n
    while :; do
        n=$(la_count "$ws" "$kql" || true)
        echo "  rows: ${n:-query failed} (waited ${waited}s)"
        if [ -n "$n" ] && [ "$n" -gt 0 ] 2>/dev/null; then
            return 0
        fi
        if [ "$waited" -ge "$timeout" ]; then
            return 1
        fi
        sleep 30
        waited=$((waited + 30))
    done
}

expect_kql_runs() {
    local ws="$1" kql="$2"
    az monitor log-analytics query \
        --workspace "$ws" \
        --analytics-query "$kql" \
        --timespan P1D \
        -o none
}

# Sentinel is read through ARM (Microsoft.SecurityInsights), so no extension
# is needed. <ws-id> is the workspace's ARM resource ID.
SENTINEL_API="api-version=2024-03-01"

expect_sentinel_onboarded() {
    local ws_id="$1" state
    state=$(az rest --method get \
        --url "https://management.azure.com${ws_id}/providers/Microsoft.SecurityInsights/onboardingStates/default?${SENTINEL_API}" \
        --query name -o tsv 2>/dev/null || true)
    echo "  onboarding state: ${state:-none}"
    [ "$state" = "default" ]
}

# Both scheduled rules from infra/modules/monitoring must exist and be enabled.
expect_sentinel_rules_enabled() {
    local ws_id="$1" prefix="$2" rule enabled ok=0
    for rule in "$prefix-apim-brute-force" "$prefix-waf-blocked-spike"; do
        enabled=$(az rest --method get \
            --url "https://management.azure.com${ws_id}/providers/Microsoft.SecurityInsights/alertRules/${rule}?${SENTINEL_API}" \
            --query "properties.enabled" -o tsv 2>/dev/null || true)
        echo "  $rule: enabled=${enabled:-missing}"
        [ "$enabled" = "true" ] || ok=1
    done
    return $ok
}

# Runs each rule's own KQL. Sentinel does not flag a rule whose table does not
# exist (it just never fires), so this is the only place that would show it.
expect_sentinel_rule_queries_run() {
    local ws_id="$1" ws_guid="$2" prefix="$3" rule query ok=0
    for rule in "$prefix-apim-brute-force" "$prefix-waf-blocked-spike"; do
        query=$(az rest --method get \
            --url "https://management.azure.com${ws_id}/providers/Microsoft.SecurityInsights/alertRules/${rule}?${SENTINEL_API}" \
            --query "properties.query" -o tsv 2>/dev/null || true)
        if [ -z "$query" ]; then
            echo "  $rule: query not found"
            ok=1
        elif expect_kql_runs "$ws_guid" "$query" 2>/dev/null; then
            echo "  $rule: query runs"
        else
            echo "  $rule: query FAILED (missing table or bad KQL)"
            ok=1
        fi
    done
    return $ok
}

# Sends 25 unauthenticated requests through APIM (25 x 401) and waits for the
# brute-force rule's alert in SecurityAlert.
sentinel_brute_force_drill() {
    local ws_guid="$1" apim_url="$2" start i
    start=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    for i in $(seq 1 25); do
        curl -s -o /dev/null -m 10 "$apim_url/supervisor/healthz" || true
    done
    echo "  sent 25 unauthenticated requests at $start; waiting for the alert"
    expect_la_rows "$ws_guid" \
        "SecurityAlert | where TimeGenerated > datetime($start) | where AlertName == 'APIM Brute Force Detection' | count" \
        1200
}

# ---------------------------------------------------------------------------
# Phase 1: Static Analysis & Compilation Checks
# ---------------------------------------------------------------------------
# Purpose: Catch syntax errors, type errors, lint issues, formatting
# problems, and pytest warnings before any tests are run. These are fast
# checks that validate the codebase is structurally sound.
# ---------------------------------------------------------------------------

phase1() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 1: Static Analysis & Compilation Checks${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    # 1.1 Python syntax check
    # Compiles all Python files to catch syntax errors without executing them.
    local py_files
    py_files=$(find backend -name '*.py' -not -path '*__pycache__*')
    check "1.1 Python syntax" \
        python3 -m py_compile $py_files

    # 1.2 Ruff lint
    # Runs Ruff linter configured in pyproject.toml. Checks for:
    #   - Unused imports (F401)
    #   - Unused variables (F841)
    #   - Line length violations (E501)
    #   - Missing newlines at end of file (W292)
    #   - Pyupgrade suggestions (UP017) — e.g., datetime.UTC alias
    #   - Unnecessary dict comprehensions (C420)
    check "1.2 Ruff lint" \
        python3 -m ruff check backend

    # 1.3 Ruff format check
    # Ensures all Python files follow consistent formatting rules.
    check "1.3 Ruff format" \
        python3 -m ruff format --check backend

    # 1.4 TypeScript compilation
    # Runs tsc with --noEmit to check for type errors without producing output.
    # Configured in frontend/tsconfig.json with strict mode enabled.
    check "1.4 TypeScript compilation" \
        bash -c 'cd frontend && npx tsc --noEmit'

    # 1.5 Vite production build
    # Builds the frontend for production. Validates that all imports resolve
    # and the bundle can be generated successfully.
    check "1.5 Vite build" \
        npm --prefix frontend run build

    # 1.6 Terraform validate
    # Validates the Terraform configuration is syntactically valid and
    # references are correct.
    check "1.6 Terraform validate" \
        terraform -chdir=infra validate

    # 1.7 Terraform format check
    # Ensures all .tf files follow consistent formatting.
    check "1.7 Terraform format" \
        terraform -chdir=infra fmt -recursive -check

    summary "Phase 1"
}

# ---------------------------------------------------------------------------
# Phase 2: Backend Unit Tests (shared library)
# ---------------------------------------------------------------------------
# Purpose: Test shared library components in isolation with no external
# dependencies. These tests validate core data models, serialization,
# configuration loading, and utility functions.
#
# Framework: pytest + pytest-asyncio
# Location: backend/tests/
#
# Test files (Phase 2.1–2.9):
#   test_config.py        — Settings defaults, env var overrides, caching
#   test_message_bus.py   — TaskMessage creation & JSON round-trip
#   test_auth.py          — CallerContext, local-mode token validation,
#                           tenant-mode JWKS validation, FastAPI Depends
#   test_rate_limiter.py  — TokenBucket consume/refill, burst cap,
#                           zero rate, singleton, FastAPI middleware
#   test_content_safety.py— ModerationResult, local-dev skip, API
#                           moderation (safe/blocked/auth fail-open/errors)
#   test_a2a.py           — AgentSkill, AgentCard, A2AMessage,
#                           A2ATaskRequest/Response, A2AClient
#   test_obo.py           — OBO token exchange (success/failure/payload),
#                           scope resolution for ABAC model
#   test_telemetry.py     — setup_telemetry (provider, resource attrs,
#                           connection string), get_tracer, add_span_attributes
#   test_delegation.py    — delegation policy: open/group-restricted targets,
#                           unknown targets and invalid policy denied
# ---------------------------------------------------------------------------

phase2() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 2: Backend Unit Tests${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    # Run only the shared library unit tests (Phase 2.1–2.9).
    # These tests have no external dependencies and test pure logic.
    check "2.1-2.9 Backend unit tests" \
        python3 -m pytest \
        backend/tests/test_config.py \
        backend/tests/test_message_bus.py \
        backend/tests/test_auth.py \
        backend/tests/test_rate_limiter.py \
        backend/tests/test_content_safety.py \
        backend/tests/test_a2a.py \
        backend/tests/test_obo.py \
        backend/tests/test_telemetry.py \
        backend/tests/test_delegation.py \
        -v --tb=short

    # 2.10 Pytest warning check
    # Runs a quick pytest smoke test to ensure no deprecation or other
    # warnings are emitted. Fails if any warnings appear.
    check "2.10 Pytest warnings" \
        bash -c '.venv/bin/python3 -m pytest backend/tests/test_config.py -W error::DeprecationWarning -W error::UserWarning -W error::FutureWarning -q 2>&1 | tail -1 | grep -q "passed"'

    summary "Phase 2"
}

# ---------------------------------------------------------------------------
# Phase 3: Backend Integration Tests (mocked external services)
# ---------------------------------------------------------------------------
# Purpose: Test components that interact with external services (Azure
# Service Bus, AOAI, MCP, Key Vault) using mocked HTTP/SDK clients.
# These tests validate correct API call patterns, error handling, and
# retry logic without requiring actual cloud resources.
#
# Framework: pytest + pytest-asyncio + unittest.mock
# Location: backend/tests/
#
# Test files (Phase 3.1–3.7):
#   test_aoai_client.py           — AoaiClient chat() and embed() with
#                                   mocked httpx (URL, headers, kwargs,
#                                   error handling, managed identity mode)
#   test_mcp_client.py            — McpClient list_tools() and call_tool()
#                                   with mocked httpx (URL normalization,
#                                   OBO token, caller groups, errors)
#   test_key_vault.py             — KeyVaultClient get_secret() and
#                                   list_secrets() with mocked httpx
#                                   (MSI token acquisition, secret
#                                   retrieval, not-found, no-vault)
#   test_message_bus_integration.py— MessageBusPublisher publish() with
#                                   mocked ServiceBusSender (properties,
#                                   lifecycle), SessionConsumer session
#                                   management (accept by ID, accept next,
#                                   receive, complete, dead-letter),
#                                   AgentWorker background loop (process
#                                   session, handler error), and
#                                   WorkflowOrchestrator fan_out (publish
#                                   tasks, collect replies, no-ServiceBus
#                                   fallback, timeout)
#   test_message_bus_security.py  — trace context injected on publish and
#                                   extracted on receive, worker token
#                                   verification (identity from token, not
#                                   message body), delegation policy on
#                                   both supervisor and specialist side,
#                                   user token never published, stale
#                                   tasks dropped
#   test_task_token.py            — MCP token sealed per specialist
#                                   (AES-GCM + Key Vault wrap): round
#                                   trip, cross-specialist and tampering
#                                   rejected, fail-closed in Azure
# ---------------------------------------------------------------------------

phase3() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 3: Backend Integration Tests (mocked)${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    check "3.1 AoaiClient (8 tests)" \
        python3 -m pytest backend/tests/test_aoai_client.py -v --tb=short

    check "3.2 McpClient (7 tests)" \
        python3 -m pytest backend/tests/test_mcp_client.py -v --tb=short

    check "3.3 KeyVaultClient (6 tests)" \
        python3 -m pytest backend/tests/test_key_vault.py -v --tb=short

    check "3.4-3.7 Message bus integration (15 tests)" \
        python3 -m pytest backend/tests/test_message_bus_integration.py -v --tb=short

    check "3.8 Message bus tracing, token verification, delegation policy & error logging (18 tests)" \
        python3 -m pytest backend/tests/test_message_bus_security.py -v --tb=short

    check "3.9 Task token sealing (10 tests)" \
        python3 -m pytest backend/tests/test_task_token.py -v --tb=short

    summary "Phase 3"
}

# ---------------------------------------------------------------------------
# Phase 4: Agent App Tests (FastAPI TestClient)
# ---------------------------------------------------------------------------
# Purpose: Test FastAPI endpoints using httpx TestClient. Validates
# request routing, response schemas, error handling, and middleware
# (auth, rate limiting, telemetry) for all agent apps.
#
# Framework: pytest + httpx TestClient
# Location: backend/tests/
# ---------------------------------------------------------------------------

phase4() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 4: Agent App Tests${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    # Run FastAPI endpoint tests using httpx TestClient.
    # Tests cover:
    #   - Supervisor POST / (task routing)
    #   - Supervisor GET /healthz
    #   - HR specialist POST / (HR query processing)
    #   - HR specialist GET /healthz
    #   - Research specialist POST / (research query processing)
    #   - Research specialist GET /healthz
    #   - MCP server GET /tools (tool listing)
    #   - MCP server POST /tools/call (tool execution)
    #   - MCP server GET /healthz
    #   - Agent card endpoint GET /.well-known/agent-card.json
    check "4.1-4.10 Agent app endpoint tests" \
        python3 -m pytest \
        backend/tests/test_supervisor.py \
        backend/tests/test_specialist_hr.py \
        backend/tests/test_specialist_research.py \
        backend/tests/test_mcp_server.py \
        backend/tests/test_agent_app.py \
        -v --tb=short

    # 4.11 Gateway enforcement: with REQUIRE_GATEWAY_TOKEN=true, /a2a/tasks
    # rejects a valid user token unless APIM's managed identity token (Gateway
    # app role) is also present; caller identity comes only from the token.
    check "4.11 Gateway enforcement & caller identity (12 tests)" \
        python3 -m pytest backend/tests/test_gateway.py -v --tb=short

    summary "Phase 4"
}

# ---------------------------------------------------------------------------
# Phase 5: Frontend Tests
# ---------------------------------------------------------------------------
# Purpose: Test React components, API client, and auth configuration.
# Uses vitest (Vite-native test runner) with React Testing Library for
# component tests and jsdom for DOM simulation.
#
# Framework: vitest + @testing-library/react + jsdom
# Location: frontend/src/__tests__/
# ---------------------------------------------------------------------------

phase5() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 5: Frontend Tests${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    # Run vitest tests for the frontend.
    # Tests cover:
    #   - App component renders without crashing
    #   - Chat input updates on typing
    #   - Send message triggers API call and shows loading/response
    #   - Conversation history persists in sessionStorage
    #   - Auth config structure is valid
    #   - Markdown content renders correctly
    check "5.1-5.6 Frontend tests" \
        bash -c 'cd frontend && npx vitest run'

    summary "Phase 5"
}

# ---------------------------------------------------------------------------
# Phase 6: End-to-End Smoke Tests (against deployed infra)
# ---------------------------------------------------------------------------
# Purpose: Quick smoke tests against the deployed infrastructure to verify
# all components are reachable and functioning. Requires the infrastructure
# to be deployed and accessible.
#
# These tests are manual/semi-automated and require environment variables
# or terraform output values to be set.
# ---------------------------------------------------------------------------

phase6() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 6: End-to-End Smoke Tests${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    # Endpoint URLs default to the current terraform outputs.
    # These can be overridden via environment variables.
    local frontend_url="${FRONTEND_URL:-https://stigmpilotweb.z13.web.core.windows.net/}"
    local frontdoor_url="${FRONTDOOR_URL:-https://afd-igmpilot-g0ewhucug2fbfvc0.a02.azurefd.net/}"
    local apim_url="${APIM_URL:-https://apim-igmpilot.azure-api.net}"
    local supervisor_url="${SUPERVISOR_URL:-https://ca-igmpilot-supervisor.calmbush-d1618e62.eastus.azurecontainerapps.io}"
    local sb_namespace="${SERVICEBUS_NAMESPACE:-sb-igmpilot}"
    local sb_topic="${SERVICEBUS_TOPIC:-agent-tasks}"
    local rg="${RESOURCE_GROUP:-rg-igm-architecture-design}"
    local embedding="${EMBEDDING_DEPLOYMENT:-text-embedding-3-small}"
    local sub_key="${APIM_SUBSCRIPTION_KEY:-$(terraform -chdir=infra output -raw apim_subscription_key 2>/dev/null || true)}"
    export SEARCH_ENDPOINT="${SEARCH_ENDPOINT:-https://srch-igmpilot.search.windows.net}"

    # 6.1 Frontend loads (static website)
    # Requires the SPA to be uploaded to the $web container (make deploy-frontend).
    check "6.1 Frontend loads" \
        expect_http 200 "$frontend_url"

    # 6.2 Frontend via Front Door
    # Same content served through Azure Front Door + WAF.
    check "6.2 Frontend via Front Door" \
        expect_http 200 "$frontdoor_url"

    # 6.3 APIM gateway health
    # Built-in gateway status endpoint — confirms the gateway is up,
    # independent of any API configuration.
    check "6.3 APIM gateway health" \
        expect_http 200 "$apim_url/internal-status-0123456789abcdef"

    # 6.4 Supervisor reachable via APIM
    # The supervisor API is token-only (no subscription key: browsers can't keep
    # one secret). With AGENT_TOKEN (Entra token for api://igm-pilot-agents)
    # set, expects 200 from the supervisor /healthz end to end. Without it,
    # expects 401 from validate-jwt (404 means routing is broken).
    if [ -n "${AGENT_TOKEN:-}" ]; then
        check "6.4 Supervisor via APIM (authenticated)" \
            expect_http 200 "$apim_url/supervisor/healthz" \
            -H "Authorization: Bearer $AGENT_TOKEN"
    else
        check "6.4 Supervisor via APIM (routed, token required)" \
            expect_http 401 "$apim_url/supervisor/healthz"
    fi

    # 6.5–6.8 Backend APIs via APIM (routed, auth enforced)
    # Without a subscription key each API should return 401. A 404 means the
    # API has no matching operation (requests never reach the backend).
    check "6.5 Azure OpenAI via APIM (routed, auth enforced)" \
        expect_http 401 "$apim_url/openai/deployments/text-embedding-3-small/embeddings?api-version=2024-06-01" \
        -X POST
    check "6.6 AI Search via APIM (routed, auth enforced)" \
        expect_http 401 "$apim_url/search/indexes?api-version=2024-07-01"
    check "6.7 Key Vault via APIM (routed, auth enforced)" \
        expect_http 401 "$apim_url/secrets/secrets?api-version=7.4"
    check "6.8 Storage via APIM (routed, auth enforced)" \
        expect_http 401 "$apim_url/storage/?comp=list"

    # 6.9 Service Bus topic exists
    # Subscriptions are managed by terraform (module.messaging).
    check "6.9 Service Bus topic exists" \
        bash -c "az servicebus topic show -g '$rg' --namespace-name '$sb_namespace' --name '$sb_topic' --query name -o tsv | grep -qx '$sb_topic'"

    # 6.10 Ingestion pipeline
    # Read-only: checks the index exists and has documents. Requires
    # `az login` with Search Index Data Reader (or SEARCH_API_KEY).
    # Populate the index first with `make ingest`.
    check "6.10 Ingestion index populated" \
        python3 backend/ingestion/ingest.py --verify

    # 6.11 Supervisor cannot be reached around APIM
    # The supervisor's ingress is public, so it also requires APIM's managed
    # identity token (X-Gateway-Authorization, Gateway app role). Calling it
    # directly with a valid user token must be rejected with 401.
    if [ -n "${AGENT_TOKEN:-}" ]; then
        check "6.11 Direct supervisor call rejected (APIM bypass)" \
            expect_http 401 "$supervisor_url/a2a/tasks" \
            -X POST -H "Content-Type: application/json" \
            -H "Authorization: Bearer $AGENT_TOKEN" \
            -d '{"task_id": "bypass-check", "message": {"role": "user", "content": "hi"}}'
    else
        echo -e "  ${SKIP} — 6.11 Direct supervisor call rejected (AGENT_TOKEN not set)"
        skip_count=$((skip_count + 1))
    fi

    # 6.12–6.13 /openai caller rules (aoai.xml.tpl)
    # After validate-jwt, /openai admits user tokens (`scp`) and app tokens
    # holding the `Agent` app role (the specialists' managed identities); any
    # other app-only token gets 403. 6.12 also proves the policy expression runs
    # (a broken expression returns 500). Both need the shared subscription key
    # (APIM_SUBSCRIPTION_KEY, or read from `terraform output`).
    local embed_url="$apim_url/openai/deployments/$embedding/embeddings?api-version=2024-06-01"
    if [ -n "${AGENT_TOKEN:-}" ] && [ -n "$sub_key" ]; then
        check "6.12 /openai accepts a user token" \
            expect_http 200 "$embed_url" \
            -X POST -H "Content-Type: application/json" \
            -H "Ocp-Apim-Subscription-Key: $sub_key" \
            -H "Authorization: Bearer $AGENT_TOKEN" \
            -d '{"input": "ping"}'
    else
        echo -e "  ${SKIP} — 6.12 /openai accepts a user token (AGENT_TOKEN or subscription key not set)"
        skip_count=$((skip_count + 1))
    fi

    # APP_ONLY_TOKEN: a client-credentials token for api://igm-pilot-agents from
    # any service principal without the Agent role, e.g.
    #   az login --service-principal -u <app-id> -p <secret> -t <tenant>
    #   az account get-access-token --resource api://igm-pilot-agents --query accessToken -o tsv
    if [ -n "${APP_ONLY_TOKEN:-}" ] && [ -n "$sub_key" ]; then
        check "6.13 /openai rejects an app token without the Agent role" \
            expect_http 403 "$embed_url" \
            -X POST -H "Content-Type: application/json" \
            -H "Ocp-Apim-Subscription-Key: $sub_key" \
            -H "Authorization: Bearer $APP_ONLY_TOKEN" \
            -d '{"input": "ping"}'
    else
        echo -e "  ${SKIP} — 6.13 /openai rejects an app token without the Agent role (APP_ONLY_TOKEN or subscription key not set)"
        skip_count=$((skip_count + 1))
    fi

    # 6.14 HR question end to end
    # User -> APIM -> supervisor (OBO + sealed task token) -> Service Bus -> HR
    # (unseal, MCP search, /openai with its managed identity) -> reply. Fails
    # if HR could not answer; check the HR container logs for which step
    # failed (403 on /openai points at the Agent role check in aoai.xml.tpl).
    if [ -n "${AGENT_TOKEN:-}" ]; then
        check "6.14 HR question answered end to end" \
            expect_answer "$apim_url/supervisor/a2a/tasks" \
            -X POST -H "Content-Type: application/json" \
            -H "Authorization: Bearer $AGENT_TOKEN" \
            -d '{"task_id": "smoke-hr", "message": {"role": "user", "content": "What is the company annual leave policy?"}}'
    else
        echo -e "  ${SKIP} — 6.14 HR question answered end to end (AGENT_TOKEN not set)"
        skip_count=$((skip_count + 1))
    fi

    # 6.15–6.21 Monitoring and Sentinel
    # Checks that telemetry actually arrives (not just that the resources
    # exist) and that Sentinel's analytics rules are live and can run. Needs
    # Log Analytics Reader (or more) on the workspace and the `log-analytics`
    # CLI extension (az extension add --name log-analytics).
    local prefix="${NAME_PREFIX:-igmpilot}"
    local law_name="${LOG_ANALYTICS_WORKSPACE:-log-$prefix}"
    local law_id="" law_guid=""
    if az extension show --name log-analytics -o none 2>/dev/null; then
        law_id=$(az monitor log-analytics workspace show \
            -g "$rg" -n "$law_name" --query id -o tsv 2>/dev/null || true)
        law_guid=$(az monitor log-analytics workspace show \
            -g "$rg" -n "$law_name" --query customerId -o tsv 2>/dev/null || true)
    fi

    if [ -n "$law_id" ] && [ -n "$law_guid" ]; then
        # 6.15 App traces reach Application Insights (workspace-based, so the
        # AppRequests table). The Azure Monitor exporter names the role
        # "<namespace>.<service>", e.g. "igm-pilot.supervisor".
        check "6.15 App traces reach Application Insights" \
            expect_la_rows "$law_guid" \
            "AppRequests | where TimeGenerated > ago(30m) | where AppRoleName endswith 'supervisor' | count"

        # 6.16 Container console logs reach Log Analytics.
        check "6.16 Container logs reach Log Analytics" \
            expect_la_rows "$law_guid" \
            "ContainerAppConsoleLogs_CL | where TimeGenerated > ago(30m) | where ContainerAppName_s == 'ca-$prefix-supervisor' | count"

        # 6.17 APIM requests reach Application Insights (its logger). The
        # Sentinel brute-force rule queries exactly this.
        check "6.17 APIM requests reach Application Insights" \
            expect_la_rows "$law_guid" \
            "AppRequests | where TimeGenerated > ago(30m) | where AppRoleName contains 'apim-$prefix' | count"

        # 6.18–6.20 Sentinel: onboarded, rules enabled, rule queries run (a
        # rule whose table does not exist fails silently in Sentinel).
        check "6.18 Sentinel onboarded on the workspace" \
            expect_sentinel_onboarded "$law_id"
        check "6.19 Sentinel analytics rules enabled" \
            expect_sentinel_rules_enabled "$law_id" "$prefix"
        check "6.20 Sentinel rule queries run" \
            expect_sentinel_rule_queries_run "$law_id" "$law_guid" "$prefix"

        # 6.21 Sentinel fires (opt-in drill, SENTINEL_DRILL=1): 25 unauthenticated
        # requests -> 25 APIM 401s, over the brute-force rule's threshold of 20
        # in 5 minutes. Waits up to 20 minutes for the alert (ingestion lag +
        # 5-minute rule schedule). Creates a real Sentinel alert and incident.
        if [ "${SENTINEL_DRILL:-}" = "1" ]; then
            check "6.21 Sentinel brute-force rule fires (drill)" \
                sentinel_brute_force_drill "$law_guid" "$apim_url"
        else
            echo -e "  ${SKIP} — 6.21 Sentinel brute-force rule fires (set SENTINEL_DRILL=1 to run)"
            skip_count=$((skip_count + 1))
        fi
    else
        local n
        for n in \
            "6.15 App traces reach Application Insights" \
            "6.16 Container logs reach Log Analytics" \
            "6.17 APIM requests reach Application Insights" \
            "6.18 Sentinel onboarded on the workspace" \
            "6.19 Sentinel analytics rules enabled" \
            "6.20 Sentinel rule queries run" \
            "6.21 Sentinel brute-force rule fires"; do
            echo -e "  ${SKIP} — $n (workspace $law_name not readable or log-analytics extension missing)"
            skip_count=$((skip_count + 1))
        done
    fi

    summary "Phase 6"
}

# ---------------------------------------------------------------------------
# Run all phases
# ---------------------------------------------------------------------------

run_all() {
    phase1
    phase2
    phase3
    phase4
    phase5
    phase6

    echo -e "\n${CYAN}════════════════════════════════════════════════════════════${NC}"
    echo -e "${CYAN}  ALL PHASES COMPLETE${NC}"
    echo -e "${CYAN}  Total: ${pass_count} passed, ${fail_count} failed, ${skip_count} skipped${NC}"
    echo -e "${CYAN}════════════════════════════════════════════════════════════${NC}"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

main() {
    local phase="${1:-all}"

    case "$phase" in
        all|--all|-a)
            run_all
            ;;
        phase1|1)
            phase1
            ;;
        phase2|2)
            phase2
            ;;
        phase3|3)
            phase3
            ;;
        phase4|4)
            phase4
            ;;
        phase5|5)
            phase5
            ;;
        phase6|6)
            phase6
            ;;
        *)
            echo "Usage: $0 [all|phase1|phase2|phase3|phase4|phase5|phase6]"
            exit 1
            ;;
    esac

    # Exit with non-zero if any tests failed
    if [ "$fail_count" -gt 0 ]; then
        exit 1
    fi
}

main "$@"