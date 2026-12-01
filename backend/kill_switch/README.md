# Kill switch (Mode 1)

Agent / Route / Model / Global containment for the STSS Pilot, as described in the SAE reference
architecture and `docs/SAE_AI_Incident_Containment_and_Kill_Switch_Design_Updated.docx`, scoped
to the December deliverable (`docs/Proposed Kill Switch Agenda.docx`): **Mode 1 only**, with
the agent, model and tool decisions of each step (choke points 1–3) enforced inline.

The kill switch package and CLI live in this directory. Two parts sit with their kind:
- its Terraform module, in [`infra/modules/kill_switch/`](../../infra/modules/kill_switch), used
  by `module "kill_switch"` in `infra/main.tf`;
- its tests, in [`backend/tests/kill_switch/`](../tests/kill_switch).

Its hooks in shared code are part of the codebase (see [Where it is wired in](#where-it-is-wired-in)).

**Status: deployed** on 2026-11-01 (`terraform apply` of `module "kill_switch"`, then
`make acr-build rollout`). The first run after deployment found the MCP server failing closed;
it was fixed on 2026-11-02 (see [Troubleshooting](#troubleshooting)). Phase 7 (128 local tests)
passes, and Phase 6 passes end to end with the kill switch enforcing.

Since then, user requests are asynchronous (Service Bus in front of every agent, including the
supervisor) and every outbound HTTP call of the agents and MCP goes through APIM. That added
two kinds of choke point: the supervisor's inbox worker (`agent_worker`, agent `supervisor`) and
the APIM outbound facades (`apim.outbound`). Both are in the agent manifest (2026-11-24): the
facades are listed and can be killed as `*:<facade>` (see [Agent manifest](#agent-manifest)).

**Automatic containment** (2026-11-17): Sentinel can engage one kill (`route *:web_search`)
through a playbook and a Container Apps job, after an approver answers an approval email (see
[Automatic containment](#automatic-containment)). In dev it is turned on in
`infra/env/dev/stage.tfvars` (`kill_switch_automation_enabled = true`, one approver); the Sentinel
automation rule exists once that is applied. The Outlook connection for the approval emails is
authorized. No automatic kill has been drilled in Azure yet.

## Contents

- [How it works](#how-it-works)
- [State document](#state-document)
- [Refresh, staleness and fail modes](#refresh-staleness-and-fail-modes)
- [Scopes](#scopes)
- [Enforcement points](#enforcement-points)
- [What a kill looks like to the user](#what-a-kill-looks-like-to-the-user)
- [Agent manifest](#agent-manifest)
- [Where it is wired in](#where-it-is-wired-in)
- [Deploy](#deploy)
- [Operating it](#operating-it)
- [Drills](#drills)
- [Automatic containment](#automatic-containment)
- [Telemetry and detection](#telemetry-and-detection)
- [Configuration](#configuration)
- [Layout](#layout)
- [Tests](#tests)
- [Troubleshooting](#troubleshooting)
- [Limitations and open items](#limitations-and-open-items)

## How it works

Control plane: where the state lives and who reads it.

```
 operator (az login)
 python -m stss_kill_switch engage agent hr --reason ... --incident INC...
        │  1. ARM GET   namedValues/kill-switch-state     -> state + ETag
        │  2. ARM PATCH value (base64), If-Match: <ETag>   412 -> re-read, retry (3x)
        ▼
 ┌─ APIM apim-stsspilot: the Mode 1 inline policy enforcement point ───────────────────┐
 │ named value  kill-switch-state      base64 JSON {version, updated_at, kills[]},    │
 │                                     resolved in the policy on every request        │
 │ named value  kill-switch-agent-ids  "<MI client ID>=<agent_id>;..."                │
 │ fragment     stss-kill-switch        killed -> 503, X-STSS-Kill-Switch: engaged,     │
 │                                     Retry-After: 300, trace "Kill switch blocked"  │
 │   included by /supervisor/*  global + agent supervisor, before validate-jwt        │
 │               /openai/*      global + model (from the path) before validate-jwt,   │
 │                              calling agent (token azp/appid) after it              │
 │               outbound facades (/content-safety, /keyvault, /tables, /blob,        │
 │               /search, /foundry, /mcp): global + route *:<facade> before           │
 │               validate-jwt, calling agent (token azp/appid) after it               │
 │ API          GET /governance/kill-switch  validate-jwt (agents API), platform      │
 │                                           access gate; no kill switch fragment:    │
 │                                           always readable                          │
 │              GET /governance/agents       the agent registry (infra/agents.yaml)   │
 │                                           with each agent's status from the state  │
 │                                           (same gate)                              │
 └─────────────────────────────────────────┬──────────────────────────────────────────┘
                                           │ polled at most once per 5 s per replica, with
                                           │ its managed identity token for
                                           │ api://stss-pilot-agents/.default
       ┌───────────────────────┬───────────┴───────────┬───────────────────────┐
       ▼                       ▼                       ▼                       ▼
  supervisor              hr specialist           research specialist     MCP server
  AGENT_ROLE=supervisor   AGENT_ROLE=hr           AGENT_ROLE=research     AGENT_ROLE=mcp
  a2a_tasks,              agent_worker,           agent_worker,           mcp.tools_call,
  agent_worker (inbox),   aoai_client,            aoai_client,            mcp.web_search
  fan_out, general,       mcp_client              mcp_client
  aoai_client
  (KillSwitch.Read,       (KillSwitch.Read,       (KillSwitch.Read,       (KillSwitch.Read)
   Agent)                  Agent)                  Agent)

 Also read, with no AGENT_ROLE (only global and model kills match them): the memory job
 caj-<prefix>-memory-builder and the doc-ingest Function (aoai_client; Agent role); and the
 kill-switch job caj-<prefix>-kill-switch, whose `verify` reads it (KillSwitch.Read).
```

The bottom row is the app roles each managed identity holds on the agents app
(`api://stss-pilot-agents`, `infra/modules/identity`). Every agent and MCP hold `KillSwitch.Read`
(not optional: they fail closed without the state); an agent holds `Agent` only if its `calls`
in `infra/agents.yaml` list `openai` (all three do). The agents app does not require assignment
(Entra ID Free), so anyone in the tenant can get a token for it; the governance API's platform
access gate (`stss-platform-access`) is what admits a managed identity, and only with an app role
other than `User`. `Agent` also opens `/openai`; `KillSwitch.Read` does not.

Data plane: one user request and every point that can refuse it (`[point]`, then what it checks).

```
 SPA ─▶ Front Door ─▶ APIM /supervisor/*  [apim.agent_facade]    global, agent supervisor
   │ then validate-jwt, gateway token, X-Turn-Id   (POST /a2a/tasks and every poll GET)
   ▼
 supervisor POST /a2a/tasks  [a2a_tasks]                        global, agent supervisor
   │ after the gateway token, user token and rate limit; before input moderation and queuing
   │ (killed: 503, nothing queued)
   ├─ Content Safety, Key Vault (seal), task store  ─▶ APIM facades  [apim.outbound]
   ▼ Service Bus topic, subscription supervisor-inbox -> 202 to the SPA
 supervisor InboxWorker (AgentWorker._process)  [agent_worker]  agent supervisor,
   │ after the stale check, before opening the token           route gateway:<this>
   │ (killed: task failed, "temporarily unavailable", if APIM /tables still admits it)
   ├─ route: AoaiClient.chat  [aoai_client]                     agent supervisor, model
   │    └─▶ APIM /openai/*  [apim.aoai]                         global, model, calling agent
   ├─ routed to general  [general]                              agent supervisor,
   │    (the supervisor answers itself; no Service Bus hop)     route supervisor:general
   ├─ fan_out, per target  [fan_out]                            agent <target>,
   │                                                            route supervisor:<target>
   ▼ Service Bus topic (task message: trace context + baggage)
 hr / research AgentWorker._process  [agent_worker]             agent <this>,
   │ after the stale check, before authorization                route <task.source>:<this>
   ├─ Key Vault (open the sealed token) ─▶ APIM /keyvault  [apim.outbound]
   ├─ McpClient.call_tool  [mcp_client]                         agent <this>, route <this>:<tool>
   │    └─▶ APIM /mcp/*  [apim.outbound]                        global, route *:mcp
   │         └─▶ MCP POST /tools/call  [mcp.tools_call]         agent mcp, route *:<tool>
   │              ├─▶ APIM /search, /blob, /keyvault, /content-safety  [apim.outbound]
   │              └─▶ web_search tool  [mcp.web_search]         model gpt-4.1-mini
   │                   └─▶ APIM /foundry/*  [apim.outbound]
   ├─ AoaiClient.chat  [aoai_client]                            agent <this>, model
   │    └─▶ APIM /openai/*  [apim.aoai]                         global, model, calling agent
   ▼ reply over Service Bus
 supervisor aggregation: AoaiClient.chat  [aoai_client]         agent supervisor, model
   │    └─▶ APIM /openai/*  [apim.aoai]                         global, model, calling agent
   ▼ answer moderated (APIM /content-safety), stored (APIM /tables), polled by the SPA

 every APIM facade  [apim.outbound]   global, route *:<facade> (before validate-jwt);
                                      calling agent from the token's azp/appid (after it)
```

A global kill matches at every point. Each in-process check is a call to
`stss_kill_switch.enforce()` / `enforce_http()` against the replica's cached state. The APIM
points read the named value on every request, so they apply a change before the services do
(up to `KILL_SWITCH_REFRESH_SECONDS` later).

- **One source of truth**: the APIM named value `kill-switch-state`. APIM resolves it inside
  the policy on every request, so the gateway enforces a change as soon as ARM has applied it
  (`verify` measures this). The services read the same document through
  `GET /governance/kill-switch` and cache it for `KILL_SWITCH_REFRESH_SECONDS` (default 5 s).
  That cache is the longest a replica keeps serving after a kill.
- **Fail closed**: if a service cannot read the state for `KILL_SWITCH_MAX_STALE_SECONDS`
  (default 60 s), or has never read it, it behaves as if a global kill were engaged (see
  [Refresh, staleness and fail modes](#refresh-staleness-and-fail-modes)). If APIM cannot
  decode the named value, the fragment's expression throws and APIM answers every request that
  includes it, and the governance API, with an error. Losing the control is treated as a kill.
- **Narrowest effective scope**: kill one route before an agent, and one agent before a model.
  Use global only for systemic conditions. The CLI requires `--confirm-global`.
- **Prove it**: `verify` measures how long the state took to propagate and probes APIM. The
  services log which state version each replica enforces (`kill_switch_state_changed`).
  Everything they refuse is logged as `kill_switch_blocked`.

## State document

One small JSON document ([`state.py`](stss_kill_switch/state.py)), stored base64-encoded in the
named value (base64 avoids XML escaping in the policy):

```json
{
  "version": 7,
  "updated_at": "2026-11-02T10:15:00+00:00",
  "kills": [
    {"scope": "agent", "target": "hr", "reason": "HR answers leaking restricted docs",
     "incident_id": "INC0012345", "engaged_by": "ops@contoso.com",
     "engaged_at": "2026-11-02T10:15:00+00:00"}
  ]
}
```

| Field | Rule |
| --- | --- |
| `version` | Incremented by every engage, release and release-all. Replicas log each new version they see; `verify` waits for it. Terraform creates version 0 with no kills. |
| `updated_at` | Time of the last change (UTC, ISO 8601). |
| `kills[].scope` / `target` | One of the [scopes](#scopes). Names match `[A-Za-z0-9._-]+`; a route is `<source>:<target>`, either side may be `*`; global's target is always `*`. Engaging a scope/target that is already engaged replaces that entry (new reason, incident, time). |
| `kills[].reason` | Free text, truncated to 200 characters. Never shown to users. |
| `kills[].incident_id` | `--incident`; the only kill detail a user-facing 503 carries (in-app only). |
| `kills[].engaged_by` | UPN (else `unique_name`, else `oid`) from the operator's ARM token; `$USER` for the file store. |
| `kills[].engaged_at` | Set by the CLI when engaging. |

The encoded state must fit the APIM named value limit of 4096 characters; the CLI refuses a
change that would exceed it ("Release kills or shorten reasons").

## Refresh, staleness and fail modes

[`enforcer.py`](stss_kill_switch/enforcer.py) keeps one `KillSwitch` per process
(`get_kill_switch()`):

| Situation | Behaviour |
| --- | --- |
| `KILL_SWITCH_STATE_URL` empty | Disabled: nothing is ever killed; a warning is logged at start-up (local dev). |
| Within `KILL_SWITCH_REFRESH_SECONDS` of the last attempt | Cached state; no request. A failed read is not retried inside the interval either. |
| Read succeeds | New state cached. A new `version` logs `kill_switch_state_changed`; recovery after failures logs "Kill switch state readable again". |
| Read fails (HTTP error such as 401/403/500, 3 s timeout, token error, invalid document) | First failure logs "Kill switch state could not be read: ..."; the last good state is used while it is at most `KILL_SWITCH_MAX_STALE_SECONDS` old (counted from the last successful read). |
| Still failing after that, or never read since start | Fail closed: a synthetic global kill, reason "Kill switch state unavailable (fail closed)", `engaged_by` `kill-switch`. Every call at every point is refused and logged as `kill_switch_blocked`. |
| Same, with `KILL_SWITCH_FAIL_MODE=open` | Keeps the last good state (or nothing killed). Dev and break-glass only. |

Reads send `Cache-Control: no-cache`, and the governance API answers `Cache-Control: no-store`.
State URLs can also be `file:///path` (local dev and drills; a missing file is the empty state).

## Scopes

| Scope | Target | Stops |
| --- | --- | --- |
| `global` | `*` | Every governed call: user requests, LLM calls, delegations, tool calls. |
| `agent` | `supervisor`, `hr`, `research`, `mcp`, `phoenix` | The agent serving requests, receiving delegated work, calling models and calling tools. Other agents keep running. |
| `route` | `<source>:<target>` | One path. Delegation: `supervisor:hr`. Tool: `hr:ai_search`. Either side may be `*`: `*:web_search` stops the tool for every caller, and `supervisor:*` stops all delegation. `*:supervisor` stops the supervisor's inbox worker (queued user requests; the worker checks `gateway:supervisor`) but not the POST. `*:mcp` stops every call to the MCP server at APIM `/mcp`. The APIM outbound facades also check `*:<facade>` (`content-safety`, `keyvault`, `tables`, `feedback-blob`, `blob`, `search`, `foundry`, `mcp`), but the CLI accepts only `*:mcp` of those (see [Limitations](#limitations-and-open-items)). `*:*` is refused; use `global`. |
| `model` | deployment: `gpt-6-luna`, `gpt-5-mini`, `gpt-6-luna-eval`, `gpt-5-mini-eval`, `text-embedding-3-small`, `gpt-4.1-mini` | Every call to that model, by any agent. The agents' chat calls fall back from `gpt-6-luna` to `gpt-5-mini` (the manifest's `fallback`, in `AoaiClient.chat`), and Phoenix's from `gpt-6-luna-eval` to `gpt-5-mini-eval` (in APIM's `aoai` policy); the other models have no fallback (`fallback: null`). |

Matching rules are in [`stss_kill_switch/state.py`](stss_kill_switch/state.py)
(`KillState.find`): global first, then agent and model by equality; a killed route `s:t`
covers a call on `S:T` when `s` is `*` or `S`, and `t` is `*` or `T`. A call whose source is
unknown is checked as `*:<target>`, so only kills with source `*` cover it. APIM uses the same
rules in [`infra/modules/kill_switch/policies/kill_switch_fragment.xml`](../../infra/modules/kill_switch/policies/kill_switch_fragment.xml);
keep the two identical (`test_apim_policies.py` checks that the fragment knows the same
scopes and named values).

Targets are validated against the [agent manifest](#agent-manifest) when engaging: agent and
model targets must be listed, a route's source must be a listed agent (or `*`) and its target a
listed agent or tool (or `*`).

## Enforcement points

| Point | Where | Checks | When killed |
| --- | --- | --- | --- |
| `apim.agent_facade` | APIM `/supervisor/*` ([`agent.xml`](../../infra/modules/apim/policies/agent.xml)), before JWT validation (`ksAgent=supervisor`): the POST and every poll `GET /a2a/tasks/{id}` | global, agent `supervisor` | 503, `X-STSS-Kill-Switch: engaged`, `Retry-After: 300`, body `{"error": "Service disabled", "requestId": "..."}` |
| `apim.aoai` | APIM `/openai/*` ([`aoai.xml`](../../infra/modules/apim/policies/aoai.xml)): before JWT (global, model from `/deployments/<name>/`) and again after it and the `Agent` role check (calling agent: the token's `azp`/`appid` looked up in `kill-switch-agent-ids`) | global, model, agent | 503, same headers and body |
| `apim.outbound` | APIM outbound facades `/content-safety`, `/keyvault`, `/tables`, `/feedback-blob`, `/blob`, `/search`, `/foundry`, `/mcp` ([`passthrough.xml`](../../infra/modules/apim/policies/passthrough.xml), one API per facade in [`infra/apim_outbound.tf`](../../infra/apim_outbound.tf)): before JWT validation (global, route `*:<facade>`) and again after it and the caller allow-list (calling agent from `azp`/`appid`; the route is checked again too) | global, route `*:<facade>`, agent | 503, same headers and body as `apim.agent_facade`; the calling service gets an HTTP error from that backend (see below) |
| `a2a_tasks` | `agent_app` `POST /a2a/tasks` (the supervisor only, `accept_tasks=True`), after the gateway token, user token and rate limit checks, inside the conversation turn, before input moderation and queuing | global, agent (this) | 503 `{"detail": {"error": "kill_switch", "message": "This assistant is temporarily disabled. Please try again later.", "incident_id": "..."}}`, `X-STSS-Kill-Switch`, `Retry-After: 300`, `X-Turn-Id`; nothing is queued; turn outcome `killed` |
| `fan_out` | `WorkflowOrchestrator.fan_out`, per target, after the delegation policy, before publishing | agent (target), route `supervisor:<target>` | target reported as an error ("Disabled by kill switch (agent:hr, incident ...)"); nothing is published for it |
| `general` | Supervisor `_answer_general`, after routing to `general`, before its LLM call (point `supervisor.general`) | agent (this), route `supervisor:general` | "I can't answer general questions right now. I can still help with HR policy and research questions." (a `completed` task, no LLM call); HR and research questions are unaffected |
| `agent_worker` | `AgentWorker._process`, after the stale check, before authorization, in every worker: the specialists' and the supervisor's `InboxWorker` (subscription `supervisor-inbox`). Each worker has an explicit agent name (`AgentWorker(..., agent=...)`; the inbox worker is `supervisor`, not its subscription name), used for the kill switch, its task token key and the delegation check | agent (this), route `<task.source>:<this>` (`gateway:supervisor` for the inbox) | Specialist: error reply with outcome `killed`, message completed (not dead-lettered), `agent.tasks` outcome `killed`, span attribute `kill_switch.blocked`. Inbox worker: the task is stored `failed` with "This assistant is temporarily unavailable. Please try again later." (`KILLED_MESSAGE`), turn outcome `killed`; the handler is not run |
| `aoai_client` | `AoaiClient.chat` / `embed`, in every agent | agent (this), model (`chat_deployment` / `embedding_deployment`) | `KillSwitchEngaged` raised; no HTTP call is made |
| `mcp_client` | `McpClient.call_tool`, in the specialists | agent (this), route `<this>:<tool>` (`*:<tool>` when `AGENT_ROLE` is unset) | `KillSwitchEngaged` raised; no HTTP call is made |
| `mcp.tools_call` | MCP `POST /tools/call`, after user token validation and rate limit, before Content Safety | agent `mcp`, route `*:<tool>` | 503, same body as `a2a_tasks` (no turn header) |
| `mcp.web_search` | MCP `web_search` tool, before the Foundry agent runs | model (`WEB_SEARCH_AGENT_MODEL`, `gpt-4.1-mini`) | `KillSwitchEngaged` is not caught in `/tools/call`, so the caller gets HTTP 500 |

The in-process point names are prefixed with the agent in the manifest's `enforced_at` lists
(`hr.agent_worker`, `supervisor.fan_out`, ...); the `enforcement_point` field of
`kill_switch_blocked` carries the bare name. Each process knows its agent ID from `AGENT_ROLE`,
which Terraform sets on every container app (`each.key` for the three agents, `mcp` for the MCP
server); set it yourself locally. Without it the agent app falls back to its card name.

The `apim.outbound` route is always `*:<facade>`: APIM does not know the caller as a route
source, so only route kills with source `*` match there, and the CLI refuses a facade kill with
any other source (`supervisor:keyvault` would be enforced nowhere). The calling agent is looked up in
`kill-switch-agent-ids`, which holds the four managed identities (five with Phoenix's, when
`phoenix_enabled` and `phoenix_llm_enabled`): an agent kill therefore also
stops that identity's calls through the facades (for example `agent mcp` stops MCP's `/search`,
`/blob`, `/keyvault`, `/content-safety` and `/foundry` calls at APIM). `/mcp` is called with
the user's OBO token, whose `azp` is the shared agents app, not an agent identity, so at `/mcp`
only global and `*:mcp` apply; agent kills of the specialists are enforced before the call
(`mcp_client`) and `agent mcp` in MCP (`mcp.tools_call`). A refused facade call is a 503 from
that backend to the service, which handles it as it handles that backend failing: Key Vault
(sealing at intake) and the task store make the POST answer 503 ("I encountered an issue ...");
a Content Safety refusal raises in the supervisor (HTTP 500 on the POST); in a worker, Key Vault
refusals make the task unauthorized (error reply, dead-lettered).

A request already in progress is checked again at the next point it reaches. How far that
stops it depends on what the code around the point does with the refusal:

- The inbox worker turns a `KillSwitchEngaged` raised by the supervisor's handler into a
  `failed` task with `KILLED_MESSAGE` (outcome `killed`), like its own `agent_worker` check.
- **But the supervisor's handler catches LLM errors itself.** Its routing call falls back to
  `hr` on any exception, and its aggregation call falls back to returning the raw specialist
  answers ("Here are the results from the specialists: ..."). A model kill that takes effect
  after the inbox worker's check therefore does not fail the task: it completes with whatever
  it can do (turn outcome `completed`), and the refusals are in the logs
  (`kill_switch_blocked`) and in the turn's envelope (`SecurityEvents`). New requests are
  refused at `apim.agent_facade` / `a2a_tasks`.
- **A global or `agent supervisor` kill also closes the supervisor's own facades** (`/tables`,
  `/feedback-blob`, `/content-safety`, `/keyvault`), and APIM applies it before the replicas do. A task the inbox
  worker refuses then cannot be stored as `failed`: the write to `/tables` is refused, the
  message is not completed and Service Bus redelivers it until `max_delivery_count` (3) or the
  5-minute TTL ends it (a redelivery after the release is processed normally, or answered as
  expired once older than `TASK_MAX_AGE_SECONDS`). A task already running fails when its answer
  is moderated or stored. Unless a redelivery finishes it, the task stays `submitted` or
  `working` (a poll after the release reports it timed out once `TASK_RESULT_TIMEOUT_SECONDS`
  have passed) and the turn has no `turn_completed` (its envelope says `incomplete`). Users see `Request failed: 503` from APIM on their polls while
  the kill lasts. `KILLED_MESSAGE` is stored when the task store is still reachable, in
  practice for `route *:supervisor`, which APIM's `/tables` facade does not match.
- The specialists catch every exception in their handler and reply with `{"error": ...}`, so a
  killed tool or model there becomes a missing specialist result, never a crash. Such a task is
  counted in `agent.tasks` as `error`, not `killed`: only the `agent_worker` entry check records
  `killed`.

## What a kill looks like to the user

What the SPA shows (see [`frontend/README.md`](../../frontend/README.md#error-handling)), and
what the turn's [audit envelope](../audit_envelope/README.md) records:

| Kill | Refused at | User sees | Envelope |
| --- | --- | --- | --- |
| `global`, or `agent supervisor` | APIM, before the supervisor (the POST and every poll) | `**Error:** Request failed: 503` (APIM's body has no `detail`); a request already polling gets the same on its next poll | New requests: none, the request never reaches the supervisor, so no turn starts (APIM's own request record still shows the 503). Requests already queued or running: usually `incomplete` (see [Enforcement points](#enforcement-points)) |
| Supervisor fails closed (state unreadable) | `a2a_tasks` | `**Error:** This assistant is temporarily disabled. Please try again later.` | `Outcome = killed` |
| `route *:supervisor` | `agent_worker` in the inbox worker | `**Error:** This assistant is temporarily unavailable. Please try again later.` (the POST was accepted; the polled task is `failed`) | `Outcome = killed` |
| `route *:<facade>` (`*:content-safety`, `*:keyvault`, `*:tables`, `*:feedback-blob`, `*:blob`, `*:search`, `*:foundry`, `*:mcp`) | `apim.outbound` | Depends on the backend: `*:mcp` stops every tool call (the specialists reply with errors: a partial answer, or `**Error:** I encountered an issue ...` when none answered, the polled task `failed`); a supervisor facade fails the POST or the task | `completed` (partial) or `error` (none answered) with block events (MCP), or `error` / `incomplete` |
| `agent hr` / `route supervisor:hr` (or `research`) | `fan_out` (or `agent_worker`) | An answer from the other specialist that mentions the error, if the router chose both; otherwise `**Error:** I encountered an issue while processing your request. Please try again later.` (the polled task is `failed`) | `completed` (partial) or `error` (no specialist left), with the block events in `SecurityEvents` |
| `route supervisor:general` | `general` | General questions get "I can't answer general questions right now. ..."; HR and research questions are answered as usual | `completed`, `RoutedTo = general`, block events |
| `model gpt-6-luna` | `aoai_client` in each agent (and `apim.aoai`) | Nothing visible: every agent's chat call falls back to `gpt-5-mini`, the approved paired model (`llm.fallback` on the span) | `completed`, block events for `gpt-6-luna` |
| `model gpt-5-mini` alone | same | Nothing visible: only the fallback is gone | none unless `gpt-6-luna` is also unavailable |
| `model gpt-6-luna` and `model gpt-5-mini` | same | The router's LLM call is refused on both, so nothing is routed (fail closed): `**Error:** I encountered an issue ...` (the polled task is `failed`) | `error`, block events |
| `agent mcp`, `route *:<tool>`, `route hr:ai_search`, `model gpt-4.1-mini` | `mcp.tools_call`, `mcp_client`, `mcp.web_search` (and, for `agent mcp`, MCP's calls through `apim.outbound`) | The affected specialist replies with an error: a partial answer, or `**Error:** I encountered an issue ...` when no specialist answered (task `failed`) | `completed` (partial) or `error`, block events |

## Agent manifest

[`stss_kill_switch/data/agent_manifest.json`](stss_kill_switch/data/agent_manifest.json) is the
inventory the kill switch governs. Its JSON Schema
([`agent_manifest.schema.json`](stss_kill_switch/data/agent_manifest.schema.json)) is generated
from the Pydantic models in [`manifest.py`](stss_kill_switch/manifest.py). Each agent records:

`agent_id`, `display_name`, `description`, `owner`, `runtime`, `identity`, `sensitivity_tier`
(Public / Internal / Confidential / Restricted), `gateway_mode` (`mode1` / `mode2`),
`control_of_record`, `models`, `routes` (`route_id`, `kind` = `delegation` / `tool` / `direct`, where `direct` is the
agent's own answer path such as `supervisor:general`,
`description`, `enforced_at`), `enforced_at`, and `continuity` (what the business does while the
agent is killed). The top level also has `schema_version` (`0.1`), `system`, `control_of_record`,
and the `models` (`model_id`, `kind`, `used_by`, `fallback`, `enforced_at`), `tools`
(`tool_id`, `backend`, `sensitivity_tier`, `enforced_at`) and `facades` (`facade_id`, `backend`,
`callers`, `enforced_at`, `continuity`) lists. Unknown fields are rejected.

Current inventory:

| Agent | Runtime | Identity | Tier | Models | Routes | Continuity when killed |
| --- | --- | --- | --- | --- | --- | --- |
| `supervisor` | `ca-stsspilot-supervisor` | `id-stsspilot-supervisor` | Confidential | `gpt-6-luna`, `gpt-5-mini` (fallback) | `supervisor:hr`, `supervisor:research`, `supervisor:general` (direct) | Users get 503; HR questions go to the HR service desk |
| `hr` | `ca-stsspilot-hr` | `id-stsspilot-hr` | Confidential | `gpt-6-luna`, `gpt-5-mini` (fallback) | `hr:ai_search` | Supervisor answers from research only |
| `research` | `ca-stsspilot-research` | `id-stsspilot-research` | Internal | `gpt-6-luna`, `gpt-5-mini` (fallback) | `research:web_search` | Supervisor answers from HR only |
| `mcp` | `ca-stsspilot-mcp` | `id-stsspilot-mcp` | Restricted | `gpt-4.1-mini` (web search agent) | none | Specialists cannot ground answers |
| `phoenix` | `ca-stsspilot-phoenix` | `id-stsspilot-phoenix` | Internal | `gpt-6-luna-eval` (falls back to `gpt-5-mini-eval`) | none | Phoenix's playground, assistant and LLM evaluators fail; traces and ratings keep working. Checked at `apim.aoai` only |

| Model | Kind | Used by | Checked at |
| --- | --- | --- | --- |
| `gpt-6-luna` | chat | supervisor, hr, research (falls back to `gpt-5-mini`) | `apim.aoai`, `aoai_client` |
| `gpt-5-mini` | chat | supervisor, hr, research (the fallback) | `apim.aoai`, `aoai_client` |
| `gpt-6-luna-eval` | chat | phoenix (falls back to `gpt-5-mini-eval`, in APIM) | `apim.aoai` |
| `gpt-5-mini-eval` | chat | eval (the LLM judge), phoenix (the fallback) | `apim.aoai` |
| `text-embedding-3-small` | embedding | ingestion, supervisor (memory retrieval), memory job | `apim.aoai`, `aoai_client` |
| `gpt-4.1-mini` | chat | mcp (Foundry web search agent, not through `/openai`; the `/foundry` facade does not check models) | `mcp.web_search` |

Tools: `ai_search` (Confidential), `web_search` (Public), `key_vault` (Restricted),
`storage_docs` (Confidential), each checked at `mcp.tools_call` and `mcp_client`.

Facades (the APIM outbound APIs of [`infra/apim_outbound.tf`](../../infra/apim_outbound.tf);
`/mcp` is the `mcp` agent), each checked at `apim.outbound` as route `*:<facade>` only:

| Facade | Backend | Callers | When killed |
| --- | --- | --- | --- |
| `content-safety` | Content Safety | supervisor, mcp, memory job | Moderation fails closed: new prompts refused, answers withheld, tool calls refused, no memories built. Only when Content Safety itself is the threat |
| `keyvault` | Key Vault (task-token keys, MCP policy secrets) | supervisor, hr, research, mcp | No task token sealed or opened: POST 503, specialists can't open tasks. Effectively stops the assistant |
| `tables` | Table Storage (tasks, history, ratings) | supervisor, memory job | POST and polls 503, no history. Effectively stops the assistant |
| `feedback-blob` | Blob, `feedback` container | supervisor | Ratings can't be saved; answers unaffected |
| `blob` | Blob, HR documents | mcp, doc ingestion | `storage_docs` fails, new blobs not indexed (they wait in the queue); search answers unaffected |
| `search` | AI Search (documents and memory indexes) | mcp, supervisor, memory job, doc ingestion | HR answers fail, memory neither read nor built, ingestion stops; web and general answers keep working |
| `foundry` | Foundry web search agent | mcp | Web search stops for everyone, at the gateway (like `*:web_search`); HR and general answers keep working |

`apim.outbound` is also in the `enforced_at` of every agent that calls a facade (supervisor, hr,
research, mcp: an agent kill stops its facade calls too), and `supervisor.agent_worker` in the
supervisor's (`route *:supervisor`).

The manifest is validated when it loads: agent IDs are unique, every model an agent uses is
listed, each route sits under its source agent and targets a listed agent (delegation) or tool,
and facade IDs are unique and shadow no agent, tool or direct route.
The CLI refuses kills for agents, models, tools or routes that are not in it, so a typo cannot
silently kill nothing (`release` does not check, so stale entries can always be removed).
`verify` uses each model's `enforced_at` to decide whether APIM can be probed for it (only
models with `apim.aoai`); for `*:<facade>` (and `*:mcp`) it sends an anonymous `GET /<facade>/`,
which the facade policy refuses with the kill switch 503 before checking any token. Use `--manifest PATH` to try a modified copy.

Tests keep the manifest in step with the code: MCP tool names, delegation targets and default
deployments, and the schema file (regenerate it with
`python -m stss_kill_switch manifest --schema > stss_kill_switch/data/agent_manifest.schema.json`
from this directory). `owner` is `TBD` everywhere; fill it in.

## Where it is wired in

The checks are calls into `stss_kill_switch` from shared code (see
[Enforcement points](#enforcement-points)):

- **Python**: `stss_shared` (`agent_app`, `message_bus`, `task_intake`, `aoai_client`,
  `mcp_client`), the MCP server and its `web_search` tool. With the Unified Audit Envelope
  (`backend/audit_envelope/`), the `a2a_tasks` check runs inside the conversation turn and the
  inbox worker's refusals close the deferred turn, both with outcome `killed`.
- **Terraform**: `module "kill_switch"` in `infra/main.tf` (inputs: APIM name, ID and gateway
  URL, `sentinel_workspace_id` from `monitoring`, `agent_catalog` from `infra/agents.yaml` for
  `GET /governance/agents`, the platform access fragment, and `agent_client_ids`: the three agent
  identities plus `mcp`, and `phoenix` when Phoenix's LLM is on, which become
  `kill-switch-agent-ids`); the `stss-kill-switch` fragment
  is included by `infra/modules/apim/policies/agent.xml` (once), `aoai.xml` (twice) and
  `passthrough.xml` (twice, rendered for each of the eight outbound facades by
  `infra/apim_outbound.tf` with `route` = the facade path and `kill_switch_fragment` =
  `module.kill_switch.fragment_name`); `container_apps` sets `KILL_SWITCH_STATE_URL`
  (`https://apim-stsspilot.azure-api.net/governance/kill-switch`), `KILL_SWITCH_TOKEN_SCOPE`
  (`api://stss-pilot-agents/.default`) and `AGENT_ROLE` on all four apps, and the first two on
  the memory job (`infra/modules/container_apps`) and the doc-ingest Function
  (`infra/modules/doc_ingest`); `identity` defines the `KillSwitch.Read` app role on the agents
  app and assigns it to every agent, the MCP identity and the kill-switch job
  (`kill_switch_reader`, `agent_kill_switch_reader`, `mcp_kill_switch_reader`,
  `kill_switch_job_reader`); the MCP identity holds no `Agent` role.
- **Build and tooling**: the four app Dockerfiles and the memory job's copy and install this
  package (the kill-switch job's image installs only this package); deploy.yml adds it to the
  doc-ingest Function's package; `make install`
  (`pip install -e backend/kill_switch`), and CI (`.github/workflows/ci.yml`) include
  it; `.env.example` lists the settings;
  `make kill-switch-status` runs `status`; `./scripts/test.sh phase7` runs the tests.

The package must be installed wherever `stss_shared` is: `make install` (or
`pip install -e backend/kill_switch`) locally; the Dockerfiles in the images. It depends on
`fastapi`, `httpx`, `pydantic` and `azure-identity`, and imports `stss_shared` lazily (for
`azure_token` and `security_event`). Installing it also adds an `stss-kill-switch` console
script, equivalent to `python -m stss_kill_switch`.

## Deploy

Order matters: **Terraform before the images**. The images read the state from the governance
API that Terraform creates, and fail closed (503 on everything) until they can.

1. `make tf-plan` then `make tf-apply` (stage `STAGE`, default `dev`), or
   `bash scripts/tf-script.sh --init --foreground` (unattended apply for `TF_STAGE`, default
   `dev`; `--init` for a new module, log in `infra/tf-apply.log`). The `module "kill_switch"`
   block creates:
   - the two named values (`kill-switch-state`, `kill-switch-agent-ids`);
   - the `stss-kill-switch` policy fragment;
   - the governance API (`/governance`, operations `GET /kill-switch` and `GET /agents`, no
     subscription key) and its release;
   - three Sentinel scheduled rules and the saved search *Kill switch activity*.

   The `identity` module adds `KillSwitch.Read` for the agents, MCP and the kill-switch job; the
   APIM module re-renders
   `agent.xml` and `aoai.xml` with the fragment, and `infra/apim_outbound.tf` renders
   `passthrough.xml` for the outbound facades.

   The state starts empty (version 0). Terraform then ignores its value
   (`lifecycle { ignore_changes = [value] }`), so `terraform apply` never releases an engaged
   kill.

2. Rebuild and roll out all four images (`make acr-build rollout`), since `shared/` changed.
   Terraform keeps the three agents at one replica (`min_replicas = 1`: their work arrives on
   Service Bus, which cannot wake a replica scaled to zero), so `make min-replicas` is no longer
   needed after an apply.

3. Check: `make kill-switch-status` shows version 0 and no kills, and no replica logs "Kill
   switch state could not be read" (see [Troubleshooting](#troubleshooting)).

## Operating it

The CLI runs as the signed-in operator (`az login`; it uses `DefaultAzureCredential`). Every
command except `manifest` reads the named value through ARM, so it needs read access to
`apim-stsspilot`; writing the state needs **API Management Service Contributor** on it.
`verify` reads the governance endpoint with an Azure CLI token for `api://stss-pilot-agents`
(the Azure CLI is pre-authorized on the agents API). APIM's platform access gate admits the
signed-in user only if they are in an agent user group or an environment group (else 403).

```bash
cd backend/kill_switch            # or anywhere, once the package is installed
python -m stss_kill_switch status   # = make kill-switch-status
python -m stss_kill_switch engage agent hr --reason "HR answers leaking restricted docs" \
    --incident INC0012345 --verify
python -m stss_kill_switch engage route '*:web_search' --reason "Bing grounding returning injected content" \
    --incident INC0012346
python -m stss_kill_switch engage model gpt-6-luna --reason "groundedness below threshold" --incident INC0012347
python -m stss_kill_switch engage global '*' --confirm-global --reason "AI control plane compromise" \
    --incident INC0012348 --verify
python -m stss_kill_switch release agent hr --verify
python -m stss_kill_switch release-all
python -m stss_kill_switch verify                         # every engaged kill
python -m stss_kill_switch verify agent hr --released     # one scope, expected open
python -m stss_kill_switch manifest                       # the inventory
python -m stss_kill_switch manifest --schema              # its JSON Schema
```

| Command | Arguments and flags |
| --- | --- |
| `status` | Prints the state document. |
| `engage SCOPE TARGET` | `SCOPE` is `global`, `agent`, `route` or `model`. `--reason` (required), `--incident` (warns when missing), `--confirm-global` (required for `global`, else exit 2), `--verify`. The target is ignored for `global` (always `*`). |
| `release SCOPE TARGET` | `--verify` (expects the scope open). Errors if the scope/target is not engaged. |
| `release-all` | Clears every kill (new version). No `--verify`. |
| `verify [SCOPE TARGET]` | Without a scope: every kill currently engaged. `--released` expects not blocked. `--timeout` seconds to wait for the version (default 90). Exit 1 if a probe fails. |
| `manifest` | `--schema` prints the JSON Schema instead. |

Global options go **before** the command:

| Option | Default | Use |
| --- | --- | --- |
| `--file PATH` | none | Local state file instead of the APIM named value (no Azure calls, no probes). |
| `--subscription-id` | `$AZURE_SUBSCRIPTION_ID`, else `az account show` | Subscription of the APIM instance. |
| `--resource-group` | `$RESOURCE_GROUP`, else `rg-stss-architecture-design` | |
| `--apim-name` | `$APIM_NAME`, else `apim-stsspilot` | |
| `--gateway-url` | `$APIM_BASE_URL`, else `https://<apim-name>.azure-api.net` | Governance endpoint and probes. |
| `--token-scope` | `$KILL_SWITCH_TOKEN_SCOPE`, else `api://stss-pilot-agents/.default` | Token for `GET /governance/kill-switch`. |
| `--manifest PATH` | the packaged manifest | |

Writes are optimistic: the CLI reads the named value and its ETag, applies the change and
PATCHes with `If-Match`. If someone else changed it in between (412), it re-reads and retries,
up to 3 times. ARM may answer 202; the CLI follows the long-running operation for up to 120 s.

`verify` prints JSON with:
- **`propagation_seconds`**: how long until the governance endpoint served the new version
  (polled every 2 s, up to `--timeout`).
- **`apim`**: unauthenticated probes. A killed scope answers 503 with
  `X-STSS-Kill-Switch: engaged` (the fragment runs before `validate-jwt`); an open one answers
  401. Probes exist for global (`GET /supervisor/healthz` and a chat completion on the first
  APIM-gated model), agent `supervisor`, and models with `apim.aoai` in the manifest. Other
  scopes are enforced only inside the services, and `apim` says so.
- **`in_app_evidence_kql`**: a Log Analytics query that shows each replica acknowledging the
  version (`kill_switch_state_changed`) and the calls it refused (`kill_switch_blocked`).

`verify` without a scope after `release-all` has nothing to check (there are no kills left);
name the scope to prove it is open again, for example `verify agent supervisor --released`.

Each state entry records `reason`, `incident_id`, `engaged_by` (UPN from the operator's token)
and `engaged_at`. The ARM Activity Log records every write to the named value and who made it.

**Recovery** (design doc §13): releasing only reverses the technical command. Before
releasing, confirm root cause, remediation and re-validation, and get the restoration
authority's approval. Then release, verify the scope with `--released`, and watch the
`kill_switch_blocked` / `agent.tasks` telemetry during the observation period.

## Drills

For a presenter-led walkthrough of the Azure drill (screens, script, talking points,
fallbacks), see [`docs/demo-runbooks/kill-switch-demo-runbook.md`](../../docs/demo-runbooks/kill-switch-demo-runbook.md).

Local, without Azure:

```bash
export KILL_SWITCH_STATE_URL=file:///tmp/kill-switch.json AGENT_ROLE=hr
python -m stss_kill_switch --file /tmp/kill-switch.json engage agent hr --reason drill
# start a service (uvicorn ...) or run the choke point tests:
python -m pytest backend/tests/kill_switch/test_choke_points.py -v
python -m stss_kill_switch --file /tmp/kill-switch.json release-all
```

With `--file`, `verify` only waits for the file to show the version (no APIM probes).

Against Azure (production-readiness evidence, Mode 1 route-kill drill). Expected results
follow from [What a kill looks like to the user](#what-a-kill-looks-like-to-the-user):

1. `engage route supervisor:research --reason drill --incident DRILL-1 --verify`. `apim` says
   the scope is enforced in-app only. Ask a question the router sends to both specialists: the
   answer comes from HR only and notes research is unavailable; the research specialist logs
   nothing for it. A pure web question gets the error "I encountered an issue while processing
   your request" (nothing left to ask: the task fails, outcome `error`).
2. `engage model gpt-6-luna --reason drill --incident DRILL-1 --verify`. The `/openai` probe
   returns 503. The chatbot still answers, on `gpt-5-mini` (`llm.fallback = true` on the
   `llm.chat` spans). Then `engage model gpt-5-mini --reason drill --incident DRILL-1 --verify`:
   the chatbot shows the error "I encountered an issue while processing your request" (the
   router's LLM call is refused on both models, so nothing is routed; the task fails, outcome
   `error`).
3. `engage agent supervisor --reason drill --incident DRILL-1 --verify`. The supervisor
   probe returns 503; the chatbot shows `Error: Request failed: 503` immediately, from APIM.
4. `release-all`, then `verify route supervisor:research --released`,
   `verify model gpt-6-luna --released`, `verify model gpt-5-mini --released` and
   `verify agent supervisor --released`. Record the
   propagation times and the KQL output.

## Automatic containment

Sentinel can engage a kill without a person, for the analytics rules mapped to one
([`infra/modules/kill_switch_automation`](../../infra/modules/kill_switch_automation/main.tf)):

```
analytics rule ─► incident ─► automation rule ─► playbook la-<prefix>-kill-switch (Logic App)
   ─► approval email to the approvers (Approve / Reject, 15 min; no answer = nothing engaged)
   ─► Container Apps job caj-<prefix>-kill-switch:
        python -m stss_kill_switch engage <scope> <target> --reason "auto: Sentinel <title>"
            --incident SENTINEL-<n> --verify
   ─► kill-switch-state (new version) ─► every service
```

- **Mapped rules.** Only *STSS: Web egress blocked across users (automatic containment)*
  (High): at least `kill_switch_auto_web_egress_min_blocks` (5) `outbound_blocked` events from
  at least `kill_switch_auto_web_egress_min_users` (2) users in 15 minutes →
  `route *:web_search`. The per-user rules in `modules/monitoring` are not mapped: a kill
  stops everyone, which is wrong for one user. Add a mapping in `local.kill_rules`.
- **Approval** (`kill_switch_auto_approval`, on by default): before engaging, the playbook sends
  an Office 365 Outlook approval email (Approve / Reject) to `kill_switch_approvers`, with the
  incident, the kill and a link to the incident, and waits `kill_switch_approval_timeout`
  (15 minutes):

  | Answer | Result |
  | --- | --- |
  | Approve, by a listed approver | The kill is engaged; `reason` ends `(approved by <address>)` |
  | Reject | Nothing is engaged; the run succeeds (a person decided) |
  | No answer in time | Nothing is engaged; the run fails → *Automatic containment failed* |
  | Answer from an address not listed (a forwarded email) | Treated as no approval (`UnknownApprover`); the run fails |
  | Email could not be sent (connection not authorized or expired) | `ApprovalFailed`; nothing is engaged; the run fails |

  List **individual** addresses: the answer is matched against them, so a distribution-list
  address would receive the email but its members' answers would not count. The automation rule
  cannot be enabled while approval is on and the list is empty (Terraform precondition).
- **The playbook** then reads the job's container, starts an execution with the `engage`
  arguments (through ARM, with its managed identity), waits for the result and comments on the
  incident (approval decision and approver, kill, execution, status, the release command). A
  run that does not end in a confirmed kill, other than a rejection, fails, which raises
  *STSS: Automatic containment failed* (High). An incident from an unmapped rule only gets a
  comment.
- **The job** runs this CLI in automation mode (`KILL_SWITCH_AUTOMATION_ALLOWED`, set only on the
  job; [`automation.py`](stss_kill_switch/automation.py)), whatever the playbook asks:

  | Guardrail | Behaviour |
  | --- | --- |
  | Allowlist | Only the kills mapped in Terraform; anything else → exit 2, `refused` |
  | Never automatic | `global` and `agent supervisor`, even if listed |
  | Never releases | `release` / `release-all` → exit 2; a person releases after root cause and approval |
  | Idempotent | Already engaged → `{"already_engaged": ...}`, no new version |
  | Rate limit | At most `kill_switch_auto_max_per_hour` (3) automatic kills (reason `auto:`) in the last hour |
  | Audit | `reason` starts `auto: Sentinel <incident title>`, `incident_id` = `SENTINEL-<n>`, `engaged_by` = `automation (<job identity object ID>)` |

  The job has no ingress and `replica_retry_limit = 0`: a failed engage is reported, not repeated.
- **Roles** (least privilege): the job's identity may read and write the `kill-switch-state`
  named value only (custom role *Kill switch writer*) and read the state (`KillSwitch.Read`);
  the playbook's identity may start that job and read its executions (*Kill switch job
  starter*) and comment on incidents (*Microsoft Sentinel Responder*); Sentinel's service
  principal may run playbooks in the resource group (*Microsoft Sentinel Automation
  Contributor*). The first and the last two are in
  [`infra/access/kill_switch_automation.tf`](../../infra/access/kill_switch_automation.tf),
  applied by an operator: CI cannot grant the power to stop the platform.
- **The one stored credential.** The Office 365 Outlook connector has no managed identity
  option: the API connection `con-<prefix>-office365` holds the delegated token of the mailbox
  that sends the approval emails (kept by Azure, never in this repository). Use a shared or
  service mailbox, not a person's. If the token expires (password change, long inactivity),
  approvals fail closed (`ApprovalFailed`) and the alert says so; authorize again.

**Turning it on** (as `doc_ingest_events_enabled`):

1. Platform apply (CI or `make tf-apply`): the job, its identity, the playbook, the Sentinel
   connection, the detection and failure rules. The automation rule is not created yet.
2. Build the image: `deploy.yml` (agents) or `make acr-build` (`jobs/kill-switch`).
3. `make access-plan access-apply`: the four grants.
4. Authorize the Outlook connection once: portal → API connections → `con-<prefix>-office365` →
   Edit API connection → Authorize (sign in as the sending mailbox) → Save.
5. Set `kill_switch_approvers` (individual addresses) and `kill_switch_automation_enabled = true`
   in `env/<stage>/stage.tfvars` and apply: the automation rule.

**Repeat incidents.** The detection rule runs every 5 minutes over the last 15 and has no
suppression or incident grouping, so one burst of blocks can raise up to three incidents, each
running the playbook and sending its own approval email. After the first approval the later
ones are harmless if approved (`already_engaged`) or rejected, but an unanswered one fails and
raises *Automatic containment failed*. See [Limitations](#limitations-and-open-items).

**Drill** (dev): make the rule fire, without real data leaving. The presenter-led version is
Act 3 of [`docs/demo-runbooks/kill-switch-demo-runbook.md`](../../docs/demo-runbooks/kill-switch-demo-runbook.md).
Dev has no restricted-term list (`outbound_terms_secret` is not set), so use an email address
or a money amount of 1,000 or more instead of a term:

1. As two test users, ask research questions that the outbound check blocks (an email address
   or an amount of 1,000 or more), at least five in total, within 15 minutes.
2. Within about 5 minutes (rule frequency) an incident appears; the playbook run starts and the
   approvers receive the approval email.
3. Approve. Expect: incident comment "Automatic containment: kill `route *:web_search`.
   Approval: Approve by … Succeeded"; `make kill-switch-status` shows the kill with `reason`
   `auto: Sentinel … (approved by …)` and `engaged_by` `automation (…)`; *STSS: Kill switch
   engaged* fires; research answers mention web search is unavailable.
4. Release by hand: `python -m stss_kill_switch release route '*:web_search' --verify`.
5. Approval checks: repeat and **Reject** (comment "Approval: Reject", no kill, no alert); repeat
   and **do not answer** (after 15 minutes: comment "Approval: NoAnswer", no kill,
   *Automatic containment failed* fires).
6. Negative checks: start the job by hand with `release-all` or with `engage global '*'`
   (`az containerapp job start ... --args ...`): both end `Failed` with `refused`. **Check the
   execution's environment first** (portal → the execution → its container): it must still
   have `KILL_SWITCH_AUTOMATION_ALLOWED`. Not verified: if overriding the arguments from the
   CLI drops the job's environment variables, the run is not in automation mode and fails for
   another reason (no subscription), which proves nothing about the guardrails. The unit tests
   (`test_automation.py`) cover the guardrails either way.

## Telemetry and detection

Security events go through `stss_shared.telemetry.security_event()` to `AppTraces` with
`event_category = security` (plus the `security.events` counter in `AppMetrics`). Every
event also carries `reason` (the message), `agent` (the service name), `caller_oid` and
`client_ip`:

| `event_type` | When | Fields |
| --- | --- | --- |
| `kill_switch_state_changed` | A replica reads a new state version, including its first read after start-up (its evidence of enforcement). Warning level when kills are engaged, else info | `version`, `previous_version`, `kills` (`agent:hr,model:...`), `incident_ids`, `enforcing_agent`, `state_updated_at` |
| `kill_switch_blocked` | A call is refused. `reason` is "Disabled by kill switch (agent:hr, incident INC...)" | `enforcement_point`, `scope`, `target`, `incident_id`, `kill_reason`, `enforcing_agent`, `caller_oid` |

Inside a conversation turn, both events are also stamped with `turn_id` and `conversation_id`,
including across the Service Bus hop, so they appear in the turn's audit envelope
(`SecurityEvents`) and in `StssTurnTimeline`.

APIM writes a trace (`source stss-kill-switch`, severity error, message `Kill switch blocked
<method> <path>: <scope>`, metadata `kill_switch_scope`) for every call it refuses. The
specialist metric `agent.tasks` gains the outcome `killed` (recorded by every `AgentWorker`, so
also by the supervisor's inbox worker, with agent `supervisor`). Note that the existing "specialist
failures" alert counts it.

Sentinel scheduled rules (in [`infra/modules/kill_switch/main.tf`](../../infra/modules/kill_switch/main.tf),
on `AppTraces` from roles `stss-pilot.*`, alert when the query returns any row):

| Rule | Severity | Runs every / looks back | Fires when |
| --- | --- | --- | --- |
| **STSS: Kill switch engaged** | High | 5 min / 10 min | A `kill_switch_state_changed` with kills: one row per version, kills and incidents, with the replicas that acknowledged it. Check it against an approved containment action. |
| **STSS: Kill switch failing closed (state unavailable)** | Medium | 5 min / 10 min | A `kill_switch_blocked` whose `kill_reason` contains "unavailable": a service cannot read the state and refuses all work. |
| **STSS: Calls blocked by the kill switch** | Low | 15 min / 15 min | 10 or more `kill_switch_blocked` for one scope and agent: sustained traffic to a killed scope. |

Saved search *Kill switch activity* (category *STSS Pilot*): the in-app events and APIM's
`Kill switch blocked` traces in one time-ordered list.

## Configuration

| Variable | Default | Meaning | Azure |
| --- | --- | --- | --- |
| `KILL_SWITCH_STATE_URL` | empty (disabled) | `https://<apim>/governance/kill-switch`, or `file:///path` | all four apps, the memory job, the doc-ingest Function |
| `KILL_SWITCH_TOKEN_SCOPE` | empty | Managed identity token scope for the governance API | `api://stss-pilot-agents/.default` |
| `KILL_SWITCH_REFRESH_SECONDS` | `5` | State cache per replica | — |
| `KILL_SWITCH_MAX_STALE_SECONDS` | `60` | Last good state kept while reads fail; then fail closed | — |
| `KILL_SWITCH_FAIL_MODE` | `closed` | `open` keeps serving when the state is unreadable (dev only) | — |
| `AGENT_ROLE` | empty | This process's `agent_id` (agent apps fall back to their card name) | `supervisor`, `hr`, `research`, `mcp`; not set on the memory job or the doc-ingest Function |
| `KILL_SWITCH_AUTOMATION_ALLOWED` | unset (not automation) | Set: the CLI runs in automation mode and engages only these kills (`scope:target`, comma-separated, e.g. `route:*:web_search`); never `global` or `agent supervisor`; never releases | the job only, from the Terraform kill map |
| `KILL_SWITCH_AUTOMATION_MAX_PER_HOUR` | `3` | Automatic kills (reason `auto:`) allowed in the last hour | the job only: `kill_switch_auto_max_per_hour` |

Terraform variables for automatic containment (`infra/variables.tf`; set per stage in
`env/<stage>/stage.tfvars`):

| Variable | Default | Meaning |
| --- | --- | --- |
| `kill_switch_automation_enabled` | `false` (dev: `true`) | Create the Sentinel automation rule that runs the playbook. Everything else is created either way |
| `kill_switch_auto_approval` | `true` | Ask for approval by email before engaging |
| `kill_switch_approvers` | `[]` | Individual addresses whose answer counts; must not be empty while approval is on |
| `kill_switch_approval_timeout` | `PT15M` | How long the playbook waits for an answer; no answer engages nothing |
| `kill_switch_auto_web_egress_min_blocks` | `5` | Blocked web queries in 15 minutes for the detection rule to fire |
| `kill_switch_auto_web_egress_min_users` | `2` | Distinct users among them |
| `kill_switch_auto_max_per_hour` | `3` | `KILL_SWITCH_AUTOMATION_MAX_PER_HOUR` on the job |
| `kill_switch_job_image` | `crstsspilot.azurecr.io/jobs/kill-switch:latest` | The job's image (`backend/kill_switch/Dockerfile`) |

The CLI reads `AZURE_SUBSCRIPTION_ID`, `RESOURCE_GROUP`, `APIM_NAME`, `APIM_BASE_URL` and
`KILL_SWITCH_TOKEN_SCOPE` as defaults for its options (see [Operating it](#operating-it)).

APIM named values:

| Name | Written by | Value |
| --- | --- | --- |
| `kill-switch-state` | Terraform once (empty, version 0), then only the CLI | base64 of the state document, at most 4096 characters, not secret |
| `kill-switch-agent-ids` | Terraform, on every apply | `<client ID>=<agent_id>` pairs separated by `;`, from the four user-assigned managed identities, plus Phoenix's when its LLM is on |

## Layout

| Path | What it is |
| --- | --- |
| [`stss_kill_switch/state.py`](stss_kill_switch/state.py) | Kill and state model, matching rules, base64 encoding (named value limit is 4096 characters). |
| [`stss_kill_switch/manifest.py`](stss_kill_switch/manifest.py), [`data/`](stss_kill_switch/data) | Agent manifest models, the manifest and its schema. |
| [`stss_kill_switch/enforcer.py`](stss_kill_switch/enforcer.py) | Polls the state, caches it and fails closed; logs `kill_switch_state_changed`. |
| [`stss_kill_switch/guards.py`](stss_kill_switch/guards.py) | `enforce` / `enforce_http` for the choke points; logs `kill_switch_blocked`. |
| [`stss_kill_switch/controller.py`](stss_kill_switch/controller.py) | APIM named value and file stores (ETag concurrency), engage / release, verification probes. |
| [`stss_kill_switch/cli.py`](stss_kill_switch/cli.py), [`__main__.py`](stss_kill_switch/__main__.py) | `python -m stss_kill_switch` (and the `stss-kill-switch` script). |
| [`stss_kill_switch/automation.py`](stss_kill_switch/automation.py) | Automation mode's guardrails (allowlist, never global or supervisor, never releases, idempotent, rate limit). |
| [`Dockerfile`](Dockerfile) | CLI-only image for the automatic containment job (`jobs/kill-switch`). |
| [`pyproject.toml`](pyproject.toml) | Package `stss-kill-switch` 0.1.0, Python 3.11+, ships `data/*.json`. |
| [`infra/modules/kill_switch/`](../../infra/modules/kill_switch) | Terraform module (outside this directory): named values, policy fragment, governance API, Sentinel rules, saved search. |
| [`…/policies/kill_switch_fragment.xml`](../../infra/modules/kill_switch/policies/kill_switch_fragment.xml) | The inline check (`ksAgent`, `ksModel`, `ksRoute` variables, or the agent from the validated JWT). |
| [`…/policies/governance.xml`](../../infra/modules/kill_switch/policies/governance.xml) | `GET /governance/kill-switch`: validate-jwt, the platform access fragment `stss-platform-access`, then returns the decoded state. |
| [`infra/modules/kill_switch_automation/`](../../infra/modules/kill_switch_automation/main.tf) | Terraform module: detection rule, automation rule, playbook and its connections, the job and its identity, the *Automatic containment failed* rule. |
| [`infra/access/kill_switch_automation.tf`](../../infra/access/kill_switch_automation.tf) | The operator-only grants that let automation stop the platform. |
| [`backend/tests/kill_switch/`](../tests/kill_switch) | Tests (outside this directory). |

## Tests

```bash
python -m pytest backend/tests/kill_switch -v      # or ./scripts/test.sh phase7 (check 7.1)
```

Result: 169 passed, 0 skipped (2026-11-24; 158 before the outbound facades were added, 147 on 2026-11-18, 129 on 2026-11-11, 128 at
deployment on 2026-11-01). The whole backend suite (`pytest backend/tests`): 946 passed. No Azure access is needed: ARM, the governance
endpoint and APIM are mocked; Service Bus is replaced by the `FakeInbox` of
`backend/tests/conftest.py` (POST, then the inbox worker drains the queue, then GET).

| File | Tests | Covers |
| --- | --- | --- |
| `test_state.py` | 39 | Scopes, name and route validation, matching (wildcards, global first), engage / release / versions, base64 and the 4096-character limit |
| `test_manifest.py` | 31 | The packaged manifest loads, schema file current, tools / delegation targets / deployments match the code, `supervisor:general` is a direct route that may not shadow an agent, chat and Phoenix model fallbacks (another model of the same kind), known and unknown targets, inconsistent manifests and unknown fields rejected |
| `test_controller.py` | 17 | File and APIM stores (ETag conflicts and retries, long-running updates), operator identity, probes, `verify`, the CLI |
| `test_enforcer.py` | 16 | Disabled, file state, caching, last good state, fail closed (stale, never read, invalid document), fail open, no retry inside the interval, evidence and block events, 503 mapping |
| `test_choke_points.py` | 18 | Each service point: `a2a_tasks` (killed: 503 and nothing queued), the inbox worker (a kill engaged after acceptance fails the task with "temporarily unavailable" without running the handler), `aoai_client` (a primary model kill falls back, an agent kill does not), `mcp_client`, `fan_out`, `agent_worker`, `mcp.tools_call`, `mcp.web_search` |
| `test_audit_envelope.py` | 14 | The kill switch with the Unified Audit Envelope (below) |
| `test_automation.py` | 15 | Automation mode: engages only allowlisted kills, never global or supervisor even if listed, never releases, already-engaged kills not rewritten, `auto:` reason required, rate limit (only recent automatic kills count), `status` and `verify` still work, no automation without the variable, empty allowlist allows nothing, an operator's CLI unaffected |
| `test_apim_policies.py` | 8 | Policy XML well-formed, fragment response, named values and variables, scopes match Python, encoding round trip, governance policy never includes the fragment |

[`test_audit_envelope.py`](../tests/kill_switch/test_audit_envelope.py) covers the kill switch and the
Unified Audit Envelope together:
- **Killed turns**: a refused turn is recorded as `turn_completed` with outcome `killed`, under
  the gateway's `X-Turn-Id`. This holds at entry (`a2a_tasks`, 503), for global kills, and for
  kills hit by the inbox worker (202, then a `failed` task; the worker logs `turn_completed`).
- **Correct labels**: other outcomes are not mislabelled; content-safety blocks stay
  `blocked_input` and handler crashes stay `error` (the task is `failed`). Kills at fan-out keep
  the turn `completed` (the user still gets the supervisor's answer); their block events are in
  the envelope.
- **Turn stamping**: every `kill_switch_blocked` event carries the turn ID, including at fan-out
  and across the Service Bus hop to a specialist. The envelope's `SecurityEvents` column
  therefore holds them.
- **Contract**: the envelope schema includes the `killed` outcome.

Killed turns' 503 responses (and every other error inside a turn) carry `X-Turn-Id`.

Coverage:
- state matching and encoding;
- manifest validation and consistency with the code;
- enforcer caching, staleness, fail-closed and fail-open, and the evidence events;
- the controller against a mocked ARM (ETag conflicts, long-running updates), probes and the CLI;
- every choke point in the services;
- the APIM policy files (well-formed XML, named values and variables). The fragment's C#
  cannot run outside APIM. The outbound facade policy is tested outside this folder, in
  [`backend/tests/test_apim_outbound_policy.py`](../tests/test_apim_outbound_policy.py) (6
  tests, including that the fragment is included before and after authentication).

The rest of the backend suite (`pytest backend/tests`) still passes with the hooks in place.

End to end in Azure, the kill switch has no dedicated check in `scripts/test.sh`; Phase 6
exercises it indirectly (every answer passes through all the points with nothing killed), and
the [drills](#drills) are the evidence for engaged kills.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| Every MCP tool call answers 503; every HR and research answer is the supervisor's fallback ("I encountered an issue ..."); Sentinel raises *STSS: Kill switch failing closed*; MCP logs `Kill switch state could not be read: ... ManagedIdentityCredential ... (invalid_scope) 400` and then `kill_switch_blocked: Disabled by kill switch (global)` | **Incident 2026-11-01.** The MCP identity could not get a token for `api://stss-pilot-agents/.default`: the agents app then required assignment, the MCP identity belongs to the MCP app and held no role on it, so Entra refused the token (`invalid_scope`). Unable to read the state, the MCP server failed closed (synthetic global kill) | **Fixed 2026-11-02**: app role `KillSwitch.Read` (Application only) on the agents app, assigned to the MCP identity (`kill_switch_reader`, `mcp_kill_switch_reader` in [`infra/modules/identity/main.tf`](../../infra/modules/identity/main.tf)); `terraform apply`, then `make min-replicas`; no image change. Default access (`00000000-...`) was tried first and is refused by Entra for a service principal on an app that declares roles. `Agent` was not used because it would open `/openai`; MCP still gets 403 there. Stop-gap while fixing: `KILL_SWITCH_FAIL_MODE=open` on `ca-stsspilot-mcp`. The app no longer requires assignment (Entra ID Free), but the role is still needed: without an app role APIM's platform access gate answers 403 on `GET /governance/kill-switch` |
| Any service refuses everything right after a deploy; logs `Kill switch state could not be read` | Images rolled out before `terraform apply` created the governance API, or the identity has no role on the agents app | Apply Terraform first (see [Deploy](#deploy)); check the identity holds `KillSwitch.Read` (agents, MCP, kill-switch job) or `Agent` (memory job, doc-ingest Function) |
| `Kill switch state could not be read: ... 401` | Token audience not accepted by `governance.xml` (`api://stss-pilot-agents` or the agents app client ID), or `KILL_SWITCH_TOKEN_SCOPE` empty | Set `KILL_SWITCH_TOKEN_SCOPE=api://stss-pilot-agents/.default` |
| Every APIM request through `/supervisor`, `/openai` and the outbound facades errors (so the services also fail on Key Vault, Content Safety, the task store and MCP), and every service fails closed a minute later | `kill-switch-state` holds a value that is not base64 JSON (edited by hand in the portal) | The CLI cannot read it either. Restore it in the portal or with `az apim nv update --named-value-id kill-switch-state --value <base64>`, for example to the empty state `eyJ2ZXJzaW9uIjowLCJ1cGRhdGVkX2F0IjoiIiwia2lsbHMiOltdfQ==` (this releases every kill: re-engage what is still needed) |
| `engage` fails with `Unknown agent` / `Unknown model` / `Unknown route ...` | Target not in the manifest | Use a listed ID (`python -m stss_kill_switch manifest`), or add it to the manifest |
| `engage` fails with `Facade '<name>' is checked in APIM for every caller` | A facade route with a source (`supervisor:keyvault`): APIM checks `*:<facade>` only | `engage route '*:<facade>'`, or an agent kill to stop one agent's backend calls |
| The SPA shows "This assistant is temporarily unavailable. Please try again later." | The inbox worker refused a queued task (`route *:supervisor`, or a supervisor kill while the task store was still reachable) | Intended containment; `status` shows the kill |
| After a global or `agent supervisor` kill, queued tasks never finish and their envelopes say `incomplete` | APIM also refuses the supervisor's `/tables` calls, so the inbox worker cannot store the result (see [Enforcement points](#enforcement-points)) | Expected; the users' polls get APIM's 503 meanwhile. Dead-lettered messages are in `supervisor-inbox` |
| `error: State kept changing; try again` | Three ETag conflicts in a row (concurrent operators) | Run `status`, then repeat |
| `verify`: `TimeoutError ... did not serve version N` | The governance endpoint is unreachable or serves an old version; or the operator token is refused (403 from the platform access gate: the operator is in no agent user group and no environment group) | Check `curl -H "Authorization: Bearer $(az account get-access-token --resource api://stss-pilot-agents --query accessToken -o tsv)" https://apim-stsspilot.azure-api.net/governance/kill-switch` |
| `verify`: probes `passed: false`, status 401 while expecting blocked | APIM has not applied the change yet, or the scope is not enforced at APIM | Re-run `verify`; check the scope is global, agent `supervisor` or a model with `apim.aoai` in the manifest (`gpt-6-luna`, `gpt-5-mini`, `gpt-6-luna-eval`, `gpt-5-mini-eval`, `text-embedding-3-small`) |
| A 503 and you need to know which layer refused it | — | `X-STSS-Kill-Switch: engaged` on both. APIM's body is `{"error": "Service disabled", "requestId": ...}`; the services' body is `{"detail": {"error": "kill_switch", ...}}` and carries `X-Turn-Id` |
| `Set --subscription-id or AZURE_SUBSCRIPTION_ID (or run az login)` | No subscription | `az login`, or pass `--subscription-id` |
| Blocked web searches but no *Web egress blocked across users* incident | Fewer than 5 `outbound_blocked` events, or one user only, in 15 minutes; or not ingested yet (2–5 min, then up to 5 min until the rule runs) | Query `AppTraces` for `event_type == "outbound_blocked"` and count blocks and distinct `caller_oid` |
| An incident but no playbook run | The automation rule does not exist (`kill_switch_automation_enabled` false or not applied), or Sentinel may not run the playbook (`make access-apply` not run: *Microsoft Sentinel Automation Contributor*) | Sentinel → Automation: the rule *STSS: Automatic containment (kill switch)*; apply, then `make access-plan access-apply` |
| Playbook run failed at *Send approval email*; *Automatic containment failed* | Outlook connection `con-<prefix>-office365` not authorized, or its token expired (password change, inactivity) | Portal → API connections → `con-<prefix>-office365` → Edit API connection → Authorize → Save. Nothing was engaged: decide by hand |
| Approved, but the incident comment says `UnknownApprover` | The answer came from an address not in `kill_switch_approvers` (a forwarded email, or a distribution list) | List the individual address and apply; engage by hand meanwhile |
| Job execution `Failed` with `refused` | Not in the allowlist, a forbidden kill, or the rate limit (3 automatic kills in the last hour) | The execution's log names the reason. Engage by hand if the kill is still needed |
| Several approval emails for one event | The rule fires again on the same blocks (no suppression; see [Automatic containment](#automatic-containment)) | Reject the repeats (or approve: idempotent). Don't leave them unanswered |

## Limitations and open items

- **Settled by the deployment (2026-11-01).** APIM Consumption accepts the fragment and
  `include-fragment`, and the fragment's C# (`JObject`, `Convert.FromBase64String`,
  `Encoding.UTF8`) compiles and runs on every `/supervisor` and `/openai` request (Phase 6
  passes through it). A managed identity did **not** get a token for `api://stss-pilot-agents`
  without an app role while the app required assignment, and now APIM's platform access gate
  refuses a token without one: the MCP server needs `KillSwitch.Read` (see
  [Troubleshooting](#troubleshooting)).
- **No engaged-kill drill in Azure is recorded yet.** Run the [drills](#drills) and record the
  propagation times in `test-plan.md`.
- **A killed web search model gives the caller 500, not 503**, because `/tools/call` does not
  catch `KillSwitchEngaged` from inside a tool. The effect is the same (the research
  specialist replies with an error).
- **The engaged rule can fire twice for one version**: it runs every 5 minutes over 10 minutes
  of data.
- **Mid-request model kills in the supervisor degrade rather than stop.** Routing and
  aggregation swallow LLM errors, so a model kill that lands after the inbox worker's check lets
  the task finish with a fallback (see [Enforcement points](#enforcement-points)); so does
  every later request while the model is killed (no entry point checks models).
- **APIM-level refusals have no turn.** A request stopped by `apim.agent_facade` never reaches
  the supervisor, so it has no `turn_started` / `turn_completed` and no audit envelope; it is
  recorded by APIM's request log and the `Kill switch blocked` trace.
- **Agent-specific tool routes (`hr:ai_search`) are enforced in the calling agent.** MCP cannot
  tell which agent called it (the OBO token's `azp` is the shared agents app). `*:<tool>` and
  agent `mcp` are enforced in MCP itself. For the same reason APIM's `/mcp` facade checks only
  global and `*:mcp`.
- **Facade routes have no source.** APIM checks `*:<facade>`, so the CLI refuses `hr:keyvault`;
  stop one agent's backend calls with an agent kill.
- **Facade kills are enforced only in APIM.** The services don't check facade routes themselves;
  they see the 503 as that backend failing. Their evidence is APIM's request log and the
  `Kill switch blocked` trace, not `kill_switch_blocked` events (the `verify` KQL shows none).
- **A supervisor or global kill strands queued tasks.** The inbox worker cannot store the
  refusal through the closed `/tables` facade, so those turns end `incomplete` rather than
  `killed` (see [Enforcement points](#enforcement-points)).
- **The route source on the bus is taken from the message.** `<source>:<specialist>` is checked
  against `task.source`, which a forged message could change. Agent kills and `*:<specialist>`
  do not depend on it. User requests queued by the supervisor carry `source = gateway`, which is
  not a manifest agent, so `gateway:supervisor` cannot be engaged; use `*:supervisor`.
- **Automatic triggering covers one rule.** Only web egress blocked across users engages a kill
  automatically ([Automatic containment](#automatic-containment)); every other kill is a human
  decision, and global and supervisor kills always are. Automatic kills need an approver's answer
  by email (Outlook; one interactive authorization of the connection). The full authority matrix
  and separation of duties for global kills remain open (agenda items 3 and 5, design facets
  7–8).
- **One burst can raise up to three incidents.** The web egress rule has no suppression or
  incident grouping, so it fires on each 5-minute run while the blocks are within its 15-minute
  window, and each incident sends an approval email. Enable suppression (15 minutes) or incident
  grouping on `azurerm_sentinel_alert_rule_scheduled.web_egress`.
- **ServiceNow** (agenda item 7): not integrated. `--incident` records the ticket number. Sentinel
  incidents from *Kill switch engaged* can be forwarded to ServiceNow with the Sentinel
  connector once a dev instance is available.
- **The agents' model fallback is in the client only.** `gpt-6-luna` falls back to
  `gpt-5-mini` (the manifest's `fallback`) in `AoaiClient.chat`, on a model kill or when the
  deployment is unavailable (404/408/429/5xx, timeout); never on 400/401/403, so a content
  filter block is not retried on another model. APIM does not reroute the agents' deployments:
  a direct `/openai` caller gets the 503. To stop the agents' LLM calls entirely, kill both
  models (or the agents). The one rerouting in APIM is Phoenix's: `aoai.xml` sends
  `gpt-6-luna-eval` calls to `gpt-5-mini-eval` when the former is killed or answers 429 / 5xx
  (one retry), unless `gpt-5-mini-eval` is killed too (`X-STSS-Model-Fallback` on the response).
- **Mode 2** (vendor-hosted agents, identity/network containment) is out of scope for
  December.
- The agenda says "single agent using tools, no A2A". This pilot has a supervisor and two
  specialists over Service Bus, so delegation routes are covered too.
