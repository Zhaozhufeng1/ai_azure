#!/usr/bin/env bash
# Roll out the event-driven doc ingestion Function (backend/ingest_docs,
# infra/modules/doc_ingest) to a stage, through the existing workflows.
#
# Steps, in order (each can be run on its own and rerun safely):
#
#   infra     CD by hand with apply: Terraform apply of main, then deploy.yml
#             (agents, the Function, the SPA). Creates the Function and its
#             queue doc-events, and the event subscription if
#             doc_ingest_events_enabled is true.
#   reindex   deploy.yml with ingest only: ingest_local.py --all, so documents
#             loaded before this change get source_blob. Then checks every
#             document has it.
#   enable    Branch from main, set doc_ingest_events_enabled = true in
#             infra/env/<stage>/stage.tfvars, open a PR, and merge it after
#             you confirm. Then run "infra" again to create the subscription.
#             (Events go to a queue, so this need not wait for the code.)
#   verify    End to end: upload a test blob (group_ids=public), wait for its
#             document in the index, delete the blob, wait for the document to
#             go. Lists the poison queue and the dead-letter container if
#             you can read them.
#   status    What is deployed now: Function, event subscription, index.
#
#   all       infra, reindex, enable, infra, verify.
#
# Usage:
#   scripts/doc-ingest-rollout.sh <step> [<step> ...]
#   STAGE=dev scripts/doc-ingest-rollout.sh all
#
# Needs: gh (signed in, repo write), az (signed in as an operator: Storage
# Blob Data Contributor on st<prefix>docs and Search Index Data Reader or
# Contributor on the search service, both from infra/access), python3.
# The workflows run from main: merge the doc ingestion PR first.

set -euo pipefail

STAGE="${STAGE:-dev}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TFVARS="infra/env/${STAGE}/stage.tfvars"
SEARCH_API_VERSION="2024-07-01"

cd "$REPO_ROOT"

log() {
    printf '\n\033[0;36m==> %s\033[0m\n' "$*"
}

die() {
    printf '\033[0;31mError: %s\033[0m\n' "$*" >&2
    exit 1
}

tfvar() {
    # A string value from stage.tfvars: name = "value"
    sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*\"\([^\"]*\)\".*/\1/p" "$TFVARS" \
        | head -1
}

[[ -f "$TFVARS" ]] || die "$TFVARS not found"
PREFIX="$(tfvar name_prefix)"
RG="$(tfvar resource_group_name)"
INDEX="$(tfvar search_index_name)"
[[ -n "$PREFIX" && -n "$RG" && -n "$INDEX" ]] \
    || die "name_prefix, resource_group_name or search_index_name missing in $TFVARS"

FUNC="func-${PREFIX}-doc-ingest"
DOCS_ACCOUNT="st${PREFIX}docs"
FUNC_ACCOUNT="st${PREFIX}func"
DEADLETTER_ACCOUNT="st${PREFIX}evdl"
TOPIC="egst-${PREFIX}-docs"
SUBSCRIPTION="docs-to-doc-ingest"
QUEUE="doc-events"
CONTAINER="hr-docs"

# --- Workflow runs -----------------------------------------------------------

latest_run_id() {
    gh run list \
        --workflow "$1" \
        --branch main \
        --event workflow_dispatch \
        --limit 1 \
        --json databaseId \
        --jq '.[0].databaseId // 0'
}

# Start a workflow on main and wait for it; fails if the run fails.
run_workflow() {
    local workflow="$1"
    shift
    local before
    before="$(latest_run_id "$workflow")"
    gh workflow run "$workflow" --ref main "$@"
    local id="$before"
    for _ in $(seq 1 30); do
        sleep 4
        id="$(latest_run_id "$workflow")"
        [[ "$id" != "$before" ]] && break
    done
    [[ "$id" != "$before" ]] || die "the $workflow run did not start"
    echo "Run: $(gh run view "$id" --json url --jq .url)"
    gh run watch "$id" --interval 20 --exit-status > /dev/null \
        || die "$workflow run $id failed: gh run view $id --log-failed"
    echo "$workflow run $id succeeded"
}

# --- Search (as the signed-in operator, on the service directly) ------------

search_endpoint() {
    local name
    name="$(az search service list \
        --resource-group "$RG" \
        --query '[0].name' \
        --output tsv)"
    [[ -n "$name" ]] || die "no search service in $RG"
    echo "https://${name}.search.windows.net"
}

