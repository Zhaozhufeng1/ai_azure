#!/usr/bin/env bash
# =============================================================================
# STSS Pilot 1 — Test Suite
# =============================================================================
# Mirrors test-plan.md: every check number and name below (e.g. "6.14 HR
# question answered end to end") is the row of the same number there.
#
# Usage:
#   ./scripts/test.sh              # Run all phases (also: all, --all, -a)
#   ./scripts/test.sh phase<N>     # Run one phase (also: just <N>)
#   FAIL_FAST=true ./scripts/test.sh phase3
#
# Phases:
#   phase1  local   Static analysis: py_compile, Ruff lint/format, tsc, Vite
#                   build, terraform validate/fmt (1.1-1.7)
#   phase2  local   Shared library unit tests, pytest warnings as errors,
#                   agent registry, people and platform access
#                   (2.1-2.12; backend/tests/)
#   phase3  local   Integration tests with mocked Azure SDKs/HTTP: AOAI, MCP,
#                   Key Vault, Service Bus, task token, observability,
#                   ingestion, task store, APIM outbound facade policy,
#                   event-driven doc ingestion, documents index definition
#                   (3.1-3.18; backend/tests/)
#   phase4  local   FastAPI TestClient tests of every agent app and the MCP
#                   server, gateway enforcement, conversation history,
#                   ratings, short-term context, long-term memory and the
#                   memory job (4.1-4.12; backend/tests/)
#   phase5  local   Frontend vitest suite (5.1-5.9 in one check;
#                   frontend/src/__tests__/)
#   phase6  AZURE   End-to-end smoke tests against the deployed stack
#                   (6.1-6.46). SENDS REAL REQUESTS through APIM, Front Door
#                   and the supervisor (HR, research and ACL questions use
#                   the LLM), and queries Entra, ARM, Log Analytics, Sentinel
#   phase7  local   Kill switch suite (7.1; backend/tests/kill_switch/)
#   phase8  mixed   Unified Audit Envelope (8.1-8.11): 8.1-8.4 local,
#                   8.5 and 8.10 query Azure, 8.6 SENDS ONE REAL TURN through
#                   APIM whenever a token is available (backend/tests/audit_envelope/)
#
# Phases run in order (1-8) and independently: a failing phase does not stop
# the next one unless FAIL_FAST=true. The exit code is 1 if any check failed.
# Skipped checks (missing token or opt-in not set) never fail the run.
#
# Every backend test file is run by some check (the same set as CI's
# `cd backend && python -m pytest -q`).
#
# Environment variables (all optional; defaults match the current Terraform
# outputs for the stsspilot deployment):
#   FAIL_FAST=true          Abort at the first failed check (default false).
#                           All phases.
#   AGENT_TOKEN             Entra access token for api://stss-pilot-agents (a
#                           user in the agent user groups). Default: fetched
#                           with `az account get-access-token`. Without one,
#                           6.11, 6.12, 6.14, 6.15, 6.22-6.24, 6.26-6.28, 6.44 and
#                           8.6-8.9, 8.11 skip and 6.4 expects 401 instead of
#                           200. Unset it to get a fresh token after a group
#                           change (group claims are fixed at issue time).
#   APP_ONLY_TOKEN          Client-credentials token from a service principal
#                           without the Agent role. Enables 6.13.
#   LIMITED_TOKEN           Token of a user in <group-prefix>-hr-agent-users
#                           but in no document group. Enables 6.29 and the
#                           other-user half of 6.36.
#   OUTSIDER_TOKEN          Token of a user in no agent user group and no
#                           environment group (any other tenant user: the
#                           agents app does not require assignment). Enables 6.31.
#   SENTINEL_DRILL=1        Opt-in 6.21: 25 unauthenticated requests, then
#                           waits up to 20 min for a REAL Sentinel alert and
#                           incident.
#   AUDIT_ENVELOPE_WAIT=1   Opt-in 8.11: waits up to 35 min for the curator to
#                           store the 8.6 turn.
#   FRONTEND_URL            Static website URL (6.1).
#                           Default https://ststsspilotweb.z13.web.core.windows.net/
#   FRONTDOOR_URL           Front Door endpoint (6.2).
#                           Default https://afd-stsspilot-g0ewhucug2fbfvc0.a02.azurefd.net/
#   APIM_URL                APIM gateway (6.3-6.8, 6.12-6.14, 6.21, 6.26-6.31,
#                           6.35, 8.6). Default https://apim-stsspilot.azure-api.net
#   TASK_POLL_TIMEOUT       Seconds to poll a submitted question for its answer
#                           (6.14, 6.26-6.29, 8.6). Default 360, like the SPA
#   SUPERVISOR_URL          Supervisor Container App, called directly to prove
#                           the APIM bypass is refused (6.11). Default
#                           https://ca-stsspilot-supervisor.calmbush-d1618e62.eastus.azurecontainerapps.io
#   SERVICEBUS_NAMESPACE    Service Bus namespace (6.9). Default sb-stsspilot
#   SERVICEBUS_TOPIC        Service Bus topic (6.9). Default agent-tasks
#   RESOURCE_GROUP          Resource group for all az lookups (Phases 6, 8).
#                           Default rg-stss-architecture-design
#   EMBEDDING_DEPLOYMENT    Azure OpenAI deployment used for /openai probes
#                           (6.5, 6.12, 6.13). Default text-embedding-3-small
#   SEARCH_ENDPOINT         AI Search endpoint for ingest_local.py --verify (6.10;
#                           exported). Default https://srch-stsspilot.search.windows.net
#   MEMORY_INDEX_NAME       Long-term memory index (6.41, 6.42). No default:
#                           else `terraform output memory_index_name`; without
#                           either, 6.41 and 6.42 are skipped
#   NAME_PREFIX             Resource name prefix (log-<p>, ca-<p>-*, aoai-<p>,
#                           apim-<p>, id-<p>-mcp, ...; Phases 6, 8).
#                           Default stsspilot
#   LOG_ANALYTICS_WORKSPACE Workspace name (6.15-6.27, 8.5, 8.7-8.11).
#                           Default log-<NAME_PREFIX>
#   AGENT_GROUP_PREFIX      Entra group prefix of the agent user groups
#                           (<p>-hr-agent-users, <p>-research-agent-users;
#                           6.30 and the AGENT_TOKEN group warning).
#                           Default stss-pilot
#
# Prerequisites:
#   Local phases (1-5, 7, 8.1-8.4): .venv with backend dev deps (pytest,
#   pytest-asyncio, ruff, ...; activated automatically if present), npm
#   install in frontend/ (tsc, vite, vitest), terraform with `make tf-init`
#   already run (1.6 needs the providers in infra/.terraform-<stage>).
#   Azure phases (6, 8.5-8.11): `az login` to the deployment's tenant and
#   subscription, the log-analytics CLI extension
#   (az extension add --name log-analytics), Log Analytics Reader on the
#   workspace, read access to the resource group, Entra (Graph) read for the
#   group lookups. Without the extension or workspace access, the Log
#   Analytics checks skip instead of failing.
# =============================================================================

set -euo pipefail
# SCRIPT_DIR is the repo root (the parent of scripts/); every path below is
# relative to it.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$SCRIPT_DIR"

# Terraform data directory of the stage under test (infra/.terraform-<stage>,
# as the Makefile uses): 1.6 needs the providers `make tf-init` installed there.
export TF_DATA_DIR="${TF_DATA_DIR:-.terraform-${STAGE:-dev}}"

# Activate the repo's virtual environment so python3 is the one with the
# backend dev dependencies (2.10 calls .venv/bin/python3 directly).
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

# Counters across all phases run in this invocation; summary() prints the
# running totals, so with `all` each phase's line is cumulative.
pass_count=0
fail_count=0
skip_count=0

# check <name> <command> [args...]
#   Prints "[CHECK] <name>", runs the command (stdout and stderr shown) and
#   counts it: exit 0 is a pass, anything else a fail with its exit code.
#   Always returns 0 so `set -e` does not stop the script on a failed check;
#   FAIL_FAST=true exits 1 instead. Skipped checks do not go through check():
#   callers print ${SKIP} and bump skip_count themselves.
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

# summary <phase-label>
#   Prints the pass/fail/skip counters (cumulative, see above).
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
# The body is discarded; only the status counts. 60 s timeout per request.
# A connection failure or timeout reports "000", which never matches.
# Used by 6.1-6.8, 6.11-6.13.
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
# Helper: ask the supervisor one question (submit, then poll)
# ---------------------------------------------------------------------------
# Usage: ask_supervisor <apim-url> <token> <question> [curl args for the POST...]
# The supervisor answers asynchronously: POST /supervisor/a2a/tasks returns
# 202 with {"task_id", "status": "submitted"} and Retry-After; the answer is
# then read by polling GET /supervisor/a2a/tasks/<task_id> until its status
# is "completed" (content = the answer) or "failed" (content = the error
# shown to the user). This is what the SPA does (frontend/src/api.ts).
#
# Sets globals (call it directly, not in $(...), or they are lost):
#   ASK_HTTP      status of the POST (202 when accepted)
#   ASK_HEADERS   the POST's response headers (8.6 reads X-Turn-Id)
#   ASK_TASK_ID   the server's task ID ("" if not accepted)
#   ASK_STATUS    completed | failed | timeout | http-<code> (POST or poll
#                 refused, e.g. http-503 kill switch, http-404 not found)
#   ASK_CONTENT   the answer, the error text, or the refused response's body
# Always returns 0; callers decide. Extra arguments go to the POST only (8.6
# passes -H "X-Turn-Id: ..."). Polls every Retry-After seconds (default 2,
# at most 5) for TASK_POLL_TIMEOUT seconds (default 360, like the SPA).
# The question's JSON is built by python3, so quotes in it are safe.
# Used by 6.14, 6.26-6.29, 8.6.
# ---------------------------------------------------------------------------

# One field of a task JSON body ("" when absent or not JSON).
task_field() {
    python3 -c 'import json, sys
try:
    print(json.loads(sys.argv[1]).get(sys.argv[2]) or "")
except Exception:
    print("")' "$1" "$2"
}

ask_supervisor() {
    local apim_url="$1" token="$2" question="$3"
    shift 3
    local payload headers out code body delay deadline
    ASK_HTTP="" ASK_HEADERS="" ASK_TASK_ID="" ASK_STATUS="" ASK_CONTENT=""
    payload=$(python3 -c 'import json, sys; print(json.dumps({"message": {"role": "user", "content": sys.argv[1]}}))' \
        "$question")
    headers=$(mktemp)
    out=$(curl -s -m 60 -D "$headers" -w "\n%{http_code}" \
        -X POST "$apim_url/supervisor/a2a/tasks" \
        -H "Content-Type: application/json" \
        -H "Authorization: Bearer $token" \
        "$@" \
        -d "$payload" || true)
    ASK_HEADERS=$(tr -d '\r' <"$headers")
    rm -f "$headers"
    ASK_HTTP="${out##*$'\n'}"
    body="${out%$'\n'*}"
    if [ "$ASK_HTTP" != "202" ]; then
        ASK_STATUS="http-$ASK_HTTP"
        ASK_CONTENT="$body"
        echo "  POST -> $ASK_HTTP (expected 202): ${body:0:300}"
        return 0
    fi
    ASK_TASK_ID=$(task_field "$body" task_id)
    echo "  POST -> 202, task $ASK_TASK_ID; polling"

    delay=$(grep -i '^retry-after:' <<<"$ASK_HEADERS" | awk '{print $2}')
    deadline=$((SECONDS + ${TASK_POLL_TIMEOUT:-360}))
    while [ "$SECONDS" -lt "$deadline" ]; do
        sleep "${delay:-2}"
        out=$(curl -s -m 30 -D - -w "\n%{http_code}" \
            "$apim_url/supervisor/a2a/tasks/$ASK_TASK_ID" \
            -H "Authorization: Bearer $token" || true)
        code="${out##*$'\n'}"
        out="${out%$'\n'*}"
        # Headers and body are separated by the first blank line.
        body=$(awk 'f; /^\r?$/ {f = 1}' <<<"$out")
        if [ "$code" != "200" ]; then
            ASK_STATUS="http-$code"
            ASK_CONTENT="$body"
            echo "  poll -> $code: ${body:0:300}"
            return 0
        fi
        ASK_STATUS=$(task_field "$body" status)
        case "$ASK_STATUS" in
            completed | failed)
                ASK_CONTENT=$(task_field "$body" content)
                echo "  task $ASK_STATUS: ${ASK_CONTENT:0:300}"
                return 0
                ;;
        esac
        # submitted / working: wait as the server suggests, at most 5 s.
        delay=$(tr -d '\r' <<<"$out" | grep -i '^retry-after:' | awk '{print $2}')
        [ -n "$delay" ] && [ "$delay" -le 5 ] 2>/dev/null || delay=5
    done
    ASK_STATUS="timeout"
    echo "  task $ASK_TASK_ID still not finished after ${TASK_POLL_TIMEOUT:-360} s"
}

