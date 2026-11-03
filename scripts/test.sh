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
#   ./scripts/test.sh phase7       # Run only Phase 7 (kill switch)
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
# Helpers: supervisor answers by content (Phase 6.26–6.31)
# ---------------------------------------------------------------------------
# ask_supervisor <apim-url> <token> <task-id> <question>
#   POSTs one task; prints "<http code>\n<body>".
# expect_answer_matches <apim-url> <token> <task-id> <question> <regex>
#   A real answer (not the fallback) whose text matches the ERE.
# expect_answer_lacks <apim-url> <token> <task-id> <question> <regex>
#   A real answer (not the fallback, so the pipeline did run for this user)
#   that does not match the ERE.
# expect_delegation_denied <apim-url> <token> <law-guid>
#   The supervisor's fallback (no specialist was allowed to answer) and, when
#   the workspace is readable, a delegation_denied event for the caller.
# expect_openai_apim_only <rg> <prefix>
#   Azure OpenAI has local auth disabled and only APIM's identity holds an
#   OpenAI role on it.
# expect_mcp_scoped_roles <rg> <prefix>
#   The MCP identity's Search/Blob/Key Vault roles are scoped to an index, a
#   container and individual secrets.
# jwt_claim <token> <claim>
#   One claim of a JWT (no signature check; tests only).
# ---------------------------------------------------------------------------

FALLBACK_ANSWER="I encountered an issue while processing"

ask_supervisor() {
    local apim_url="$1" token="$2" task_id="$3" question="$4" payload
    payload=$(python3 -c 'import json, sys; print(json.dumps({"task_id": sys.argv[1], "message": {"role": "user", "content": sys.argv[2]}}))' \
        "$task_id" "$question")
    curl -s -m 180 -w "\n%{http_code}" \
        -X POST "$apim_url/supervisor/a2a/tasks" \
        -H "Content-Type: application/json" \
        -H "Authorization: Bearer $token" \
        -d "$payload" || true
}

expect_answer_matches() {
    local regex="$5" out code body
    out=$(ask_supervisor "$1" "$2" "$3" "$4")
    code="${out##*$'\n'}"
    body="${out%$'\n'*}"
    echo "  -> $code: ${body:0:300}"
    [ "$code" = "200" ] \
        && ! grep -q "$FALLBACK_ANSWER" <<<"$body" \
        && grep -Eq "$regex" <<<"$body"
}

expect_answer_lacks() {
    local regex="$5" out code body
    out=$(ask_supervisor "$1" "$2" "$3" "$4")
    code="${out##*$'\n'}"
    body="${out%$'\n'*}"
    echo "  -> $code: ${body:0:300}"
    if [ "$code" != "200" ] || grep -q "$FALLBACK_ANSWER" <<<"$body"; then
        echo "  no real answer: the check proves nothing (is the user in the agent user group?)"
        return 1
    fi
    if grep -Eq "$regex" <<<"$body"; then
        echo "  answer contains restricted content (/$regex/)"
        return 1
    fi
}

expect_openai_apim_only() {
    local rg="$1" prefix="$2" account_id local_auth apim_pid holders
    account_id=$(az cognitiveservices account show -g "$rg" -n "aoai-$prefix" --query id -o tsv)
    local_auth=$(az cognitiveservices account show -g "$rg" -n "aoai-$prefix" \
        --query properties.disableLocalAuth -o tsv)
    apim_pid=$(az apim show -g "$rg" -n "apim-$prefix" --query identity.principalId -o tsv)
    holders=$(az role assignment list --scope "$account_id" \
        --query "[?contains(roleDefinitionName, 'OpenAI')].principalId" -o tsv | sort -u)
    echo "  disableLocalAuth: $local_auth"
    echo "  OpenAI role holders: $(tr '\n' ' ' <<<"$holders")(APIM: $apim_pid)"
    [ "$local_auth" = "true" ] && [ "$holders" = "$apim_pid" ]
}