search_get() {
    # GET <path> on the search service, JSON on stdout.
    local token
    token="$(az account get-access-token \
        --resource https://search.azure.com \
        --query accessToken \
        --output tsv)"
    curl --silent --show-error --fail \
        --header "Authorization: Bearer $token" \
        "$(search_endpoint)$1"
}

# Number of index documents whose source_blob is the given blob name.
count_for_blob() {
    local filter
    filter="$(python3 - "$1" <<'PY'
import sys
from urllib.parse import quote

name = sys.argv[1].replace("'", "''")  # OData string literal
print(quote(f"source_blob eq '{name}'"))
PY
)"
    search_get "/indexes/${INDEX}/docs?api-version=${SEARCH_API_VERSION}&search=*&\$count=true&\$top=0&\$filter=${filter}" \
        | python3 -c 'import json, sys; print(json.load(sys.stdin)["@odata.count"])'
}

# --- Steps ------------------------------------------------------------------

step_infra() {
    log "Terraform apply and deploy (cd.yml, apply=true)"
    run_workflow cd.yml \
        -f apply=true \
        -f description="Doc ingestion Function rollout (${STAGE})"
}

step_reindex() {
    log "Re-ingest the documents index (deploy.yml, ingest only)"
    run_workflow deploy.yml \
        -f environment="$STAGE" \
        -f agents=false \
        -f functions=false \
        -f frontend=false \
        -f ingest=true

    log "Check every document has source_blob"
    local docs
    docs="$(search_get "/indexes/${INDEX}/docs?api-version=${SEARCH_API_VERSION}&search=*&\$select=id,source_blob&\$top=1000")"
    python3 - "$docs" <<'PY'
import json
import sys

docs = json.loads(sys.argv[1])["value"]
for d in docs:
    print(f"  {d['id']:<28} {d.get('source_blob') or '-'}")
missing = [d["id"] for d in docs if not d.get("source_blob")]
if missing:
    sys.exit(f"Without source_blob (not in the manifest, so not re-ingested): {missing}")
print(f"All {len(docs)} documents have source_blob.")
PY
}

step_enable() {
    git fetch --quiet origin main
    if git show "origin/main:${TFVARS}" \
        | grep -Eq '^[[:space:]]*doc_ingest_events_enabled[[:space:]]*=[[:space:]]*true'; then
        log "doc_ingest_events_enabled is already true on main"
        return
    fi
    [[ -z "$(git status --porcelain)" ]] \
        || die "the working tree has changes: commit or stash them first"

    local branch="doc-ingest-events-${STAGE}"
    local start
    start="$(git rev-parse --abbrev-ref HEAD)"
    log "Enable blob events on branch $branch"
    git switch --create "$branch" origin/main

    if grep -q '^[[:space:]]*doc_ingest_events_enabled' "$TFVARS"; then
        sed -i.bak \
            's/^[[:space:]]*doc_ingest_events_enabled[[:space:]]*=.*/doc_ingest_events_enabled = true/' \
            "$TFVARS"
        rm -f "${TFVARS}.bak"
    else
        printf '\n# Blob events -> the doc ingestion Function (after its code is deployed).\ndoc_ingest_events_enabled = true\n' \
            >> "$TFVARS"
    fi
    git add "$TFVARS"
    git commit --quiet --file - <<EOF
Enable doc ingestion blob events (${STAGE})

Creates the Event Grid subscription that writes hr-docs blob events to the
queue the Function pulls from (infra/modules/doc_ingest).
EOF
    git push --quiet --set-upstream origin "$branch"
    gh pr create \
        --base main \
        --head "$branch" \
        --title "Enable doc ingestion blob events (${STAGE})" \
        --body "Doc ingestion rollout: sets \`doc_ingest_events_enabled = true\` in \`${TFVARS}\`, which creates the Event Grid subscription \`${SUBSCRIPTION}\` (hr-docs blob events -> queue \`${QUEUE}\`, pulled by \`${FUNC}\`). After merge: \`scripts/doc-ingest-rollout.sh infra verify\`."
    git switch --quiet "$start"

    local answer
    read -r -p "Merge the PR into main now? [y/N] " answer
    if [[ "$answer" =~ ^[Yy]$ ]]; then
        gh pr merge "$branch" --merge --delete-branch
        echo "Merged. Next: scripts/doc-ingest-rollout.sh infra verify"
    else
        echo "Not merged. After merging: scripts/doc-ingest-rollout.sh infra verify"
        exit 0
    fi
}