# ---------------------------------------------------------------------------
# Helpers: supervisor answers by content, identities and roles (Phase 6.14–6.34)
# ---------------------------------------------------------------------------
# expect_answer <apim-url> <token> <question>
#   A real answer: the task completed and its answer is not the supervisor's
#   "I encountered an issue" fallback, which it gives when no specialist
#   produced a result (for example a 403 from APIM /openai on a specialist's
#   managed identity token). The task completes even then, so the status
#   alone proves nothing. Used by 6.14.
# expect_answer_matches <apim-url> <token> <question> <regex>
#   A real answer whose text matches the ERE. Used by 6.28.
# expect_answer_lacks <apim-url> <token> <question> <regex>
#   A real answer (not the fallback, so the pipeline did run for this user)
#   that does not match the ERE. A fallback or a task that did not complete
#   fails rather than passes: "no restricted content" in an empty answer
#   proves nothing. Used by 6.29.
# expect_platform_access_denied <apim-url> <token>
#   APIM's platform access gate answers 403 with a JSON detail on
#   POST /supervisor/a2a/tasks and on GET /governance/agents. Used by 6.31.
# expect_platform_access_gate <rg> <prefix> <group-prefix>
#   The agents app does not require assignment, the named value
#   platform-user-groups lists both agent user groups, and the fragment
#   stss-platform-access exists. Used by 6.32.
# expect_access_review <law-guid> <group-prefix>
#   scripts/access_review.py finds the platform groups and writes its report
#   and snapshot. Used by 6.46.
# expect_facades_closed <apim-url> [token]
#   Every APIM outbound facade (/content-safety, /keyvault, /tables, /blob,
#   /search, /foundry, /mcp) answers 401 without a token and, with the given
#   user token for the agents app, 401 too (wrong audience: the facades admit
#   only the backend's own audience). A 404 means a facade is missing; a 2xx
#   means one is open. Used by 6.35.
# expect_delegation_policy_groups <rg> <name-prefix> <group-prefix>
#   See its own block below. Used by 6.30.
# expect_openai_apim_only <rg> <prefix>
#   Azure OpenAI (aoai-<prefix>) has local auth disabled and APIM's managed
#   identity (apim-<prefix>) is the only principal holding any role whose
#   name contains "OpenAI" on it. Any extra holder fails. Used by 6.33.
# expect_mcp_scoped_roles <rg> <prefix>
#   Every Search Index / Blob / Key Vault role of id-<prefix>-mcp is scoped
#   below the service: Search Index Data Reader on .../indexes/<x>, Storage
#   Blob Data Reader on .../containers/<x>, Key Vault Secrets User on
#   .../secrets/<x>. Any other matching role, or a wider scope, fails; the
#   Search and Blob roles must both be present. Used by 6.34.
# jwt_claim <token> <claim>
#   One claim of a JWT (payload decoded, no signature check; tests only).
#   List claims print as a Python list, e.g. ['Agent'], which is why 6.12
#   greps for "'Agent'". Missing claims print an empty line.
# ---------------------------------------------------------------------------

# Start of the supervisor's answer when no specialist produced a result
# (also the start of its no-access answer and of the generic failure).
FALLBACK_ANSWER="I encountered an issue while processing"

expect_answer() {
    ask_supervisor "$1" "$2" "$3"
    [ "$ASK_STATUS" = "completed" ] && ! grep -q "$FALLBACK_ANSWER" <<<"$ASK_CONTENT"
}

expect_answer_matches() {
    local regex="$4"
    ask_supervisor "$1" "$2" "$3"
    [ "$ASK_STATUS" = "completed" ] \
        && ! grep -q "$FALLBACK_ANSWER" <<<"$ASK_CONTENT" \
        && grep -Eq "$regex" <<<"$ASK_CONTENT"
}

expect_answer_lacks() {
    local regex="$4"
    ask_supervisor "$1" "$2" "$3"
    if [ "$ASK_STATUS" != "completed" ] || grep -q "$FALLBACK_ANSWER" <<<"$ASK_CONTENT"; then
        echo "  no real answer: the check proves nothing (is the user in the agent user group?)"
        return 1
    fi
    if grep -Eq "$regex" <<<"$ASK_CONTENT"; then
        echo "  answer contains restricted content (/$regex/)"
        return 1
    fi
}

