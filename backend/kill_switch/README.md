# Kill switch (Mode 1)

Agent / Route / Model / Global containment for the IGM Pilot, as described in the SAE reference
architecture and `docs/SAE_AI_Incident_Containment_and_Kill_Switch_Design_Updated.docx`, scoped
to the December deliverable (`docs/Proposed Kill Switch Agenda.docx`): **Mode 1 only**, with
the agent, model and tool decisions of each step (choke points 1–3) enforced inline.

The kill switch package and CLI live in this directory. Two parts sit with their kind:
- its Terraform module, in [`infra/modules/kill_switch/`](../../infra/modules/kill_switch), used
  by `module "kill_switch"` in `infra/main.tf`;
- its tests, in [`backend/tests/kill_switch/`](../tests/kill_switch).

Its hooks in shared code are part of the codebase (see [Where it is wired in](#where-it-is-wired-in)).
It is **not deployed yet** (see [Deploy](#deploy)).

## Contents

- [How it works](#how-it-works)
- [Scopes](#scopes)
- [Enforcement points](#enforcement-points)
- [Agent manifest](#agent-manifest)
- [Where it is wired in](#where-it-is-wired-in)
- [Deploy](#deploy)
- [Operating it](#operating-it)
- [Drills](#drills)
- [Telemetry and detection](#telemetry-and-detection)
- [Configuration](#configuration)
- [Layout](#layout)
- [Tests](#tests)
- [Limitations and open items](#limitations-and-open-items)

## How it works

```
 operator (az login)                                APIM (Mode 1 inline PEP)
 python -m igm_kill_switch engage agent hr ...      ┌──────────────────────────────────────┐
        │  ARM PATCH (If-Match ETag)                │ named value  kill-switch-state       │
        └──────────────────────────────────────────►│   base64 JSON {version, kills[]}     │
                                                    │ fragment     igm-kill-switch ──► 503  │
                                                    │   /supervisor/*  agent supervisor     │
                                                    │   /openai/*      model, calling agent │
                                                    │ API GET /governance/kill-switch       │
                                                    └───────────────┬──────────────────────┘
                                                                    │ polled every 5 s
                                                                    │ (managed identity token)
               ┌────────────────────────────┬───────────────────────┼──────────────────────┐
               ▼                            ▼                       ▼                      ▼
          supervisor                   hr specialist          research specialist     MCP server
          /a2a/tasks, fan_out,         agent_worker,          agent_worker,           /tools/call,
          aoai_client                  aoai_client,           aoai_client,            web_search model
                                       mcp_client             mcp_client
```

- **One source of truth**: the APIM named value `kill-switch-state`. APIM reads it on every
  request (no propagation delay). The services read it through `GET /governance/kill-switch`
  and cache it for `KILL_SWITCH_REFRESH_SECONDS` (default 5 s). That cache is the longest a
  replica keeps serving after a kill.
- **Fail closed**: if a service cannot read the state for `KILL_SWITCH_MAX_STALE_SECONDS`
  (default 60 s), or has never read it, it behaves as if a global kill were engaged. If APIM
  cannot decode the named value, the policy errors and APIM returns an error for every
  request. Losing the control is treated as a kill.
- **Narrowest effective scope**: kill one route before an agent, and one agent before a model.
  Use global only for systemic conditions. The CLI requires `--confirm-global`.
- **Prove it**: `verify` measures how long the state took to propagate and probes APIM. The
  services log which state version each replica enforces. Everything they refuse is logged as
  `kill_switch_blocked`.

## Scopes

| Scope | Target | Stops |
| --- | --- | --- |
| `global` | `*` | Every governed call: user requests, LLM calls, delegations, tool calls. |
| `agent` | `supervisor`, `hr`, `research`, `mcp` | The agent serving requests, receiving delegated work, calling models and calling tools. Other agents keep running. |
| `route` | `<source>:<target>` | One path. Delegation: `supervisor:hr`. Tool: `hr:ai_search`. Either side may be `*`: `*:web_search` stops the tool for every caller, and `supervisor:*` stops all delegation. `*:*` is refused; use `global`. |
| `model` | deployment, e.g. `gpt-5-mini` | Every call to that model, by any agent. No automatic fallback: no paired model is approved yet (`fallback: null` in the manifest). |

Matching rules are in [`igm_kill_switch/state.py`](igm_kill_switch/state.py). APIM uses the
same rules in [`infra/modules/kill_switch/policies/kill_switch_fragment.xml`](../../infra/modules/kill_switch/policies/kill_switch_fragment.xml);
keep the two identical.

## Enforcement points

| Point | Where | Checks | When killed |
| --- | --- | --- | --- |
| `apim.agent_facade` | APIM `/supervisor/*`, before JWT validation | global, agent `supervisor` | 503, `X-IGM-Kill-Switch: engaged` |
| `apim.aoai` | APIM `/openai/*`: before JWT (global, model in the path) and after it (calling agent, from the token's `azp`/`appid` → `kill-switch-agent-ids`) | global, model, agent | 503 |
| `a2a_tasks` | `agent_app` `POST /a2a/tasks` | global, agent (this) | 503 with the incident ID only |
| `fan_out` | `WorkflowOrchestrator`, per target, before publishing | agent (target), route `supervisor:<target>` | target reported as an error; nothing is published for it |
| `agent_worker` | `AgentWorker._process`, after the stale check | agent (this), route `<source>:<this>` | error reply, message completed (not dead-lettered), `agent.tasks` outcome `killed` |
| `aoai_client` | `AoaiClient.chat` / `embed` | agent (this), model | `KillSwitchEngaged` raised; no HTTP call is made |
| `mcp_client` | `McpClient.call_tool` | agent (this), route `<this>:<tool>` | `KillSwitchEngaged` raised; no HTTP call is made |
| `mcp.tools_call` | MCP `POST /tools/call` | agent `mcp`, route `*:<tool>` | 503 |
| `mcp.web_search` | MCP `web_search` tool | model (`WEB_SEARCH_AGENT_MODEL`) | raised before the Foundry agent runs |

A request already in progress is stopped at the next point it reaches. For example, a
supervisor killed during fan-out is stopped at the aggregation LLM call (503). Each process
knows its agent ID from `AGENT_ROLE`, which Terraform sets on every container app.

## Agent manifest

[`igm_kill_switch/data/agent_manifest.json`](igm_kill_switch/data/agent_manifest.json) is the
inventory the kill switch governs. Its JSON Schema
([`agent_manifest.schema.json`](igm_kill_switch/data/agent_manifest.schema.json)) is generated
from the Pydantic models in [`manifest.py`](igm_kill_switch/manifest.py). Each agent records:

`agent_id`, `display_name`, `owner`, `runtime`, `identity`, `sensitivity_tier`
(Public / Internal / Confidential / Restricted), `gateway_mode` (`mode1` / `mode2`),
`control_of_record`, `models`, `routes` (`route_id`, `kind`, `enforced_at`), `enforced_at`, and
`continuity` (what the business does while the agent is killed).

The CLI refuses kills for agents, models, tools or routes that are not in the manifest. Tests
keep the manifest in step with the code: MCP tool names, delegation targets and default
deployments. `owner` is `TBD` everywhere; fill it in.

## Where it is wired in

The checks are calls into `igm_kill_switch` from shared code (see
[Enforcement points](#enforcement-points)):

- **Python**: `igm_shared` (`agent_app`, `message_bus`, `aoai_client`, `mcp_client`), the MCP
  server and its `web_search` tool. With the Unified Audit Envelope (`backend/audit_envelope/`),
  the `agent_app` checks run inside the conversation turn and set its outcome to `killed`.
- **Terraform**: `module "kill_switch"` in `infra/main.tf`; the `igm-kill-switch` fragment is
  included by `infra/modules/apim/policies/agent.xml` and `aoai.xml`; `container_apps` sets
  `KILL_SWITCH_STATE_URL`, `KILL_SWITCH_TOKEN_SCOPE` and `AGENT_ROLE` (also `mcp`); `monitoring`
  outputs `sentinel_workspace_id` for the Sentinel rules.
- **Build and tooling**: the four Dockerfiles install this package; `make install`, CI and
  `docker-compose.yml` (`AGENT_ROLE`) include it; `.env.example` lists the settings;
  `./scripts/test.sh phase7` runs the tests.

The package must be installed wherever `igm_shared` is: `make install` (or
`pip install -e backend/kill_switch`) locally; the Dockerfiles in the images.

## Deploy

1. `make tf-apply`. The `module "kill_switch"` block creates:
   - the two named values;
   - the `igm-kill-switch` policy fragment;
   - the governance API;
   - three Sentinel rules and a saved search.

   The state starts empty. Terraform then ignores its value, so `terraform apply` never
   releases an engaged kill.

2. Rebuild and roll out all four images (`make acr-build rollout`), since `shared/` changed.

## Operating it

The CLI runs as the signed-in operator (`az login`). Writing the state needs **API Management
Service Contributor** on `apim-igmpilot`. Reading the governance endpoint uses an Azure CLI
token for `api://igm-pilot-agents`.

```bash
cd backend/kill_switch
python -m igm_kill_switch status
python -m igm_kill_switch engage agent hr --reason "HR answers leaking restricted docs" \
    --incident INC0012345 --verify
python -m igm_kill_switch engage route '*:web_search' --reason "Bing grounding returning injected content" \
    --incident INC0012346
python -m igm_kill_switch engage model gpt-5-mini --reason "groundedness below threshold" --incident INC0012347
python -m igm_kill_switch engage global '*' --confirm-global --reason "AI control plane compromise" \
    --incident INC0012348 --verify
python -m igm_kill_switch release agent hr --verify
python -m igm_kill_switch verify            # every engaged kill
python -m igm_kill_switch manifest          # the inventory
```

Defaults are `--resource-group rg-igm-architecture-design` and `--apim-name apim-igmpilot`. The
subscription comes from `az account show`. Use `--file PATH` for a local state file.

`verify` prints:
- **Propagation time**: how long until the governance endpoint served the new version.
- **APIM probes**: unauthenticated requests. A killed scope answers 503 with
  `X-IGM-Kill-Switch: engaged`; an open one answers 401. APIM probes cover global, agent
  `supervisor` and APIM-gated models. Other scopes are enforced only inside the services.
- **A KQL query**: shows each replica acknowledging the version and the calls it refused.

Each state entry records `reason`, `incident_id`, `engaged_by` (UPN from the operator's token)
and `engaged_at`. The ARM Activity Log records every write to the named value and who made it.

**Recovery** (design doc §13): releasing only reverses the technical command. Before
releasing, confirm root cause, remediation and re-validation, and get the restoration
authority's approval. Then release, verify with `--released`, and watch the
`kill_switch_blocked` / `agent.tasks` telemetry during the observation period.

## Drills

Local, without Azure:

```bash
export KILL_SWITCH_STATE_URL=file:///tmp/kill-switch.json AGENT_ROLE=hr
python -m igm_kill_switch --file /tmp/kill-switch.json engage agent hr --reason drill
# start a service (uvicorn ...) or run the choke point tests:
python -m pytest backend/tests/kill_switch/test_choke_points.py -v
python -m igm_kill_switch --file /tmp/kill-switch.json release-all
```

Against Azure (production-readiness evidence, Mode 1 route-kill drill):

1. `engage route supervisor:research --incident DRILL-1 --verify`. Ask a web question. The
   answer comes from HR only, and the research specialist logs nothing for it.
2. `engage model gpt-5-mini --verify`. `/openai` probes return 503. The chatbot reports the
   service is unavailable.
3. `engage agent supervisor --verify`. The chatbot gets 503 immediately, from APIM.
4. `release-all`, then `verify --released`. Record the propagation times and the KQL output.

## Telemetry and detection

Security events go to `AppTraces` with `event_category = security`:

| `event_type` | When | Fields |
| --- | --- | --- |
| `kill_switch_state_changed` | A replica reads a new state version (its evidence of enforcement) | `version`, `previous_version`, `kills` (`agent:hr,model:...`), `incident_ids`, `enforcing_agent`, `state_updated_at` |
| `kill_switch_blocked` | A call is refused | `enforcement_point`, `scope`, `target`, `incident_id`, `kill_reason`, `enforcing_agent`, `caller_oid` |

APIM writes a trace (`source igm-kill-switch`, message `Kill switch blocked ...`) for every
call it refuses. The specialist metric `agent.tasks` gains the outcome `killed`. Note that the
existing "specialist failures" alert counts it.

Sentinel rules (in [`infra/modules/kill_switch/main.tf`](../../infra/modules/kill_switch/main.tf)):
- **IGM: Kill switch engaged** (High): one incident per new state version with kills. Check it
  against an approved containment action.
- **IGM: Kill switch failing closed** (Medium): a service cannot read the state.
- **IGM: Calls blocked by the kill switch** (Low): sustained traffic to a killed scope.

Saved search: *Kill switch activity*.

## Configuration

| Variable | Default | Meaning | Azure |
| --- | --- | --- | --- |
| `KILL_SWITCH_STATE_URL` | empty (disabled) | `https://<apim>/governance/kill-switch`, or `file:///path` | all four apps |
| `KILL_SWITCH_TOKEN_SCOPE` | empty | Managed identity token scope for the governance API | `api://igm-pilot-agents/.default` |
| `KILL_SWITCH_REFRESH_SECONDS` | `5` | State cache per replica | — |
| `KILL_SWITCH_MAX_STALE_SECONDS` | `60` | Last good state kept while reads fail; then fail closed | — |
| `KILL_SWITCH_FAIL_MODE` | `closed` | `open` keeps serving when the state is unreadable (dev only) | — |
| `AGENT_ROLE` | empty | This process's `agent_id` | `supervisor`, `hr`, `research`, `mcp` |

## Layout

| Path | What it is |
| --- | --- |
| [`igm_kill_switch/state.py`](igm_kill_switch/state.py) | Kill and state model, matching rules, base64 encoding (named value limit is 4096 characters). |
| [`igm_kill_switch/manifest.py`](igm_kill_switch/manifest.py), [`data/`](igm_kill_switch/data) | Agent manifest models, the manifest and its schema. |
| [`igm_kill_switch/enforcer.py`](igm_kill_switch/enforcer.py) | Polls the state, caches it and fails closed; logs `kill_switch_state_changed`. |
| [`igm_kill_switch/guards.py`](igm_kill_switch/guards.py) | `enforce` / `enforce_http` for the choke points; logs `kill_switch_blocked`. |
| [`igm_kill_switch/controller.py`](igm_kill_switch/controller.py) | APIM named value and file stores (ETag concurrency), engage / release, verification probes. |
| [`igm_kill_switch/cli.py`](igm_kill_switch/cli.py) | `python -m igm_kill_switch`. |
| [`infra/modules/kill_switch/`](../../infra/modules/kill_switch) | Terraform module (outside this directory): named values, policy fragment, governance API, Sentinel rules, saved search. |
| [`backend/tests/kill_switch/`](../tests/kill_switch) | Tests (outside this directory). |

## Tests

```bash
python -m pytest backend/tests/kill_switch -v
```

Result: 128 passed, 0 skipped (2026-11-01). The whole backend suite (`pytest backend/tests`): 432 passed.

[`test_audit_envelope.py`](../tests/kill_switch/test_audit_envelope.py) covers the kill switch and the
Unified Audit Envelope together:
- **Killed turns**: a refused turn is recorded as `turn_completed` with outcome `killed`, under
  the gateway's `X-Turn-Id`. This holds at entry, for global kills and for kills mid-request.
- **Correct labels**: other outcomes are not mislabelled; content-safety blocks stay
  `blocked_input` and crashes stay `error`. Kills at fan-out keep the turn `completed`
  (the user still gets the supervisor's answer); their block events are in the envelope.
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
  cannot run outside APIM.

The rest of the backend suite (`pytest backend/tests`) still passes with the hooks in place.

## Limitations and open items

- **Not deployed yet.** Check these on the first `terraform apply`:
  - APIM Consumption accepts the policy fragment and `include-fragment`.
  - The fragment's C# expression compiles. `JObject`, `Convert.FromBase64String`,
    `Encoding.UTF8` and `Regex` are on APIM's allowed list, but only APIM can confirm.
  - The managed identities can get a token for `api://igm-pilot-agents` without an app role,
    which the governance API requires.
- **Agent-specific tool routes (`hr:ai_search`) are enforced in the calling agent.** MCP cannot
  tell which agent called it (the OBO token's `azp` is the shared agents app). `*:<tool>` and
  agent `mcp` are enforced in MCP itself.
- **The route source on the bus is taken from the message.** `<source>:<specialist>` is checked
  against `task.source`, which a forged message could change. Agent kills and `*:<specialist>`
  do not depend on it.
- **No automatic triggering.** The Sentinel rules detect and evidence kills, but a human engages
  them. Automatic containment (Sentinel → Logic App → this CLI or the ARM call), the authority
  matrix and separation of duties for global kills are next steps (agenda items 3 and 5, design
  facets 7–8).
- **ServiceNow** (agenda item 7): not integrated. `--incident` records the ticket number. Sentinel
  incidents from *Kill switch engaged* can be forwarded to ServiceNow with the Sentinel
  connector once a dev instance is available.
- **No model fallback.** There is no approved paired model, so a model kill stops that model
  outright.
- **Mode 2** (vendor-hosted agents, identity/network containment) is out of scope for
  December.
- The agenda says "single agent using tools, no A2A". This pilot has a supervisor and two
  specialists over Service Bus, so delegation routes are covered too.
