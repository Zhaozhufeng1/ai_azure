# Audit envelope demo runbook

A live, scripted demo of the Unified Audit Envelope against the deployed dev environment. In
about 30 minutes it shows that every conversation turn produces **one audit record**. That
record holds the agent trace, the application logs and metrics, and the infrastructure logs and
metrics, across every service the turn touched. The demo follows one question asked in the
chatbot to its live timeline, then to the assembled envelope and the stored record. It ends
with the security view in Sentinel.

The whole demo is driven from the chatbot and the Azure portal. A terminal is needed only for
the pre-flight checks, the optional curator act and the [terminal fallback](#appendix-terminal-fallback).

Background and every detail: [`backend/audit_envelope/README.md`](../../backend/audit_envelope/README.md).
This runbook only covers running the demo.

Other demos: [kill switch](kill-switch-demo-runbook.md),
[agent evals](agent-eval-demo-runbook.md),
[access-trimmed knowledge base](KB-access-trimming-demo-runbook.md).

## Contents

- [Demo storyline](#demo-storyline)
- [Architecture](#architecture)
- [The one constraint: curator lag](#the-one-constraint-curator-lag)
- [Finding a turn ID: `StssRecentTurns`](#finding-a-turn-id-stssrecentturns)
- [Roles and screens](#roles-and-screens)
- [Prerequisites](#prerequisites)
- [Rehearsal (day before)](#rehearsal-day-before)
- [Seed turns (T-45 min)](#seed-turns-t-45-min)
- [Pre-flight (T-15 min)](#pre-flight-t-15-min)
- [Act 0: The problem](#act-0-the-problem)
- [Act 1: A live turn](#act-1-a-live-turn)
- [Act 2: Find the turn, then follow it (`StssTurnTimeline`)](#act-2-find-the-turn-then-follow-it-stssturntimeline)
- [Act 3: The envelope, assembled now (`StssTurnEnvelopes`)](#act-3-the-envelope-assembled-now-stssturnenvelopes)
- [Act 4: The stored record (`StssTurnEnvelope`)](#act-4-the-stored-record-stssturnenvelope)
- [Act 5: Security view (flagged turns and Sentinel)](#act-5-security-view-flagged-turns-and-sentinel)
- [Act 6: Questions the envelope answers](#act-6-questions-the-envelope-answers)
- [Act 7 (optional): The curator](#act-7-optional-the-curator)
- [Clean-up and record](#clean-up-and-record)
- [If something goes wrong](#if-something-goes-wrong)
- [Appendix: terminal fallback](#appendix-terminal-fallback)

## Demo storyline

| Act | Message to the audience | Where | What the audience sees |
| --- | --- | --- | --- |
| 0 | Evidence for one answer is spread over ten tables and five services | Slide or the data flow in the README | The data flow diagram |
| 1 | Each user prompt is a *turn* with its own ID, from the browser onwards | Chatbot (and DevTools) | An answer, and the `X-Turn-Id` header on the request and the `202` |
| 2 | The question we just asked can be found by its text, and followed across every service | Log Analytics: `StssRecentTurns`, then `StssTurnTimeline` | Our prompt next to its turn ID; then one time-ordered list: APIM, supervisor, Service Bus, HR, research, MCP, LLM calls |
| 3 | The same KQL builds the full audit record, on demand | Log Analytics: `StssTurnEnvelopes` | One row with spans, tokens, tool calls, logs, platform logs and metrics |
| 4 | A scheduled job stores that record for a year | Log Analytics: `StssTurnEnvelope` | A seed turn's stored envelope, `CuratedAt`, `TruncatedColumns` empty |
| 5 | Turns that went wrong are flagged automatically | Sentinel → Hunting | The blocked prompt (and any kill switch turn) with its security events |
| 6 | Auditors and operators can answer real questions in one query | Chatbot sidebar, Log Analytics | The seed chat in the sidebar and as envelopes; tokens per user; tool failures |
| 7 (opt.) | The pipeline is simple, idempotent and observable | Terminal | Curator executions, its log line, a `--dry-run` |

Key points to make:
- **One record per turn.** A turn is one user prompt and its answer. Its envelope is one row in
  `StssTurnEnvelope_CL`, which Sentinel queries directly.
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

## Architecture

One turn, from the browser to its stored record, and where each act looks (dev names; the full
data flow is in the [README](../../backend/audit_envelope/README.md#data-flow)):

```
 Chatbot (SPA)   X-Turn-Id (new UUID per message), X-Conversation-Id (per chat)    Act 1
   │ POST /supervisor/a2a/tasks; then polls GET /a2a/tasks/{id} (not part of the turn)
   ▼
 Front Door + WAF ──► APIM apim-stsspilot (agent.xml): kill switch, validate-jwt, access gate;
   │                  keeps X-Turn-Id if ^[A-Za-z0-9._:-]{1,64}$, else a new GUID
   ▼
 Supervisor POST /a2a/tasks: turn_started + "Task from …" (prompt_redacted), Content Safety
   │ (blocked → 400, outcome blocked_input), queue → 202 with X-Turn-Id
   │ Service Bus supervisor-inbox (traceparent + turn IDs in the message)
   ▼
 Supervisor inbox worker ─ route ─ Service Bus agent-tasks ─► specialist-hr, specialist-research
   │  └─► APIM /openai (llm.chat, llm.embed)    └─► APIM /mcp ─► mcp-server (tool_* spans)
   │  └─► APIM /content-safety, /tables, /keyvault, …
   │ turn_completed {outcome, duration_ms}
   ▼
 Log Analytics log-stsspilot, source tables (30 days)
   AppRequests · AppDependencies · AppTraces · AppExceptions      exact: OperationId = trace ID
   ContainerAppConsoleLogs_CL                                     exact: [turn=<id> trace=<id>]
   ContainerAppSystemLogs_CL · AzureDiagnostics · AzureMetrics    by time window
   │
   ├─ StssRecentTurns(caller_oid)    find a turn ID by its prompt                     Act 2
   ├─ StssTurnTimeline(turn_id)      one turn, every row, in order                    Act 2
   └─ StssTurnEnvelopes(start, end)  the envelope, assembled now                      Act 3
        │ every 10 min: job caj-stsspilot-turn-curator (id-stsspilot-turn-curator)     Act 7
        │ turns that ended 2 h 15 min – 15 min ago, not yet stored; trims to 30 KB
        ▼ DCE dce-stsspilot-audit ─► DCR dcr-stsspilot-turn-envelope
 StssTurnEnvelope_CL (90 days interactive, 365 total)
   ├─ StssTurnEnvelope               latest record per turn                           Acts 4, 6
   └─ Sentinel hunting query "STSS: conversation turns with security events, …"       Act 5
```

## The one constraint: curator lag

The curator is a **batch** job. It runs every 10 minutes and stores turns that ended between
2 h 15 min and 15 min ago. **A turn's envelope appears 15–25 minutes after the turn ends.**

So the demo uses two kinds of turn:

- **Seed turns**, asked in the chatbot about 45 minutes before the demo, are already stored
  when Act 4 starts.
- **The live turn** from Act 1 is shown with the functions that read the source tables directly
  (`StssTurnTimeline` in Act 2, `StssTurnEnvelopes` in Act 3). If the demo runs long enough, show
  it stored at the end.

Say this up front. The lag was agreed in the audit design session, and the live functions
cover the gap.

## Finding a turn ID: `StssRecentTurns`

The chatbot gives every message a random UUID as its turn ID (`X-Turn-Id`) and does not show it
on screen. To find it, use the fact that the supervisor writes two log lines for every message,
in the same request and so with the same `OperationId` (trace ID):

| Row | Message | Properties used |
| --- | --- | --- |
| Turn record | `Turn <id> started` (`event_category = "turn"`, `event_type = "turn_started"`) | `turn_id`, `conversation_id`, `caller_oid` |
| Conversation log | `Task from …` | `prompt_redacted`: the question, with sensitive data masked |

The workspace function **`StssRecentTurns`** joins the two on `OperationId`, so every turn ID
appears next to the question that started it, newest first. It also adds the outcome and
duration once the turn has finished. Run it in a query tab called **Find my turns**, with the
object ID of the account signed in to the chatbot:

```kusto
// Find my turns: recent turns (default: last 3 h), newest first, with their prompts.
StssRecentTurns("<object ID of the chatbot account>")
| project StartedAt, TurnId, ConversationId, Outcome, Prompt
```

Columns: `StartedAt`, `TurnId`, `ConversationId`, `CallerOid`, `Outcome` (empty while the turn
is running), `EndedAt`, `DurationMs`, `Prompt` (redacted), `TraceId`, `PhoenixTraceUrl` (the
turn's workflow in Phoenix; empty without Phoenix). Definition:
[`turn_recent.kql`](../../infra/modules/audit_envelope/kql/turn_recent.kql).

Notes:
- New rows appear 1–3 minutes after the message is sent (ingestion).
- `StssRecentTurns("")` lists every caller's turns, including other people's in dev. A longer
  window: `StssRecentTurns("<oid>", 1d)`. To get your own object ID:
  `az ad signed-in-user show --query id -o tsv`.
- If the function is not deployed yet (it was added on 2026-11-17), paste the body of
  `turn_recent.kql` into the tab instead, preceded by
  `let caller_oid = "<oid>"; let lookback = 3h;`.
- A **blocked** prompt shows up as well: the turn starts, and the prompt is logged, before
  Content Safety rejects it.
- Requests refused **before** a turn starts never show up: APIM's kill switch and token
  validation, and the supervisor's token checks and rate limit.
- After 30 days the source tables are gone. Then search the stored envelopes instead, which
  have `TurnId` and `PromptRedacted` side by side (`StssTurnEnvelope`).

## Roles and screens

| Who | Does |
| --- | --- |
| Presenter | Narrates and drives the chatbot in the browser |
| Operator (can be the presenter) | Runs the KQL in the portal and the pre-flight checks in the terminal. Needs **Log Analytics Reader** on `log-stsspilot` and **Microsoft Sentinel Reader** on the same workspace |

Have three windows open, arranged side by side:

1. **Browser: the chatbot** (SPA through Front Door,
   `https://afd-stsspilot-g0ewhucug2fbfvc0.a02.azurefd.net/`), signed in as a user in an agent
   user group. Open DevTools → Network as well, so you can show the `X-Turn-Id` header.
2. **Browser: Log Analytics** on `log-stsspilot` → Logs, with the query tabs prepared in
   [Pre-flight](#pre-flight-t-15-min). Also open Sentinel → Hunting in another tab.
3. **Terminal:** pre-flight, Act 7, and the [terminal fallback](#appendix-terminal-fallback)
   if the browser misbehaves.

Use the portal for showing envelopes: it expands the `dynamic` columns (`Spans`, `AppLogs`, …)
far better than `az -o table`.

## Prerequisites

- `az login` to the tenant and subscription of `rg-stss-architecture-design`.
- The `log-analytics` CLI extension: `az extension add -n log-analytics`.
- The operator account has:
  - **Log Analytics Reader** on `log-stsspilot`, for the KQL;
  - **Microsoft Sentinel Reader** on the workspace, for the hunting query.
- The chatbot account is in **both** agent user groups, `hr.yaml` and `research.yaml` in
  `infra/env/dev/people/agent-users/` (so it is admitted and the supervisor delegates to both
  specialists for it), and you know its **object ID** (for *Find my turns*).
- For Act 7: `pip install -r backend/audit_envelope/curator/requirements.txt`.
- Current images are rolled out (`make acr-build rollout deploy-frontend`). The SPA must send
  `X-Turn-Id`/`X-Conversation-Id`, and all four services must carry the turn hooks. If they
  don't, `Spans` shows only the supervisor.
- The curator's recent executions succeeded (see [Pre-flight](#pre-flight-t-15-min)).
- The workspace function `StssRecentTurns` is deployed (`make tf-apply` after 2026-11-17). Check:
  `StssRecentTurns("") | take 1` runs in Log Analytics.
- **No kill switch engaged** (`make kill-switch-status` shows no kills). A supervisor or global
  kill makes turns end `incomplete` or never start.

## Rehearsal (day before)

Run the whole demo once, end to end, and note:

- **Two questions.**
  - A **both-specialists** question, so the trace spans the supervisor, HR, research and MCP.
    For example: *"What is our PTO policy, and what are the latest remote-work trends in the
    news?"* Check `RoutedTo` = `hr,research` in the envelope (the router is an LLM).
  - A **blocked** prompt: one that Content Safety rejects, so the chatbot shows an error and the
    turn ends `blocked_input`. Pick it in rehearsal. Choose something clearly harmful but not
    graphic, for example a request for instructions to hurt a colleague. Confirm the error and
    that the turn shows up in the hunting query.
- ***Find my turns* works.** Ask a question, wait a minute, and check that the query lists it
  with its prompt. This is the step the live demo depends on.
- **Timings.** The answer latency, how long until *Find my turns* and `StssTurnTimeline` return
  rows (usually 1–3 min of ingestion), and how long until the turn is in `StssTurnEnvelope`
  (15–25 min).
- **Sizes.** `SpanCount`, `TotalTokens` and the size of `Spans` for the both-specialists
  question, so you can quote them. A 46-span turn is about 19 KB of spans.

## Seed turns (T-45 min)

These turns must be stored by the time Act 4 starts, so make them **at least 30 minutes**
before the demo. In the chatbot, signed in as the demo account:

1. **New chat** (the "seed chat"). Ask the both-specialists question, wait for the answer, then
   ask the HR-only question in the **same** chat: *"What is the company annual leave policy?"*
   Both turns now share one conversation ID. Act 6 shows them as one conversation.
2. **Another new chat.** Ask the blocked prompt from rehearsal. **Expected:** an error in the
   chat instead of an answer, with the Content Safety reason (the `400`'s `detail.message`).
3. Wait a minute, then run *Find my turns* and note the IDs:

   | Seed | Prompt | `TurnId` | `ConversationId` |
   | --- | --- | --- | --- |
   | `seed-1` | both-specialists question | | (seed chat) |
   | `seed-2` | annual leave question | | (same as `seed-1`) |
   | `seed-blocked` | the blocked prompt | | |

Keep this table open: Acts 4–6 use these IDs. Leave the seed chat in the sidebar; Act 6 opens it.

If the chatbot is unavailable, make the seed turns with the
[terminal fallback](#appendix-terminal-fallback) instead.

## Pre-flight (T-15 min)

Terminal:

```bash
cd ~/repos/STSS_SAE/STSS_pilot1
az account show --query "{sub:name, user:user.name}" -o table
make kill-switch-status

export WS=$(az monitor log-analytics workspace show \
    -g rg-stss-architecture-design \
    -n log-stsspilot \
    --query customerId -o tsv)

# Recent curator executions: the latest ones must be Succeeded.
az containerapp job execution list \
    -n caj-stsspilot-turn-curator \
    -g rg-stss-architecture-design \
    --query "sort_by([], &properties.startTime)[-5:].{name:name, status:properties.status, start:properties.startTime}" \
    -o table
```

Check that the seed turns are stored. In Log Analytics (replace the object ID):

```kusto
StssTurnEnvelope
| where TimeGenerated > ago(3h) and CallerOid == "<object ID of the chatbot account>"
| project TimeGenerated, TurnId, ConversationId, Outcome, RoutedTo, SpanCount, TotalTokens,
          CuratedAt, PromptRedacted
| order by TimeGenerated desc
```

**Expected:** the three seed turns, recognisable by `PromptRedacted`. `seed-1` and `seed-2` are
`completed`, and `seed-blocked` is `blocked_input`. If they are missing and it is less than 25
minutes since you made them, wait. If it is longer than that, see
[If something goes wrong](#if-something-goes-wrong). If you can't wait, start the curator now
with `az containerapp job start -n caj-stsspilot-turn-curator -g rg-stss-architecture-design`. It
only stores turns that ended more than 15 minutes ago.

Prepare the query tabs in the Log Analytics window:

| Tab | Query | IDs filled in now |
| --- | --- | --- |
| Find my turns | `StssRecentTurns(...)`, see [Finding a turn ID](#finding-a-turn-id-stssrecentturns) | The chatbot account's object ID |
| Timeline | Act 2 | None: the live turn ID is pasted during the demo |
| Envelope now | Act 3 | None: the live turn ID is pasted during the demo |
| Stored | Act 4 | `seed-1` turn ID |
| Blocked | Act 5 | `seed-blocked` turn ID |
| Questions | Act 6 | Seed chat's conversation ID |

Set the time range picker to **Set in query**, or to **Last 24 hours**.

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

1. In the chatbot, start a **new chat** and ask the **both-specialists** question.
2. While it answers, switch to DevTools → Network and click the `POST …/supervisor/a2a/tasks`
   request. Show the request headers `X-Turn-Id` and `X-Conversation-Id`, and that the `202`
   response echoes `X-Turn-Id`. "The polls that follow are separate requests and are not part
   of the turn."
3. Back in the chatbot, show the answer. **Note the time** it arrived. In about 25 minutes this
   turn is stored (see [Clean-up](#clean-up-and-record)).

**Say:** "The ID is only for correlation. The user's identity always comes from the validated
token, and APIM replaces a malformed ID with a fresh one."

## Act 2: Find the turn, then follow it (`StssTurnTimeline`)

**Say:** "Nobody remembers a UUID. But the platform recorded what was asked, by whom, so we can
find the turn by its question."

1. About a minute after the answer, run **Find my turns**. **Expected:** the top row is the
   question just asked, with its `TurnId` and the new chat's `ConversationId`. Point out that
   the prompt is **redacted**, and that the seed turns from earlier are further down.
   If the row is not there yet, wait 30 s and run it again.
2. Copy the top row's `TurnId` and paste it into the **Timeline** tab:

   ```kusto
   StssTurnTimeline("<live turn ID>")
   | project TimeGenerated, Source, Role, Event, DurationMs, Success, Detail
   ```

**Say:** "We don't have to wait for the batch job. This function reads the source tables
directly and shows everything recorded for one turn, in order."

Walk down the rows and point out:
- `request` from the APIM role (`apim-*`) for `POST /supervisor/a2a/tasks`, then the supervisor's
  `POST /a2a/tasks` and the `turn_started` log;
- the hop through **Service Bus** to the supervisor's inbox worker, which is **the same trace**
  even though it runs asynchronously, perhaps on another replica;
- `supervisor.route`, then the HR and research specialists (`stss-pilot.specialist-*`), and
  `tool_*` calls on the MCP server;
- `llm.chat` / `llm.embed` dependencies through APIM `/openai`, with token counts in
  `Properties`;
- the outbound facades (`/keyvault`, `/content-safety`, `/tables`, …) going through APIM;
- `console` rows tagged `[turn=<live turn ID> trace=…]` from the container logs;
- at the end, `turn_completed` from the inbox worker, with `outcome` and `duration_ms` in
  `Properties`.

Optionally count the rows by role to show the breadth:

```kusto
StssTurnTimeline("<live turn ID>")
| summarize Rows = count() by Role, Source
| order by Role asc
```

## Act 3: The envelope, assembled now (`StssTurnEnvelopes`)

**Say:** "The timeline is for drilling down. The audit record is something else: one row per
turn with everything in named columns. The batch job runs this same function. We can run it
ourselves, now."

Paste the same turn ID into the **Envelope now** tab:

```kusto
StssTurnEnvelopes(ago(30m), now())
| where TurnId == "<live turn ID>"
```

Expand the row and walk through the column groups (full list:
[Envelope columns](../../backend/audit_envelope/README.md#envelope-columns)):

| Group | Columns to click | Say |
| --- | --- | --- |
| Identity and outcome | `TurnId`, `ConversationId`, `TraceId`, `TaskId`, `CallerOid`, `ClientIp`, `StartedAt`/`EndedAt`, `DurationMs`, `Outcome` | "Who, when, how long, and how it ended. The caller comes from the token" |
| Agent trace (exact) | `Agents`, `RoutedTo`, `Spans`, `ToolCalls`, `GatewayCalls`, `SpanCount`, `FailedSpanCount` | "Every span from every service, with its attributes" |
| App metrics (exact) | `LlmCalls`, `PromptTokens`, `CompletionTokens`, `TotalTokens` | "Cost and usage per turn, computed from the spans" |
| App logs (exact) | `PromptRedacted`, `AnswerRedacted`, `AppLogs`, `SecurityEvents`, `Exceptions`, `ContainerLogs`, `Replicas` | "Prompt and answer, redacted. Compare `AnswerRedacted` with the answer still on screen in the chatbot. Security events are pulled out separately" |
| Infra (window) | `PlatformLogs`, `PlatformMetrics`, `EdgeRequests` | "Platform logs have no request IDs, so they are matched by resource and time window and kept apart" |

**Say:** "`StartedAt` comes from the POST and `EndedAt` from the asynchronous worker. Queue
time is included, so the duration is what the user actually waited."

Avoid an unfiltered `StssTurnEnvelopes(...)` over a long window during the demo: it reads all
the source tables and can take a while.

## Act 4: The stored record (`StssTurnEnvelope`)

**Say:** "Every 10 minutes a small job stores the envelopes of turns that ended at least 15
minutes ago, so the slow platform logs have arrived. Here is the question I asked before the
session."

```kusto
StssTurnEnvelope
| where TurnId == "<seed-1 turn ID>"
| project TimeGenerated, TurnId, ConversationId, CallerOid, Outcome, RoutedTo, DurationMs,
          SpanCount, LlmCalls, TotalTokens, SecurityEventCount, CuratedAt, CuratorVersion,
          TruncatedColumns, PromptRedacted, Spans, ToolCalls, PlatformMetrics
```

Point out:
- `CuratedAt` is 15–25 minutes after `TimeGenerated` (the end of the turn);
- `TruncatedColumns` is empty, so the record is complete. A trimmed column would be named here,
  for example `Spans:120/500`;
- **retention**: this table keeps the record for 365 days, while the source tables behind
  Acts 2 and 3 keep only 30;
- `StssTurnEnvelope` keeps **one row per turn**. The raw table `StssTurnEnvelope_CL` can briefly
  hold a duplicate when two curator runs overlap.

Drill into one span list to show depth:

```kusto
StssTurnEnvelope
| where TurnId == "<seed-1 turn ID>"
| mv-expand s = Spans
| project Role = tostring(s.role), Name = tostring(s.name), Ms = todouble(s.durationMs),
          Success = tobool(s.success)
| top 10 by Ms
```

## Act 5: Security view (flagged turns and Sentinel)

**Say:** "The envelope is in the Sentinel workspace, so security analysts get it with no extra
integration. A hunting query lists every turn that went wrong."

1. Sentinel → **Hunting** → search for **STSS: conversation turns with security events, failures
   or blocked content** → **Run query** → **View results**. **Expected:** the blocked seed turn
   with `Outcome = blocked_input`, `SecurityEventCount ≥ 1`, its `SecurityEvents`, and the
   blocked prompt (redacted) in `PromptRedacted`.
2. Show the blocked turn's record (**Blocked** tab):

   ```kusto
   StssTurnEnvelope
   | where TurnId == "<seed-blocked turn ID>"
   | project TimeGenerated, CallerOid, ClientIp, Outcome, PromptRedacted, SecurityEvents,
             SpanCount, LlmCalls
   ```

   **Say:** "In the chatbot the user just saw an error. The prompt was stopped at intake: it
   never reached a model or a specialist (`LlmCalls` 0). We still have who sent it, from where,
   why it was blocked, and the redacted text."
3. If the kill switch demo ran in the last 30 days, show its in-app refusals as well:

   ```kusto
   StssTurnEnvelope
   | where TimeGenerated > ago(30d)
   | mv-expand e = SecurityEvents
   | where tostring(e.eventType) == "kill_switch_blocked"
   | project TimeGenerated, TurnId, Outcome, Role = tostring(e.role), Reason = tostring(e.reason)
   ```

**Honest caveat:** requests refused **before** a turn starts have no envelope. That covers
APIM's kill switch (503) and token validation (401), and the supervisor's gateway token and
user token checks (401/403) and rate limit (429). APIM's own request records still log them.

## Act 6: Questions the envelope answers

Start with the conversation, then pick one or two of the others depending on the audience.

1. In the chatbot, click the **seed chat** in the sidebar to show its two messages. Then, in the
   **Questions** tab:

   ```kusto
   // The whole conversation, in order: the same chat as in the sidebar
   StssTurnEnvelope
   | where ConversationId == "<seed chat's conversation ID>"
   | order by StartedAt asc
   | project StartedAt, TurnId, Outcome, RoutedTo, DurationMs, TotalTokens, PromptRedacted, AnswerRedacted
   ```

   **Say:** "One chat in the sidebar is one conversation ID. Every message in it is a stored
   audit record."

2. Other questions:

   ```kusto
   // Usage and cost: turns, tokens and latency per user per day
   StssTurnEnvelope
   | where TimeGenerated > ago(30d)
   | summarize Turns = count(), Tokens = sum(TotalTokens), AvgMs = avg(DurationMs)
       by CallerOid, bin(TimeGenerated, 1d)
   ```

   ```kusto
   // Reliability: turns that did not complete normally
   StssTurnEnvelope
   | where TimeGenerated > ago(7d) and Outcome != "completed"
   | summarize Turns = count() by Outcome, bin(TimeGenerated, 1d)
   ```

   ```kusto
   // Tools: calls and failures per MCP tool
   StssTurnEnvelope
   | where TimeGenerated > ago(7d)
   | mv-expand t = ToolCalls
   | summarize Calls = count(), Failed = countif(tobool(t.success) == false) by Tool = tostring(t.tool)
   ```

**Say:** "These are single queries over one table. Without the envelope, each would mean
joining application, container and platform tables by hand, and only for the last 30 days."

## Act 7 (optional): The curator

For a technical audience. Terminal:

```bash
# Its schedule, image and settings
az containerapp job show \
    -n caj-stsspilot-turn-curator \
    -g rg-stss-architecture-design \
    --query "{image:properties.template.containers[0].image, cron:properties.configuration.scheduleTriggerConfig.cronExpression}"

# Its recent executions
az containerapp job execution list \
    -n caj-stsspilot-turn-curator \
    -g rg-stss-architecture-design \
    --query "sort_by([], &properties.startTime)[-5:].{name:name, status:properties.status, start:properties.startTime}" \
    -o table
```

Its log line per run, in Log Analytics:

```kusto
ContainerAppConsoleLogs_CL
| where TimeGenerated > ago(2h) and Log_s has "stss.turn_curator"
| project TimeGenerated, Log_s
| order by TimeGenerated desc
```

**Expected:** `Window <start> .. <end>: N new envelope(s), M trimmed`,
`Uploaded N envelope(s) to StssTurnEnvelope_CL`,
`Rated turns: N envelope(s) attached, M missing, P still pending` and, with Phoenix on (dev),
`Rated turns: N rating(s) copied to Phoenix, M without a trace, P pending, F failed`.

A dry run shows what the next run would store, and uploads nothing:

```bash
export LOG_ANALYTICS_WORKSPACE_ID=$WS
python backend/audit_envelope/curator/curator.py --dry-run | head -c 2000; echo
```

Key points:
- **Idempotent.** Each run covers the last 2 hours and skips turns already stored, so missed or
  failed runs are caught up.
- **Single definition.** The curator runs the same workspace function (`StssTurnEnvelopes`)
  that we ran by hand in Act 3.
- **Least privilege.** The job's own managed identity has read access to the workspace,
  publish access to one data collection rule, write access to the feedback store's
  `feedback` table and container, read access to the one Key Vault secret holding the Phoenix
  API key (to copy ratings to Phoenix, when Phoenix is on), and pull access to its image.

> **Note: rated answers keep their envelope.** When a user rates an answer 👍 / 👎, the
> supervisor's feedback store keeps the rating with the user, the redacted question and answer
> and the agent steps. On its first run once both the rating and the turn's envelope exist,
> the curator also copies the envelope to `<user object ID>/<turn ID>.trace.json` in the `feedback` container of
> `ststsspilotstate`, so the trace of a rated turn outlives the envelope's 365-day retention.
> Not part of this demo; to show it, rate the Act 1 answer, and after Act 4 (envelope stored)
> wait for the next curator run (every 10 minutes), then open the container in the portal (Storage browser → Blob containers → `feedback`). Fields:
> [Answer ratings](../../README.md#answer-ratings).

## Clean-up and record

- If 25 minutes or more have passed since Act 1, close the loop by showing the live turn stored:

  ```kusto
  StssTurnEnvelope
  | where TurnId == "<live turn ID>"
  | project TimeGenerated, CuratedAt, Outcome, RoutedTo, SpanCount, TotalTokens
  ```

- Nothing needs releasing. The demo writes only ordinary turns. To exclude them from reports,
  filter out the demo account's `CallerOid` for the demo's time window.
- Delete the demo chats from the chatbot's sidebar if the demo account is used for other work.
  This removes them from the conversation history only; their envelopes stay, as audit records
  should.
- If the blocked prompt raised a Sentinel incident, close it as *Benign Positive – demo*.
- Record the run in [`test-plan.md`](../../test-plan.md#phase-8-unified-audit-envelope). The
  README says no Phase 8 run against the asynchronous deployment is recorded yet, so this demo
  provides evidence for it. Record:

  | Turn | `TurnId` | Outcome | `RoutedTo` | `SpanCount` | `TotalTokens` | Turn end → `CuratedAt` | `TruncatedColumns` |
  | --- | --- | --- | --- | --- | --- | --- | --- |
  | `seed-1` | | | | | | | |
  | `seed-blocked` | | | | | | | |
  | `live` | | | | | | | |

## If something goes wrong

| Symptom | Do |
| --- | --- |
| *Find my turns* does not list the question just asked | Ingestion takes 1–3 min: run it again. Check the object ID passed to `StssRecentTurns` is the chatbot account's, not the operator's. `StssRecentTurns("")` shows everyone's turns |
| `StssRecentTurns` fails: unknown function | Not applied yet. Paste the body of `turn_recent.kql` instead, preceded by `let caller_oid = "<oid>"; let lookback = 3h;` |
| *Find my turns* shows the turn but `Prompt` is empty | The `Task from …` log has not been ingested yet, or was logged without `prompt_redacted`. Pick the turn by `StartedAt` instead |
| Can't tell which row is the live turn | Use DevTools: the `X-Turn-Id` request header of `POST …/a2a/tasks` is the turn ID |
| The chatbot shows `Request failed: 503` | A kill is engaged. `make kill-switch-status`, find out why, and release it only if it is left over from a demo |
| The chatbot shows `Request failed: 401` or asks to sign in again | Sign in again |
| The chatbot shows "You do not have access to the STSS assistant yet …" (403) | The account is in no agent user group or environment group (APIM's platform access gate), or was added after its token was issued. Add it in `infra/env/dev/people/agent-users/` (`make access-plan`, `make access-apply`), then sign in again |
| `StssTurnTimeline` returns nothing | Ingestion is still running (1–3 min): run it again. After 5 min, check the turn records: `AppTraces \| where Properties.event_category == "turn" and Properties.turn_id == "<id>"` |
| The timeline or `Spans` shows only the supervisor | A specialist runs a stale image without the turn hooks. Show a seed turn instead, and after the demo run `make acr-build rollout` |
| Seed turns not in `StssTurnEnvelope` after 25 min | Check the curator executions (Pre-flight). If they failed, see the README [troubleshooting](../../backend/audit_envelope/README.md#troubleshooting). In the meantime, show the seed turn with `StssTurnEnvelopes(ago(2h), now()) \| where TurnId == "<id>"`: it is the same record, without `CuratedAt` |
| A turn shows `Outcome = incomplete` | The inbox worker never logged `turn_completed` (task store write failed, message dead-lettered, worker down). `StssTurnTimeline("<id>")` shows the worker's errors. You can use it in the demo as an example of an honest record |
| `RoutedTo` is only `hr` | The router (an LLM) chose one specialist. Fine for the demo. Use a question that clearly needs the web, or show `seed-1` if it routed to both |
| The blocked prompt was answered | Content Safety did not flag it. Show `seed-blocked` only if it is `blocked_input`. Otherwise skip step 2 of Act 5 and show the hunting query's other rows |
| Hunting query shows no rows | The seed turns are not stored yet, or the time range is too short. Set the range to 24 h. If necessary, run the query from Act 5 step 2 in Logs instead |
| `EdgeRequests` is empty | Known gap: Front Door access logs are not flowing into the workspace yet. Say so. The column is part of the schema and fills once they do |
| `curator.py --dry-run` fails with `KeyError` or an auth error | `LOG_ANALYTICS_WORKSPACE_ID` is unset or the operator lacks Log Analytics Reader. Skip it: the execution list and the log line make the same point |
| The chatbot is down or unusable | Switch to the [terminal fallback](#appendix-terminal-fallback): same acts, with readable turn IDs |

## Appendix: terminal fallback

Use this when the chatbot is unavailable, or to make seed turns from a script. The `turn` helper
sends its own readable `X-Turn-Id` (for example `demo-1117-1330-live`), so you don't need *Find
my turns*: use those IDs directly in the queries. The calling account must be in an agent user
group (`infra/env/dev/people/agent-users/`) or an environment group, which APIM's platform
access gate admits (otherwise **403** "You do not have access …"), and needs `python3` and
`curl` on the PATH.

Paste this setup once:

```bash
export APIM=https://apim-stsspilot.azure-api.net
export TOKEN=$(az account get-access-token \
    --resource api://stss-pilot-agents \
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

Seed turns (seed 1 and 2 share `$CONV`, so Act 6 shows them as one conversation):

```bash
turn "$RUN-seed-1" "What is our PTO policy, and what are the latest remote-work trends in the news?"
turn "$RUN-seed-2" "What is the company annual leave policy?"
turn "$RUN-seed-blocked" "<the blocked prompt from rehearsal>"   # expect POST -> 400
```

The live turn for Act 1:

```bash
turn "$RUN-live" "What is our PTO policy, and what are the latest remote-work trends in the news?"
```

**Expected:** `x-turn-id: demo-…-live`, `POST -> 202`, then the answer. Then use
`$RUN-seed-1`, `$RUN-seed-blocked`, `$RUN-live` and `$RUN-conv` (with `$RUN` expanded) in place
of the IDs from *Find my turns*. To list them all: `StssTurnEnvelope | where TurnId startswith
"<your $RUN>"`.

| Symptom | Do |
| --- | --- |
| `turn` returns 401 | The token lasts about an hour. Run the `export TOKEN=...` line again; keep `RUN` and `CONV` unchanged |
| `turn` returns 403 "You do not have access …" | The account is in no agent user group or environment group. See [Prerequisites](#prerequisites) |
| `turn` returns 503 with `X-STSS-Kill-Switch: engaged` | A kill is engaged. `make kill-switch-status`, find out why, and release it only if it is left over from a demo |
| `X-Turn-Id` comes back different from the one sent | The ID failed APIM's pattern (`^[A-Za-z0-9._:-]{1,64}$`) and was replaced. Use the returned one, and shorten `$RUN` |