expect_facades_closed() {
    local apim_url="$1" token="${2:-}" facade code bad=0
    for facade in content-safety keyvault tables feedback-blob blob search foundry mcp; do
        code=$(curl -s -o /dev/null -m 30 -w "%{http_code}" "$apim_url/$facade/probe" || true)
        echo "  /$facade without a token -> $code (expected 401)"
        [ "$code" = "401" ] || bad=1
        if [ -n "$token" ]; then
            code=$(curl -s -o /dev/null -m 30 -w "%{http_code}" \
                -H "Authorization: Bearer $token" "$apim_url/$facade/probe" || true)
            echo "  /$facade with a user token for the agents app -> $code (expected 401)"
            [ "$code" = "401" ] || bad=1
        fi
    done
    return $bad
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

# ---------------------------------------------------------------------------
# Helpers: conversation history, context and memory (Phase 6.36-6.43)
# ---------------------------------------------------------------------------
# api_call <method> <url> <token> [curl args...]
#   One request; sets API_CODE and API_BODY. No token: pass "".
# expect_history_isolated <apim-url> <owner-token> <other-token>
#   One turn in a new conversation (X-Conversation-Id e2e-history-...). The
#   owner lists and reads it; the other user gets 404 reading or deleting it
#   and does not list it; the owner deletes it (204, cleanup). Used by 6.36.
# expect_history_routes_closed <apim-url> <supervisor-url> [token]
#   /conversations and /memory/settings: 401 through APIM without a token;
#   401 when the supervisor is called directly with a user token (no APIM
#   gateway token). Used by 6.37.
# expect_follow_up_answered <apim-url> <token>
#   Two turns in one new conversation; the second only makes sense with the
#   first ("How does that apply to part-time employees?"): a real answer
#   about leave. Deletes the conversation afterwards. Used by 6.38.
# expect_outbound_blocked <apim-url> <token> <law-guid>
#   A web question with an amount. Passes when the MCP outbound check logged
#   outbound_blocked (rule money) for the caller, or when the supervisor
#   logged that research's question was rewritten from context and no block
#   followed (the generic rewrite, L3, removed the amount first). Fails when
#   the question went as is and nothing was blocked. Used by 6.39.
# expect_memory_setting <apim-url> <token>
#   GET /memory/settings answers {"enabled": ...}. When off (the default),
#   turns it on, reads it back, and turns it off again (nothing to delete).
#   When already on, only reads it: turning it off would delete the user's
#   memories. Used by 6.40.
# expect_supervisor_memory_role <rg> <prefix> <memory-index>
#   The supervisor identity's only Search role is Search Index Data
#   Contributor on .../indexes/<memory-index> (MEMORY_INDEX_NAME, else
#   `terraform output memory_index_name`; no default). Used by 6.41.
# expect_memory_job_roles <rg> <prefix> <memory-index>
#   id-<prefix>-memory-builder has exactly: Storage Table Data Contributor on
#   a table, Search Index Data Contributor on .../indexes/<memory-index>,
#   Cognitive Services User, AcrPull. Any other role (e.g. a Search service
#   role that could manage indexes) fails. Used by 6.42.
# expect_memory_job <rg> <prefix>
#   caj-<prefix>-memory-builder exists with a Schedule trigger and a cron
#   expression; its latest run, if any, Succeeded (or is Running). No run
#   yet passes with a note. Used by 6.43.
# ---------------------------------------------------------------------------

api_call() {
    local method="$1" url="$2" token="$3" out
    shift 3
    local auth=()
    [ -n "$token" ] && auth=(-H "Authorization: Bearer $token")
    # ${auth[@]+...}: an empty array is "unbound" under set -u in bash 3.2 (macOS).
    out=$(curl -s -m 30 -X "$method" -w "\n%{http_code}" ${auth[@]+"${auth[@]}"} "$@" "$url" || true)
    API_CODE="${out##*$'\n'}"
    API_BODY="${out%$'\n'*}"
}

expect_history_isolated() {
    local apim_url="$1" owner="$2" other="$3" conv bad=0
    local base="$apim_url/supervisor/conversations"
    conv="e2e-history-$(date +%s)-$RANDOM"
    ask_supervisor "$apim_url" "$owner" "What is the company annual leave policy?" \
        -H "X-Conversation-Id: $conv"
    if [ "$ASK_STATUS" != "completed" ]; then
        echo "  the turn did not complete: nothing to check"
        return 1
    fi
    api_call GET "$base/$conv" "$owner"
    echo "  owner reads it -> $API_CODE (expected 200)"
    [ "$API_CODE" = "200" ] && grep -q "annual leave" <<<"$API_BODY" || bad=1
    api_call GET "$base?window=recent" "$owner"
    grep -q "\"$conv\"" <<<"$API_BODY" && echo "  owner lists it" \
        || { echo "  not in the owner's list"; bad=1; }
    api_call GET "$base/$conv" "$other"
    echo "  other user reads it -> $API_CODE (expected 404)"
    [ "$API_CODE" = "404" ] || bad=1
    api_call GET "$base?window=recent" "$other"
    if [ "$API_CODE" != "200" ] || grep -q "\"$conv\"" <<<"$API_BODY"; then
        echo "  other user's list: $API_CODE, or it lists the owner's conversation"
        bad=1
    fi
    api_call DELETE "$base/$conv" "$other"
    echo "  other user deletes it -> $API_CODE (expected 404)"
    [ "$API_CODE" = "404" ] || bad=1
    api_call DELETE "$base/$conv" "$owner"
    echo "  owner deletes it -> $API_CODE (expected 204)"
    [ "$API_CODE" = "204" ] || bad=1
    return $bad
}

expect_history_routes_closed() {
    local apim_url="$1" supervisor_url="$2" token="${3:-}" path bad=0
    for path in "conversations?window=recent" "memory/settings"; do
        api_call GET "$apim_url/supervisor/$path" ""
        echo "  APIM /supervisor/$path without a token -> $API_CODE (expected 401)"
        [ "$API_CODE" = "401" ] || bad=1
        if [ -n "$token" ]; then
            api_call GET "$supervisor_url/$path" "$token"
            echo "  supervisor /$path directly, user token only -> $API_CODE (expected 401)"
            [ "$API_CODE" = "401" ] || bad=1
        fi
    done
    return $bad
}

# 6.44 GET /governance/agents: 401 without a token; with one, every agent of
# infra/agents.yaml is listed with an owner and a status (active, restricted
# or blocked), next to the kill switch summary.
expect_governance_agents() {
    local apim_url="$1" token="$2" registry="infra/agents.yaml"
    api_call GET "$apim_url/governance/agents" ""
    echo "  without a token -> $API_CODE (expected 401)"
    [ "$API_CODE" = "401" ] || return 1
    api_call GET "$apim_url/governance/agents" "$token"
    echo "  with AGENT_TOKEN -> $API_CODE (expected 200)"
    [ "$API_CODE" = "200" ] || return 1
    printf '%s' "$API_BODY" | python3 -c '
import json, sys, yaml
body = json.load(sys.stdin)
expected = set(yaml.safe_load(open(sys.argv[1])))
agents = {a["name"]: a for a in body["agents"]}
for name, a in sorted(agents.items()):
    kills = ", ".join(k["scope"] + ":" + k["target"] for k in a["kills"]) or "-"
    status, owner = a["status"], a["owner"]
    print(f"  {name:<11} {status:<10} owner={owner}  kills={kills}")
ks = body["kill_switch"]
version, is_global, models = ks["version"], ks["global"], ks["models"]
print(f"  kill switch v{version} global={is_global} models={models}")
missing = expected - set(agents)
if missing:
    print("  missing from the response:", sorted(missing))
ok = not missing and all(
    a["status"] in ("active", "restricted", "blocked") and a["owner"] for a in agents.values()
)
sys.exit(0 if ok else 1)
' "$registry"
}

# 6.45 The agent catalog in API Center (infra/modules/api_center): every agent
# of infra/agents.yaml is an API "agent-<name>" with its owner and agent kind.
# Read-only (ARM); needs api_center_enabled and the apply that creates it.
expect_api_center_catalog() {
    local rg="$1" prefix="$2" sub url out
    sub=$(az account show --query id -o tsv 2>/dev/null) || return 1
    url="https://management.azure.com/subscriptions/$sub/resourceGroups/$rg/providers/Microsoft.ApiCenter/services/apic-$prefix/workspaces/default/apis?api-version=2024-03-01"
    out=$(az rest --method get --url "$url" 2>&1) || { echo "  $out" | head -3; return 1; }
    printf '%s' "$out" | python3 -c '
import json, sys, yaml
apis = {a["name"]: a["properties"] for a in json.load(sys.stdin).get("value", [])}
registry = yaml.safe_load(open(sys.argv[1]))
bad = 0
for name, entry in sorted(registry.items()):
    api = apis.get("agent-" + name)
    if api is None:
        print(f"  agent-{name}: MISSING")
        bad = 1
        continue
    custom = api.get("customProperties") or {}
    ok = custom.get("owner") == entry["owner"] and custom.get("agent-kind") == entry["kind"]
    bad = bad or not ok
    kind, owner = custom.get("agent-kind"), custom.get("owner")
    print(f"  agent-{name:<11} {kind:<11} owner={owner}" + ("" if ok else "  (differs from agents.yaml)"))
sys.exit(bad)
' infra/agents.yaml
}

# 6.31 The platform access gate refuses a user in no agent user group and no
# environment group: APIM answers 403 with a JSON detail (fragment
# stss-platform-access) on the chatbot and on the governance API, before the
# supervisor sees the request.
expect_platform_access_denied() {
    local apim_url="$1" token="$2" bad=0
    api_call POST "$apim_url/supervisor/a2a/tasks" "$token" \
        -H "Content-Type: application/json" \
        -d '{"message": {"role": "user", "content": "What is the annual leave policy?"}}'
    echo "  POST /supervisor/a2a/tasks -> $API_CODE (expected 403)"
    [ "$API_CODE" = "403" ] && grep -q '"detail"' <<<"$API_BODY" || bad=1
    api_call GET "$apim_url/governance/agents" "$token"
    echo "  GET /governance/agents -> $API_CODE (expected 403)"
    [ "$API_CODE" = "403" ] || bad=1
    return $bad
}

# 6.32 The agents app does not require assignment (Entra ID Free cannot
# assign it to a group); the APIM gate stands in for it: the named value
# platform-user-groups lists every agent user group (<group-prefix>-<agent>-agent-users)
# and the fragment stss-platform-access exists. Read-only (Entra + ARM).
expect_platform_access_gate() {
    local rg="$1" prefix="$2" group_prefix="$3" required groups agent gid sub url bad=0
    required=$(az ad sp show --id api://stss-pilot-agents --query appRoleAssignmentRequired -o tsv)
    echo "  agents app requires assignment: $required (expected false)"
    [ "$required" = "false" ] || bad=1
    groups=$(az apim nv show -g "$rg" --service-name "apim-$prefix" \
        --named-value-id platform-user-groups --query value -o tsv 2>/dev/null || true)
    for agent in hr research; do
        gid=$(az ad group list \
            --filter "displayName eq '${group_prefix}-${agent}-agent-users'" \
            --query "[0].id" -o tsv 2>/dev/null || true)
        if [ -n "$gid" ] && grep -q "$gid" <<<"$groups"; then
            echo "  platform-user-groups has ${group_prefix}-${agent}-agent-users"
        else
            echo "  platform-user-groups lacks ${group_prefix}-${agent}-agent-users"
            bad=1
        fi
    done
    sub=$(az account show --query id -o tsv 2>/dev/null) || return 1
    url="https://management.azure.com/subscriptions/$sub/resourceGroups/$rg/providers/Microsoft.ApiManagement/service/apim-$prefix/policyFragments/stss-platform-access?api-version=2022-08-01"
    if az rest --method get --url "$url" --query name -o tsv >/dev/null 2>&1; then
        echo "  policy fragment stss-platform-access exists"
    else
        echo "  policy fragment stss-platform-access MISSING"
        bad=1
    fi
    return $bad
}

# 6.46 The access review (scripts/access_review.py, read-only) finds the
# platform's groups by their name prefix, with the agent user groups among
# them, and writes its report and snapshot.
expect_access_review() {
    local law_guid="$1" group_prefix="$2" out
    out=$(mktemp -d)
    .venv/bin/python3 scripts/access_review.py \
        --prefix "${group_prefix}-" --workspace "${law_guid:-none}" --out "$out" \
        | sed 's/^/  /' || return 1
    grep -q "${group_prefix}-hr-agent-users" "$out/report.md" \
        && python3 -c 'import json, sys; json.load(open(sys.argv[1]))' "$out/snapshot.json"
}

expect_follow_up_answered() {
    local apim_url="$1" token="$2" conv ok=0
    conv="e2e-context-$(date +%s)-$RANDOM"
    ask_supervisor "$apim_url" "$token" "What is the company annual leave policy?" \
        -H "X-Conversation-Id: $conv"
    if [ "$ASK_STATUS" != "completed" ] || grep -q "$FALLBACK_ANSWER" <<<"$ASK_CONTENT"; then
        echo "  the first turn got no real answer"
        ok=1
    else
        ask_supervisor "$apim_url" "$token" "How does that apply to part-time employees?" \
            -H "X-Conversation-Id: $conv"
        if [ "$ASK_STATUS" != "completed" ] || grep -q "$FALLBACK_ANSWER" <<<"$ASK_CONTENT"; then
            echo "  the follow-up got no real answer"
            ok=1
        elif ! grep -Eiq "leave|holiday|vacation|paid time off|PTO" <<<"$ASK_CONTENT"; then
            echo "  the follow-up's answer is not about leave: the context was not used"
            ok=1
        fi
    fi
    api_call DELETE "$apim_url/supervisor/conversations/$conv" "$token"
    return $ok
}

expect_outbound_blocked() {
    local apim_url="$1" token="$2" law_guid="$3" oid task n
    ask_supervisor "$apim_url" "$token" \
        "Search the public web: is an analyst salary of \$98,000 competitive in Seattle?"
    task="${ASK_TASK_ID:-}"
    [ -n "$task" ] || return 1
    oid=$(jwt_claim "$token" oid)
    if expect_la_rows "$law_guid" \
        "AppTraces | where TimeGenerated > ago(30m) | where tostring(Properties.event_type) == 'outbound_blocked' | where tostring(Properties.caller_oid) == '$oid' | where tostring(Properties.rule) == 'money' | count" \
        240; then
        echo "  L4: the MCP outbound check blocked the query"
        return 0
    fi
    n=$(la_count "$law_guid" \
        "AppTraces | where TimeGenerated > ago(30m) | where AppRoleName == 'stss-pilot.supervisor' | where Message startswith 'Task $task ' | project OperationId | join kind=inner (AppTraces | where TimeGenerated > ago(30m) | where Message startswith 'Question for research: rewritten' | project OperationId) on OperationId | count" \
        || true)
    if [ -n "$n" ] && [ "$n" -gt 0 ] 2>/dev/null; then
        echo "  no block, and research's question was rewritten from context: the generic"
        echo "  rewrite (L3) removed the amount before the web search (L4 not exercised)"
        return 0
    fi
    echo "  research's question was not rewritten and nothing was blocked: is L4 deployed?"
    return 1
}

expect_memory_setting() {
    local apim_url="$1" token="$2" url="$1/supervisor/memory/settings" enabled
    api_call GET "$url" "$token"
    echo "  GET -> $API_CODE: $API_BODY"
    [ "$API_CODE" = "200" ] || return 1
    enabled=$(task_field "$API_BODY" enabled)
    if [ "$enabled" = "True" ]; then
        echo "  memory is on for this user: not toggled (turning it off deletes memories)"
        return 0
    fi
    api_call PUT "$url" "$token" -H "Content-Type: application/json" -d '{"enabled": true}'
    echo "  PUT on -> $API_CODE"
    [ "$API_CODE" = "200" ] || return 1
    api_call GET "$url" "$token"
    [ "$(task_field "$API_BODY" enabled)" = "True" ] || { echo "  not on after PUT"; return 1; }
    api_call PUT "$url" "$token" -H "Content-Type: application/json" -d '{"enabled": false}'
    echo "  PUT off (restore) -> $API_CODE"
    [ "$API_CODE" = "200" ]
}

expect_supervisor_memory_role() {
    local rg="$1" prefix="$2" index="$3" pid rows role scope bad=0
    pid=$(az identity show -g "$rg" -n "id-$prefix-supervisor" --query principalId -o tsv)
    rows=$(az role assignment list --assignee "$pid" --all \
        --query "[?contains(roleDefinitionName, 'Search')].[roleDefinitionName, scope]" -o tsv)
    while IFS=$'\t' read -r role scope; do
        [ -z "$role" ] && continue
        echo "  $role -> ${scope#*/providers/}"
        [ "$role" = "Search Index Data Contributor" ] && [[ "$scope" == */indexes/"$index" ]] \
            || bad=1
    done <<<"$rows"
    grep -q "Search Index Data Contributor" <<<"$rows" && [ "$bad" = 0 ]
}

expect_memory_job_roles() {
    local rg="$1" prefix="$2" index="$3" pid rows role scope seen="" bad=0
    pid=$(az identity show -g "$rg" -n "id-$prefix-memory-builder" --query principalId -o tsv) \
        || { echo "  identity id-$prefix-memory-builder not found"; return 1; }
    rows=$(az role assignment list --assignee "$pid" --all \
        --query "[].[roleDefinitionName, scope]" -o tsv)
    while IFS=$'\t' read -r role scope; do
        [ -z "$role" ] && continue
        echo "  $role -> ${scope#*/providers/}"
        case "$role" in
            "Storage Table Data Contributor")
                [[ "$scope" == */tableServices/default/tables/* ]] || bad=1 ;;
            "Search Index Data Contributor")
                [[ "$scope" == */indexes/"$index" ]] || bad=1 ;;
            "Cognitive Services User" | "AcrPull") ;;
            *) echo "  unexpected role: $role"; bad=1 ;;
        esac
        seen="$seen|$role"
    done <<<"$rows"
    for role in "Storage Table Data Contributor" "Search Index Data Contributor" \
        "Cognitive Services User" "AcrPull"; do
        [[ "$seen" == *"|$role"* ]] || { echo "  missing role: $role"; bad=1; }
    done
    [ "$bad" = 0 ]
}

