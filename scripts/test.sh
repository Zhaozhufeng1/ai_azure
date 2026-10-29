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
        ((pass_count++))
    else
        local rc=$?
        echo -e "  ${FAIL} — $name (exit code $rc)"
        ((fail_count++))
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

    # 1.8 Pytest warning check
    # Runs a quick pytest smoke test to ensure no deprecation or other
    # warnings are emitted. Fails if any warnings appear.
    check "1.8 Pytest warnings" \
        python3 -m pytest backend/tests/test_config.py -W error::DeprecationWarning -W error::UserWarning -W error::FutureWarning -q 2>&1 | tail -1 | grep -q "passed"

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
        -v --tb=short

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
#                                   error handling)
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
# ---------------------------------------------------------------------------

phase3() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 3: Backend Integration Tests (mocked)${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    check "3.1 AoaiClient (6 tests)" \
        python3 -m pytest backend/tests/test_aoai_client.py -v --tb=short

    check "3.2 McpClient (7 tests)" \
        python3 -m pytest backend/tests/test_mcp_client.py -v --tb=short

    check "3.3 KeyVaultClient (6 tests)" \
        python3 -m pytest backend/tests/test_key_vault.py -v --tb=short

    check "3.4-3.7 Message bus integration (14 tests)" \
        python3 -m pytest backend/tests/test_message_bus_integration.py -v --tb=short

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

    # Load terraform outputs for endpoint URLs
    local frontend_url="${FRONTEND_URL:-}"
    local apim_url="${APIM_URL:-}"
    local sb_namespace="${SERVICEBUS_NAMESPACE:-}"
    local sb_topic="${SERVICEBUS_TOPIC:-agent-tasks}"

    # 6.1 Frontend loads
    # Verify the frontend static site returns HTML content.
    if [ -n "$frontend_url" ]; then
        check "6.1 Frontend loads" \
            curl -sf -o /dev/null -w "%{http_code}" "$frontend_url" | grep -q 200
    else
        echo -e "  ${SKIP} — 6.1 Frontend loads (FRONTEND_URL not set)"
        ((skip_count++))
    fi

    # 6.2 APIM health endpoint
    # Verify the APIM gateway is reachable and returns 200.
    if [ -n "$apim_url" ]; then
        check "6.2 APIM health" \
            curl -sf -o /dev/null -w "%{http_code}" "$apim_url/healthz" | grep -q 200
    else
        echo -e "  ${SKIP} — 6.2 APIM health (APIM_URL not set)"
        ((skip_count++))
    fi

    # 6.3 Supervisor reachable via APIM
    # Verify the supervisor agent responds through the APIM gateway.
    if [ -n "$apim_url" ]; then
        check "6.3 Supervisor via APIM" \
            curl -sf -o /dev/null -w "%{http_code}" \
            -H "Content-Type: application/json" \
            "$apim_url/agents/supervisor" | grep -q 200
    else
        echo -e "  ${SKIP} — 6.3 Supervisor via APIM (APIM_URL not set)"
        ((skip_count++))
    fi

    # 6.4 Service Bus topic exists
    # Verify the agent-tasks topic exists with the expected subscriptions.
    if [ -n "$sb_namespace" ]; then
        check "6.4 Service Bus topic exists" \
            az servicebus topic show \
            --namespace-name "$sb_namespace" \
            --name "$sb_topic" \
            --query "name" -o tsv | grep -q "$sb_topic"
    else
        echo -e "  ${SKIP} — 6.4 Service Bus topic (SERVICEBUS_NAMESPACE not set)"
        ((skip_count++))
    fi

    # 6.5 Ingestion pipeline
    # Run the ingestion script to verify documents can be indexed.
    # Requires Azure credentials to be configured.
    check "6.5 Ingestion pipeline" \
        python3 backend/ingestion/ingest.py --verify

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