expect_mcp_scoped_roles() {
    local rg="$1" prefix="$2" pid rows bad=0 role scope
    pid=$(az identity show -g "$rg" -n "id-$prefix-mcp" --query principalId -o tsv)
    rows=$(az role assignment list --assignee "$pid" --all \
        --query "[?contains(roleDefinitionName, 'Search Index') || contains(roleDefinitionName, 'Blob') || contains(roleDefinitionName, 'Key Vault')].[roleDefinitionName, scope]" \
        -o tsv)
    while IFS=$'\t' read -r role scope; do
        [ -z "$role" ] && continue
        echo "  $role -> ${scope#*/providers/}"
        case "$role" in
            "Search Index Data Reader") [[ "$scope" == */indexes/* ]] || bad=1 ;;
            "Storage Blob Data Reader") [[ "$scope" == */containers/* ]] || bad=1 ;;
            "Key Vault Secrets User") [[ "$scope" == */secrets/* ]] || bad=1 ;;
            *) bad=1 ;;
        esac
    done <<<"$rows"
    grep -q "Search Index Data Reader" <<<"$rows" && grep -q "Storage Blob Data Reader" <<<"$rows" \
        && [ "$bad" = 0 ]
}

jwt_claim() {
    python3 - "$1" "$2" <<'PY'
import base64, json, sys
part = sys.argv[1].split(".")[1]
part += "=" * (-len(part) % 4)
print(json.loads(base64.urlsafe_b64decode(part)).get(sys.argv[2], ""))
PY
}

expect_delegation_denied() {
    local apim_url="$1" token="$2" law_guid="$3" out code body oid
    out=$(ask_supervisor "$apim_url" "$token" "smoke-outsider-$(date +%s)" \
        "What is the company annual leave policy?")
    code="${out##*$'\n'}"
    body="${out%$'\n'*}"
    echo "  -> $code: ${body:0:300}"
    if [ "$code" != "200" ] || ! grep -q "$FALLBACK_ANSWER" <<<"$body"; then
        echo "  expected the fallback answer: a specialist answered a non-member"
        return 1
    fi
    [ -n "$law_guid" ] || return 0
    oid=$(jwt_claim "$token" oid)
    expect_la_rows "$law_guid" \
        "AppTraces | where TimeGenerated > ago(30m) | where tostring(Properties.event_type) == 'delegation_denied' | where tostring(Properties.caller_oid) == '$oid' | count"
}

# expect_delegation_policy_groups <rg> <name-prefix> <group-prefix>
#   DELEGATION_POLICY on the supervisor and both specialists maps each
#   specialist to exactly its Terraform user group (<group-prefix>-<agent>-agent-users).
expect_delegation_policy_groups() {
    local rg="$1" prefix="$2" group_prefix="$3" agent app gid policy
    local groups="{" sep=""
    for agent in hr research; do
        gid=$(az ad group list \
            --filter "displayName eq '${group_prefix}-${agent}-agent-users'" \
            --query "[0].id" -o tsv 2>/dev/null || true)
        if [ -z "$gid" ]; then
            echo "  group ${group_prefix}-${agent}-agent-users not found (terraform apply?)"
            return 1
        fi
        echo "  ${group_prefix}-${agent}-agent-users: $gid"
        groups="${groups}${sep}\"${agent}\": \"${gid}\""
        sep=", "
    done
    groups="${groups}}"
    for app in supervisor hr research; do
        policy=$(az containerapp show \
            -n "ca-$prefix-$app" -g "$rg" \
            --query "properties.template.containers[0].env[?name=='DELEGATION_POLICY'].value | [0]" \
            -o tsv 2>/dev/null || true)
        python3 - "$app" "$groups" "$policy" <<'PY' || return 1
import json, sys
app, groups, raw = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3]
try:
    policy = json.loads(raw)
except json.JSONDecodeError:
    sys.exit(f"  {app}: DELEGATION_POLICY is not JSON: {raw!r}")
bad = {a: policy.get(a) for a, gid in groups.items() if policy.get(a) != [gid]}
if bad:
    sys.exit(f"  {app}: not restricted to the agent user groups: {bad}")
print(f"  {app}: DELEGATION_POLICY restricts each specialist to its group")
PY
    done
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

# Rules and alerts defined in infra/modules/monitoring (names without the
# "<prefix>-" prefix). Keep in sync with that module.
SENTINEL_RULES="apim-brute-force waf-blocked-spike task-token-tampering gateway-bypass token-rejections delegation-denials harmful-content rate-limit-abuse secret-access-denied openai-unauthorized"
LOG_ALERTS="specialist-failures specialist-timeouts llm-failures llm-token-budget app-exceptions security-event-spike"

expect_sentinel_onboarded() {
    local ws_id="$1" state
    state=$(az rest --method get \
        --url "https://management.azure.com${ws_id}/providers/Microsoft.SecurityInsights/onboardingStates/default?${SENTINEL_API}" \
        --query name -o tsv 2>/dev/null || true)
    echo "  onboarding state: ${state:-none}"
    [ "$state" = "default" ]
}

# Every scheduled rule from infra/modules/monitoring must exist and be enabled.
expect_sentinel_rules_enabled() {
    local ws_id="$1" prefix="$2" name rule enabled ok=0
    for name in $SENTINEL_RULES; do
        rule="$prefix-$name"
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
    local ws_id="$1" ws_guid="$2" prefix="$3" name rule query ok=0
    for name in $SENTINEL_RULES; do
        rule="$prefix-$name"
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

# Azure Monitor log search alerts (scheduledQueryRules): each must exist, be
# enabled, and its query must run. <rg-id> is the resource group's ARM ID.
expect_log_alerts_live() {
    local rg_id="$1" ws_guid="$2" prefix="$3" name url enabled query ok=0
    for name in $LOG_ALERTS; do
        url="https://management.azure.com${rg_id}/providers/Microsoft.Insights/scheduledQueryRules/${prefix}-${name}?api-version=2023-03-15-preview"
        enabled=$(az rest --method get --url "$url" \
            --query "properties.enabled" -o tsv 2>/dev/null || true)
        query=$(az rest --method get --url "$url" \
            --query "properties.criteria.allOf[0].query" -o tsv 2>/dev/null || true)
        if [ "$enabled" != "true" ]; then
            echo "  $prefix-$name: enabled=${enabled:-missing}"
            ok=1
        elif expect_kql_runs "$ws_guid" "$query" 2>/dev/null; then
            echo "  $prefix-$name: enabled, query runs"
        else
            echo "  $prefix-$name: query FAILED"
            ok=1
        fi
    done
    return $ok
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
#   test_observability.py         — prompt/answer redaction, security
#                                   event fields (Sentinel/alert contract),
#                                   LLM token metrics, auth events
# ---------------------------------------------------------------------------

phase3() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 3: Backend Integration Tests (mocked)${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    check "3.1 AoaiClient (8 tests)" \
        python3 -m pytest backend/tests/test_aoai_client.py -v --tb=short

    check "3.2 McpClient (9 tests)" \
        python3 -m pytest backend/tests/test_mcp_client.py -v --tb=short

    check "3.3 KeyVaultClient (6 tests)" \
        python3 -m pytest backend/tests/test_key_vault.py -v --tb=short

    check "3.4-3.7 Message bus integration (17 tests)" \
        python3 -m pytest backend/tests/test_message_bus_integration.py -v --tb=short

    check "3.8 Message bus tracing, token verification, delegation policy & error logging (20 tests)" \
        python3 -m pytest backend/tests/test_message_bus_security.py -v --tb=short

    check "3.9 Task token sealing (10 tests)" \
        python3 -m pytest backend/tests/test_task_token.py -v --tb=short

    check "3.10 Observability: redaction, security events, metrics, user-token auth (20 tests)" \
        python3 -m pytest backend/tests/test_observability.py -v --tb=short

    check "3.11 Ingestion: document group names -> Entra object IDs (9 tests)" \
        python3 -m pytest backend/tests/test_ingestion.py -v --tb=short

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
    export SEARCH_ENDPOINT="${SEARCH_ENDPOINT:-https://srch-igmpilot.search.windows.net}"

    # AGENT_TOKEN defaults to an Azure CLI token for the agents API (the CLI is
    # pre-authorized on it). Without a token the authenticated checks skip, and
    # so do the telemetry checks that wait for the traffic they generate.
    if [ -z "${AGENT_TOKEN:-}" ]; then
        AGENT_TOKEN=$(az account get-access-token \
            --resource api://igm-pilot-agents \
            --query accessToken -o tsv 2>/dev/null || true)
        if [ -n "$AGENT_TOKEN" ]; then
            echo "  AGENT_TOKEN not set; using an Azure CLI token for api://igm-pilot-agents"
        else
            echo "  AGENT_TOKEN not set and az could not get one; authenticated checks will skip"
        fi
    fi

    # A token issued before the user joined the agent user groups has no
    # group claim for them: every specialist then refuses (delegation_denied)
    # and 6.14/6.26-6.28 fail for a reason that is not a bug. Warn up front.
    if [ -n "${AGENT_TOKEN:-}" ]; then
        local token_groups agent gid missing=""
        token_groups=$(jwt_claim "$AGENT_TOKEN" groups)
        for agent in hr research; do
            gid=$(az ad group list \
                --filter "displayName eq '${AGENT_GROUP_PREFIX:-igm-pilot}-${agent}-agent-users'" \
                --query "[0].id" -o tsv 2>/dev/null || true)
            if [ -n "$gid" ] && ! grep -q "$gid" <<<"$token_groups"; then
                missing="$missing ${AGENT_GROUP_PREFIX:-igm-pilot}-${agent}-agent-users"
            fi
        done
        if [ -n "$missing" ]; then
            echo -e "  ${YELLOW}WARNING${NC}: AGENT_TOKEN has no claim for:$missing"
            echo "  Its specialists will refuse every task. If you were added after this token"
            echo "  was issued: unset AGENT_TOKEN (test.sh then gets a fresh one) and rerun."
        fi
    fi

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

    # 6.5 /openai is routed and needs a token (validate-jwt; no subscription key
    # exists). A 404 means the API has no matching operation.
    check "6.5 Azure OpenAI via APIM requires a token" \
        expect_http 401 "$apim_url/openai/deployments/$embedding/embeddings?api-version=2024-06-01" \
        -X POST
    # 6.6–6.8 The tool backends are not exposed through APIM: the MCP server
    # calls them directly with its managed identity. A 401 here would mean an
    # old key-only APIM API (search/secrets/storage) is still deployed.
    check "6.6 AI Search not exposed through APIM" \
        expect_http 404 "$apim_url/search/indexes?api-version=2024-07-01"
    check "6.7 Key Vault not exposed through APIM" \
        expect_http 404 "$apim_url/secrets/secrets?api-version=7.4"
    check "6.8 Storage not exposed through APIM" \
        expect_http 404 "$apim_url/storage/?comp=list"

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

    # 6.12–6.13 /openai caller rule (policies/aoai.xml)
    # After validate-jwt, /openai admits only tokens holding the `Agent` app
    # role (agent identities, the GitHub deploy identity, `ingestion_user_ids`);
    # everything else gets 403, so users reach the LLM only through the agents.
    # 6.12 expects 200 or 403 from AGENT_TOKEN's own roles claim, and also proves
    # the policy expression runs (a broken expression returns 500).
    local embed_url="$apim_url/openai/deployments/$embedding/embeddings?api-version=2024-06-01"
    if [ -n "${AGENT_TOKEN:-}" ]; then
        local expected=403 holder="without"
        if grep -q "'Agent'" <<<"$(jwt_claim "$AGENT_TOKEN" roles)"; then
            expected=200 holder="with"
        fi
        check "6.12 /openai admits a user token only with the Agent role ($holder it)" \
            expect_http "$expected" "$embed_url" \
            -X POST -H "Content-Type: application/json" \
            -H "Authorization: Bearer $AGENT_TOKEN" \
            -d '{"input": "ping"}'
    else
        echo -e "  ${SKIP} — 6.12 /openai admits a user token only with the Agent role (AGENT_TOKEN not set)"
        skip_count=$((skip_count + 1))
    fi

    # APP_ONLY_TOKEN: a client-credentials token for api://igm-pilot-agents from
    # a service principal without the Agent role. The agents app requires
    # assignment, so Entra normally refuses to issue one (AADSTS501051): that
    # refusal is the first barrier, this check the second.
    if [ -n "${APP_ONLY_TOKEN:-}" ]; then
        check "6.13 /openai rejects an app token without the Agent role" \
            expect_http 403 "$embed_url" \
            -X POST -H "Content-Type: application/json" \
            -H "Authorization: Bearer $APP_ONLY_TOKEN" \
            -d '{"input": "ping"}'
    else
        echo -e "  ${SKIP} — 6.13 /openai rejects an app token without the Agent role (APP_ONLY_TOKEN not set)"
        skip_count=$((skip_count + 1))
    fi

    # 6.14 HR question end to end
    # User -> APIM -> supervisor (OBO + sealed task token) -> Service Bus -> HR
    # (unseal, MCP search, /openai with its managed identity) -> reply. Fails
    # if HR could not answer; check the HR container logs for which step
    # failed (403 on /openai points at the Agent role check in policies/aoai.xml).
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
        # Needs supervisor traffic, which only the authenticated checks send.
        if [ -n "${AGENT_TOKEN:-}" ]; then
            check "6.15 App traces reach Application Insights" \
                expect_la_rows "$law_guid" \
                "AppRequests | where TimeGenerated > ago(30m) | where AppRoleName endswith 'supervisor' | count"
        else
            echo -e "  ${SKIP} — 6.15 App traces reach Application Insights (AGENT_TOKEN not set: no supervisor traffic)"
            skip_count=$((skip_count + 1))
        fi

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

        # 6.22–6.24 The app's own logs, metrics and security events arrive
        # (igm_shared/telemetry.py). 6.14 drives LLM calls (tokens) and 6.11
        # produces a gateway_bypass security event; both need AGENT_TOKEN.
        if [ -n "${AGENT_TOKEN:-}" ]; then
            check "6.22 App logs reach Application Insights (AppTraces)" \
                expect_la_rows "$law_guid" \
                "AppTraces | where TimeGenerated > ago(30m) | where AppRoleName startswith 'igm-pilot.' | count"
            check "6.23 LLM token metrics arrive (AppMetrics)" \
                expect_la_rows "$law_guid" \
                "AppMetrics | where TimeGenerated > ago(30m) | where Name == 'llm.tokens.total' | count"
            check "6.24 Security events arrive (gateway_bypass from 6.11)" \
                expect_la_rows "$law_guid" \
                "AppTraces | where TimeGenerated > ago(30m) | where tostring(Properties.event_type) == 'gateway_bypass' | count"
        else
            local n
            for n in \
                "6.22 App logs reach Application Insights (AppTraces)" \
                "6.23 LLM token metrics arrive (AppMetrics)" \
                "6.24 Security events arrive (gateway_bypass from 6.11)"; do
                echo -e "  ${SKIP} — $n (AGENT_TOKEN not set: 6.11/6.14 sent no traffic)"
                skip_count=$((skip_count + 1))
            done
        fi

        # 6.25 Azure Monitor log search alerts on app telemetry are live.
        local rg_id
        rg_id=$(az group show -n "$rg" --query id -o tsv 2>/dev/null || true)
        check "6.25 Azure Monitor log alerts enabled and queries run" \
            expect_log_alerts_live "$rg_id" "$law_guid" "$prefix"
    else
        local n
        for n in \
            "6.15 App traces reach Application Insights" \
            "6.16 Container logs reach Log Analytics" \
            "6.17 APIM requests reach Application Insights" \
            "6.18 Sentinel onboarded on the workspace" \
            "6.19 Sentinel analytics rules enabled" \
            "6.20 Sentinel rule queries run" \
            "6.21 Sentinel brute-force rule fires" \
            "6.22 App logs reach Application Insights (AppTraces)" \
            "6.23 LLM token metrics arrive (AppMetrics)" \
            "6.24 Security events arrive (gateway_bypass from 6.11)" \
            "6.25 Azure Monitor log alerts enabled and queries run"; do
            echo -e "  ${SKIP} — $n (workspace $law_name not readable or log-analytics extension missing)"
            skip_count=$((skip_count + 1))
        done
    fi

    # 6.26–6.31 Routing, research, document ACLs and agent user groups.
    # Compensation figures appear only in confidential/compensation-bands.md
    # (ACL: hr-admins), so they show whether that document reached the answer.
    local comp_question="What is the salary range for Level 3 (Senior) in the compensation bands?"
    local comp_regex='(60|80|110|150|200),000|\b(60|80|110|150|200)[kK]\b'
    local group_prefix="${AGENT_GROUP_PREFIX:-igm-pilot}"

    if [ -n "${AGENT_TOKEN:-}" ]; then
        # 6.26 / 6.27 One web-style question. The supervisor must route it to
        # research (not the hr fallback), and research must answer it. Both
        # read the supervisor's telemetry for this task (same OperationId),
        # because the reply alone does not say which specialist answered.
        # 6.26 reads the routing decision (span `supervisor.route`, attribute
        # `targets`), which is made before the delegation check, so routing is
        # tested even when the caller may not use research.
        local research_task="smoke-research-$(date +%s)"
        echo -e "\n${CYAN}[SEND]${NC} research question ($research_task)"
        ask_supervisor "$apim_url" "$AGENT_TOKEN" "$research_task" \
            "Search the public web: what are the latest discoveries of the James Webb Space Telescope?" \
            | head -c 300
        echo
        if [ -n "$law_guid" ]; then
            local task_logs="AppTraces | where TimeGenerated > ago(30m) | where AppRoleName == 'igm-pilot.supervisor' | where Message startswith 'Task $research_task ' | project OperationId | join kind=inner (AppTraces | where TimeGenerated > ago(30m) | project OperationId, Message) on OperationId"
            check "6.26 Supervisor routes a web question to research" \
                expect_la_rows "$law_guid" \
                "AppTraces | where TimeGenerated > ago(30m) | where AppRoleName == 'igm-pilot.supervisor' | where Message startswith 'Task $research_task ' | project OperationId | join kind=inner (AppDependencies | where TimeGenerated > ago(30m) | where Name == 'supervisor.route' | project OperationId, targets = tostring(Properties.targets)) on OperationId | where targets has 'research' | count"
            # research among the specialists that returned a result
            check "6.27 Research question answered end to end (web_search)" \
                expect_la_rows "$law_guid" \
                "$task_logs | where Message startswith 'Session ' | extend answered = extract(@'results from \[([^\]]*)\]', 1, Message) | where answered has 'research' | count" \
                120
        else
            for n in "6.26 Supervisor routes a web question to research" \
                     "6.27 Research question answered end to end (web_search)"; do
                echo -e "  ${SKIP} — $n (workspace $law_name not readable)"
                skip_count=$((skip_count + 1))
            done
        fi

        # 6.28 Document ACL, allowed: the AGENT_TOKEN user is in the hr-admins
        # document group, so the confidential figures reach the answer.
        check "6.28 Restricted HR document visible to its group (hr-admins)" \
            expect_answer_matches "$apim_url" "$AGENT_TOKEN" "smoke-acl-allowed" \
            "$comp_question" "$comp_regex"
    else
        for n in "6.26 Supervisor routes a web question to research" \
                 "6.27 Research question answered end to end (web_search)" \
                 "6.28 Restricted HR document visible to its group (hr-admins)"; do
            echo -e "  ${SKIP} — $n (AGENT_TOKEN not set)"
            skip_count=$((skip_count + 1))
        done
    fi

    # 6.29 Document ACL, denied. LIMITED_TOKEN: a second user who IS in
    # <group-prefix>-hr-agent-users (so HR answers) but in NO document group.
    # Get it in a separate CLI profile so your own login is untouched:
    #   AZURE_CONFIG_DIR=$(mktemp -d) sh -c 'az login && az account get-access-token --resource api://igm-pilot-agents --query accessToken -o tsv'
    if [ -n "${LIMITED_TOKEN:-}" ]; then
        check "6.29 Restricted HR document hidden from non-members" \
            expect_answer_lacks "$apim_url" "$LIMITED_TOKEN" "smoke-acl-denied" \
            "$comp_question" "$comp_regex"
    else
        echo -e "  ${SKIP} — 6.29 Restricted HR document hidden from non-members (LIMITED_TOKEN not set)"
        skip_count=$((skip_count + 1))
    fi

    # 6.30 Agent user groups: the deployed DELEGATION_POLICY (supervisor, hr,
    # research) restricts each specialist to its Terraform user group, i.e. not
    # open ([]) and not stale group IDs. Needs only az (Graph read + ACA read).
    check "6.30 DELEGATION_POLICY restricts specialists to their user groups" \
        expect_delegation_policy_groups "$rg" "$prefix" "$group_prefix"

    # 6.31 Agent user groups, denied. OUTSIDER_TOKEN: a user in neither agent
    # user group. No specialist may answer (fallback reply), and a
    # delegation_denied security event is logged for that user. The agents app
    # now requires assignment (6.32) and Terraform assigns only agent users, so
    # such a user normally cannot get a token at all (AADSTS50105): this needs
    # one assigned to the app by hand (portal: Enterprise apps > Users and groups).
    if [ -n "${OUTSIDER_TOKEN:-}" ]; then
        check "6.31 Non-member of the agent user groups is refused" \
            expect_delegation_denied "$apim_url" "$OUTSIDER_TOKEN" "$law_guid"
    else
        echo -e "  ${SKIP} — 6.31 Non-member of the agent user groups is refused (OUTSIDER_TOKEN not set)"
        skip_count=$((skip_count + 1))
    fi

    # 6.32–6.34 Secretless access: no keys, and each service trusts only the
    # identity that should call it.
    # 6.32 Only assigned users and apps get a token for the agents API.
    check "6.32 Agents app requires assignment" \
        bash -c "az ad sp show --id api://igm-pilot-agents --query appRoleAssignmentRequired -o tsv | grep -qx true"
    # 6.33 Azure OpenAI: API keys disabled, and APIM's managed identity is the
    # only principal with an OpenAI role, so APIM /openai is the only way in.
    check "6.33 Azure OpenAI trusts only APIM" \
        expect_openai_apim_only "$rg" "$prefix"
    # 6.34 MCP's data roles are scoped to the docs index, the docs container
    # and the policy's secrets, not to whole services.
    check "6.34 MCP data roles narrowly scoped" \
        expect_mcp_scoped_roles "$rg" "$prefix"

    summary "Phase 6"
}

# ---------------------------------------------------------------------------
# Phase 7: Kill Switch (backend/kill_switch/)
# ---------------------------------------------------------------------------
# Purpose: The kill switch's suite: state, manifest, enforcement, controller,
# CLI, the APIM policy files and every choke point in the services. Runs
# locally; no Azure needed.
#
# Framework: pytest
# Location: backend/tests/kill_switch/
# ---------------------------------------------------------------------------

phase7() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 7: Kill Switch${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    check "7.1 Kill switch: state, manifest, enforcement, controller, choke points" \
        python3 -m pytest backend/tests/kill_switch -v --tb=short

    summary "Phase 7"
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
    phase7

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
        phase7|7)
            phase7
            ;;
        *)
            echo "Usage: $0 [all|phase1|phase2|phase3|phase4|phase5|phase6|phase7]"
            exit 1
            ;;
    esac

    # Exit with non-zero if any tests failed
    if [ "$fail_count" -gt 0 ]; then
        exit 1
    fi
}

main "$@"