expect_memory_job() {
    local rg="$1" prefix="$2" job="caj-$2-memory-builder" info trigger cron status
    info=$(az containerapp job show -g "$rg" -n "$job" \
        --query "[properties.configuration.triggerType, properties.configuration.scheduleTriggerConfig.cronExpression]" \
        -o tsv 2>/dev/null) || { echo "  job $job not found"; return 1; }
    trigger=$(cut -f1 <<<"$info")
    cron=$(cut -f2 <<<"$info")
    echo "  $job: trigger $trigger, schedule '$cron' (UTC)"
    [ "$trigger" = "Schedule" ] && [ -n "$cron" ] || return 1
    status=$(az containerapp job execution list -g "$rg" -n "$job" \
        --query "sort_by([], &properties.startTime)[-1].properties.status" -o tsv 2>/dev/null)
    if [ -z "$status" ]; then
        echo "  no run yet (first one on the schedule, or make memory-job-run)"
        return 0
    fi
    echo "  last run: $status"
    [ "$status" = "Succeeded" ] || [ "$status" = "Running" ]
}

jwt_claim() {
    python3 - "$1" "$2" <<'PY'
import base64, json, sys
part = sys.argv[1].split(".")[1]
part += "=" * (-len(part) % 4)
print(json.loads(base64.urlsafe_b64decode(part)).get(sys.argv[2], ""))
PY
}

# expect_delegation_policy_groups <rg> <name-prefix> <group-prefix>
#   DELEGATION_POLICY on the supervisor and both specialists maps each
#   specialist to exactly its Terraform user group (<group-prefix>-<agent>-agent-users).
#   Looks up both group IDs in Entra, reads the env var from ca-<prefix>-<app>
#   and fails if a group is missing, the value is not JSON, or a specialist's
#   entry is anything other than [<its group id>] (open [], absent, stale or
#   extra IDs). Read-only (Graph + Container Apps). Used by 6.30.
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
#   The default timespan PT1H bounds the query; the KQL's own `ago(30m)`
#   filters are tighter. Needs the log-analytics CLI extension.
# expect_la_rows <workspace-guid> <kql> [timeout-seconds]
#   Retries la_count until it is > 0: ingestion into Log Analytics lags by a
#   few minutes, so fresh data may not be queryable straight away.
#   Polls every 30 s up to the timeout (default 300 s; 120 s for 6.27, 1200 s
#   for the 6.21 drill, 2100 s for 8.11). A failing query (missing table,
#   bad KQL, no access) is retried too and fails at the timeout.
#   la_count reads the column named Count, so a query may end in
#   `| summarize Count = ... | where ...` instead of `| count` (8.7, 8.8):
#   no row means 0, the surviving row's Count is > 0.
# expect_kql_runs <workspace-guid> <kql>
#   Asserts a query runs without error over the last day (rows not required).
#   Used for Sentinel rule queries, log alert queries and the 8.10 functions.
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
SENTINEL_RULES="apim-brute-force waf-blocked-spike task-token-tampering gateway-bypass token-rejections delegation-denials outbound-blocked harmful-content rate-limit-abuse secret-access-denied openai-unauthorized"
LOG_ALERTS="specialist-failures specialist-timeouts llm-failures llm-token-budget app-exceptions security-event-spike"

# expect_sentinel_onboarded <ws-id>
#   Sentinel's onboardingStates/default exists on the workspace. Used by 6.18.
expect_sentinel_onboarded() {
    local ws_id="$1" state
    state=$(az rest --method get \
        --url "https://management.azure.com${ws_id}/providers/Microsoft.SecurityInsights/onboardingStates/default?${SENTINEL_API}" \
        --query name -o tsv 2>/dev/null || true)
    echo "  onboarding state: ${state:-none}"
    [ "$state" = "default" ]
}

# expect_sentinel_rules_enabled <ws-id> <prefix>
#   Every scheduled rule from infra/modules/monitoring must exist and be
#   enabled. Checks all rules (prints each) before failing. Used by 6.19.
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

# expect_sentinel_rule_queries_run <ws-id> <ws-guid> <prefix>
#   Runs each rule's own KQL (as deployed, read back from ARM) over the last
#   day. Sentinel does not flag a rule whose table does not exist (it just
#   never fires), so this is the only place that would show it. Rows are not
#   required. Used by 6.20.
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

# sentinel_brute_force_drill <ws-guid> <apim-url>
#   Sends 25 unauthenticated requests through APIM (25 x 401) and waits up to
#   20 min for the brute-force rule's alert ("APIM Brute Force Detection") in
#   SecurityAlert, counting only alerts after the first request. Creates a
#   real alert and incident. Used by 6.21 (opt-in, SENTINEL_DRILL=1).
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

# expect_log_alerts_live <rg-id> <ws-guid> <prefix>
#   Azure Monitor log search alerts (scheduledQueryRules <prefix>-<name> for
#   each of LOG_ALERTS): each must exist, be enabled, and its first
#   criterion's query must run on the workspace. <rg-id> is the resource
#   group's ARM ID. Used by 6.25.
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
# Helpers: Unified Audit Envelope (backend/audit_envelope/)
# ---------------------------------------------------------------------------
# One stored record per conversation turn. Checks that need it deployed
# (8.6–8.9) fail until the images and the Terraform module are rolled out.
# Used by Phase 8.
# ---------------------------------------------------------------------------

# expect_audit_envelopes_built <ws-guid>
#   Runs kql/turn_envelopes.kql itself (not the deployed function) over the
#   last 48 h, with turns derived from the supervisor's logs (--synthetic, so
#   no turn hooks need to be deployed), and expects at least one envelope
#   carrying spans ("Spans": <n >= 1> in run_kql.py's output): the joins work
#   on the real schema. Prints the first line of the output. Used by 8.5.
expect_audit_envelopes_built() {
    local ws="$1" out
    out=$(python3 backend/audit_envelope/scripts/run_kql.py \
        --workspace "$ws" --hours 48 --synthetic) || return 1
    echo "$out" | head -1
    echo "$out" | grep -q '"Spans": [1-9]'
}

# expect_turn_id_echoed <apim-url> <token> <turn-id> <conversation-id>
#   One REAL turn through APIM ("What is the PTO policy?") with its own
#   X-Turn-Id / X-Conversation-Id: expects 202 with the same X-Turn-Id back,
#   then polls until the task completes (ask_supervisor). The turn ends when
#   the supervisor's inbox worker stores the answer (turn_completed), so
#   8.7-8.9 and 8.11, which look for this turn in Log Analytics, need the
#   task finished, not just accepted. The agent app echoes X-Turn-Id on
#   errors too, so the printed line shows whether a 4xx/5xx still carried
#   it; the check itself passes only on 202 and a completed task.
expect_turn_id_echoed() {
    local apim="$1" token="$2" turn="$3" conv="$4" echoed
    ask_supervisor "$apim" "$token" "What is the PTO policy?" \
        -H "X-Turn-Id: $turn" \
        -H "X-Conversation-Id: $conv"
    echoed=$(grep -i '^x-turn-id:' <<<"$ASK_HEADERS" | awk '{print $2}')
    echo "  HTTP $ASK_HTTP, X-Turn-Id sent $turn, echoed ${echoed:-none}, task ${ASK_STATUS:-none}"
    [ "$ASK_HTTP" = "202" ] && [ "$echoed" = "$turn" ] && [ "$ASK_STATUS" = "completed" ]
}

# expect_audit_infra <rg> <prefix> <law-name> <ws-guid>
#   The envelope's storage and curator are deployed and work: table
#   StssTurnEnvelope_CL, data collection rule dcr-<prefix>-turn-envelope,
#   job caj-<prefix>-turn-curator with a Schedule trigger whose latest run
#   (by start time) Succeeded, and the four workspace functions
#   (StssTurnEnvelopes, StssTurnEnvelope, StssTurnTimeline, StssRecentTurns) run. Checks every
#   part before failing. Used by 8.10.
expect_audit_infra() {
    local rg="$1" prefix="$2" law="$3" ws="$4" ok=0 trigger status fn
    if az monitor log-analytics workspace table show \
        -g "$rg" --workspace-name "$law" -n StssTurnEnvelope_CL -o none 2>/dev/null; then
        echo "  table StssTurnEnvelope_CL: present"
    else
        echo "  table StssTurnEnvelope_CL: missing"
        ok=1
    fi
    if az resource show -g "$rg" -n "dcr-$prefix-turn-envelope" \
        --resource-type Microsoft.Insights/dataCollectionRules -o none 2>/dev/null; then
        echo "  data collection rule: present"
    else
        echo "  data collection rule dcr-$prefix-turn-envelope: missing"
        ok=1
    fi
    trigger=$(az containerapp job show -g "$rg" -n "caj-$prefix-turn-curator" \
        --query properties.configuration.triggerType -o tsv 2>/dev/null || true)
    status=$(az containerapp job execution list -g "$rg" -n "caj-$prefix-turn-curator" \
        --query "sort_by([], &properties.startTime)[-1].properties.status" -o tsv 2>/dev/null || true)
    echo "  curator job: trigger ${trigger:-missing}, latest run ${status:-none}"
    [ "$trigger" = "Schedule" ] && [ "$status" = "Succeeded" ] || ok=1
    for fn in "StssTurnEnvelopes(ago(1h), now())" "StssTurnEnvelope" "StssTurnTimeline('none')" "StssRecentTurns('')"; do
        if expect_kql_runs "$ws" "$fn | count" 2>/dev/null; then
            echo "  function $fn: runs"
        else
            echo "  function $fn: FAILED"
            ok=1
        fi
    done
    return $ok
}

# ---------------------------------------------------------------------------
# Phase 1: Static Analysis & Compilation Checks
# ---------------------------------------------------------------------------
# Purpose: Catch syntax errors, type errors, lint issues, formatting
# problems and build failures before any tests are run. These are fast
# checks that validate the codebase is structurally sound. (Pytest warnings
# are checked in 2.10.)
#
# Needs: local only. python3 with ruff (.venv), npm install in frontend/,
# terraform with `make tf-init` done (1.6 loads the providers from
# infra/.terraform-<stage>; no Azure call, no plan).
# Checks: 1.1-1.7
# Location: backend/ (Python), frontend/ (TypeScript), infra/ (Terraform)
# ---------------------------------------------------------------------------

