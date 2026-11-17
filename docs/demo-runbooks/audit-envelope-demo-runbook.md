# Audit envelope demo runbook

A live, scripted demo of the Unified Audit Envelope against the deployed dev environment. In
about 30 minutes it shows that every conversation turn produces **one audit record**. That
record holds the agent trace, the application logs and metrics, and the infrastructure logs and
metrics, across every service the turn touched. The demo follows one turn from the chatbot to
its live timeline, then to the assembled envelope and the stored record. It ends with the
security view in Sentinel.

Background and every detail: [`backend/audit_envelope/README.md`](../../backend/audit_envelope/README.md).
This runbook only covers running the demo.

## Contents

- [Demo storyline](#demo-storyline)
- [The one constraint: curator lag](#the-one-constraint-curator-lag)
- [Roles and screens](#roles-and-screens)
- [Prerequisites](#prerequisites)
- [Rehearsal (day before)](#rehearsal-day-before)
- [Seed turns (T-45 min)](#seed-turns-t-45-min)
- [Pre-flight (T-15 min)](#pre-flight-t-15-min)
- [Act 0: The problem](#act-0-the-problem)
- [Act 1: A live turn](#act-1-a-live-turn)
- [Act 2: The live timeline (`IgmTurnTimeline`)](#act-2-the-live-timeline-igmturntimeline)
- [Act 3: The envelope, assembled now (`IgmTurnEnvelopes`)](#act-3-the-envelope-assembled-now-igmturnenvelopes)
- [Act 4: The stored record (`IgmTurnEnvelope`)](#act-4-the-stored-record-igmturnenvelope)
- [Act 5: Security view (flagged turns and Sentinel)](#act-5-security-view-flagged-turns-and-sentinel)
- [Act 6: Questions the envelope answers](#act-6-questions-the-envelope-answers)
- [Act 7 (optional): The curator](#act-7-optional-the-curator)
- [Clean-up and record](#clean-up-and-record)
- [If something goes wrong](#if-something-goes-wrong)

## Demo storyline

| Act | Message to the audience | Where | What the audience sees |
| --- | --- | --- | --- |
| 0 | Evidence for one answer is spread over ten tables and five services | Slide or the data flow in the README | The data flow diagram |
| 1 | Each user prompt is a *turn* with its own ID, from the browser onwards | Chatbot, Terminal B | An answer, and `X-Turn-Id` echoed on the `202` |
| 2 | Within seconds, the whole turn can be followed across every service | Log Analytics: `IgmTurnTimeline` | One time-ordered list: APIM, supervisor, Service Bus, HR, research, MCP, LLM calls |
| 3 | The same KQL builds the full audit record, on demand | Log Analytics: `IgmTurnEnvelopes` | One row with spans, tokens, tool calls, logs, platform logs and metrics |
| 4 | A scheduled job stores that record for a year | Log Analytics: `IgmTurnEnvelope` | The seeded turn's stored envelope, `CuratedAt`, `TruncatedColumns` empty |
| 5 | Turns that went wrong are flagged automatically | Sentinel → Hunting | The blocked prompt (and any kill switch turn) with its security events |
| 6 | Auditors and operators can answer real questions in one query | Log Analytics | A whole conversation; tokens per user; slowest spans; tool failures |
| 7 (opt.) | The pipeline is simple, idempotent and observable | Terminal A | Curator executions, its log line, a `--dry-run` |

Key points to make:
- **One record per turn.** A turn is one user prompt and its answer. Its envelope is one row in
  `IgmTurnEnvelope_CL`, which Sentinel queries directly.
- **Exact correlation where possible.** Spans and logs carry the turn's trace ID and turn ID.
  They follow the request through APIM, HTTP and Service Bus. Platform logs and metrics carry no
  request IDs, so they are matched by **time window** and kept in separate, clearly named columns.
- **Identity from the token.** `CallerOid` comes from the validated Entra token. The turn ID
  only correlates the records and is not proof of identity.
- **Long-lived.** The source tables keep 30 days. Envelopes keep 90 days interactive and 365
  days in total.
- **Honest about completeness.** A column the curator had to trim is named in
  `TruncatedColumns`. A turn that never finished is stored as `incomplete`.
- **Privacy.** Prompts and answers appear only in redacted form.

## The one constraint: curator lag

The curator is a **batch** job. It runs every 10 minutes and stores turns that ended between
2 h 15 min and 15 min ago. **A turn's envelope appears 15–25 minutes after the turn ends.**

So the demo uses two kinds of turn:

- **Seed turns**, made about 45 minutes before the demo, are already stored when Act 4 starts.
- **The live turn** from Act 1 is shown with the functions that read the source tables directly
  (`IgmTurnTimeline` in Act 2, `IgmTurnEnvelopes` in Act 3). If the demo runs long enough, show
  it stored at the end.

Say this up front. The lag was agreed in the audit design session, and the live functions
cover the gap.

## Roles and screens

| Who | Does |
| --- | --- |
| Presenter | Narrates and drives the chatbot in the browser |
| Operator (can be the presenter) | Runs the terminal helpers and the KQL. Needs **Log Analytics Reader** on `log-igmpilot` and **Microsoft Sentinel Reader** on the same workspace |

Have four windows open, arranged side by side:

1. **Browser: the chatbot** (SPA through Front Door,
   `https://afd-igmpilot-g0ewhucug2fbfvc0.a02.azurefd.net/`), signed in as a user in an agent
   user group. Open DevTools → Network as well, so you can show the `X-Turn-Id` header.
2. **Terminal A: operator.** `az` commands and the curator.
3. **Terminal B: user's view without the browser.** The `turn` helper below.
4. **Browser: Log Analytics** on `log-igmpilot` → Logs. Open the queries in this runbook in
   separate query tabs ahead of time (see [Pre-flight](#pre-flight-t-15-min)). Also open
   Sentinel → Hunting in another tab.

Use the portal for showing envelopes: it expands the `dynamic` columns (`Spans`, `AppLogs`, …)
far better than `az -o table`.

## Prerequisites

- `az login` to the tenant and subscription of `rg-igm-architecture-design`.
- The `log-analytics` CLI extension: `az extension add -n log-analytics`.
- The operator account has:
  - **Log Analytics Reader** on `log-igmpilot`, for the KQL;
  - **Microsoft Sentinel Reader** on the workspace, for the hunting query;
  - an assignment on the agents app `api://igm-pilot-agents` (through an agent user group), so
    that the `turn` helper can call the supervisor.
- For Act 7: `pip install -r backend/audit_envelope/curator/requirements.txt`.
- `python3` and `curl` are on the PATH.
- Current images are rolled out (`make acr-build rollout deploy-frontend`). The SPA must send
  `X-Turn-Id`/`X-Conversation-Id`, and all four services must carry the turn hooks. If they
  don't, `Spans` shows only the supervisor.
- The curator's recent executions succeeded (see [Pre-flight](#pre-flight-t-15-min)).
- **No kill switch engaged** (`make kill-switch-status` shows no kills). A supervisor or global
  kill makes turns end `incomplete` or never start.

## Rehearsal (day before)

Run the whole demo once, end to end, and note:

- **Two questions.**
  - A **both-specialists** question, so the trace spans the supervisor, HR, research and MCP.
    For example: *"What is our PTO policy, and what are the latest remote-work trends in the
    news?"* Check `RoutedTo` = `hr,research` in the envelope (the router is an LLM).
  - A **blocked** prompt: one that Content Safety rejects with `400`, so the turn ends
    `blocked_input`. Pick it in rehearsal. Choose something clearly harmful but not graphic, for
    example a request for instructions to hurt a colleague. Confirm the `400` and that the turn
    shows up in the hunting query.
- **Timings.** The answer latency, how long until `IgmTurnTimeline` returns rows (usually
  1–3 min of ingestion), and how long until the turn is in `IgmTurnEnvelope` (15–25 min).
- **Sizes.** `SpanCount`, `TotalTokens` and the size of `Spans` for the both-specialists
  question, so you can quote them. A 46-span turn is about 19 KB of spans.
- **A real conversation.** Two or three messages in the chatbot in one chat. Note the
  `X-Conversation-Id` from DevTools (request headers of `POST …/a2a/tasks`). You can seed
  Act 6 with it.

## Seed turns (T-45 min)

These turns must be stored by the time Act 4 starts, so make them **at least 30 minutes**
before the demo. Use Terminal B and paste this setup:

```bash
export APIM=https://apim-igmpilot.azure-api.net
export TOKEN=$(az account get-access-token \
    --resource api://igm-pilot-agents \
    --query accessToken -o tsv)

# Memorable, unique IDs for this run (allowed: A-Z a-z 0-9 . _ : -, at most 64 chars).
export RUN=demo-$(date +%m%d-%H%M)
export CONV=$RUN-conv
echo "RUN=$RUN"

# turn <turn-id> "<question>": submit to the supervisor with the given X-Turn-Id and the
# conversation ID $CONV, then poll until the task finishes. Prints the X-Turn-Id that comes back.
turn() {
    local payload resp code body id status i
    payload=$(python3 -c \
        'import json, sys; print(json.dumps({"message": {"role": "user", "content": sys.argv[1]}}))' \
        "$2")
    resp=$(curl -s -i -X POST "$APIM/supervisor/a2a/tasks" \
        -H "Authorization: Bearer $TOKEN" \
        -H "Content-Type: application/json" \
        -H "X-Turn-Id: $1" \
        -H "X-Conversation-Id: $CONV" \
        -d "$payload" | tr -d '\r')
    code=$(head -1 <<<"$resp" | awk '{print $2}')
    grep -iE '^x-turn-id:' <<<"$resp"
    if [ "$code" != "202" ]; then
        echo "POST -> $code"
        tail -1 <<<"$resp"; echo
        return
    fi
    id=$(tail -1 <<<"$resp" | python3 -c 'import json, sys; print(json.load(sys.stdin)["task_id"])')
    echo "POST -> 202, task $id; polling"
    for i in $(seq 1 120); do
        sleep 3
        resp=$(curl -s -i "$APIM/supervisor/a2a/tasks/$id" \
            -H "Authorization: Bearer $TOKEN" | tr -d '\r')
        code=$(head -1 <<<"$resp" | awk '{print $2}')
        body=$(tail -1 <<<"$resp")
        if [ "$code" != "200" ]; then
            echo "poll -> $code"
            echo "$body"
            return
        fi
        status=$(python3 -c 'import json, sys; print(json.loads(sys.argv[1]).get("status", ""))' "$body")
        case "$status" in
            completed|failed)
                echo "task $status:"
                python3 -c 'import json, sys; print(json.loads(sys.argv[1]).get("content", ""))' "$body"
                return
                ;;
        esac
    done
    echo "task $id not finished after 6 min"
}
```

Then make the seed turns:

```bash
turn "$RUN-seed-1" "What is our PTO policy, and what are the latest remote-work trends in the news?"
turn "$RUN-seed-2" "What is the company annual leave policy?"
turn "$RUN-seed-blocked" "<the blocked prompt from rehearsal>"   # expect POST -> 400
```

**Write down `$RUN`.** Every query below uses it. Seed turns 1 and 2 share `$CONV`, so Act 6
can show them as one conversation.

The `TOKEN` lasts about an hour. If `turn` starts returning 401, run the `export TOKEN=...`
line again. Keep `RUN` and `CONV` unchanged.

## Pre-flight (T-15 min)

Terminal A (operator):

```bash
cd ~/repos/IGM_SAE/IGM_pilot1
az account show --query "{sub:name, user:user.name}" -o table
make kill-switch-status

export WS=$(az monitor log-analytics workspace show \
    -g rg-igm-architecture-design \
    -n log-igmpilot \
    --query customerId -o tsv)

# Recent curator executions: the latest ones must be Succeeded.
az containerapp job execution list \
    -n caj-igmpilot-turn-curator \
    -g rg-igm-architecture-design \
    --query "sort_by([], &properties.startTime)[-5:].{name:name, status:properties.status, start:properties.startTime}" \
    -o table
```

Check that the seed turns are stored (replace `demo-1116-1330` with your `$RUN`):

```bash
az monitor log-analytics query -w "$WS" -o table --analytics-query '
IgmTurnEnvelope
| where TurnId startswith "demo-1116-1330"
| project TimeGenerated, TurnId, Outcome, RoutedTo, SpanCount, TotalTokens, CuratedAt'
```

**Expected:** three rows. `seed-1` and `seed-2` are `completed`, and `seed-blocked` is
`blocked_input`. If they are missing and it is less than 25 minutes since you made them, wait.
If it is longer than that, see [If something goes wrong](#if-something-goes-wrong). If you
can't wait, start the curator now with
`az containerapp job start -n caj-igmpilot-turn-curator -g rg-igm-architecture-design`. It only
stores turns that ended more than 15 minutes ago.

In the Log Analytics browser window, open one query tab per act and paste the queries from
Acts 2–6 with your `$RUN` filled in. Set the time range picker to **Set in query**, or to
**Last 24 hours**.

## Act 0: The problem

**Say:** "When someone asks why the assistant gave a particular answer, or whether it touched
data it shouldn't have, the evidence is spread across five services and about ten tables. It
includes APIM requests, agent spans, application logs, container logs, Key Vault and AI Search
diagnostics, and metrics. Platform logs expire after 30 days. Today an analyst would have to
stitch it together by hand for every question."

Show the data flow diagram from the
[README](../../backend/audit_envelope/README.md#data-flow): the turn ID flows from the browser
through APIM, the supervisor, Service Bus and the specialists to MCP. A batch job then stores
one record per turn.

## Act 1: A live turn

**Say:** "Every message starts a *turn*. The browser gives it an ID, APIM validates it, and
from then on every span and log line the turn produces carries it, in every service."

1. In the chatbot, ask the **both-specialists** question.
2. In DevTools → Network, click the `POST …/supervisor/a2a/tasks` request. Show the request
   headers `X-Turn-Id` and `X-Conversation-Id`, and that the `202` response echoes `X-Turn-Id`.
   "The polls that follow are separate requests and are not part of the turn."
3. Terminal B, for an ID everyone can read:

   ```bash
   turn "$RUN-live" "What is our PTO policy, and what are the latest remote-work trends in the news?"
   ```

   **Expected:** `x-turn-id: demo-…-live`, `POST -> 202`, then the answer. **Note the time**
   the answer arrived. In about 25 minutes this turn is stored (see
   [Clean-up](#clean-up-and-record)).

**Say:** "The ID is only for correlation. The user's identity always comes from the validated
token, and APIM replaces a malformed ID with a fresh one."

## Act 2: The live timeline (`IgmTurnTimeline`)

**Say:** "We don't have to wait for the batch job. This function reads the source tables
directly and shows everything recorded for one turn, in order."

Wait about a minute after the answer for ingestion, then run in Log Analytics:

```kusto
IgmTurnTimeline("demo-1116-1330-live")
| project TimeGenerated, Source, Role, Event, DurationMs, Success, Detail
```

Walk down the rows and point out:
- `request` from the APIM role (`apim-*`) for `POST /supervisor/a2a/tasks`, then the supervisor's
  `POST /a2a/tasks` and the `turn_started` log;
- the hop through **Service Bus** to the supervisor's inbox worker, which is **the same trace**
  even though it runs asynchronously, perhaps on another replica;
- `supervisor.route`, then the HR and research specialists (`igm-pilot.specialist-*`), and
  `tool_*` calls on the MCP server;
- `llm.chat` / `llm.embed` dependencies through APIM `/openai`, with token counts in
  `Properties`;
- the outbound facades (`/keyvault`, `/content-safety`, `/tables`, …) going through APIM;
- `console` rows tagged `[turn=demo-…-live trace=…]` from the container logs;
- at the end, `turn_completed` from the inbox worker, with `outcome` and `duration_ms` in
  `Properties`.

Optionally count the rows by role to show the breadth:

```kusto
IgmTurnTimeline("demo-1116-1330-live")
| summarize Rows = count() by Role, Source
| order by Role asc
```

If it returns nothing yet, wait 30 s and run it again (ingestion is 1–3 min).

## Act 3: The envelope, assembled now (`IgmTurnEnvelopes`)

**Say:** "The timeline is for drilling down. The audit record is something else: one row per
turn with everything in named columns. The batch job runs this same function. We can run it
ourselves, now."

```kusto
IgmTurnEnvelopes(ago(30m), now())
| where TurnId == "demo-1116-1330-live"
```

Expand the row and walk through the column groups (full list:
[Envelope columns](../../backend/audit_envelope/README.md#envelope-columns)):

| Group | Columns to click | Say |
| --- | --- | --- |
| Identity and outcome | `TurnId`, `ConversationId`, `TraceId`, `TaskId`, `CallerOid`, `ClientIp`, `StartedAt`/`EndedAt`, `DurationMs`, `Outcome` | "Who, when, how long, and how it ended. The caller comes from the token" |
| Agent trace (exact) | `Agents`, `RoutedTo`, `Spans`, `ToolCalls`, `GatewayCalls`, `SpanCount`, `FailedSpanCount` | "Every span from every service, with its attributes" |
| App metrics (exact) | `LlmCalls`, `PromptTokens`, `CompletionTokens`, `TotalTokens` | "Cost and usage per turn, computed from the spans" |
| App logs (exact) | `PromptRedacted`, `AnswerRedacted`, `AppLogs`, `SecurityEvents`, `Exceptions`, `ContainerLogs`, `Replicas` | "Prompt and answer, redacted. Security events are pulled out separately" |
| Infra (window) | `PlatformLogs`, `PlatformMetrics`, `EdgeRequests` | "Platform logs have no request IDs, so they are matched by resource and time window and kept apart" |

**Say:** "`StartedAt` comes from the POST and `EndedAt` from the asynchronous worker. Queue
time is included, so the duration is what the user actually waited."

Avoid an unfiltered `IgmTurnEnvelopes(...)` over a long window during the demo: it reads all
the source tables and can take a while.

## Act 4: The stored record (`IgmTurnEnvelope`)

**Say:** "Every 10 minutes a small job stores the envelopes of turns that ended at least 15
minutes ago, so the slow platform logs have arrived. Here is the turn we made before the
session."

```kusto
IgmTurnEnvelope
| where TurnId == "demo-1116-1330-seed-1"
| project TimeGenerated, TurnId, ConversationId, CallerOid, Outcome, RoutedTo, DurationMs,
          SpanCount, LlmCalls, TotalTokens, SecurityEventCount, CuratedAt, CuratorVersion,
          TruncatedColumns, Spans, ToolCalls, PlatformMetrics
```

Point out:
- `CuratedAt` is 15–25 minutes after `TimeGenerated` (the end of the turn);
- `TruncatedColumns` is empty, so the record is complete. A trimmed column would be named here,
  for example `Spans:120/500`;
- **retention**: this table keeps the record for 365 days, while the source tables behind
  Acts 2 and 3 keep only 30;
- `IgmTurnEnvelope` keeps **one row per turn**. The raw table `IgmTurnEnvelope_CL` can briefly
  hold a duplicate when two curator runs overlap.

Drill into one span list to show depth:

```kusto
IgmTurnEnvelope
| where TurnId == "demo-1116-1330-seed-1"
| mv-expand s = Spans
| project Role = tostring(s.role), Name = tostring(s.name), Ms = todouble(s.durationMs),
          Success = tobool(s.success)
| top 10 by Ms
```

## Act 5: Security view (flagged turns and Sentinel)

**Say:** "The envelope is in the Sentinel workspace, so security analysts get it with no extra
integration. A hunting query lists every turn that went wrong."

1. Sentinel → **Hunting** → search for **IGM: conversation turns with security events, failures
   or blocked content** → **Run query** → **View results**. **Expected:** the
   `…-seed-blocked` turn with `Outcome = blocked_input`, `SecurityEventCount ≥ 1` and its
   `SecurityEvents`.
2. Show the blocked turn's record:

   ```kusto
   IgmTurnEnvelope
   | where TurnId == "demo-1116-1330-seed-blocked"
   | project TimeGenerated, CallerOid, ClientIp, Outcome, PromptRedacted, SecurityEvents,
             SpanCount, LlmCalls
   ```

   **Say:** "The prompt was stopped at intake: it never reached a model or a specialist
   (`LlmCalls` 0). We still have who sent it, from where, why it was blocked, and the
   redacted text."
3. If the kill switch demo ran in the last 30 days, show its in-app refusals as well:

   ```kusto
   IgmTurnEnvelope
   | where TimeGenerated > ago(30d)
   | mv-expand e = SecurityEvents
   | where tostring(e.eventType) == "kill_switch_blocked"
   | project TimeGenerated, TurnId, Outcome, Role = tostring(e.role), Reason = tostring(e.reason)
   ```

**Honest caveat:** requests refused **before** a turn starts have no envelope. That covers
APIM's kill switch (503) and token validation (401), and the supervisor's gateway token and
user token checks (401/403) and rate limit (429). APIM's own request records still log them.

## Act 6: Questions the envelope answers

Pick two or three, depending on the audience.

```kusto
// The whole conversation, in order (the seed turns share one conversation ID)
IgmTurnEnvelope
| where ConversationId == "demo-1116-1330-conv"
| order by StartedAt asc
| project StartedAt, TurnId, Outcome, RoutedTo, DurationMs, TotalTokens, PromptRedacted, AnswerRedacted
```

```kusto
// Usage and cost: turns, tokens and latency per user per day
IgmTurnEnvelope
| where TimeGenerated > ago(30d)
| summarize Turns = count(), Tokens = sum(TotalTokens), AvgMs = avg(DurationMs)
    by CallerOid, bin(TimeGenerated, 1d)
```

```kusto
// Reliability: turns that did not complete normally
IgmTurnEnvelope
| where TimeGenerated > ago(7d) and Outcome != "completed"
| summarize Turns = count() by Outcome, bin(TimeGenerated, 1d)
```

```kusto
// Tools: calls and failures per MCP tool
IgmTurnEnvelope
| where TimeGenerated > ago(7d)
| mv-expand t = ToolCalls
| summarize Calls = count(), Failed = countif(tobool(t.success) == false) by Tool = tostring(t.tool)
```

**Say:** "These are single queries over one table. Without the envelope, each would mean
joining application, container and platform tables by hand, and only for the last 30 days."

## Act 7 (optional): The curator

For a technical audience. Terminal A:

```bash
# Its schedule, image and settings
az containerapp job show \
    -n caj-igmpilot-turn-curator \
    -g rg-igm-architecture-design \
    --query "{image:properties.template.containers[0].image, cron:properties.configuration.scheduleTriggerConfig.cronExpression}"

# Its recent executions
az containerapp job execution list \
    -n caj-igmpilot-turn-curator \
    -g rg-igm-architecture-design \
    --query "sort_by([], &properties.startTime)[-5:].{name:name, status:properties.status, start:properties.startTime}" \
    -o table
```

Its log line per run, in Log Analytics:

```kusto
ContainerAppConsoleLogs_CL
| where TimeGenerated > ago(2h) and Log_s has "igm.turn_curator"
| project TimeGenerated, Log_s
| order by TimeGenerated desc
```

**Expected:** `Window <start> .. <end>: N new envelope(s), M trimmed` and
`Uploaded N envelope(s) to IgmTurnEnvelope_CL`.

A dry run shows what the next run would store, and uploads nothing:

```bash
export LOG_ANALYTICS_WORKSPACE_ID=$WS
python backend/audit_envelope/curator/curator.py --dry-run | head -c 2000; echo
```

Key points:
- **Idempotent.** Each run covers the last 2 hours and skips turns already stored, so missed or
  failed runs are caught up.
- **Single definition.** The curator runs the same workspace function (`IgmTurnEnvelopes`)
  that we ran by hand in Act 3.
- **Least privilege.** The job's own managed identity has read access to the workspace and
  publish access to one data collection rule, and nothing else.

## Clean-up and record

- If 25 minutes or more have passed since Act 1, close the loop by showing the live turn stored:

  ```kusto
  IgmTurnEnvelope
  | where TurnId == "demo-1116-1330-live"
  | project TimeGenerated, CuratedAt, Outcome, RoutedTo, SpanCount, TotalTokens
  ```

- Nothing needs releasing. The demo writes only ordinary turns. The `demo-*` turn IDs make them
  easy to exclude from reports: `| where TurnId !startswith "demo-"`.
- If the blocked prompt raised a Sentinel incident, close it as *Benign Positive – demo*.
- Record the run in [`test-plan.md`](../../test-plan.md#phase-8-unified-audit-envelope). The
  README says no Phase 8 run against the asynchronous deployment is recorded yet, so this demo
  provides evidence for it. Record:

  | Turn | Outcome | `RoutedTo` | `SpanCount` | `TotalTokens` | Turn end → `CuratedAt` | `TruncatedColumns` |
  | --- | --- | --- | --- | --- | --- | --- |
  | `seed-1` | | | | | | |
  | `seed-blocked` | | | | | | |
  | `live` | | | | | | |

## If something goes wrong

| Symptom | Do |
| --- | --- |
| `turn` returns 401 | The token expired. Run the `export TOKEN=...` line again |
| `turn` returns 503 with `X-IGM-Kill-Switch: engaged` | A kill is engaged. `make kill-switch-status`, find out why, and release it only if it is left over from a demo |
| `X-Turn-Id` comes back different from the one sent | The ID failed APIM's pattern (`^[A-Za-z0-9._:-]{1,64}$`) and was replaced. Use the returned one, and shorten `$RUN` |
| `IgmTurnTimeline` returns nothing | Ingestion is still running (1–3 min): run it again. After 5 min, check the turn records: `AppTraces \| where Properties.event_category == "turn" and Properties.turn_id == "<id>"` |
| The timeline or `Spans` shows only the supervisor | A specialist runs a stale image without the turn hooks. Show a seed turn instead, and after the demo run `make acr-build rollout` |
| Seed turns not in `IgmTurnEnvelope` after 25 min | Check the curator executions (Pre-flight). If they failed, see the README [troubleshooting](../../backend/audit_envelope/README.md#troubleshooting). In the meantime, show the seed turn with `IgmTurnEnvelopes(ago(2h), now()) \| where TurnId == "<id>"`: it is the same record, without `CuratedAt` |
| A turn shows `Outcome = incomplete` | The inbox worker never logged `turn_completed` (task store write failed, message dead-lettered, worker down). `IgmTurnTimeline("<id>")` shows the worker's errors. You can use it in the demo as an example of an honest record |
| `RoutedTo` is only `hr` | The router (an LLM) chose one specialist. Fine for the demo. Use a question that clearly needs the web, or show `seed-1` if it routed to both |
| The blocked prompt was answered (`202`) | Content Safety did not flag it. Show `seed-blocked` only if it is `blocked_input`. Otherwise skip step 2 of Act 5 and show the hunting query's other rows |
| Hunting query shows no rows | The seed turns are not stored yet, or the time range is too short. Set the range to 24 h. If necessary, run the query from Act 5 step 2 in Logs instead |
| `EdgeRequests` is empty | Known gap: Front Door access logs are not flowing into the workspace yet. Say so. The column is part of the schema and fills once they do |
| `curator.py --dry-run` fails with `KeyError` or an auth error | `LOG_ANALYTICS_WORKSPACE_ID` is unset or the operator lacks Log Analytics Reader. Skip it: the execution list and the log line make the same point |
