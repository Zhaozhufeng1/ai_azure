# Unified Audit Envelope

The pipeline produces **one audit record per conversation turn**. A turn is one user prompt and its
answer. Each record holds everything the platform recorded for that turn: the agent trace, application
logs and metrics, and infrastructure logs and metrics. Records are stored in the Log Analytics table
`StssTurnEnvelope_CL`, which Sentinel can query directly.

The implementation lives in two places:

- **This directory:** the curator, the schema and scripts. Tests live with the other backend tests in
  [`backend/tests/audit_envelope/`](../tests/audit_envelope/).
- **[`infra/modules/audit_envelope/`](../../infra/modules/audit_envelope/):** the Terraform module and the
  KQL it deploys, called from `infra/main.tf` as `module "audit_envelope"`.

It also hooks into shared code (see [Hooks in shared code](#hooks-in-shared-code)).

**Status: deployed** on 2026-11-01 (Terraform module, curator image, hooks in all four
services). Phase 8 passed 11/11 end to end, including a real turn's envelope stored by the
curator. It is a **batch** pipeline, not a stream: an envelope is stored 15–25 minutes after
its turn ends; `StssTurnTimeline` and `StssTurnEnvelopes` read the source tables live in the
meantime.

Since then, user requests are asynchronous: the supervisor's `POST /a2a/tasks` answers `202`
and its inbox worker answers later from Service Bus. A turn therefore **starts in the POST and
ends in the inbox worker** (a deferred turn), and its duration covers the queue and the
processing. The KQL and the curator did not need to change (see
[Deferred turns](#deferred-turns-asynchronous-requests)).

## Contents

- [Data flow](#data-flow)
- [How a turn is identified](#how-a-turn-is-identified)
- [What a turn's envelope contains](#what-a-turns-envelope-contains)
- [Envelope columns](#envelope-columns)
- [The curator](#the-curator)
- [Layout](#layout)
- [Hooks in shared code](#hooks-in-shared-code)
- [Testing](#testing)
- [Deploy](#deploy)
- [Query](#query)
- [Operations](#operations)
- [Troubleshooting](#troubleshooting)
- [Verification so far](#verification-so-far)
- [Design notes and limits](#design-notes-and-limits)
- [Mapping to the audit design session agenda](#mapping-to-the-audit-design-session-agenda)

## Data flow

```text
 EMIT TIME (live, per request)
 ─────────────────────────────
 SPA (api.ts)          X-Turn-Id = client task_id (UUID per message), X-Conversation-Id (per
   │                   chat); then polls GET /a2a/tasks/{id} (no turn headers, own traces)
   ▼
 Front Door + WAF      /supervisor/* -> APIM (access log: AzureDiagnostics FrontDoorAccessLog)
   │
   ▼
 APIM agent.xml        kill switch; validate-jwt; X-Turn-Id kept if ^[A-Za-z0-9._:-]{1,64}$
   │                   else a new GUID; bad X-Conversation-Id blanked; client baggage dropped;
   │                   App Insights logs both headers (request record = GatewayCalls)
   ▼
 supervisor POST       start_turn(): turn/conversation IDs as OTel baggage; logs turn_started;
 (agent_app)           kill switch, input moderation, queue the task -> Turn.deferred = True,
   │                   202 with X-Turn-Id (errors before queuing: turn_completed here)
   │ traceparent + baggage in the message's application properties
   ▼
 Service Bus ═════▶ supervisor InboxWorker (supervisor-inbox): attached(context) -> same trace
   │                  and turn IDs; route, fan out, aggregate, moderate, store the result,
   │                  then record_turn_completed() logs turn_completed {outcome, duration_ms}
   │   └─▶ APIM /openai/*  (llm.chat / llm.embed spans with token counts)
   │   └─▶ APIM /content-safety, /keyvault, /tables (outbound facades)
   ▼
 Service Bus ═════▶ hr / research AgentWorker: attached(context) -> same trace, same turn IDs
                      │
                      ▼
                    APIM /mcp ─▶ MCP POST /tools/call (tool_<name> spans)
                      ─▶ APIM /search, /foundry, /keyvault, /blob ─▶ AI Search, Bing, Key Vault, Blob

 Every service: TurnSpanProcessor (spans), TurnLogFilter (logs; console "[turn=<id> trace=<id>]")
   │
   ▼
 Log Analytics workspace (source tables, 30-day retention)
   AppRequests · AppDependencies · AppTraces · AppExceptions     exact: OperationId = trace ID
   ContainerAppConsoleLogs_CL                                    exact: [turn=<id> ...] tag
   ContainerAppSystemLogs_CL · AzureDiagnostics · AzureMetrics   window: turn ±1 min
   │
 STORE TIME (batch: every 10 min, 15 min behind)
 ───────────────────────────────────────────────
   ▼
 StssTurnEnvelopes(start, end)   workspace function = kql/turn_envelopes.kql
   │
   ▼
 curator job caj-stsspilot-turn-curator (Container Apps job, cron */10 * * * *)
   window [now-15m-120m, now-15m)  ->  leftanti join: drop TurnIds already stored
   -> trim columns to 30 KB (TruncatedColumns)  ->  add CuratedAt, CuratorVersion
   │ Logs Ingestion API (managed identity id-stsspilot-turn-curator)
   ▼
 DCE dce-stsspilot-audit ─▶ DCR dcr-stsspilot-turn-envelope (stream Custom-StssTurnEnvelope_CL)
   │
   ▼
 StssTurnEnvelope_CL (90 days interactive, 365 total)
   ├─ StssTurnEnvelope      latest curation per TurnId (dedup view, + PhoenixTraceUrl)
   └─ Sentinel hunting query "STSS: conversation turns with security events, failures or ..."
   │
 RATED TURNS (same curator run, after the upload)
 ───────────────────────────────────────────────
   ▼
 feedback table (trace_status = pending) ─▶ stored envelope ─▶ feedback/<oid>/<turn>.trace.json
   │                                        (feedback_traces.py; row complete / missing)
   ▼  phoenix_status = pending, when PHOENIX_URL and PHOENIX_API_KEY are set
 Phoenix POST /v1/trace_annotations  user_feedback on the turn's trace (phoenix_feedback.py)

 StssTurnTimeline(turn_id)   live drill-down straight from the source tables (no curator lag)
 StssRecentTurns(caller_oid) live list of recent turns with their prompts: find a turn ID
```

The supervisor's reply path (specialist → Service Bus reply session → supervisor) is part of
the same trace, and so is the hop from the POST to the inbox worker. The supervisor's own
`/openai` calls (routing and aggregation) use its managed identity; their spans carry the turn
IDs like every other span.

## How a turn is identified

| Step | Where | What happens |
| --- | --- | --- |
| 1 | [`frontend/src/api.ts`](../../frontend/src/api.ts) | Each message gets a new `task_id` (`crypto.randomUUID()`), sent as both the body's `task_id` (ignored by the server) and `X-Turn-Id`. `X-Conversation-Id` is the chat's ID (generated on the first message, then reused while the chat is open). Other clients may send neither. The polls that follow carry neither header and are not part of the turn's trace. |
| 2 | [`agent.xml`](../../infra/modules/apim/policies/agent.xml) | After the kill switch and `validate-jwt`: `X-Turn-Id` is kept when it matches `^[A-Za-z0-9._:-]{1,64}$`, otherwise replaced with a new GUID; a malformed `X-Conversation-Id` is replaced with an empty value; a client `baggage` header is deleted. APIM's App Insights diagnostic logs both headers on the backend request (`headers_to_log` in [`apim/main.tf`](../../infra/modules/apim/main.tf)). |
| 3 | `agent_app` `POST /a2a/tasks` | After the gateway token, user token and rate limit checks, `start_turn()` validates the IDs again (same pattern; generates a UUID if needed), binds them as baggage (`stss.turn_id`, `stss.conversation_id`) and logs `turn_started`. An internal call inside a turn joins it instead of starting a new one. |
| 4 | everywhere | Baggage travels with the W3C trace context over HTTP and in Service Bus application properties (also from the POST to the supervisor's inbox worker). Spans get `turn.id` / `conversation.id`; logs get `turn_id` / `conversation_id` / `trace_id`; console lines get `[turn=<id> trace=<id>]`. |
| 5 | `agent_app` / `task_intake.InboxWorker` | If the POST fails before the task is queued (kill switch, input moderation, intake error), `start_turn()` logs `turn_completed` when the POST ends. Once the task is queued, the POST sets `Turn.deferred = True` and returns `202`; `start_turn()` then logs nothing more, and the inbox worker logs `turn_completed` (`record_turn_completed()`) after storing the task's result, possibly on another replica. `X-Turn-Id` is on the `202` and on error responses (HTTPException). |

Both turn records are `AppTraces` rows from logger `stss.turn` with `event_category = "turn"`,
`event_type`, `turn_id`, `conversation_id`, `caller_oid`, `client_ip`, `agent` (and `outcome`,
`duration_ms` on the second). `task_id` is on the worker's `turn_completed` only: the server's
task ID (the one the SPA polls). The curator builds one envelope per `turn_completed`.

Outcome:

| Outcome | Set by | When |
| --- | --- | --- |
| `completed` | inbox worker | Answer stored (including the supervisor's fallback and "no access" answers when no specialist answered) |
| `blocked_input` | POST | The prompt failed Content Safety (400); nothing queued |
| `censored_output` | inbox worker | The answer failed Content Safety and was replaced |
| `killed` | POST or inbox worker | Refused by the kill switch inside the agent: `a2a_tasks` (503, nothing queued), or in the inbox worker (`agent_worker` check, or a `KillSwitchEngaged` raised by the handler; the task is stored `failed` with "This assistant is temporarily unavailable ..."). A global or `agent supervisor` kill also closes the supervisor's `/tables` facade: the store write fails, no `turn_completed` is logged, and the turn shows as `incomplete` (only route kills such as `*:supervisor` end as `killed` here) |
| `error` | POST or inbox worker | POST: any other exception or HTTP error before queuing, including an intake failure (503). Worker: the handler failed, the task expired in the queue (`TASK_MAX_AGE_SECONDS`) or its sealed token was rejected |
| `incomplete` | KQL | `turn_started` but no `turn_completed` within 10 minutes |

Requests refused **before** the turn starts have no envelope: APIM's kill switch and
`validate-jwt` (401), the supervisor's gateway token or token checks (401/403) and its rate
limit (429). APIM's own request record still has them. The SPA's polls never start a turn.

### Deferred turns (asynchronous requests)

A queued request's two turn records come from different places: `turn_started` from the POST,
`turn_completed` from the inbox worker (`record_turn_completed()` in
[`turn_context.py`](../shared/stss_shared/turn_context.py), called by
[`task_intake.InboxWorker`](../shared/stss_shared/task_intake.py) after the task store write).
What that means for the envelope:

- **Same trace, same IDs.** The worker continues the POST's trace from the message's
  application properties and takes the turn and conversation IDs from the task payload (else
  from the baggage), so `TraceId` (`take_any(OperationId)` over both records) and the exact
  correlation are unchanged. `PromptRedacted` comes from the POST's "Task from ..." log,
  `AnswerRedacted` from the worker's "Task <id> answered" log; both match the KQL's
  `Message startswith "Task "` rule.
- **Duration.** `StartedAt` is the POST's `turn_started`, `EndedAt` the worker's
  `turn_completed`. `DurationMs` is measured by the worker from the task's `accepted_at` (wall
  clock, set at intake after the token exchange and sealing) to the stored result: queue wait
  plus processing, without the POST's own checks, and subject to clock differences between
  replicas. `EndedAt - StartedAt` is the whole turn.
- **`TaskId`** is the server's task ID from the worker's record (unique; it was the
  client-chosen body `task_id` before). Turns that end in the POST have none.
- **The KQL's 10-minute `lookback`** ("longer than any turn") still holds: the worker answers a
  task older than `TASK_MAX_AGE_SECONDS` (240 s) as an `error` without running it, and the
  supervisor waits about 2 minutes for specialist replies, so a deferred turn normally ends
  within about 7 minutes. `TASK_RESULT_TIMEOUT_SECONDS` (600 s, when a poll reports a pending
  task as timed out) matches the lookback. If `TASK_MAX_AGE_SECONDS` or the fan-out wait is
  raised so a turn can exceed 10 minutes, raise `lookback` in `turn_envelopes.kql` too, or such
  turns are stored `incomplete` and their late `turn_completed` is dropped.
- **New causes of `incomplete`**: the worker cannot store the result (the task store or its
  APIM `/tables` facade refuses or fails, for example during a global or `agent supervisor`
  kill: `turn_completed` is logged only after the write); the answer's moderation raises
  (Content Safety unreachable) and the message is dead-lettered without a result; the message
  expires (5-minute TTL) or is dead-lettered after 3 deliveries; the inbox worker is not
  running.
- **Wider windows.** Window-correlated columns (`PlatformLogs`, `PlatformMetrics`,
  `EdgeRequests`) cover the queue time too, so concurrent turns share more rows. `EdgeRequests`
  (Front Door rows for `/supervisor/` from the turn's client IP) now includes the SPA's polls,
  which can fill its 10 entries.
- **More gateway calls.** The agents' and MCP's calls to Key Vault, Content Safety, the task
  store, MCP, AI Search, Blob and Foundry now go through APIM outbound facades in the same
  trace, so they appear in `GatewayCalls` (role `apim-*`, cap 50) and `Spans`. The polls are
  separate traces and are not in the envelope.

The curator needed no change: it still builds one envelope per `turn_completed` in its window.

## What a turn's envelope contains

| Asked for | Envelope columns | Source | Correlation |
|---|---|---|---|
| Agent trace | `Spans` (every span, every service, with attributes), `Agents`, `RoutedTo`, `ToolCalls`, `GatewayCalls`, `LlmCalls`, token counts, `SpanCount`/`FailedSpanCount` | AppRequests, AppDependencies (APIM, supervisor, specialists, MCP, `/openai`) | **exact**: trace ID |
| Application logs | `AppLogs`, `SecurityEvents`, `Exceptions`, `PromptRedacted`/`AnswerRedacted`, `ContainerLogs` | AppTraces, AppExceptions, ContainerAppConsoleLogs_CL | **exact**: trace ID, `[turn=…]` tag |
| Application metrics | `TotalTokens`, `PromptTokens`, `CompletionTokens`, `LlmCalls`, `DurationMs`, per-span `durationMs` | span attributes | **exact** |
| Infra logs | `PlatformLogs` (container system events, Key Vault, AI Search, OpenAI, Service Bus), `EdgeRequests` (Front Door) | ContainerAppSystemLogs_CL, AzureDiagnostics | **window**: the resources the turn used, during the turn ±1 min |
| Infra metrics | `PlatformMetrics` (per-app CPU/memory/replicas/restarts, APIM, Service Bus, OpenAI, Search, Key Vault) | AzureMetrics | **window**: 1-minute bins overlapping the turn |

Plus the turn's identity and outcome: `TurnId`, `ConversationId`, `TraceId`, `CallerOid` (from the
validated token), `ClientIp`, `StartedAt`/`EndedAt`, and `Outcome` (`completed`, `blocked_input`,
`censored_output`, `killed`, `error`, or `incomplete`). The full field list is in
[`schema/envelope.schema.json`](schema/envelope.schema.json).

**Exact correlation** means the row carries the turn's trace ID or turn ID. **Window correlation**
means the row comes from a resource the turn used, during the turn. Platform logs and metrics carry
no request IDs, so concurrent turns share those rows, and the envelope keeps them in separate,
clearly named columns. App metrics (AppMetrics) are deliberately not tagged with the turn ID, because
it would be an unbounded metric dimension. Per-turn numbers come from the spans instead.

## Envelope columns

`StssTurnEnvelope_CL`, in table order. Types are the Log Analytics column types
(`local.envelope_columns` in [`main.tf`](../../infra/modules/audit_envelope/main.tf)); the
same columns, in the same order, are produced by `turn_envelopes.kql` plus the curator, and
described in [`envelope.schema.json`](schema/envelope.schema.json) (test 8.3 keeps the KQL,
the Terraform list, the schema and the curator's list columns identical; the DCR stream is
generated from the same Terraform list). Lists keep at most the item count shown, in time order.

| Column | Type | Content and source |
| --- | --- | --- |
| `TimeGenerated` | datetime | When the turn ended (= `EndedAt`) |
| `SchemaVersion` | string | `1.0` |
| `TurnId` | string | `X-Turn-Id` (validated or generated by APIM, else by the agent); `turn_id` of the turn records |
| `ConversationId` | string | `X-Conversation-Id`; empty when the client sent none or a malformed one |
| `TraceId` | string | W3C trace ID: `OperationId` of the turn records and of every span and log of the turn |
| `TaskId` | string | `task_id` of the turn records: the server's task ID, on the inbox worker's `turn_completed` (the ID the SPA polls); empty for turns that ended in the POST |
| `CallerOid` | string | Entra object ID of the user, from the validated token |
| `ClientIp` | string | First `X-Forwarded-For` hop |
| `EntryAgent` | string | Agent that served the turn (`supervisor`) |
| `StartedAt`, `EndedAt` | datetime | `turn_started` (POST) / `turn_completed` (inbox worker, or the POST if it failed before queuing) times; for an incomplete turn `EndedAt` = start + 10 min |
| `DurationMs` | real | `duration_ms` of `turn_completed`: measured by the inbox worker from the task's acceptance to its stored result (queue plus processing), or by the POST for turns that ended there; `EndedAt - StartedAt` when absent |
| `Outcome` | string | See [the outcomes](#how-a-turn-is-identified) |
| `Agents` | dynamic | App Insights roles in the trace (`stss-pilot.supervisor`, `stss-pilot.specialist-hr`, `stss-pilot.specialist-research`, `stss-pilot.mcp-server`) |
| `RoutedTo` | string | `targets` attribute of the `supervisor.route` span, e.g. `hr,research` |
| `LlmCalls` | int | Count of `llm.chat` and `llm.embed` spans |
| `PromptTokens`, `CompletionTokens` | long | Sum of `llm.tokens.prompt` / `llm.tokens.completion` over `llm.chat` spans |
| `TotalTokens` | long | Sum of `llm.tokens.total` over chat and embedding spans |
| `SpanCount`, `FailedSpanCount` | int | Spans in the trace; spans with `Success == false` |
| `SecurityEventCount` | int | Length of `SecurityEvents` (so at most 50) |
| `ExceptionCount` | int | Length of `Exceptions` (at most 50) |
| `PromptRedacted` | string | `prompt_redacted` of the entry agent's "Task from ..." log (POST) |
| `AnswerRedacted` | string | `answer_redacted` of the inbox worker's "Task ... answered" log (the replacement text if the answer was censored; for a failed task the internal error, redacted, not the text the user sees) |
| `ToolCalls` | dynamic (50) | `tool_*` spans: `time`, `tool`, `durationMs`, `success`, `resultCount` |
| `GatewayCalls` | dynamic (50) | APIM request records (role `apim-*`) in the trace: `/supervisor`, `/openai` and the outbound facades (`out-keyvault`, `out-mcp`, ...): `time`, `name`, `durationMs`, `resultCode`, `apimRequestId`, `api` |
| `Spans` | dynamic (500) | Every span of the trace (AppRequests, AppDependencies): `time`, `kind`, `role`, `name`, `spanId`, `parentId`, `durationMs`, `success`, `resultCode`, `target`, `attributes` |
| `AppLogs` | dynamic (300) | AppTraces of the trace: `time`, `role`, `severity`, `message`, `properties` (code location and the turn IDs removed) |
| `SecurityEvents` | dynamic (50) | AppTraces with `event_category = security` (content safety, delegation, authorization, `kill_switch_blocked`, ...): `time`, `role`, `eventType`, `reason`, `severity` |
| `Exceptions` | dynamic (50) | AppExceptions of the trace: `time`, `role`, `type`, `message`, `problemId` |
| `ContainerLogs` | dynamic (300) | ContainerAppConsoleLogs_CL lines tagged `[turn=<TurnId> ...]`: `time`, `app`, `revision`, `replica`, `stream`, `log` |
| `Replicas` | dynamic | Container replicas (`ContainerGroupName_s`) that logged for the turn |
| `PlatformLogs` | dynamic (200) | Window: ContainerAppSystemLogs_CL of the apps in the trace, and AzureDiagnostics from Key Vault, AI Search, Azure OpenAI and Service Bus: `time`, `source`, `resource`, `operation`, `result`, `detail`, `correlationId` |
| `PlatformMetrics` | dynamic (200) | Window: AzureMetrics (1-minute bins overlapping the turn) of the apps in the trace, APIM, Service Bus, Azure OpenAI, AI Search, Key Vault, summarized per resource and metric: `maximum`, `average`, `total`, `bins` |
| `EdgeRequests` | dynamic (10) | Window: Front Door access log entries for `/supervisor/` from the turn's `ClientIp` (the POST and the SPA's polls): `time`, `uri`, `status`, `trackingReference`, `wafAction` |
| `CuratedAt` | datetime | When the curator ran (added by the curator) |
| `CuratorVersion` | string | `CURATOR_VERSION` in `curator.py`, currently `1.1` (added by the curator) |
| `TruncatedColumns` | dynamic | Columns the curator trimmed, as `Column:kept/total` (text columns by name); empty when complete |

## The curator

[`curator/curator.py`](curator/curator.py) runs as the Container Apps job
`caj-stsspilot-turn-curator` (cron `*/10 * * * *` UTC, one replica, 0.25 vCPU / 0.5 GiB, 600 s
timeout, 1 retry), with its own user-assigned identity `id-stsspilot-turn-curator`. Each run:

1. **Window.** `end = now - LAG_MINUTES` (15), `start = end - CATCHUP_MINUTES` (120): the turns
   that **ended** between 2 h 15 min and 15 min ago. The lag lets platform logs and metrics
   arrive; the 2-hour span lets a run catch up after missed or failed runs.
2. **Query.** `StssTurnEnvelopes(start, end)` with a `leftanti` join on `TurnId` against
   `StssTurnEnvelope_CL` rows whose `TimeGenerated` is within `[start - 1h, end + 1h]`, so turns
   already stored are skipped. Runs through the Log Analytics query API (`LogsQueryClient`,
   role Log Analytics Reader on the workspace); a partial result fails the run.
3. **Shape.** Dates to ISO 8601, list columns returned as JSON text parsed back into lists,
   `CuratedAt` and `CuratorVersion` added.
4. **Trim.** Any list column whose JSON exceeds 30,000 bytes (Log Analytics truncates values
   above 32 KB) keeps its longest prefix that fits, and is recorded in `TruncatedColumns` as
   `Column:kept/total`. `PromptRedacted` / `AnswerRedacted` are cut at 30,000 bytes the same way.
5. **Upload.** Logs Ingestion API (`LogsIngestionClient`, which splits batches under the 1 MB
   request limit) to the data collection endpoint `dce-stsspilot-audit`, rule
   `dcr-stsspilot-turn-envelope`, stream `Custom-StssTurnEnvelope_CL` (role Monitoring Metrics
   Publisher on the rule). The rule's transform is `source` (no change).
6. **Rated turns** ([`curator/feedback_traces.py`](curator/feedback_traces.py)). The answer
   ratings in the feedback store's `feedback` table with `trace_status = pending` (see
   [Answer ratings](../../README.md#answer-ratings) for its fields) get their turn's stored envelope:
   `StssTurnEnvelope_CL | where TurnId in (…) | summarize arg_max(CuratedAt, *) by TurnId,
   CallerOid`, matched on turn ID **and** user (a client can reuse a turn ID). Each one found is
   written to `<oid>/<turn>.trace.json` in the `feedback` container and its row set to
   `complete` (`trace_blob`, `trace_at`); a row whose turn started more than a day ago with no
   envelope is set to `missing`; the rest stay pending for the next run. The envelope is copied
   as stored (trimmed columns stay trimmed, see `TruncatedColumns`), so the trace outlives the
   envelope's own retention. Roles: Storage Table Data Contributor on the `feedback` table and
   Storage Blob Data Contributor on the `feedback` container, nothing else in the account. A
   failure here fails the run (exit 1) after the envelopes are uploaded; the next run retries.
   It also stores the envelope's `TraceId` on the row (`trace_id`), for the next step.
7. **Ratings to the eval platform** ([`curator/phoenix_feedback.py`](curator/phoenix_feedback.py),
   only when `PHOENIX_URL` and `PHOENIX_API_KEY` are set, see
   [Agent evals](../eval/README.md)). Rows with `phoenix_status = pending` (set by every rating
   change) and `trace_status = complete` get the trace annotation `user_feedback` on their
   turn's trace in Phoenix: label `up` / `down` / `none`, score 1 / 0 / none, annotator `HUMAN`,
   one per user (identifier: `user:` plus the first 16 hex characters of the SHA-256 of the
   user's object ID, never the ID itself), through `POST /v1/trace_annotations?sync=true`. Upserted, so a changed rating replaces the earlier one. The row is
   then `synced` (`phoenix_at`, `phoenix_trace_url`); if Phoenix still has no such trace a
   day after the turn (the agents were not exporting yet), `missing`; otherwise it stays
   pending. Uses Phoenix's REST API with a system API key, read from Key Vault
   (`phoenix-ingest-key`, role Key Vault Secrets User on that secret only). A failure fails
   the run (exit 1); the next run retries.

It logs one line per run, `Window <start> .. <end>: N new envelope(s), M trimmed`, then
`Uploaded N envelope(s) to StssTurnEnvelope_CL` (nothing is uploaded when there is nothing new),
then `Rated turns: N envelope(s) attached, M missing, P still pending`, then (step 7)
`Rated turns: N rating(s) copied to Phoenix, M without a trace, P pending, F failed`.

| Environment variable | Default | Set by Terraform to |
| --- | --- | --- |
| `LOG_ANALYTICS_WORKSPACE_ID` | required | Workspace (customer) ID |
| `LOGS_INGESTION_ENDPOINT` | required (not for `--dry-run`) | The DCE's logs ingestion endpoint |
| `DCR_IMMUTABLE_ID` | required (not for `--dry-run`) | The DCR's immutable ID |
| `DCR_STREAM_NAME` | `Custom-StssTurnEnvelope_CL` | same |
| `ENVELOPE_FUNCTION` | `StssTurnEnvelopes` | not set |
| `LAG_MINUTES` | `15` | `curator_lag_minutes` |
| `CATCHUP_MINUTES` | `120` | `curator_catchup_minutes` |
| `AZURE_CLIENT_ID` | none | The job identity's client ID (`DefaultAzureCredential`) |
| `FEEDBACK_TABLE_ENDPOINT` | none (steps 6 and 7 skipped) | The state account's table endpoint |
| `FEEDBACK_BLOB_ENDPOINT` | required with the above | The state account's blob endpoint |
| `FEEDBACK_TABLE` | `feedback` | same |
| `FEEDBACK_CONTAINER` | `feedback` | same |
| `PHOENIX_URL` | none (step 7 skipped) | Phoenix's internal URL (its API), when `phoenix_export_enabled` |
| `PHOENIX_PUBLIC_URL` | `PHOENIX_URL` | What people open (Front Door): the base of `phoenix_trace_url` on rating rows |
| `PHOENIX_API_KEY` | none (step 7 skipped; also while it is the placeholder `not-set`) | The Key Vault secret `phoenix-ingest-key` (a Container Apps secret reference) |

Options: `--dry-run` prints the envelopes as JSON lines and uploads nothing (steps 6 and 7 are
skipped too); `--start` and
`--end` (ISO 8601, both required together) replace the window, for backfill. The Logs Ingestion
API rejects `TimeGenerated` values more than 2 days old, so backfill is limited to that.

The image ([`curator/Dockerfile`](curator/Dockerfile)): `python:3.11-slim`, the packages of
[`requirements.txt`](curator/requirements.txt) (`azure-identity`, `azure-monitor-query`,
`azure-monitor-ingestion`, and for step 6 `azure-data-tables`, `azure-storage-blob`),
`curator.py`, `feedback_traces.py` and `phoenix_feedback.py`, run as `nobody`. It is built from this folder only,
as `audit/turn-curator` in `crstsspilot`: by CD (`deploy.yml` with `agents`, which also points
the job at the commit's tag) or by hand (`make acr-build`, then `make rollout` points the job at
the new tag). Terraform creates the job with `crstsspilot.azurecr.io/audit/turn-curator:latest`
and then ignores its image, so an apply never resets what was deployed.

## Layout

| Path | What |
|---|---|
| [`infra/modules/audit_envelope/`](../../infra/modules/audit_envelope/) | Custom table, data collection endpoint and rule, the four workspace functions, a Sentinel hunting query, the curator job and its identity and roles, and per-container-app metrics plus OpenAI `RequestResponse` diagnostic settings |
| [`…/audit_envelope/kql/turn_envelopes.kql`](../../infra/modules/audit_envelope/kql/turn_envelopes.kql) | `StssTurnEnvelopes(start, end)`: assembles envelopes from the source tables. This is the single definition: the curator runs it, and people can too |
| [`…/audit_envelope/kql/turn_timeline.kql`](../../infra/modules/audit_envelope/kql/turn_timeline.kql) | `StssTurnTimeline(turn_id, lookback = 1d)`: a live, time-ordered drill-down for one turn (requests, dependencies, logs, exceptions, console lines), with no curator lag; each row has `PhoenixTraceUrl` |
| [`…/audit_envelope/kql/turn_recent.kql`](../../infra/modules/audit_envelope/kql/turn_recent.kql) | `StssRecentTurns(caller_oid, lookback = 3h)`: recent turns, newest first, each with its redacted prompt, outcome, trace ID and link to the trace in Phoenix (`PhoenixTraceUrl`), live from the source tables; finds a turn ID by what was asked (the chatbot does not show it). `caller_oid = ""` lists every caller |
| [`…/audit_envelope/kql/turn_envelope_latest.kql`](../../infra/modules/audit_envelope/kql/turn_envelope_latest.kql) | `StssTurnEnvelope`: the stored envelopes, one per turn (latest curation), plus `PhoenixTraceUrl` |
| [`curator/`](curator/) | The curator job (Python, Dockerfile): window → query → trim to the column size limit → Logs Ingestion API (`curator.py`); then the rated turns' envelopes copied to the feedback store (`feedback_traces.py`), and the ratings to Phoenix (`phoenix_feedback.py`) |
| [`schema/envelope.schema.json`](schema/envelope.schema.json) | Envelope schema for consumers |
| [`scripts/run_kql.py`](scripts/run_kql.py) | Runs the envelope KQL file (not the deployed function) against a workspace with `az monitor log-analytics query`: `--workspace <customer id>` (required), `--hours` (default 24), `--synthetic` derives turns from the supervisor's "Task ..." logs (turn ID = trace ID), `--full` prints whole envelopes instead of a summary with list lengths. Check 8.5 uses it (`--hours 48 --synthetic`) |
| [`backend/tests/audit_envelope/`](../tests/audit_envelope/) | Pytest files for turn context, the curator and schema consistency, next to the other backend tests. Run by `scripts/test.sh` Phase 8 |

## Hooks in shared code

| File | What |
|---|---|
| [`backend/shared/stss_shared/turn_context.py`](../shared/stss_shared/turn_context.py) | Turn IDs as OTel baggage; `TurnSpanProcessor` stamps `turn.id`/`conversation.id` on every span, `TurnLogFilter` stamps logs and console lines, `start_turn()` logs `turn_started` and, unless the turn is `deferred`, `turn_completed` with outcome and duration; `record_turn_completed()` logs `turn_completed` for a deferred turn |
| [`backend/shared/stss_shared/telemetry.py`](../shared/stss_shared/telemetry.py) | Registers the span processor and log filter; console format `[turn=<id> trace=<id>]` |
| [`backend/shared/stss_shared/agent_app.py`](../shared/stss_shared/agent_app.py) | `POST /a2a/tasks` (supervisor only, `accept_tasks=True`) starts the turn from `X-Turn-Id`/`X-Conversation-Id` (after the gateway, token and rate limit checks), sets the outcome when it fails before queuing (`blocked_input`, `killed` for kill switch refusals, `error`), marks the turn `deferred` once the task is queued, and returns `X-Turn-Id`, also on `HTTPException` error responses (`_turn_id_on_errors`) |
| [`backend/shared/stss_shared/task_intake.py`](../shared/stss_shared/task_intake.py) | `submit_task()` puts the turn and conversation IDs, `accepted_at` and the client IP in the queued task; `InboxWorker` sets the final outcome (`completed`, `censored_output`, `killed`, `error`) and calls `record_turn_completed()` after storing the result |
| [`backend/shared/stss_shared/message_bus.py`](../shared/stss_shared/message_bus.py) | `AgentWorker._process` attaches the extracted context, so the turn's baggage reaches the worker's logs and child spans (specialists and the supervisor's inbox worker) |
| [`frontend/src/api.ts`](../../frontend/src/api.ts) | The SPA sends `X-Conversation-Id` and `X-Turn-Id` (its per-message task ID) on the POST; polls carry neither |
| [`infra/modules/apim/policies/agent.xml`](../../infra/modules/apim/policies/agent.xml) | Validates or generates `X-Turn-Id`, blanks a malformed `X-Conversation-Id`, drops client `baggage` |
| [`infra/modules/apim/main.tf`](../../infra/modules/apim/main.tf) | APIM's App Insights diagnostic logs both headers |
| [`infra/main.tf`](../../infra/main.tf) | `module "audit_envelope"` |

## Testing

All checks are Phase 8 of [`scripts/test.sh`](../../scripts/test.sh) (`./scripts/test.sh phase8`),
documented with results in [`test-plan.md`](../../test-plan.md#phase-8-unified-audit-envelope):

| Check | What |
|---|---|
| 8.1–8.2 | Ruff lint and format of `backend/audit_envelope` and its tests; `terraform fmt -check` of the module |
| 8.3 | Curator (8 tests: window, query skips stored turns, record shaping, list and text trimming, dry run, upload, nothing to upload), its rated-turns step (7 tests: envelope copied per turn and user, pending / complete / missing, invalid IDs skipped) and schema consistency (3 tests) |
| 8.4 | Turn context hooks (26 tests: IDs on spans and logs, baggage across Service Bus, turn events with outcome, `X-Turn-Id` on the `202` and on errors; the deferred turn: no `turn_completed` at the `202`, the inbox worker logs it with outcome, caller, server task ID and duration, a worker failure is an `error` turn, a queue failure carries the turn ID) |
| 8.5 | `run_kql.py --hours 48 --synthetic` builds envelopes with spans from live data (needs only Log Analytics) |
| 8.6 | One real turn through APIM (`What is the PTO policy?`, fresh `X-Turn-Id` and `X-Conversation-Id`): expects `202` with the same `X-Turn-Id` back, then polls `GET /a2a/tasks/{id}` until the task is `completed`, so the turn has ended (the inbox worker logged `turn_completed`) before 8.7–8.9 and 8.11 look for it |
| 8.7–8.9 | That turn in Log Analytics: `turn_started` and `turn_completed`; `turn.id` on spans in the supervisor and a specialist, and `conversation.id`; console lines with `[turn=<id> ` |
| 8.10 | Table `StssTurnEnvelope_CL`, rule `dcr-stsspilot-turn-envelope`, job with a Schedule trigger whose latest run succeeded, and the four functions run |
| 8.11 | Opt-in (`AUDIT_ENVELOPE_WAIT=1`, waits up to 35 min): `StssTurnEnvelope` has that turn with its conversation ID and spans |

8.6–8.9 and 8.11 need `AGENT_TOKEN` (taken from `az account get-access-token --resource
api://stss-pilot-agents` when unset); 8.5 and 8.7–8.11 need the `log-analytics` CLI extension
and read access to `log-stsspilot`. Overrides: `APIM_URL`, `RESOURCE_GROUP`, `NAME_PREFIX`,
`LOG_ANALYTICS_WORKSPACE`. Locally, `pytest backend/tests/audit_envelope` runs all 55 tests
(curator 8, rated turns 7, ratings to Phoenix 11, schema consistency 3, turn context 26). `test.sh`
8.3 runs the curator, rated-turn, Phoenix and schema files (29); 8.4 the turn context (26).

## Deploy

Run from the repo root. Order matters: the curator job needs its image in the registry, and
the service images need the kill switch's governance API (deployed together with this module).

```bash
# 1. Run the local phases.
for p in phase1 phase2 phase3 phase4 phase5 phase7 phase8; do ./scripts/test.sh $p; done

# 2. Infrastructure first: the new images need the kill switch's APIM governance API.
#    Review the plan: it contains whatever else is uncommitted in infra/.
make tf-plan                                    # plan for STAGE (default dev), saved
make tf-apply                                   # applies that saved plan
# or: bash scripts/tf-script.sh --init --foreground
#     init (new module) + unattended apply for TF_STAGE (default dev); log in
#     infra/tf-apply.log (works from any directory; --help for usage)

# 3. Build and roll out the four service images and the curator job, then the SPA
#    (together: the SPA must match the supervisor's asynchronous API).
#    acr-build also builds audit/turn-curator; rollout points the job at the new tag.
#    Terraform keeps the agents at one replica, so min-replicas is no longer needed.
make acr-build rollout deploy-frontend

# 4. Verify end to end (Phase 8). AUDIT_ENVELOPE_WAIT=1 also waits about 30 min for the stored record.
AUDIT_ENVELOPE_WAIT=1 ./scripts/test.sh phase8
```

Without `--foreground`, `tf-script.sh` returns at once and applies in the background
(`tail -f infra/tf-apply.log`). The module creates 20 resources: the table, DCE, DCR, four
functions, the hunting query, the curator identity and its five role assignments (six with the
Phoenix sync: Key Vault Secrets User on `phoenix-ingest-key`), the job, per-app metric
diagnostic settings for the container apps of `infra/agents.yaml` (the three agents and `mcp`),
and the Azure OpenAI `RequestResponse` diagnostic setting.

If the job's first scheduled run comes before the image is pushed, it fails to pull; and right
after the apply its first run may fail with `InsufficientAccessError` while the new role
assignments propagate (see [Troubleshooting](#troubleshooting)). Both heal on later runs: the
2-hour catch-up window covers the missed turns.

## Query

```kusto
// Stored envelopes (Sentinel or Log Analytics)
StssTurnEnvelope | where TimeGenerated > ago(1d) | project TimeGenerated, TurnId, CallerOid, Outcome, DurationMs, TotalTokens, RoutedTo

// One turn, live (the turn ID is the X-Turn-Id response header); older than a day: add a lookback
StssTurnTimeline("3f2a9c1e-…")
StssTurnTimeline("3f2a9c1e-…", 7d)

// Find a turn ID by its prompt: my recent turns (or "" for everyone), newest first
StssRecentTurns("<caller object ID>")
StssRecentTurns("", 1d)

// Everything for one conversation
StssTurnEnvelope | where ConversationId == "…" | order by StartedAt asc

// Ad hoc assembly for any window, before the curator has run
StssTurnEnvelopes(ago(2h), now())

// Turns that did not complete normally
StssTurnEnvelope | where TimeGenerated > ago(7d) and Outcome != "completed"
| summarize Turns = count() by Outcome, bin(TimeGenerated, 1d)

// Kill switch refusals inside turns
StssTurnEnvelope | where TimeGenerated > ago(7d)
| mv-expand e = SecurityEvents | where tostring(e.eventType) == "kill_switch_blocked"
| project TimeGenerated, TurnId, Outcome, Role = tostring(e.role), Reason = tostring(e.reason)

// Tokens per user per day
StssTurnEnvelope | where TimeGenerated > ago(30d)
| summarize Turns = count(), Tokens = sum(TotalTokens), AvgMs = avg(DurationMs) by CallerOid, bin(TimeGenerated, 1d)

// The slowest spans of one turn
StssTurnEnvelope | where TurnId == "…"
| mv-expand s = Spans | project Role = tostring(s.role), Name = tostring(s.name), Ms = todouble(s.durationMs), Success = tobool(s.success)
| top 10 by Ms

// Tool calls and their results
StssTurnEnvelope | where TimeGenerated > ago(1d)
| mv-expand t = ToolCalls | summarize Calls = count(), Failed = countif(tobool(t.success) == false) by Tool = tostring(t.tool)

// Envelopes that are not complete (trimmed columns)
StssTurnEnvelope | where array_length(TruncatedColumns) > 0 | project TimeGenerated, TurnId, TruncatedColumns

// Answer ratings (thumbs up / down) with the turn they rate. Ratings are logged when given,
// usually after the turn's envelope is stored, so join at query time, on the turn and the user
// (a client can reuse a turn ID). The kept copy, with the text and the trace: README "Answer ratings".
let ratings = AppTraces
    | where TimeGenerated > ago(30d)
    | where tostring(Properties.event_type) == "turn_feedback"
    | extend TurnId = tostring(Properties.turn_id), CallerOid = tostring(Properties.caller_oid),
             Rating = tostring(Properties.rating)
    | summarize arg_max(TimeGenerated, Rating) by TurnId, CallerOid;   // the latest ("none" = cleared)
ratings
| where Rating != "none"
| join kind=leftouter (StssTurnEnvelope | where TimeGenerated > ago(32d)) on TurnId, CallerOid
| project RatedAt = TimeGenerated, TurnId, Rating, Outcome, RoutedTo, DurationMs, CallerOid

// Share of thumbs-down per route, last 30 days
AppTraces
| where TimeGenerated > ago(30d)
| where tostring(Properties.event_type) == "turn_feedback"
| extend TurnId = tostring(Properties.turn_id), CallerOid = tostring(Properties.caller_oid),
         Rating = tostring(Properties.rating)
| summarize arg_max(TimeGenerated, Rating) by TurnId, CallerOid
| where Rating != "none"
| join kind=inner (StssTurnEnvelope | where TimeGenerated > ago(32d)) on TurnId, CallerOid
| summarize Up = countif(Rating == "up"), Down = countif(Rating == "down") by Route = tostring(RoutedTo)
| extend DownShare = round(100.0 * Down / (Up + Down), 1)

// Curator runs (its console lines)
ContainerAppConsoleLogs_CL | where TimeGenerated > ago(1d) and Log_s has "stss.turn_curator"
| project TimeGenerated, Log_s | order by TimeGenerated desc
```

Use `StssTurnEnvelope` (one row per turn), not the raw `StssTurnEnvelope_CL`, which can hold two
rows for a turn. The Sentinel hunting query *STSS: conversation turns with security events,
failures or blocked content* (Sentinel > Hunting) lists turns with security events, exceptions
or failed spans, or with outcome `blocked_input`, `censored_output`, `error` or `incomplete`.
`killed` is not in that list, but a turn refused by the kill switch in-app carries its
`kill_switch_blocked` event, so `SecurityEventCount > 0` includes it.

## Operations

All commands use the defaults `rg-stss-architecture-design` and prefix `stsspilot`.

```bash
# Run the curator now (outside its schedule), then list executions and their status
az containerapp job start -n caj-stsspilot-turn-curator -g rg-stss-architecture-design
az containerapp job execution list -n caj-stsspilot-turn-curator -g rg-stss-architecture-design \
    --query "sort_by([], &properties.startTime)[].{name:name, status:properties.status, start:properties.startTime}" -o table

# The job's settings (image, schedule, environment)
az containerapp job show -n caj-stsspilot-turn-curator -g rg-stss-architecture-design \
    --query "{image:properties.template.containers[0].image, cron:properties.configuration.scheduleTriggerConfig.cronExpression, env:properties.template.containers[0].env}"

# Preview what the next run would store, from a workstation (needs Log Analytics Reader)
export LOG_ANALYTICS_WORKSPACE_ID=$(az monitor log-analytics workspace show \
    -g rg-stss-architecture-design -n log-stsspilot --query customerId -o tsv)
python backend/audit_envelope/curator/curator.py --dry-run

# Backfill a window (at most 2 days back). Uploading from a workstation also needs
# LOGS_INGESTION_ENDPOINT, DCR_IMMUTABLE_ID (see the job's env above) and Monitoring Metrics
# Publisher on the DCR, which Terraform grants only to the job's identity.
python backend/audit_envelope/curator/curator.py --start 2026-11-01T00:00:00Z --end 2026-11-01T06:00:00Z

# Try a change to the envelope KQL before applying it
python backend/audit_envelope/scripts/run_kql.py --workspace "$LOG_ANALYTICS_WORKSPACE_ID" --hours 24
```

Running the curator locally needs `pip install -r backend/audit_envelope/curator/requirements.txt`.
Change the schedule, lag, window or retention with the module variables `curator_schedule`,
`curator_lag_minutes`, `curator_catchup_minutes`, `envelope_retention_days` and
`envelope_total_retention_days`. Adding a column means changing four places in step (the KQL
`project`, `local.envelope_columns`, the JSON Schema and, for lists, `LIST_COLUMNS` in the
curator); 8.3 fails until they agree. Bump `SchemaVersion` in the KQL when you do.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| A job execution fails with `InsufficientAccessError` on the query (seen on the first run after the 2026-11-01 deploy, 04:00 UTC) | The curator's Log Analytics Reader role had not propagated yet | None: later runs succeed (04:10 UTC onwards did) and the 2-hour window catches up. Expect it on a fresh deploy |
| Execution fails to start / image pull error | `audit/turn-curator` not pushed, or the job's identity has no AcrPull yet | `make acr-build rollout`; wait for role propagation |
| Upload fails with 403 | Monitoring Metrics Publisher on the DCR missing or not yet propagated (also when uploading from a workstation) | Check `curator_ingest`; wait, or use `--dry-run` locally |
| No envelope 25 minutes after a turn | The turn has no `turn_completed` yet (still queued or running, or it will appear as `incomplete` about 25 min after it started), the job is not running, or the turn never started (refused before the turn, see [above](#how-a-turn-is-identified)) | Check `AppTraces \| where Properties.event_category == "turn" and Properties.turn_id == "<id>"`, then the job executions; `StssTurnTimeline("<id>")` shows the live data |
| Turn has `turn_started` but no `turn_completed`, and the user got "The request took too long to complete" | The inbox worker did not finish the deferred turn: the task store write failed (it logs `turn_completed` only after it), the answer's moderation raised, the message expired or was dead-lettered, or the worker was down (see [Deferred turns](#deferred-turns-asynchronous-requests)) | `StssTurnTimeline("<id>")` for the worker's errors; dead-lettered messages in the `supervisor-inbox` subscription |
| `StssTurnTimeline` returns nothing for a turn older than a day | Default `lookback` is `1d` | Pass a longer one: `StssTurnTimeline("<id>", 7d)` |
| `Spans` empty, or only the supervisor's | Trace ID missing on the turn records, or the specialist ran a stale image without the hooks | Roll out current images (`make acr-build rollout`); check 8.8 |
| `ConversationId` empty | The client sent no or a malformed `X-Conversation-Id` (curl, scripts) | Expected; the SPA always sends one |
| `TruncatedColumns` not empty | A column exceeded 30 KB (very long turns) | The full detail is still in the source tables for 30 days: `StssTurnTimeline` or `TraceId` |
| `EdgeRequests` always empty | No Front Door access log rows in the workspace | Check the `ds-stsspilot-frontdoor` diagnostic setting and that requests come through Front Door |
| A turn appears twice in `StssTurnEnvelope_CL` | A run started before the previous run's rows were queryable | Query `StssTurnEnvelope` (latest per turn) |
| A rating's `phoenix_status` stays `pending` | The turn's envelope is not attached yet (`trace_status` still `pending`), or step 7 is skipped (`PHOENIX_URL` / `PHOENIX_API_KEY` not set: `phoenix_export_enabled` off) | Wait for the envelope (15–25 min after the turn); check the job's env and the line `rating(s) copied to Phoenix` |
| `phoenix_status = missing` | Phoenix never received the turn's trace (rated before the agents exported, or the export failed) | Expected for turns before `phoenix_export_enabled`; otherwise check the agents' `PHOENIX_API_KEY` secret |
| Backfill rejected | `TimeGenerated` older than 2 days | Not possible through Logs Ingestion; use `StssTurnEnvelopes(start, end)` while the source tables still hold the data |

## Verification so far

Results are recorded per check in [`test-plan.md`](../../test-plan.md#phase-8-unified-audit-envelope).
In short:

- Deployed 2026-11-01: `terraform apply` (17 resources in `module.audit_envelope`, plus in-place
  updates to the APIM agent policy and diagnostic) at about 03:5x UTC, `make acr-build`
  (including the curator) and `make rollout` by 04:10 UTC.
- Phase 8, 2026-11-01 ~04:13–04:43 UTC: **11 of 11 passed**, including 8.11: the curator
  stored the 8.6 turn's envelope, with its conversation ID and spans, in `StssTurnEnvelope_CL`.
- The curator's first scheduled run (04:00 UTC) failed with `InsufficientAccessError` (role
  propagation); every run from 04:10 UTC succeeded.
- Before deployment, 8.5 already built 16 envelopes from the live workspace, each with the full
  trace across APIM, the supervisor, the specialists and MCP, plus tokens, tool calls, app logs,
  platform logs and metrics.
- The envelope also diagnosed the 2026-11-01 kill switch incident: the failing turns'
  `StssTurnTimeline` showed MCP `/tools/call` answering 503 because the MCP server's kill switch
  failed closed (see [`backend/kill_switch/README.md`](../kill_switch/README.md#troubleshooting)).
- `pytest backend/tests` passes with both features in place (432 tests at deployment; 464 on
  2026-11-11, after the asynchronous intake, with 37 in `backend/tests/audit_envelope`).
- The deferred turn (POST `202`, `turn_completed` from the inbox worker) is covered by the local
  tests so far: `scripts/test.sh` was updated for it on 2026-11-11 (8.6 expects `202` and polls
  for the answer), but `test-plan.md` records no Phase 8 run against the new deployment yet.

## Design notes and limits

- **Lag:** an envelope is written 15–25 min after its turn ends. The 15 min lets platform logs and
  metrics arrive, and the job runs every 10 min. The audit agenda agreed that lag is acceptable.
  `StssTurnTimeline` and `StssTurnEnvelopes` give immediate access from the source tables.
- **Catch-up and duplicates:** each run covers 2 h and skips turns already stored, so missed runs are
  caught up. A turn can be written twice if a run starts before the previous run's rows are
  queryable, and `StssTurnEnvelope` keeps the latest. For backfill, run
  `curator.py --start … --end …` (Logs Ingestion accepts data at most 2 days old).
- **Size:** each list column is capped in the KQL (`Spans` 500, `AppLogs` and `ContainerLogs`
  300, `PlatformLogs` and `PlatformMetrics` 200, `ToolCalls`, `GatewayCalls`, `SecurityEvents`
  and `Exceptions` 50, `EdgeRequests` 10) and trimmed by the curator to 30 KB, under Log
  Analytics' 32 KB value limit. Trimmed columns are listed in `TruncatedColumns`, so an envelope
  never silently claims to be complete. The KQL caps are not recorded there; the counts
  (`SpanCount`, ...) are computed before the cap, except `SecurityEventCount` and
  `ExceptionCount`, which are list lengths. A 46-span turn is about 19 KB of spans.
- **Incomplete turns:** a turn with `turn_started` but no `turn_completed` after 10 min (crashed
  replica, timeout, a deferred turn the inbox worker never finished; a queued task is dropped
  after 240 s and the supervisor waits about 2 minutes for replies) is stored with
  `Outcome = incomplete` and `EndedAt` = start + 10 min, by the first run whose window covers
  that time (about 25 minutes after the start). If a `turn_completed` arrives later, it is not
  stored: the turn is already in the table.
- **Batch, not streaming:** nothing is pushed per turn; the job runs every 10 minutes and
  writes whatever ended in its window. For alerting on the live signal, query the source
  tables (Sentinel rules on `AppTraces` already do).
- **APIM-level refusals:** a request stopped by APIM (kill switch, `validate-jwt`) or by the
  supervisor's gateway, token or rate limit checks never starts a turn, so it has no envelope.
- **Retention:** 90 days interactive, 365 total (`envelope_retention_days`,
  `envelope_total_retention_days`). The source tables keep the workspace's 30 days, so the envelope
  is the long-lived record.
- **Integrity:**
  - Turn IDs are correlation IDs, not identity. `CallerOid` always comes from the validated token.
  - APIM does not reject malformed IDs: it replaces a malformed `X-Turn-Id` with a new GUID,
    blanks a malformed `X-Conversation-Id`, and drops client `baggage`. A client can still
    choose any well-formed ID, including one already used; `TraceId` and `StartedAt` tell
    such turns apart, and `StssTurnEnvelope` keeps one row per `TurnId`.
  - A client can still send its own `traceparent`, and APIM continues it. Reusing one across requests
    would merge traces. Turn events and spans carry `turn.id` as well, so this is detectable. Stripping
    `traceparent` at Front Door would prevent it (not done here).
- **Privacy:** prompts and answers appear only in redacted form, the same as the existing
  conversation logs. Span attributes include `caller.groups` (group object IDs), as today.
- **Gaps in the platform's own logs:**
  - The APIM Consumption tier exports no GatewayLogs; APIM's App Insights records cover it instead.
  - No Front Door access logs were present in the workspace, so `EdgeRequests` stays empty until
    they flow.
  - Azure OpenAI `RequestResponse` logs carry no trace ID, so they are window-correlated.

## Mapping to the audit design session agenda

| Agenda topic | Answer in this implementation |
|---|---|
| 1. What is an envelope | One per **conversation turn**, a level above spans and below the session. Lag is allowed |
| 2. Auditable touchpoints | APIM (inbound, `/openai` and the outbound facades), supervisor (POST and inbox worker), Service Bus, specialists, MCP tools, `/openai`, Content Safety, Key Vault, AI Search, the task store, containers, Front Door |
| 3. Event model | `turn_started` and `turn_completed` events, plus [`schema/envelope.schema.json`](schema/envelope.schema.json) (common fields plus per-category lists) |
| 4. Envelope writers | Emit time: `stss_shared` (shared SDK) and the APIM policy. Store time: the central curator job |
| 5. Governance fields | Caller from the token; turn and conversation IDs from APIM-validated headers; outcome from the entry agent (its POST, or its inbox worker for queued requests). Manifest fields are not yet included |
| 6. Consumers | Sentinel (same workspace, hunting query); the schema for others (for example Purview) |
| 7. Correlation | `conversation_id` → `turn_id` → `trace_id` → span. Carried by W3C trace context plus baggage over HTTP and Service Bus |
| 8. Native logs | The envelope is the curated record; native tables remain the diagnostic detail, reachable through `TraceId` or `StssTurnTimeline` |
| 9. Delivery and storage | Logs Ingestion API → `StssTurnEnvelope_CL`; job retry, 2 h catch-up, dedup view |
| 10. Gateway Control Manifest | Partly: the kill switch now has an agent manifest ([`agent_manifest.json`](../kill_switch/stss_kill_switch/data/agent_manifest.json), `schema_version` 0.1), but the envelope does not record it yet. Next: `ManifestVersion` and `PolicyVersion` (for example the kill switch state version in force) columns, envelope schema version 1.1 |