phase1() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 1: Static Analysis & Compilation Checks${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    # 1.1 Python syntax check
    # Compiles all Python files to catch syntax errors without executing them.
    # $py_files is unquoted on purpose: one argument per file (no backend
    # path contains spaces).
    local py_files
    py_files=$(find backend -name '*.py' -not -path '*__pycache__*')
    # shellcheck disable=SC2086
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
    # Builds the frontend for production (`tsc && vite build` in
    # frontend/package.json). Validates that all imports resolve and the
    # bundle can be generated successfully; writes frontend/dist/.
    check "1.5 Vite build" \
        npm --prefix frontend run build

    # 1.6 Terraform validate
    # Validates the Terraform configuration is syntactically valid and
    # references are correct. Local only (no state, no Azure), but needs the
    # providers from `make tf-init` (infra/.terraform-<stage>).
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
# Needs: local only (.venv with the backend dev dependencies).
# Checks: 2.1-2.9 run as ONE check (119 tests); 2.10, 2.11 (44 tests) and
# 2.12 (44 tests) separately.
# Location: backend/tests/
#
# Test files (Phase 2.1–2.9, test count in brackets):
#   2.1 test_config.py        [16] — Settings defaults, env var overrides,
#                                    caching
#   2.2 test_message_bus.py   [10] — TaskMessage creation & JSON round-trip
#   2.3 test_auth.py          [12] — CallerContext, local-mode token
#                                    validation, tenant-mode JWKS
#                                    validation, FastAPI Depends
#   2.4 test_rate_limiter.py  [14] — TokenBucket consume/refill, burst cap,
#                                    zero rate, singleton, FastAPI middleware
#   2.5 test_content_safety.py[13] — ModerationResult, local-dev skip, API
#                                    moderation (safe/blocked/auth
#                                    fail-open/errors)
#   2.6 test_a2a.py           [17] — AgentSkill, AgentCard, A2AMessage,
#                                    A2ATaskRequest/Response, A2AClient
#   2.7 test_obo.py           [23] — OBO token exchange
#                                    (success/failure/payload), scope
#                                    resolution for ABAC model, shared
#                                    in-flight exchange, retries, LRU cache
#   2.8 test_telemetry.py     [8]  — setup_telemetry (provider, resource
#                                    attrs, connection string), get_tracer,
#                                    add_span_attributes
#   2.9 test_delegation.py    [6]  — delegation policy: open/group-restricted
#                                    targets, unknown targets and invalid
#                                    policy denied
#   2.11 test_agent_registry.py [44] — infra/agents.yaml rules, the backend
#                                    defaults match it, registry.py, the
#                                    supervisor's routing built from it, the
#                                    GET /governance/agents policy
#   2.12 test_people_access.py [44] — the people files (infra/env/*/people/), the
#                                    APIM platform access gate, the access
#                                    review's logic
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
    # warnings are emitted. -W error:: turns Deprecation/User/FutureWarning
    # into errors, so any such warning fails a test; the check passes only
    # if pytest's last summary line says "passed". Runs inside bash -c so
    # the pipe into grep is the check's own exit code (see expect_http).
    # Calls .venv/bin/python3 directly, so it needs the repo's .venv.
    check "2.10 Pytest warnings" \
        bash -c '.venv/bin/python3 -m pytest backend/tests/test_config.py -W error::DeprecationWarning -W error::UserWarning -W error::FutureWarning -q 2>&1 | tail -1 | grep -q "passed"'

    # 2.11 The agent registry (infra/agents.yaml) and its runtime view.
    check "2.11 Agent registry" \
        python3 -m pytest backend/tests/test_agent_registry.py -q --tb=short

    # 2.12 Who may do what: people files, the APIM gate, the access review.
    check "2.12 People and platform access" \
        python3 -m pytest backend/tests/test_people_access.py -q --tb=short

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
# Needs: local only; no Azure resources or credentials (every SDK and HTTP
# call is mocked; Service Bus mocks in backend/tests/sb_mocks.py).
# Checks: 3.1-3.18, one pytest run per file (3.18 the eval directory); the test counts in the check
# names must match test-plan.md (verify with pytest --collect-only -q).
# Location: backend/tests/
#
# Test files (Phase 3.1–3.18):
#   3.1 test_aoai_client.py       — AoaiClient chat() and embed() with
#                                   mocked httpx (URL, headers, kwargs,
#                                   error handling, managed identity mode)
#   3.2 test_mcp_client.py        — McpClient list_tools() and call_tool()
#                                   with mocked httpx (URL normalization,
#                                   OBO token, caller groups, errors)
#   3.3 test_key_vault.py         — KeyVaultClient get_secret() and
#                                   list_secrets() with mocked httpx
#                                   (MSI token acquisition, secret
#                                   retrieval, not-found, no-vault)
#   3.4-3.7 test_message_bus_integration.py
#                                 — MessageBusPublisher publish() with
#                                   mocked ServiceBusSender (properties,
#                                   lifecycle), SessionConsumer session
#                                   management (accept by ID, accept next,
#                                   receive, complete, dead-letter),
#                                   AgentWorker background loop (process
#                                   session, handler error), and
#                                   WorkflowOrchestrator fan_out (publish
#                                   tasks, collect replies, no-ServiceBus
#                                   fallback, timeout)
#   3.8 test_message_bus_security.py
#                                 — trace context injected on publish and
#                                   extracted on receive, worker token
#                                   verification (identity from token, not
#                                   message body), delegation policy on
#                                   both supervisor and specialist side,
#                                   user token never published, stale
#                                   tasks dropped, error logging, task
#                                   outcome metrics, task-token security
#                                   events
#   3.9 test_task_token.py        — MCP token sealed per specialist
#                                   (AES-GCM + Key Vault wrap): round
#                                   trip, cross-specialist and tampering
#                                   rejected, fail-closed in Azure
#   3.10 test_observability.py    — prompt/answer redaction, security
#                                   event fields (Sentinel/alert contract),
#                                   LLM token metrics, auth events,
#                                   user-token auth (validate_user_token)
#   3.11 test_ingestion_local.py  — document ACL group names in the
#                                   manifest -> Entra object IDs
#                                   (DOCUMENT_GROUP_IDS): public kept,
#                                   unmapped names fail, non-map rejected,
#                                   shipped sample manifest resolves;
#                                   no schema copy in the folder (3.15), no
#                                   memory index: that is the memory job
#   3.12 test_task_store.py       — asynchronous requests' task state: save,
#                                   load, update, owner and status kept,
#                                   long answers clipped, stale detection,
#                                   in-process store without an endpoint
#   3.13 test_apim_outbound_policy.py
#                                 — passthrough.xml rendered as Terraform
#                                   does: well-formed, validates the caller's
#                                   token for the backend audience, caller
#                                   allow-list (403), token forwarded
#                                   unchanged, kill switch before and after
#                                   authentication
#   3.14 test_ingest_docs.py      — event-driven doc ingestion (Azure
#                                   Function): blob event -> current blob
#                                   state -> upsert or delete, idempotent
#                                   and order-independent, ACL fails closed,
#                                   transient errors raised for a retry,
#                                   APIM /blob and /search requests
#   3.15 test_doc_index.py        — the documents index definition
#                                   (stss_shared.doc_index), the only
#                                   contract between the two ingestion
#                                   folders: fields, vector size, own copy
#                                   per index, index names, create/update
#   3.16 test_azure_auth.py       — one credential per process (sync and
#                                   async), shared by every client
#   3.17 test_eval_tracing.py     — OpenInference span kinds, redacted
#                                   inputs/outputs, the Phoenix exporter
#   3.18 tests/eval/              — stss_eval: evaluators, dataset, runner,
#                                   gate, summary publishing
# ---------------------------------------------------------------------------

phase3() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 3: Backend Integration Tests (mocked)${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    check "3.1 AoaiClient (18 tests)" \
        python3 -m pytest backend/tests/test_aoai_client.py -v --tb=short

    check "3.2 McpClient (9 tests)" \
        python3 -m pytest backend/tests/test_mcp_client.py -v --tb=short

    check "3.3 KeyVaultClient (6 tests)" \
        python3 -m pytest backend/tests/test_key_vault.py -v --tb=short

    check "3.4-3.7 Message bus integration (17 tests)" \
        python3 -m pytest backend/tests/test_message_bus_integration.py -v --tb=short

    check "3.8 Message bus tracing, token verification, delegation policy & error logging (23 tests)" \
        python3 -m pytest backend/tests/test_message_bus_security.py -v --tb=short

    check "3.9 Task token sealing (10 tests)" \
        python3 -m pytest backend/tests/test_task_token.py -v --tb=short

    check "3.10 Observability: redaction, security events, metrics, user-token auth (20 tests)" \
        python3 -m pytest backend/tests/test_observability.py -v --tb=short

    check "3.11 Ingestion: group names -> object IDs, documents index (11 tests)" \
        python3 -m pytest backend/tests/test_ingestion_local.py -v --tb=short

    check "3.12 Task store: asynchronous request state (7 tests)" \
        python3 -m pytest backend/tests/test_task_store.py -v --tb=short

    check "3.13 APIM outbound facade policy (6 tests)" \
        python3 -m pytest backend/tests/test_apim_outbound_policy.py -v --tb=short

    check "3.14 Event-driven doc ingestion: blob event -> documents index (46 tests)" \
        python3 -m pytest backend/tests/test_ingest_docs.py -v --tb=short

    check "3.15 Documents index definition, shared by both ingestion paths (20 tests)" \
        python3 -m pytest backend/tests/test_doc_index.py -v --tb=short

    check "3.16 One credential per process: shared token cache (4 tests)" \
        python3 -m pytest backend/tests/test_azure_auth.py -v --tb=short

    check "3.17 Eval tracing: OpenInference spans, redaction, Phoenix export (16 tests)" \
        python3 -m pytest backend/tests/test_eval_tracing.py -v --tb=short

    check "3.18 Eval runner and evaluators (backend/eval, 36 tests)" \
        python3 -m pytest backend/tests/eval -v --tb=short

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
# Needs: local only. LLM, MCP, Service Bus and moderation calls are mocked;
# OTEL_SDK_DISABLED=true (backend/tests/conftest.py) so importing several
# agent apps in one run does not deadlock the instrumentation.
# Checks: 4.1-4.10 run as ONE check (82 tests); 4.11 separately (13 tests);
# 4.12 as ONE check over five files (167 tests).
# Location: backend/tests/
#   4.1-4.2  test_supervisor.py          [26]
#   4.3-4.4  test_specialist_hr.py       [6]
#   4.5-4.6  test_specialist_research.py [5]
#   4.7-4.9  test_mcp_server.py          [31]
#   4.10     test_agent_app.py           [14]
#   4.11     test_gateway.py             [13]
#   4.12     test_conversation_history.py [26], test_feedback.py [21],
#            test_short_term_context.py [58], test_long_term_memory.py [34],
#            test_memory_job.py [28]
# ---------------------------------------------------------------------------

phase4() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 4: Agent App Tests${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    # Run FastAPI endpoint tests using httpx TestClient.
    # Tests cover:
    #   - Supervisor GET /healthz, POST /a2a/tasks (202) and the inbox worker
    #     answering it (aggregated answer, routing falls back to hr, no
    #     results, aggregation failure returns the raw answers, no-access
    #     answer when every specialist is denied)
    #   - HR specialist: GET /healthz, no HTTP task endpoint, its Service Bus
    #     handler (answer, MCP error, empty search results)
    #   - Research specialist: GET /healthz, no HTTP task endpoint, its
    #     Service Bus handler (web answer, grounded answer with sources,
    #     empty web results)
    #   - MCP server GET /healthz, GET /tools, POST /tools/call (each tool,
    #     unknown tool, moderation, body caller groups ignored), key_vault
    #     secret policy, ai_search ACL filter, storage_docs ACL,
    #     web_search Foundry agent
    #   - Agent app factory: GET /healthz, GET /.well-known/agent-card.json,
    #     POST /a2a/tasks (202, Location, Retry-After) with input moderation,
    #     GET /a2a/tasks/{id} (owner only, pending, completed, failed, timed
    #     out), output moderation in the inbox worker, no task routes unless
    #     accept_tasks
    check "4.1-4.10 Agent app endpoint tests" \
        python3 -m pytest \
        backend/tests/test_supervisor.py \
        backend/tests/test_specialist_hr.py \
        backend/tests/test_specialist_research.py \
        backend/tests/test_mcp_server.py \
        backend/tests/test_agent_app.py \
        -v --tb=short

    # 4.11 Gateway enforcement: with REQUIRE_GATEWAY_TOKEN=true, POST and GET
    # /a2a/tasks reject a valid user token unless APIM's managed identity
    # token (Gateway app role) is also present; caller identity comes only
    # from the token.
    check "4.11 Gateway enforcement & caller identity (13 tests)" \
        python3 -m pytest backend/tests/test_gateway.py -v --tb=short

    # 4.12 Conversation history, short-term context and long-term memory
    # (plan docs/plans/conversation-history-and-memory.md, phases 1-3):
    #   - history per user: labels, store isolation, windows, deletes, purge,
    #     the /conversations routes end to end with the inbox worker
    #   - short-term context: the label rule per destination, context and
    #     rewrites per destination (the "Falcon" leak cases), taint,
    #     summaries, the outbound check on web_search
    #   - long-term memory: builder, retrieval through the rule, AI Search
    #     requests, opt-in setting, delete cascade, "Memories used"
    #   - the memory job (backend/memory_job): the scheduled build's exit
    #     codes, index creation (names required, own schema copy each)
    #   - answer ratings: kept with the user, the redacted text and the agent workflow
    check "4.12 History, ratings, short-term context, long-term memory, memory job (167 tests)" \
        python3 -m pytest \
        backend/tests/test_conversation_history.py \
        backend/tests/test_feedback.py \
        backend/tests/test_short_term_context.py \
        backend/tests/test_long_term_memory.py \
        backend/tests/test_memory_job.py \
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
# Needs: local only (npm install in frontend/); MSAL and the API client are
# mocked, so no sign-in or network.
# Checks: 5.1-5.9 run as ONE check, named "5.1-5.9 Frontend tests" (60
# tests, 3 files; rows of test-plan.md).
# Location: frontend/src/__tests__/
#   App.test.tsx        [35]: 5.1-5.3, 5.6 [18], 5.7 sidebar history [7],
#                       5.8 memory [5], 5.9 ratings [5]
#   api.test.ts         [22]: 5.4 server-side history [10] and submit and
#                       poll [4], 5.8 memory [4], 5.9 ratings [4]
#   authConfig.test.ts  [3]: 5.5
# ---------------------------------------------------------------------------

phase5() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 5: Frontend Tests${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    # Run vitest tests for the frontend.
    # Tests cover:
    #   - App component renders (header, welcome screen, suggestion chips,
    #     sign-in and new-chat buttons, the user's name, composer column)
    #   - Chat input updates on typing; send disabled when empty or busy
    #   - Send message triggers the API call and shows the reply or an error
    #   - Conversation history from the server (sidebar, older view, open,
    #     delete, Clear, Forget everything, errors), old per-tab history
    #     removed; the memory setting and "Memories used"
    #   - sendMessage: POST answered 202, then GET /a2a/tasks/{id} polled
    #     until completed; failed task, rejected POST and timeout as errors
    #   - Answer ratings: thumbs up / down, clear, put back when not saved,
    #     rated by the server's X-Turn-Id
    #   - Auth config exports, MSAL instance, apiBaseUrl default /supervisor
    #   - Markdown content renders (bold, inline code, code blocks, lists)
    check "5.1-5.9 Frontend tests" \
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
# WARNING: sends REAL requests. Every run calls the static site, Front Door,
# APIM and the supervisor directly; with a token it also asks real questions
# (6.14, 6.26/6.27, 6.28, 6.29: LLM calls, Service Bus traffic,
# telemetry). SENTINEL_DRILL=1 (6.21) creates a real Sentinel incident.
#
# Needs: `az login`, read access to the resource group, Graph read (group
# lookups), Log Analytics Reader on the workspace and the log-analytics CLI
# extension (else 6.15-6.25 skip and 6.26/6.27 skip). Endpoints default to
# the current Terraform outputs; override with the env vars in the header.
#
# Checks:
#   6.1-6.3    static site, Front Door, APIM gateway reachable
#   6.4-6.8    APIM routing and auth: /supervisor and /openai need a token;
#              AI Search only through its token-checked facade (401); the
#              old key-based tool APIs are gone (404)
#   6.9-6.10   Service Bus topic, AI Search index populated
#   6.11-6.14  APIM bypass refused, /openai Agent-role rule, HR end to end
#              (submit, 202, poll until the answer is stored)
#   6.15-6.25  telemetry arrives; Sentinel rules and Azure Monitor alerts
#   6.26-6.31  routing to research, document ACLs, agent user groups (6.31:
#              APIM refuses a user in no platform group)
#   6.32-6.34  secretless access: the APIM platform access gate, OpenAI
#              trusts only APIM, MCP roles narrowly scoped
#   6.35       every APIM outbound facade closed without the backend's token
#   6.36-6.43  conversation history, context, memory, the memory job
#   6.44-6.46  agent registry (GET /governance/agents, API Center), the
#              access review of the platform groups
# Location: this file (no pytest); the helpers above.
# ---------------------------------------------------------------------------

phase6() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 6: End-to-End Smoke Tests${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    # Endpoint URLs default to the current terraform outputs.
    # These can be overridden via environment variables.
    local frontend_url="${FRONTEND_URL:-https://ststsspilotweb.z13.web.core.windows.net/}"
    local frontdoor_url="${FRONTDOOR_URL:-https://afd-stsspilot-g0ewhucug2fbfvc0.a02.azurefd.net/}"
    local apim_url="${APIM_URL:-https://apim-stsspilot.azure-api.net}"
    local supervisor_url="${SUPERVISOR_URL:-https://ca-stsspilot-supervisor.calmbush-d1618e62.eastus.azurecontainerapps.io}"
    local sb_namespace="${SERVICEBUS_NAMESPACE:-sb-stsspilot}"
    local sb_topic="${SERVICEBUS_TOPIC:-agent-tasks}"
    local rg="${RESOURCE_GROUP:-rg-stss-architecture-design}"
    local embedding="${EMBEDDING_DEPLOYMENT:-text-embedding-3-small}"
    export SEARCH_ENDPOINT="${SEARCH_ENDPOINT:-https://srch-stsspilot.search.windows.net}"

    # AGENT_TOKEN defaults to an Azure CLI token for the agents API (the CLI is
    # pre-authorized on it). Without a token the authenticated checks skip, and
    # so do the telemetry checks that wait for the traffic they generate.
    # The token is fetched once and reused by Phase 8 in an `all` run (it is
    # a global, not local).
    if [ -z "${AGENT_TOKEN:-}" ]; then
        AGENT_TOKEN=$(az account get-access-token \
            --resource api://stss-pilot-agents \
            --query accessToken -o tsv 2>/dev/null || true)
        if [ -n "$AGENT_TOKEN" ]; then
            echo "  AGENT_TOKEN not set; using an Azure CLI token for api://stss-pilot-agents"
        else
            echo "  AGENT_TOKEN not set and az could not get one; authenticated checks will skip"
        fi
    fi

    # A token issued before the user joined the agent user groups has no
    # group claim for them: every specialist then refuses (delegation_denied)
    # and 6.14/6.26-6.28 fail for a reason that is not a bug. Warn up front.
    # Warning only: nothing is counted. A group that cannot be looked up (no
    # Graph access, not deployed) is not reported here; 6.30 covers that.
    if [ -n "${AGENT_TOKEN:-}" ]; then
        local token_groups agent gid missing=""
        token_groups=$(jwt_claim "$AGENT_TOKEN" groups)
        for agent in hr research; do
            gid=$(az ad group list \
                --filter "displayName eq '${AGENT_GROUP_PREFIX:-stss-pilot}-${agent}-agent-users'" \
                --query "[0].id" -o tsv 2>/dev/null || true)
            if [ -n "$gid" ] && ! grep -q "$gid" <<<"$token_groups"; then
                missing="$missing ${AGENT_GROUP_PREFIX:-stss-pilot}-${agent}-agent-users"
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
    # independent of any API configuration. Needs no token, so a failure
    # here explains any 6.4-6.8 failure.
    check "6.3 APIM gateway health" \
        expect_http 200 "$apim_url/internal-status-0123456789abcdef"

    # 6.4 Supervisor reachable via APIM
    # The supervisor API is token-only (no subscription key: browsers can't keep
    # one secret). With AGENT_TOKEN (Entra token for api://stss-pilot-agents)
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
    # exists). A 404 means the API has no matching operation. Sent without
    # any token or body: validate-jwt rejects it before the backend is
    # called, so no LLM call is made.
    check "6.5 Azure OpenAI via APIM requires a token" \
        expect_http 401 "$apim_url/openai/deployments/$embedding/embeddings?api-version=2024-06-01" \
        -X POST
    # 6.6 AI Search is reached only through its outbound facade (/search,
    # infra/apim_outbound.tf), which validates the caller's own token for the
    # search audience and admits only the MCP identity: without a token, 401.
    # A 404 means the facade is missing; a 2xx that it is open. 6.35 checks
    # every facade.
    # 6.7–6.8 The old key-based tool APIs (/secrets, /storage, removed on
    # 2026-11-01) stay gone: 404 (no API matches the path). Their successors
    # are the /keyvault and /blob facades (6.35). No token is sent.
    check "6.6 AI Search only through its token-checked APIM facade" \
        expect_http 401 "$apim_url/search/indexes?api-version=2024-07-01"
    check "6.7 Old key-based Key Vault API gone" \
        expect_http 404 "$apim_url/secrets/secrets?api-version=7.4"
    check "6.8 Old key-based Storage API gone" \
        expect_http 404 "$apim_url/storage/?comp=list"

    # 6.9 Service Bus topic exists
    # Subscriptions are managed by terraform (module.messaging). Control
    # plane read only (az servicebus topic show); no message is sent.
    check "6.9 Service Bus topic exists" \
        bash -c "az servicebus topic show -g '$rg' --namespace-name '$sb_namespace' --name '$sb_topic' --query name -o tsv | grep -qx '$sb_topic'"

    # 6.10 Ingestion pipeline
    # Read-only: checks the index exists and has documents. Requires
    # `az login` with Search Index Data Reader (or SEARCH_API_KEY).
    # Populate the index first with `make ingest_local`.
    check "6.10 Ingestion index populated" \
        python3 backend/ingestion_local/ingest_local.py --verify

    # 6.11 Supervisor cannot be reached around APIM
    # The supervisor's ingress is public, so it also requires APIM's managed
    # identity token (X-Gateway-Authorization, Gateway app role). Calling it
    # directly with a valid user token must be rejected with 401.
    # Needs a real user token: without one a 401 would come from the missing
    # user token and prove nothing about the gateway check. The rejection
    # also logs the gateway_bypass security event that 6.24 looks for.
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
    # role (agent identities, the GitHub deploy identity, people/app-roles.yaml ingestion);
    # everything else gets 403, so users reach the LLM only through the agents.
    # 6.12 expects 200 or 403 from AGENT_TOKEN's own roles claim, and also proves
    # the policy expression runs (a broken expression returns 500). The 200
    # case makes one tiny embeddings call ("ping").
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

    # APP_ONLY_TOKEN: a client-credentials token for api://stss-pilot-agents from
    # a service principal without the Agent role. The agents app does not
    # require assignment, so any service principal of the tenant can get one;
    # /openai refuses it (this check), and so does the platform access gate on
    # /supervisor and /governance (no app role, no groups).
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
    # User -> APIM -> supervisor intake (OBO, sealed with its own key, task
    # stored, 202) -> Service Bus supervisor-inbox -> inbox worker -> Service
    # Bus -> HR (unseal, MCP search through APIM /mcp, /openai with its managed
    # identity) -> reply -> answer stored; the check polls GET
    # /a2a/tasks/<id> until it completes. Fails if HR could not answer; check
    # the HR container logs for which step failed (403 on /openai points at
    # the Agent role check in policies/aoai.xml). A real question: Service Bus
    # round trips, AI Search and LLM calls. Its traffic also feeds 6.15, 6.22
    # and 6.23.
    if [ -n "${AGENT_TOKEN:-}" ]; then
        check "6.14 HR question answered end to end" \
            expect_answer "$apim_url" "$AGENT_TOKEN" "What is the company annual leave policy?"
    else
        echo -e "  ${SKIP} — 6.14 HR question answered end to end (AGENT_TOKEN not set)"
        skip_count=$((skip_count + 1))
    fi

    # 6.15–6.21 Monitoring and Sentinel
    # Checks that telemetry actually arrives (not just that the resources
    # exist) and that Sentinel's analytics rules are live and can run. Needs
    # Log Analytics Reader (or more) on the workspace and the `log-analytics`
    # CLI extension (az extension add --name log-analytics).
    local prefix="${NAME_PREFIX:-stsspilot}"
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
        # "<namespace>.<service>", e.g. "stss-pilot.supervisor".
        # Needs supervisor traffic, which only the authenticated checks send.
        if [ -n "${AGENT_TOKEN:-}" ]; then
            check "6.15 App traces reach Application Insights" \
                expect_la_rows "$law_guid" \
                "AppRequests | where TimeGenerated > ago(30m) | where AppRoleName endswith 'supervisor' | count"
        else
            echo -e "  ${SKIP} — 6.15 App traces reach Application Insights (AGENT_TOKEN not set: no supervisor traffic)"
            skip_count=$((skip_count + 1))
        fi

        # 6.16 Container console logs reach Log Analytics. No token needed:
        # the supervisor logs on its own (startup, health probes).
        check "6.16 Container logs reach Log Analytics" \
            expect_la_rows "$law_guid" \
            "ContainerAppConsoleLogs_CL | where TimeGenerated > ago(30m) | where ContainerAppName_s == 'ca-$prefix-supervisor' | count"

        # 6.17 APIM requests reach Application Insights (its logger). The
        # Sentinel brute-force rule queries exactly this. No token needed:
        # 6.3-6.8 above already sent requests through APIM.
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
        # (stss_shared/telemetry.py). 6.14 drives LLM calls (tokens) and 6.11
        # produces a gateway_bypass security event; both need AGENT_TOKEN.
        if [ -n "${AGENT_TOKEN:-}" ]; then
            check "6.22 App logs reach Application Insights (AppTraces)" \
                expect_la_rows "$law_guid" \
                "AppTraces | where TimeGenerated > ago(30m) | where AppRoleName startswith 'stss-pilot.' | count"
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
        # Read only: the alerts are not triggered.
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
    # comp_regex matches those band figures written as 110,000 or 110k.
    local comp_question="What is the salary range for Level 3 (Senior) in the compensation bands?"
    local comp_regex='(60|80|110|150|200),000|\b(60|80|110|150|200)[kK]\b'
    local group_prefix="${AGENT_GROUP_PREFIX:-stss-pilot}"

    if [ -n "${AGENT_TOKEN:-}" ]; then
        # 6.26 / 6.27 One web-style question. The supervisor must route it to
        # research (not the hr fallback), and research must answer it. Both
        # read the supervisor's telemetry for this task (same OperationId),
        # because the reply alone does not say which specialist answered.
        # 6.26 reads the routing decision (span `supervisor.route`, attribute
        # `targets`), which is made before the delegation check, so routing is
        # tested even when the caller may not use research.
        # The question itself is sent once here and not counted as a check
        # (its answer is only printed). The queries key on the server's task
        # ID (a new UUID per request; the supervisor logs "Task <id> queued
        # for supervisor" at intake, in the same trace as the inbox worker's
        # spans), so they find this run's task only. ask_supervisor polls
        # until the task finishes, so the routing and fan-out logs exist.
        # 6.27 waits 120 s at most: by then 6.26 has already waited for
        # ingestion of the same task.
        echo -e "\n${CYAN}[SEND]${NC} research question"
        ask_supervisor "$apim_url" "$AGENT_TOKEN" \
            "Search the public web: what are the latest discoveries of the James Webb Space Telescope?"
        local research_task="${ASK_TASK_ID:-not-accepted}"
        if [ -n "$law_guid" ]; then
            local task_logs="AppTraces | where TimeGenerated > ago(30m) | where AppRoleName == 'stss-pilot.supervisor' | where Message startswith 'Task $research_task ' | project OperationId | join kind=inner (AppTraces | where TimeGenerated > ago(30m) | project OperationId, Message) on OperationId"
            check "6.26 Supervisor routes a web question to research" \
                expect_la_rows "$law_guid" \
                "AppTraces | where TimeGenerated > ago(30m) | where AppRoleName == 'stss-pilot.supervisor' | where Message startswith 'Task $research_task ' | project OperationId | join kind=inner (AppDependencies | where TimeGenerated > ago(30m) | where Name == 'supervisor.route' | project OperationId, targets = tostring(Properties.targets)) on OperationId | where targets has 'research' | count"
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
            expect_answer_matches "$apim_url" "$AGENT_TOKEN" "$comp_question" "$comp_regex"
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
    #   AZURE_CONFIG_DIR=$(mktemp -d) sh -c 'az login && az account get-access-token --resource api://stss-pilot-agents --query accessToken -o tsv'
    # The check needs a real HR answer: a fallback (HR refused or failed)
    # fails it, since an empty answer would hide nothing.
    if [ -n "${LIMITED_TOKEN:-}" ]; then
        check "6.29 Restricted HR document hidden from non-members" \
            expect_answer_lacks "$apim_url" "$LIMITED_TOKEN" "$comp_question" "$comp_regex"
    else
        echo -e "  ${SKIP} — 6.29 Restricted HR document hidden from non-members (LIMITED_TOKEN not set)"
        skip_count=$((skip_count + 1))
    fi

    # 6.30 Agent user groups: the deployed DELEGATION_POLICY (supervisor, hr,
    # research) restricts each specialist to its Terraform user group, i.e. not
    # open ([]) and not stale group IDs. Needs only az (Graph read + ACA read).
    check "6.30 DELEGATION_POLICY restricts specialists to their user groups" \
        expect_delegation_policy_groups "$rg" "$prefix" "$group_prefix"

    # 6.31 Agent user groups, denied. OUTSIDER_TOKEN: a user in no agent user
    # group and no environment group. The agents app does not require
    # assignment (6.32), so any tenant user gets a token; APIM's platform
    # access gate refuses it with 403 before the supervisor sees the request,
    # on the chatbot and on the governance API.
    if [ -n "${OUTSIDER_TOKEN:-}" ]; then
        check "6.31 Non-member of the platform groups is refused by APIM" \
            expect_platform_access_denied "$apim_url" "$OUTSIDER_TOKEN"
    else
        echo -e "  ${SKIP} — 6.31 Non-member of the platform groups is refused by APIM (OUTSIDER_TOKEN not set)"
        skip_count=$((skip_count + 1))
    fi

    # 6.32–6.34 Secretless access: no keys, and each service trusts only the
    # identity that should call it.
    # All three are read-only az queries (Entra, ARM and Azure RBAC); no
    # request goes through APIM.
    # 6.32 Who may use the agents API: APIM's gate, not app assignment.
    check "6.32 Agents app gated by APIM on the agent user groups" \
        expect_platform_access_gate "$rg" "$prefix" "$group_prefix"
    # 6.33 Azure OpenAI: API keys disabled, and APIM's managed identity is the
    # only principal with an OpenAI role, so APIM /openai is the only way in.
    check "6.33 Azure OpenAI trusts only APIM" \
        expect_openai_apim_only "$rg" "$prefix"
    # 6.34 MCP's data roles are scoped to the docs index, the docs container
    # and the policy's secrets, not to whole services.
    check "6.34 MCP data roles narrowly scoped" \
        expect_mcp_scoped_roles "$rg" "$prefix"

    # 6.35 The APIM outbound facades (infra/apim_outbound.tf, passthrough.xml)
    # all exist and are closed: each answers 401 without a token and, with
    # AGENT_TOKEN, 401 again (a user token for the agents app has the wrong
    # audience for every backend). Only the agents' and MCP's managed
    # identities (and, on /mcp, the agents app's OBO token) get through; that
    # path is exercised by 6.14. No backend is reached.
    check "6.35 APIM outbound facades refuse calls without the backend's token" \
        expect_facades_closed "$apim_url" "${AGENT_TOKEN:-}"

    # 6.36-6.43 Conversation history, context and memory (plan
    # docs/plans/conversation-history-and-memory.md). 6.36, 6.38 and 6.39 send
    # real questions; 6.36 and 6.38 delete the conversations they create.
    # Memory building (conversations 10+ days old) and the full "Falcon"
    # leak case are covered by the unit tests (4.12): they cannot be set up
    # or asserted reliably against the deployment.

    # 6.36 History is per user: the owner reads and lists their turn; another
    # user (LIMITED_TOKEN) gets 404 and does not see it.
    if [ -n "${AGENT_TOKEN:-}" ] && [ -n "${LIMITED_TOKEN:-}" ]; then
        check "6.36 Conversation history is the owner's only" \
            expect_history_isolated "$apim_url" "$AGENT_TOKEN" "$LIMITED_TOKEN"
    else
        echo -e "  ${SKIP} — 6.36 Conversation history is the owner's only (AGENT_TOKEN and LIMITED_TOKEN needed)"
        skip_count=$((skip_count + 1))
    fi

    # 6.37 The history and memory routes need a token and APIM.
    check "6.37 History and memory routes need a token and APIM" \
        expect_history_routes_closed "$apim_url" "$supervisor_url" "${AGENT_TOKEN:-}"

    if [ -n "${AGENT_TOKEN:-}" ]; then
        # 6.38 Short-term context: a follow-up that needs the previous turn.
        check "6.38 A follow-up question uses the conversation" \
            expect_follow_up_answered "$apim_url" "$AGENT_TOKEN"

        # 6.39 Outbound check (L4) or generic rewrite (L3): an amount does not
        # reach Bing. Reads Log Analytics.
        if [ -n "$law_guid" ]; then
            check "6.39 An amount in a web question never reaches Bing" \
                expect_outbound_blocked "$apim_url" "$AGENT_TOKEN" "$law_guid"
        else
            echo -e "  ${SKIP} — 6.39 An amount in a web question never reaches Bing (workspace not readable)"
            skip_count=$((skip_count + 1))
        fi

        # 6.40 Long-term memory is opt-in: the setting reads and toggles.
        check "6.40 Memory setting: off by default, can be turned on" \
            expect_memory_setting "$apim_url" "$AGENT_TOKEN"
    else
        for n in "6.38 A follow-up question uses the conversation" \
                 "6.39 An amount in a web question never reaches Bing" \
                 "6.40 Memory setting: off by default, can be turned on"; do
            echo -e "  ${SKIP} — $n (AGENT_TOKEN not set)"
            skip_count=$((skip_count + 1))
        done
    fi

    # 6.41 The supervisor may write the memory index only (read-only, ARM).
    # The index has no default name: MEMORY_INDEX_NAME, else the Terraform
    # output (var.memory_index_name); skipped if neither is available.
    local memory_index="${MEMORY_INDEX_NAME:-}"
    if [ -z "$memory_index" ]; then
        memory_index=$(TF_DATA_DIR="${TF_DATA_DIR:-.terraform-${STAGE:-dev}}" \
            terraform -chdir="$SCRIPT_DIR/infra" output -raw memory_index_name 2>/dev/null || true)
    fi
    if [ -n "$memory_index" ]; then
        check "6.41 Supervisor's Search role scoped to the memory index ($memory_index)" \
            expect_supervisor_memory_role "$rg" "${NAME_PREFIX:-stsspilot}" "$memory_index"
        # 6.42 The memory job's identity: only what the build needs (read-only, ARM).
        check "6.42 Memory job identity: conversations table, memory index, Content Safety, AcrPull only" \
            expect_memory_job_roles "$rg" "${NAME_PREFIX:-stsspilot}" "$memory_index"
    else
        for n in 6.41 6.42; do
            echo -e "  ${SKIP} — $n (MEMORY_INDEX_NAME not set, no terraform output memory_index_name)"
            skip_count=$((skip_count + 1))
        done
    fi

    # 6.43 The memory job exists on a schedule; its last run (if any) succeeded.
    check "6.43 Memory job scheduled, last run succeeded" \
        expect_memory_job "$rg" "${NAME_PREFIX:-stsspilot}"

    # 6.44 The agent registry with live kill switch status (read-only).
    if [ -n "${AGENT_TOKEN:-}" ]; then
        check "6.44 GET /governance/agents lists every registered agent and its status" \
            expect_governance_agents "$apim_url" "$AGENT_TOKEN"
    else
        echo -e "  ${SKIP} — 6.44 GET /governance/agents (AGENT_TOKEN needed)"
        skip_count=$((skip_count + 1))
    fi

    # 6.45 The agent catalog in API Center (read-only, ARM).
    check "6.45 API Center lists every registered agent with its owner and kind" \
        expect_api_center_catalog "$rg" "${NAME_PREFIX:-stsspilot}"

    # 6.46 The access review (read-only: Graph and Log Analytics).
    check "6.46 Access review reports the platform groups" \
        expect_access_review "$law_guid" "$group_prefix"

    summary "Phase 6"
}

# ---------------------------------------------------------------------------
# Phase 7: Kill Switch (backend/kill_switch/)
# ---------------------------------------------------------------------------
# Purpose: The kill switch's suite: state, manifest, enforcement, controller,
# CLI, the automatic containment guardrails, the APIM policy files, every choke point in the services, and killed
# turns in the Unified Audit Envelope. Runs locally; no Azure needed.
#
# Framework: pytest
# Needs: local only (.venv). test_audit_envelope.py reads the envelope's
# schema (backend/audit_envelope/schema/) and KQL
# (infra/modules/audit_envelope/kql/) from the repo.
# Checks: 7.1, ONE check for the whole directory (169 tests, none skip).
# Location: backend/tests/kill_switch/
#   test_state.py [39], test_manifest.py [31], test_controller.py [17],
#   test_enforcer.py [16], test_choke_points.py [18],
#   test_automation.py [15], test_audit_envelope.py [14],
#   test_apim_policies.py [8]
# ---------------------------------------------------------------------------

phase7() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 7: Kill Switch${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    # 7.1 The whole directory in one pytest run (169 tests): state,
    # manifest, enforcer, controller and CLI, APIM policy files, choke
    # points in the services, killed turns in the audit envelope.
    check "7.1 Kill switch: state, manifest, enforcement, controller, choke points" \
        python3 -m pytest backend/tests/kill_switch -v --tb=short

    summary "Phase 7"
}

# ---------------------------------------------------------------------------
# Phase 8: Unified Audit Envelope (backend/audit_envelope/)
# ---------------------------------------------------------------------------
# Purpose: One stored record per conversation turn (StssTurnEnvelope_CL).
#   8.1–8.4   local: lint, Terraform format, curator and schema tests,
#             turn context hooks
#   8.5       Log Analytics only: the envelope KQL on live data
#   8.6–8.9   one real turn through APIM (submitted, then polled until the
#             inbox worker stores the answer and logs turn_completed): needs
#             the hooks deployed and AGENT_TOKEN
#   8.10      the audit_envelope Terraform module and curator deployed
#   8.11      opt-in (AUDIT_ENVELOPE_WAIT=1): that turn's stored envelope
#
# WARNING: 8.6 sends ONE REAL turn through APIM (an HR question, so LLM
# calls) whenever a token is available, and AGENT_TOKEN defaults to an Azure
# CLI token: running phase8 while signed in to az sends it, even before the
# hooks are deployed. 8.6-8.10 fail until the images and the Terraform
# module are rolled out.
#
# Needs: 8.1-8.4 local (.venv, terraform). 8.5, 8.7-8.11 need az, the
# log-analytics extension and Log Analytics Reader (else they skip).
# Uses Phase 6's defaults (APIM_URL, RESOURCE_GROUP, NAME_PREFIX,
# LOG_ANALYTICS_WORKSPACE).
# Framework: pytest, az CLI
# Location: backend/tests/audit_envelope/ (8.3 [29 tests], 8.4 [26 tests]),
# backend/audit_envelope/scripts/run_kql.py (8.5)
# ---------------------------------------------------------------------------

phase8() {
    echo -e "\n${YELLOW}════════════════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Phase 8: Unified Audit Envelope${NC}"
    echo -e "${YELLOW}════════════════════════════════════════════════════════════${NC}"

    # Same defaults and overrides as Phase 6. Unlike Phase 6, no group-claim
    # warning is printed for AGENT_TOKEN.
    local apim_url="${APIM_URL:-https://apim-stsspilot.azure-api.net}"
    local rg="${RESOURCE_GROUP:-rg-stss-architecture-design}"
    local prefix="${NAME_PREFIX:-stsspilot}"
    local law_name="${LOG_ANALYTICS_WORKSPACE:-log-$prefix}"
    local law_guid=""
    if az extension show --name log-analytics -o none 2>/dev/null; then
        law_guid=$(az monitor log-analytics workspace show \
            -g "$rg" -n "$law_name" --query customerId -o tsv 2>/dev/null || true)
    fi
    if [ -z "${AGENT_TOKEN:-}" ]; then
        AGENT_TOKEN=$(az account get-access-token \
            --resource api://stss-pilot-agents \
            --query accessToken -o tsv 2>/dev/null || true)
    fi

    # 8.1–8.2 Static (1.6 validates the module as part of infra/). Local;
    # 1.2/1.3/1.7 already cover these paths, 8.1/8.2 report them on their own.
    check "8.1 Audit envelope: Ruff lint and format" \
        bash -c 'python3 -m ruff check backend/audit_envelope backend/tests/audit_envelope && python3 -m ruff format --check backend/audit_envelope backend/tests/audit_envelope'
    check "8.2 Audit envelope: Terraform format" \
        terraform fmt -recursive -check infra/modules/audit_envelope

    # 8.3 Curator logic (window, query, trimming to the column limit, upload /
    # dry run, rated turns' envelopes copied to their rating records, ratings
    # sent to Phoenix as trace annotations) and the
    # envelope's columns kept identical in the KQL, Terraform table, JSON
    # Schema and curator.
    check "8.3 Audit envelope: curator, Phoenix feedback and schema consistency (29 tests)" \
        python3 -m pytest \
        backend/tests/audit_envelope/test_curator.py \
        backend/tests/audit_envelope/test_feedback_traces.py \
        backend/tests/audit_envelope/test_phoenix_feedback.py \
        backend/tests/audit_envelope/test_schema_consistency.py \
        -v --tb=short

    # 8.4 Hooks in stss_shared: turn IDs on spans and logs, across the Service
    # Bus hops (baggage), turn events with outcome, X-Turn-Id on the 202 and
    # on errors, the deferred turn (turn_completed from the inbox worker).
    check "8.4 Audit envelope: turn IDs on spans, logs, Service Bus and agent app (26 tests)" \
        python3 -m pytest backend/tests/audit_envelope/test_turn_context.py -v --tb=short

    # 8.5 The envelope KQL itself (not the deployed function) on live data.
    if [ -n "$law_guid" ]; then
        check "8.5 Envelope KQL builds turn envelopes from live data" \
            expect_audit_envelopes_built "$law_guid"
    else
        echo -e "  ${SKIP} — 8.5 Envelope KQL (workspace $law_name not readable or log-analytics extension missing)"
        skip_count=$((skip_count + 1))
    fi

    # 8.6–8.9 and 8.11 share one turn with fresh IDs. The IDs are generated
    # even when 8.6 skips; then nothing carries them and 8.7-8.9, 8.11 skip
    # too (same AGENT_TOKEN condition).
    local audit_turn audit_conv
    audit_turn=$(python3 -c 'import uuid; print(uuid.uuid4())')
    audit_conv=$(python3 -c 'import uuid; print(uuid.uuid4())')
    if [ -n "${AGENT_TOKEN:-}" ]; then
        check "8.6 Turn ID echoed by the supervisor" \
            expect_turn_id_echoed "$apim_url" "$AGENT_TOKEN" "$audit_turn" "$audit_conv"
    else
        echo -e "  ${SKIP} — 8.6 Turn ID echoed (AGENT_TOKEN not set)"
        skip_count=$((skip_count + 1))
    fi

    if [ -n "${AGENT_TOKEN:-}" ] && [ -n "$law_guid" ]; then
        # 8.7 turn_started (POST) and turn_completed (inbox worker). The
        # summarize keeps a row (Count = 2) only when both event types are
        # there; expect_la_rows reads that Count (see la_count).
        check "8.7 Turn events reach Log Analytics" \
            expect_la_rows "$law_guid" \
            "AppTraces | where TimeGenerated > ago(30m) | where tostring(Properties.event_category) == 'turn' and tostring(Properties.turn_id) == '$audit_turn' | summarize Count = dcount(tostring(Properties.event_type)) | where Count == 2"
        # 8.8 Spans stamped in the supervisor AND a specialist (the baggage
        # crossed Service Bus), and the conversation ID too. Count is the
        # specialist span count, so the row's Count > 0 only when all three
        # conditions hold.
        check "8.8 Turn IDs on spans across Service Bus" \
            expect_la_rows "$law_guid" \
            "union AppRequests, AppDependencies | where TimeGenerated > ago(30m) | where tostring(Properties['turn.id']) == '$audit_turn' | summarize Sup = countif(AppRoleName == 'stss-pilot.supervisor'), Count = countif(AppRoleName startswith 'stss-pilot.specialist'), Conv = countif(tostring(Properties['conversation.id']) == '$audit_conv') | where Sup > 0 and Count > 0 and Conv > 0"
        # 8.9 Console lines carry [turn=<id> trace=<id>].
        check "8.9 Container console lines tagged with the turn" \
            expect_la_rows "$law_guid" \
            "ContainerAppConsoleLogs_CL | where TimeGenerated > ago(30m) | where Log_s has '[turn=$audit_turn ' | count"
    else
        local n
        for n in \
            "8.7 Turn events reach Log Analytics" \
            "8.8 Turn IDs on spans across Service Bus" \
            "8.9 Container console lines tagged with the turn"; do
            echo -e "  ${SKIP} — $n (needs AGENT_TOKEN and Log Analytics)"
            skip_count=$((skip_count + 1))
        done
    fi

    # 8.10 Read only (az and Log Analytics); needs no token and does not use
    # the 8.6 turn.
    if [ -n "$law_guid" ]; then
        check "8.10 Envelope storage and curator deployed (table, rule, job, functions)" \
            expect_audit_infra "$rg" "$prefix" "$law_name" "$law_guid"
    else
        echo -e "  ${SKIP} — 8.10 Envelope storage and curator (workspace $law_name not readable)"
        skip_count=$((skip_count + 1))
    fi

    # 8.11 The curator writes a turn 15–25 min after it ends (15 min lag +
    # 10 min schedule), so this waits up to 35 min (2100 s). Opt-in because
    # of that wait.
    if [ "${AUDIT_ENVELOPE_WAIT:-}" = "1" ] && [ -n "${AGENT_TOKEN:-}" ] && [ -n "$law_guid" ]; then
        check "8.11 Turn envelope stored by the curator" \
            expect_la_rows "$law_guid" \
            "StssTurnEnvelope | where TurnId == '$audit_turn' and ConversationId == '$audit_conv' and array_length(Spans) > 0 | count" \
            2100
    else
        echo -e "  ${SKIP} — 8.11 Turn envelope stored (opt-in: AUDIT_ENVELOPE_WAIT=1, about 30 min)"
        skip_count=$((skip_count + 1))
    fi

    summary "Phase 8"
}

# ---------------------------------------------------------------------------
# Run all phases
# ---------------------------------------------------------------------------
# Runs 1-8 in order, each regardless of earlier failures (unless FAIL_FAST),
# then prints the totals. Includes Phases 6 and 8: real requests to Azure.
# ---------------------------------------------------------------------------

run_all() {
    phase1
    phase2
    phase3
    phase4
    phase5
    phase6
    phase7
    phase8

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
        phase8|8)
            phase8
            ;;
        *)
            echo "Usage: $0 [all|phase1|phase2|phase3|phase4|phase5|phase6|phase7|phase8]"
            exit 1
            ;;
    esac

    # Exit with non-zero if any tests failed
    if [ "$fail_count" -gt 0 ]; then
        exit 1
    fi
}

main "$@"