step_verify() {
    log "End-to-end check: upload -> indexed -> delete -> removed"
    az eventgrid system-topic event-subscription show \
        --resource-group "$RG" \
        --system-topic-name "$TOPIC" \
        --name "$SUBSCRIPTION" \
        --query provisioningState \
        --output tsv > /dev/null 2>&1 \
        || die "no event subscription $SUBSCRIPTION: run enable, then infra"

    local blob="rollout-check/check-$(date +%s).md"
    local file
    file="$(mktemp)"
    printf '# Doc ingestion rollout check\n\nTemporary document written by scripts/doc-ingest-rollout.sh at %s. It is deleted again within minutes.\n' \
        "$(date -u +%FT%TZ)" > "$file"

    echo "Upload $CONTAINER/$blob (group_ids=public)"
    az storage blob upload \
        --auth-mode login \
        --account-name "$DOCS_ACCOUNT" \
        --container-name "$CONTAINER" \
        --name "$blob" \
        --file "$file" \
        --metadata group_ids=public title=Rollout%20check \
        --only-show-errors \
        --output none
    rm -f "$file"

    # Flex Consumption starts from zero: allow a cold start.
    local n=0
    for i in $(seq 1 36); do
        n="$(count_for_blob "$blob")"
        [[ "$n" -ge 1 ]] && break
        sleep 5
    done
    if [[ "$n" -ge 1 ]]; then
        echo "Indexed after about $((i * 5)) s"
    else
        echo "Not indexed within 3 minutes. Deleting the blob anyway."
    fi

    echo "Delete $CONTAINER/$blob"
    az storage blob delete \
        --auth-mode login \
        --account-name "$DOCS_ACCOUNT" \
        --container-name "$CONTAINER" \
        --name "$blob" \
        --only-show-errors \
        --output none

    [[ "$n" -ge 1 ]] || die "the Function did not index the test blob: check Application Insights (cloud_RoleName $FUNC), the queues $QUEUE and $QUEUE-poison, and the dead-letter container"

    for i in $(seq 1 36); do
        n="$(count_for_blob "$blob")"
        [[ "$n" -eq 0 ]] && break
        sleep 5
    done
    [[ "$n" -eq 0 ]] || die "the document is still in the index 3 minutes after the blob was deleted"
    echo "Removed after about $((i * 5)) s"

    log "Poison queue ($QUEUE-poison)"
    az storage message peek \
        --auth-mode login \
        --account-name "$FUNC_ACCOUNT" \
        --queue-name "${QUEUE}-poison" \
        --num-messages 32 \
        --query 'length(@)' \
        --output tsv 2>/dev/null \
        || echo "(cannot read $FUNC_ACCOUNT/${QUEUE}-poison as you: no queue data role there)"

    log "Dead-letter container"
    az storage blob list \
        --auth-mode login \
        --account-name "$DEADLETTER_ACCOUNT" \
        --container-name deadletter \
        --query '[].name' \
        --output tsv 2>/dev/null \
        || echo "(cannot read $DEADLETTER_ACCOUNT/deadletter as you: no data role there)"
    echo "Verify passed."
}

step_status() {
    log "Status ($STAGE)"
    printf 'Function:            '
    az functionapp show \
        --resource-group "$RG" \
        --name "$FUNC" \
        --query state \
        --output tsv 2>/dev/null \
        || echo "not found"
    printf 'Functions deployed:  '
    local functions
    functions="$(az functionapp function list \
        --resource-group "$RG" \
        --name "$FUNC" \
        --query '[].name' \
        --output tsv 2>/dev/null || true)"
    echo "${functions:-none}" | tr '\n' ' '
    echo
    printf 'Event subscription:  '
    az eventgrid system-topic event-subscription show \
        --resource-group "$RG" \
        --system-topic-name "$TOPIC" \
        --name "$SUBSCRIPTION" \
        --query provisioningState \
        --output tsv 2>/dev/null \
        || echo "none (doc_ingest_events_enabled is false)"
    printf 'Index documents:     '
    search_get "/indexes/${INDEX}/docs?api-version=${SEARCH_API_VERSION}&search=*&\$count=true&\$top=0" \
        | python3 -c 'import json, sys; print(json.load(sys.stdin)["@odata.count"])'
}

[[ $# -ge 1 ]] || {
    sed -n '2,32p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
}

for step in "$@"; do
    case "$step" in
        infra) step_infra ;;
        reindex) step_reindex ;;
        enable) step_enable ;;
        verify) step_verify ;;
        status) step_status ;;
        all)
            step_infra
            step_reindex
            step_enable
            step_infra
            step_verify
            ;;
        *) die "unknown step: $step (infra, reindex, enable, verify, status, all)" ;;
    esac
done
