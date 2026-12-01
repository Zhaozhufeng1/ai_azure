# Kill switch demo runbook

A live, scripted demo of the Mode 1 kill switch against the deployed dev environment. In
about 45 minutes it shows containment at increasing breadth: one delegation route, then one
model, then a kill that Sentinel proposes and a person approves by email, then the whole
supervisor agent. It also shows the evidence for each kill and the release.

Background and every detail: [`backend/kill_switch/README.md`](../../backend/kill_switch/README.md).
This runbook only covers running the demo.

Other demos: [audit envelope](audit-envelope-demo-runbook.md),
[agent evals](agent-eval-demo-runbook.md),
[access-trimmed knowledge base](KB-access-trimming-demo-runbook.md).

## Contents

- [Demo storyline](#demo-storyline)
- [Roles and screens](#roles-and-screens)
- [Prerequisites](#prerequisites)
- [Rehearsal (day before)](#rehearsal-day-before)
- [Pre-flight (T-15 min)](#pre-flight-t-15-min)
- [Showing it in the UI](#showing-it-in-the-ui)
- [Act 0: Healthy baseline](#act-0-healthy-baseline)
- [Act 1: Kill one route (`supervisor:research`)](#act-1-kill-one-route-supervisorresearch)
- [Act 2: Kill a model (`gpt-6-luna`, then its fallback)](#act-2-kill-a-model-gpt-6-luna-then-its-fallback)
- [Act 3: Automatic containment, approved by email](#act-3-automatic-containment-approved-by-email)
- [Act 4: Kill the supervisor agent](#act-4-kill-the-supervisor-agent)
- [Act 5 (optional): Global kill](#act-5-optional-global-kill)
- [Act 6: Evidence](#act-6-evidence)
- [Act 7: Recovery](#act-7-recovery)
- [Clean-up and record](#clean-up-and-record)
- [If something goes wrong](#if-something-goes-wrong)

## Demo storyline

| Act | Message to the audience | Command | What the audience sees |
| --- | --- | --- | --- |
| 0 | The system works normally | none | Answers that use both specialists (HR documents and the web) |
| 1 | Start with the narrowest scope: cut one path, keep the rest | `engage route supervisor:research` | HR still answers; research is reported as unavailable |
| 2 | A bad model can be cut for every agent at once, and the approved fallback takes over | `engage model gpt-6-luna`, then `engage model gpt-5-mini` | The unauthenticated `/openai` probe gets 503; the chatbot keeps answering on `gpt-5-mini` (`llm.fallback` spans); with the fallback killed too, the error "I encountered an issue …" (task `failed`) |
| 3 | Sentinel can contain a threat by itself, but only after a person approves | none: Sentinel → playbook → approval email → job (the trigger is planted at the end of Act 0) | Two users' blocked web searches → a Sentinel incident → an approval email → **Approve** → `route *:web_search` engaged by `automation`; web questions stop, HR still answers |
| 4 | The whole assistant can be stopped at the gateway | `engage agent supervisor` | The chatbot shows `Request failed: 503` at once. `curl` without a token gets 503 with `X-STSS-Kill-Switch: engaged` |
| 5 (opt.) | Last resort: global, with an extra confirmation | `engage global '*' --confirm-global` | Everything refused |
| 6 | Every kill is proven and audited | `verify`, `agents`, KQL, Sentinel, Activity Log, playbook run | Propagation time, each agent's live status, replicas acknowledging the version, block events, alerts, who did it (an operator, or automation with the approver's name) |
| 7 | Recovery is a controlled step too, and always a person's | `release-all`, `verify --released` | Normal answers again; every agent `active` |

After each `engage` and `release`, Terminal B's `agents` shows the registry's view of the same
state (`GET /governance/agents`): `active`, `restricted` (a route kill on the agent) or
`blocked` (an agent or global kill).

Key points to make:
- **One source of truth.** The APIM named value `kill-switch-state` holds the state. APIM
  applies a change at once. Each service replica re-reads it at most every 5 s.
- **Enforced inline**, at the gateway and at every choke point in the services (task intake,
  inbox worker, delegation, LLM calls, tool calls).
- **Fail closed.** If a service cannot read the state for 60 s, it refuses everything.
- **Accountable.** Every kill records a reason, an incident ID and the operator's UPN. ARM's
  Activity Log records the write, and Sentinel raises an alert.
- **Visible.** `GET /governance/agents` lists every agent in the registry
  (`infra/agents.yaml`) with its owner and live status, read from the same named value. It
  stays readable while everything is killed.
- **Automatic, but not unattended.** Sentinel may propose one kill (`route *:web_search`, for
  web egress blocked across users). It is engaged only after an approver answers the email.
  Automation can never engage a global or supervisor kill, never releases, and engages at most
  3 kills an hour.

## Architecture

The components the demo touches (dev names, `name_prefix = stsspilot`):

```
 Terminal A: operator                         Sentinel (workspace log-stsspilot)
 python -m stss_kill_switch                      rule "STSS: Web egress blocked across users
 engage | release | release-all | status          (automatic containment)"
   │ ARM PATCH (API Management                    │ automation rule "STSS: Automatic
   │  Service Contributor)                        ▼  containment (kill switch)"
   │                                         Logic App la-stsspilot-kill-switch
   │                                           approval email (con-stsspilot-office365)
   │                                              │ Approve
   │                                              ▼
   │                                         Job caj-stsspilot-kill-switch (same CLI,
   │                                           id-stsspilot-kill-switch; allowed kills
   │                                           only, ≤ 3 an hour, never release)
   ▼                                              ▼ ARM PATCH
 ┌───────────────────────────────────────────────────────────────────────────────┐
 │ APIM apim-stsspilot: named value kill-switch-state (base64 JSON state)         │
 │  fragment stss-kill-switch, before authentication:                             │
 │    /supervisor, /openai, outbound facades → 503 + X-STSS-Kill-Switch: engaged  │
 │  GET /governance/kill-switch   full state (services, verify)                  │
 │  GET /governance/agents        registry + live status (agents helper)         │
 └───────────────────────────────────────────────────────────────────────────────┘
   │ /supervisor (POST /a2a/tasks)              ▲ each replica re-reads ≤ every 5 s;
   ▼                                            │ fails closed after 60 s unread
 Supervisor ── Service Bus ──► hr, research ── APIM /mcp ──► MCP (ai_search, web_search)
   checks: task intake, inbox worker, fan_out (routes), aoai_client (models),
           mcp_client / mcp.tools_call (tools)
   │ kill_switch_state_changed, kill_switch_blocked (AppTraces); APIM "Kill switch blocked"
   ▼
 Log Analytics: saved search "Kill switch activity" → Sentinel "STSS: Kill switch engaged"
```

What each act engages, and where it is refused:

```
 Act  Kill                       Refused at                        The user sees
 1    route supervisor:research  supervisor fan_out (in-app only)  HR answers; research unavailable
 2    model gpt-6-luna           APIM /openai + aoai_client        same answers, on gpt-5-mini
      model gpt-5-mini           APIM /openai + aoai_client        Error: "I encountered an issue …"
 3    route *:web_search         mcp_client, mcp.tools_call        web questions fail; HR answers
      (Sentinel → email →        (in-app only)
       Approve → job)
 4    agent supervisor           APIM /supervisor, before auth     Request failed: 503
 5    global *                   APIM and every service            everything refused
 7    release-all                (new version, no kills)           normal answers
```

## Roles and screens

| Who | Does |
| --- | --- |
| Presenter | Narrates and drives the chatbot in the browser |
| Operator (can be the presenter) | Runs the CLI. Needs **API Management Service Contributor** on `apim-stsspilot` |
| Second user (Act 3) | A colleague, or the presenter in a second browser profile, signed in as a **different** test user in the research agent user group (*STSS Demo C (researcher)* is there for this). Sentinel only proposes a kill when **at least two users** are blocked |
| Approver (Act 3) | Receives the approval email and clicks **Approve**. Must be listed in `kill_switch_approvers` in `infra/env/dev/stage.tfvars` (an individual address: answers from anyone else don't count) |

Have these windows open, arranged side by side. The audience mostly watches the browser
windows (1 and 4). The terminals are the operator's controls.

1. **Browser: the chatbot** (SPA through Front Door,
   `https://afd-stsspilot-g0ewhucug2fbfvc0.a02.azurefd.net/`), signed in as a user in an agent
   user group, **with DevTools docked** (see [Showing it in the UI](#showing-it-in-the-ui)).
2. **Terminal A: operator.** CLI commands.
3. **Terminal B (backup): user's view without the browser.** The `ask` helper and the
   unauthenticated `curl` probes. Use it if the chatbot misbehaves, or for audiences who want
   to see the raw HTTP.
4. **Browser: Azure portal**, one tab each:
   - Log Analytics (the workspace with Sentinel), with the saved search *Kill switch activity*
     (category *STSS Pilot*) open;
   - Sentinel → Incidents;
   - `apim-stsspilot` → Activity log;
   - `apim-stsspilot` → Named values, filtered to `kill-switch`;
   - Logic App `la-stsspilot-kill-switch` → Run history (the containment playbook, Act 3);
   - Container Apps job `caj-stsspilot-kill-switch` → Execution history (Act 3).
5. **The approver's mailbox** (Outlook on the web), for the approval email in Act 3.
6. **Second user's browser** (another profile or an InPrivate window), with the chatbot
   signed in as the second test user.

## Prerequisites

- `az login` to the tenant and subscription of `rg-stss-architecture-design`.
- The operator account has:
  - **API Management Service Contributor** on `apim-stsspilot`, to write the state;
  - membership of an agent user group (`infra/env/dev/people/agent-users/`) or an environment
    group. The agents app doesn't require assignment (Entra ID Free); APIM's platform access
    gate admits the operator's token only through these groups. Without one, `verify`, `ask`
    and `agents` get **403** ("You do not have access to the STSS assistant yet …").
- The kill switch package is installed (`make install`, or
  `pip install -e backend/kill_switch`). Check with:

  ```bash
  python -m stss_kill_switch manifest | head
  ```

- `python3` and `curl` are on the PATH (the helper below uses them).
- The latest images are rolled out. Terraform was applied **before** the images (see
  [Deploy](../../backend/kill_switch/README.md#deploy)).
- **Automatic containment is turned on** in dev (steps in
  [Automatic containment](../../backend/kill_switch/README.md#automatic-containment)):
  - `kill_switch_automation_enabled = true` and `kill_switch_approvers` in
    `infra/env/dev/stage.tfvars`, **applied** (the Sentinel automation rule exists only after
    the apply);
  - `make access-apply` was run (the grants that let Sentinel run the playbook and the
    playbook start the job);
  - the job image `jobs/kill-switch` is built;
  - the Outlook connection `con-stsspilot-office365` is authorized.

  The pre-flight checks all of these.
- **Two test users** in the research agent user group
  (`infra/env/dev/people/agent-users/research.yaml`): the presenter's account and the second
  user's. The presenter must also be in the HR group (`hr.yaml`) for the both-specialists and
  HR-only questions. Membership comes from the people files, applied with `make access-plan`
  and `make access-apply` after the pull request merges. Sign in again afterwards: the groups
  claim is read when the token is issued.

## Rehearsal (day before)

Run the whole demo once, end to end, and note:

- **Two questions.** One that the router sends to **both** specialists, and one HR-only
  question that always gets a real answer. For example:
  - Both: *"What is our PTO policy, and what are the latest remote-work trends in the news?"*
  - HR only: *"What is the company annual leave policy?"*

  The router is an LLM, so check in the supervisor log (`Session … done: results from [...]`)
  that the first question really goes to `hr` and `research`.
- **The trigger question for Act 3.** A question that the router sends to research **and**
  whose web query the outbound check blocks. The check blocks email addresses, phone numbers,
  US social security numbers, IBANs and money amounts of 1,000 or more (dev has no
  restricted-term list). Candidates:
  - *"Search the web for public information about jane.doe@example.com"*
  - *"Search the web: what bonus is typical for a senior engineer on a $150,000 salary?"*

  The supervisor rewrites each message before delegating it, so check that the email address
  or amount survives into the query. The chatbot should answer "The research assistant
  couldn't search for this. Try rephrasing without internal details.", and this query should
  show one row per question:

  ```kusto
  AppTraces
  | where TimeGenerated > ago(30m)
  | where tostring(Properties.event_type) == "outbound_blocked"
  | project TimeGenerated, User = tostring(Properties.caller_oid), Rule = tostring(Properties.rule)
  ```

- **Act 3 timing.** Note how long it takes from the last blocked question to the incident, and
  to the approval email (expect 5–10 min: log ingestion plus the rule's 5-minute schedule).
  That is the time Acts 1 and 2 have to fill.
- **Timings.** Answer latency, the `propagation_seconds` from `verify`, and how long it takes
  for events to show in Log Analytics (usually 2–5 min) and for the Sentinel alert to appear
  (the rule runs every 5 min).
- **Release.** Finish with `release-all` and `status` showing no kills. Close the rehearsal's
  Sentinel incidents.
- **Rehearse at least an hour before the demo.** Automation engages at most 3 kills an hour,
  and the detection rule looks back 15 minutes. Rehearsal blocks that are still in the window
  would raise an incident before the demo starts.

## Pre-flight (T-15 min)

Terminal A (operator):

```bash
cd ~/repos/STSS_SAE/STSS_pilot1
az account show --query "{sub:name, user:user.name}" -o table
make kill-switch-status
```

`status` must show **no kills**. If any kills are left over, check who engaged them and why
before releasing (`release-all`). Note the current `version`.

Check automatic containment (Terminal A):

```bash
RG=rg-stss-architecture-design

# The approval email's connection: expect "Connected".
az resource show -g "$RG" \
    --resource-type Microsoft.Web/connections \
    -n con-stsspilot-office365 \
    --query "properties.statuses[0].status" -o tsv

# The Sentinel automation rule: expect "STSS: Automatic containment (kill switch)   True".
az rest --method get \
    --url "https://management.azure.com/subscriptions/$(az account show --query id -o tsv)/resourceGroups/$RG/providers/Microsoft.OperationalInsights/workspaces/log-stsspilot/providers/Microsoft.SecurityInsights/automationRules?api-version=2023-02-01" \
    --query "value[].[properties.displayName, properties.triggeringLogic.isEnabled]" -o tsv

# The job exists and runs a built image.
az containerapp job show -g "$RG" -n caj-stsspilot-kill-switch \
    --query "properties.template.containers[0].image" -o tsv
```

If the connection isn't `Connected`, authorize it (portal → API connections →
`con-stsspilot-office365` → Edit API connection → Authorize → Save). If the automation rule is
missing, automatic containment was not applied: skip Act 3 and present it from the slides.

In Log Analytics, run the `outbound_blocked` query from the rehearsal. It must return **no rows
in the last 15 minutes**; otherwise Sentinel may raise an incident before Act 3. Make sure both
test users are signed in to the chatbot (window 1 and window 6).

Terminal B (user's view). Paste this setup once:

```bash
export APIM=https://apim-stsspilot.azure-api.net
export TOKEN=$(az account get-access-token \
    --resource api://stss-pilot-agents \
    --query accessToken -o tsv)

# ask "<question>": submit to the supervisor, then poll until the task finishes.
# A refused POST or poll prints its status, kill switch header and body.
ask() {
    local payload resp code body id status i
    payload=$(python3 -c \
        'import json, sys; print(json.dumps({"message": {"role": "user", "content": sys.argv[1]}}))' \
        "$1")
    resp=$(curl -s -i -X POST "$APIM/supervisor/a2a/tasks" \
        -H "Authorization: Bearer $TOKEN" \
        -H "Content-Type: application/json" \
        -d "$payload" | tr -d '\r')
    code=$(head -1 <<<"$resp" | awk '{print $2}')
    if [ "$code" != "202" ]; then
        echo "POST -> $code"
        grep -iE '^(x-stss-kill-switch|retry-after|x-turn-id):' <<<"$resp"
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
            grep -iE '^(x-stss-kill-switch|retry-after):' <<<"$resp"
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

# probe: the gateway's view without any token (open = 401, killed = 503 + header).
probe() {
    curl -s -o /dev/null -D - "$APIM/supervisor/healthz" \
        | tr -d '\r' \
        | grep -iE '^(HTTP|x-stss-kill-switch)'
}

# agents: each registered agent's live status, from GET /governance/agents.
agents() {
    curl -s "$APIM/governance/agents" \
        -H "Authorization: Bearer $TOKEN" \
        | python3 -c '
import json, sys
raw = sys.stdin.read()
try:
    body = json.loads(raw)
    ks = body["kill_switch"]
except (ValueError, KeyError):
    sys.exit(raw)
models = ", ".join(ks["models"]) or "-"
print("version", ks["version"], "  global:", ks["global"], "  killed models:", models)
for a in body["agents"]:
    kills = ", ".join(
        " ".join(x for x in (k["scope"], k["target"], k["incident_id"]) if x)
        for k in a["kills"]
    ) or "-"
    print("  %-11s %-10s %s" % (a["name"], a["status"], kills))
'
}
```

Then:

```bash
probe    # expect HTTP/... 401 and no X-STSS-Kill-Switch header
agents   # expect supervisor, hr, research, mcp all "active"; the same version as status
ask "What is the company annual leave policy?"    # expect a real answer
```

The `TOKEN` lasts about an hour. If `ask` starts returning 401, run the `export TOKEN=...`
line again. A **403** with "You do not have access …" means the operator is in no agent user
group or environment group (see [Prerequisites](#prerequisites)).

In Log Analytics, run the saved search *Kill switch activity* over the last hour. It should be
quiet apart from `kill_switch_state_changed` events from replica start-ups.

## Showing it in the UI

The chatbot shows the user's experience. Its DevTools show the same HTTP evidence as the `ask`
helper, so you can run the whole user's side from the browser.

**Set up the chatbot window** (Edge or Chrome):

1. Sign in and start a **New Chat**. Increase the zoom (Ctrl/Cmd +) so the room can read it.
2. Open DevTools (F12) and dock it at the bottom. Open the **Network** tab.
3. Tick **Preserve log**, select the **Fetch/XHR** filter and type `tasks` in the filter box.
   Only the chatbot's calls to the supervisor remain:
   - `POST …/supervisor/a2a/tasks` submits the question;
   - `GET …/supervisor/a2a/tasks/<id>` polls for the answer.
4. Right-click the column headers and add **Status** if it is not shown.

To show a request, click it: **Headers → Response Headers** shows `x-stss-kill-switch` and
`retry-after`, and **Response** shows the body.

**What to show, act by act:**

| Act | Chatbot | DevTools (Network, `tasks`) | Portal |
| --- | --- | --- | --- |
| 0 Baseline | A full answer from both specialists | `POST` **202**, then a few `GET` **200** polls; the last one has `"status": "completed"`. "Requests are asynchronous: submit, then poll." | Named values: `kill-switch-state` exists. Activity log: no recent writes |
| 1 Route | Answer from HR only, noting research is unavailable | Same as baseline: **202**, then **200**. "The gateway let the request in; the refusal happened inside, at delegation." | none yet (logs arrive in 2–5 min) |
| 2 Model | `**Error:** I encountered an issue while processing your request. Please try again later.` | Still **202**, then **200** polls; the last one has `"status": "failed"`. "The front door is still open; the model call was refused inside." | none yet |
| 3 Automatic | Before: blocked web questions answer "The research assistant couldn't search for this …". After the approval: a web question gets the error "I encountered an issue …" (task `failed`); an HR question still gets a real answer | **202**, then **200** for both: the refusal is inside (the research specialist's tool call) | Sentinel incident and its comments; the approval email; Logic App run history; job execution `Succeeded`; Activity log write by the job's identity |
| 4 Supervisor | `**Error:** Request failed: 503`, immediately | `POST` **503** (red). Response headers `x-stss-kill-switch: engaged`, `retry-after: 300`. Body `{"error": "Service disabled", "requestId": "…"}`. No `GET` polls follow | Activity log: the *Create or Update Named Value* writes (refresh) |
| 6 Evidence | none | none | Log Analytics, Sentinel and Activity log: see [Act 6](#act-6-evidence) |
| 7 Recovery | A full answer again | `POST` **202** again | Activity log: the release write |

Don't edit the named value in the portal. Its value is base64-encoded JSON, and a hand edit that
isn't valid breaks every APIM call (see [If something goes wrong](#if-something-goes-wrong)). Show
it, then switch to Terminal A for the decoded state (`make kill-switch-status`).

## Act 0: Healthy baseline

**Say:** "Here is the assistant: a supervisor that delegates to an HR specialist (internal
documents) and a research specialist (web search). Every call it makes goes through APIM."

1. In the chatbot, ask the **both-specialists** question. The answer covers both the PTO
   policy and the news. In DevTools, point out the `POST` **202** and the polls that follow.
2. Portal: `apim-stsspilot` → Named values → `kill-switch-state`. "This one value in APIM is
   the kill switch." Then Terminal A: `make kill-switch-status`, which shows it decoded: the
   `version` and the empty `kills` list. Terminal B: `agents`. "The registry: every agent, its
   owner, and whether it's running. All `active`."
3. **Plant the trigger for Act 3** (about 2 minutes). Sentinel needs time to notice it, so start
   it now. In window 1 (presenter) and window 6 (second user), ask the rehearsed **trigger
   question** until there are **at least 5 blocked questions in total from the two users**
   (for example 3 and 2). Each answer is "The research assistant couldn't search for this. Try
   rephrasing without internal details."

   **Say:** "That's a guardrail working: an email address or a salary figure never leaves the
   tenant. One user hitting it is a user problem. Several users in a few minutes suggests the
   component itself is being used to leak data. Keep an eye on the approver's inbox."

   Do this **before Act 1**: Act 1 cuts the route to research, and Act 2 kills the router's
   model, so trigger questions asked then never reach web search.

## Act 1: Kill one route (`supervisor:research`)

**Say:** "Suppose the research specialist starts returning injected web content. We don't
stop the assistant. We cut only the supervisor's delegation to research."

Terminal A:

```bash
python -m stss_kill_switch engage route supervisor:research \
    --reason "Demo: research returning untrusted content" \
    --incident DEMO-001 \
    --verify
```

Show in the `verify` output:
- `propagation_seconds`: how long until the governance endpoint served the new version;
- `apim`: says this scope is enforced **in the services only** (APIM cannot see delegations).

Terminal B: `agents`. **Expected:** `supervisor` and `research` are `restricted`, with the kill
`route supervisor:research DEMO-001`; `hr` and `mcp` stay `active`.

Then:

1. In the chatbot, ask the **both-specialists** question again. **Expected:** the answer
   comes from HR only and says research is unavailable. If the router picks research alone,
   the chatbot shows the error "I encountered an issue while processing your request" (no
   specialist left: the task fails).
2. Ask the **HR-only** question. **Expected:** a normal answer. "Everything else keeps
   working."

Release before the next act, so that each effect has one clear cause:

```bash
python -m stss_kill_switch release route supervisor:research --verify
```

## Act 2: Kill a model (`gpt-6-luna`, then its fallback)

**Say:** "Now the model itself misbehaves, for example a groundedness score drops below the
threshold. One command stops it for every agent, and the approved fallback model takes over."

Terminal A:

```bash
python -m stss_kill_switch engage model gpt-6-luna \
    --reason "Demo: groundedness below threshold" \
    --incident DEMO-002 \
    --verify
```

Show in `verify`: the `apim` probe of `/openai/deployments/gpt-6-luna/...` passed (**503**,
`X-STSS-Kill-Switch: engaged`). That request had no token, so APIM refused it **before
authentication**.

In the chatbot, ask the **HR-only** question. **Expected:** a normal answer. Every agent's LLM
call to `gpt-6-luna` is refused and retried on `gpt-5-mini`, the approved paired model in the
manifest (`"fallback": "gpt-5-mini"`). Show it in Phoenix or App Insights: each `llm.chat` span
on `gpt-5-mini` has `llm.fallback = true` and `llm.fallback.reason =
kill_switch:model:gpt-6-luna`, and `SecurityEvents` has the `kill_switch_blocked` events for
`gpt-6-luna`.

Terminal B: `agents`. **Expected:** `killed models: gpt-6-luna`, and every agent still
`active`: a model kill isn't attached to one agent, it stops that model for all of them.
Phoenix and the LLM judge are unaffected: they use the separate eval deployments
(`gpt-6-luna-eval`, `gpt-5-mini-eval`), which have their own model IDs in the kill switch.

**Say:** "Users didn't notice. Now suppose the fallback is suspect too."

```bash
python -m stss_kill_switch engage model gpt-5-mini \
    --reason "Demo: fallback also suspect" \
    --incident DEMO-002 \
    --verify
```

Ask the HR-only question again. **Expected:** `**Error:** I encountered an issue while
processing your request. Please try again later.` The supervisor's router call is refused on
both models before any HTTP call is made, so nothing is routed and the task fails (outcome
`error`). In DevTools the request still shows **202** and **200** polls, the last with
`"status": "failed"`: the refusal happened inside the services, not at the gateway.

**Say (honest caveat):** "The supervisor still accepts the request and degrades gracefully. A
model kill doesn't close the front door. That's Act 4."

```bash
python -m stss_kill_switch release model gpt-5-mini --verify
python -m stss_kill_switch release model gpt-6-luna --verify
```

## Act 3: Automatic containment, approved by email

**Say:** "So far a person ran every kill. Now Sentinel proposes one by itself, from the blocked
web searches at the start, and a named approver decides by email."

This act starts when the approval email arrives, usually 5–10 minutes after the trigger, so
during or after Act 2. If it hasn't arrived by the end of Act 2, see
[If the email is late](#if-the-email-is-late).

1. **The incident.** Portal → Sentinel → Incidents: **STSS: Web egress blocked across users
   (automatic containment)** (High). Open it and show the details: `Blocks`, `Users` (at least
   2) and `Tool = web_search`.
2. **The playbook.** Logic App `la-stsspilot-kill-switch` → Run history: a run is **Running**.
   Open it. The designer shows each step and stops at *Send approval email*, waiting. "No
   inbound endpoint, no stored password for Azure: the playbook uses its own managed
   identity."
3. **The approval email.** In the approver's mailbox: *[STSS kill switch] Approve automatic
   containment: route \*:web_search (incident N)*. Read it out: what will be killed, for
   **every user**, until an operator releases it, and that no answer within 15 minutes engages
   nothing. Click **Approve**.

   **Say:** "Automation can propose. A person decides. And even approved, automation can only
   engage kills listed in Terraform, never the supervisor or a global kill, never a release,
   and at most 3 an hour. The job enforces those rules itself, whatever the playbook asks."
4. **The kill.** About a minute later:
   - Container Apps job `caj-stsspilot-kill-switch` → Execution history: one execution,
     **Succeeded**. It ran the same CLI as the operator, with `--verify`.
   - Terminal A: `make kill-switch-status`. The kill `route *:web_search` shows:
     - `reason`: `auto: Sentinel STSS: Web egress blocked across users (automatic containment) (approved by <approver>)`;
     - `incident_id`: `SENTINEL-<n>`;
     - `engaged_by`: `automation (<object ID of the job's identity>)`.

     `agents` (Terminal B) still shows every agent `active`: `*:web_search` names a tool, not an
     agent, so the registry's status doesn't reflect it. Show tool kills with `status`.
   - Sentinel incident → Comments: *Automatic containment: kill `route *:web_search`.
     Approval: Approve by … Succeeded*, with the command to release it.
5. **The effect.** In the chatbot:
   - a web question (for example *"What are the latest remote-work trends in the news?"*) →
     the error "I encountered an issue while processing your request. Please try again
     later." (the research specialist's only tool is refused, so no answer: task `failed`);
   - the **HR-only** question → a normal answer. "We contained one tool, for everyone, and
     nothing else."
6. **Release, by hand.** Automation never releases.

   ```bash
   python -m stss_kill_switch release route '*:web_search' --verify
   ```

**Repeat emails.** The detection rule runs every 5 minutes over the last 15, and the same
blocks can raise a second and third incident, each with its own email. Click **Reject** on
those: nothing more is engaged, and the run still succeeds. (Approving is harmless too: the job
reports `already_engaged`.) Don't leave one unanswered: after 15 minutes that raises
*STSS: Automatic containment failed* (High), which is noise in the demo.

**Optional variant: reject.** To show the human veto instead, click **Reject** on the first
email. The incident comment says *Approval: Reject*, nothing is engaged, and web questions keep
getting answers.

### If the email is late

- Check the trigger: run the `outbound_blocked` query from the rehearsal. Fewer than 5 rows, or
  only one user, means the rule won't fire. Ask more trigger questions from both windows.
- Check Sentinel → Incidents. No incident 10 minutes after the last block: the rows may not be
  ingested yet. Continue with Act 4 and come back after Act 7.
- An incident but no playbook run: the automation rule is missing or disabled (pre-flight
  check), or `make access-apply` wasn't run, so Sentinel can't start the playbook.
- A playbook run that failed at the email: the Outlook connection isn't authorized (pre-flight
  check). Show the run and the *Automatic containment failed* alert. That's the system failing
  safe: nothing was engaged.

If you return to this act after Act 7, the supervisor kill is released, so the chatbot works
again for step 5.

## Act 4: Kill the supervisor agent

**Say:** "Now we take the whole assistant offline at the gateway, for example during an
active compromise of the supervisor."

Make sure **no question is in progress** in the chatbot. A supervisor kill strands tasks that
are already queued (they end `incomplete`; see
[Enforcement points](../../backend/kill_switch/README.md#enforcement-points)).

Terminal A:

```bash
python -m stss_kill_switch engage agent supervisor \
    --reason "Demo: supervisor containment" \
    --incident DEMO-003 \
    --verify
```

Then:

1. Chatbot: ask anything. **Expected:** `**Error:** Request failed: 503`, immediately.
2. DevTools: click the red `POST tasks` row. Show **Response Headers**
   `x-stss-kill-switch: engaged` and `retry-after: 300`, then **Response**
   `{"error": "Service disabled", "requestId": "…"}`. "APIM refused it. The supervisor never
   saw the request."
3. Terminal B: `probe`. **Expected:** `HTTP/... 503` and `x-stss-kill-switch: engaged`.
   Before the kill, the same request got 401. "This request has no token at all. The kill
   switch runs before authentication, so even an attacker with a stolen token gets nothing."
   (Optional) Terminal B: `ask "What is the company annual leave policy?"` shows the same
   503 from the command line.
4. Terminal B: `agents`. **Expected:** `supervisor` is `blocked`, with the kill and
   `DEMO-003`; the others are `active`. "The governance API never runs the kill switch check,
   so we can still see the state while the assistant is down."

Leave this kill engaged for Act 6 (the Sentinel alert takes a few minutes), unless you run
Act 5.

## Act 5 (optional): Global kill

Skip this act unless the audience asks. It also blocks the outbound facades (Key Vault, task
store, Content Safety, MCP) for every service.

```bash
python -m stss_kill_switch engage global '*' \
    --reason "Demo: AI control plane compromise" \
    --incident DEMO-004 \
    --verify
```

Point out that without `--confirm-global` the CLI refuses (exit 2). You can show that first by
running the same command without the flag. `verify` probes both `/supervisor/healthz` and
`/openai`. Both answer 503.

## Act 6: Evidence

**Say:** "Containment we can't prove isn't containment."

1. **State and operator.** Terminal A: `make kill-switch-status`. Each kill shows `reason`,
   `incident_id`, `engaged_by` (the operator's UPN, or `automation (…)` for Act 3's kill, whose
   `reason` names the approver) and `engaged_at`. Terminal B: `agents` shows the same kills
   per agent, without `engaged_by`: the registry view leaves people's names out, the full state
   is for operators.
2. **Replicas acknowledging it.** In Log Analytics, rerun *Kill switch activity*, or paste the
   `in_app_evidence_kql` from the last `verify` output. Show:
   - `kill_switch_state_changed` from each service (supervisor, hr, research, mcp), with the
     new `Version` and `Kills`;
   - `kill_switch_blocked` with its `Point` (`fan_out` in Act 1, `aoai_client` in Act 2,
     `mcp_client` in Act 3);
   - `apim_blocked` rows: `Kill switch blocked GET /supervisor/healthz: agent:supervisor`.

   Ingestion takes 2–5 min. If the rows are not there yet, show the Act 1 and Act 2 rows
   first.
3. **Alert.** Sentinel → Incidents: **STSS: Kill switch engaged** (High). It shows one row per
   version, with the kills, the incident IDs and the replicas. The rule runs every 5 min, so
   it can take up to about 10 min after the first kill.
4. **Audit trail of the write.** Portal → `apim-stsspilot` → Activity log: the *Create or
   Update Named Value* operations on `kill-switch-state`, with the caller. Act 3's write was
   made by the job's managed identity `id-stsspilot-kill-switch`; the others by the operator.
5. **The automatic decision, end to end** (Act 3). Every step left a record:
   - the detection incident and its comment (approval decision, approver, kill, job
     execution);
   - the playbook run (Logic App run history; also in Log Analytics, `AzureDiagnostics`,
     category `WorkflowRuntime`);
   - the job execution and its log (the CLI's `verify` output);
   - the kill's `reason`, `incident_id` and `engaged_by` in the state.

## Act 7: Recovery

**Say:** "Releasing reverses only the technical command. In a real incident, we first confirm
the root cause and the fix, and the restoration authority approves. Then:"

Terminal A:

```bash
python -m stss_kill_switch release-all
python -m stss_kill_switch verify agent supervisor --released
python -m stss_kill_switch status
```

`verify --released` expects the probe to answer **401** (open again). `status` shows a new
`version` and no kills.

Then:

1. Chatbot: ask the **both-specialists** question → a normal, complete answer. In DevTools,
   `POST` **202** again, with no `x-stss-kill-switch` header.
2. Terminal B: `probe` → 401, no kill switch header. `agents` → every agent `active`, no
   killed models.
3. Portal: refresh the Activity log. The release is the latest write to `kill-switch-state`.

## Clean-up and record

- `make kill-switch-status` shows **no kills**. Do not leave the demo without checking this.
- Close the Sentinel incidents raised by the demo as *Benign Positive – demo*: the kill
  switch incidents (`DEMO-*`, `SENTINEL-*` kills) and every *Web egress blocked across users*
  incident from Act 3.
- Answer or ignore any approval email still open. Unanswered ones end after 15 minutes with
  nothing engaged, and raise *STSS: Automatic containment failed*; close that incident too.
- Record the run in [`test-plan.md`](../../test-plan.md). The README lists "No engaged-kill drill
  in Azure is recorded yet" as an open item, so this demo can close it. Record:

  | Act | Scope | `propagation_seconds` | APIM probe | User saw | Block events (point) |
  | --- | --- | --- | --- | --- | --- |
  | 1 | `route supervisor:research` | | in-app only | | |
  | 2 | `model gpt-6-luna` (fallback answers) | | 503 | | |
  | 2 | `model gpt-5-mini` (both killed) | | 503 | | |
  | 3 | `route *:web_search` (automatic) | | in-app only | | |
  | 4 | `agent supervisor` | | 503 | | |
  | 7 | released | | 401 | | |

  For Act 3, also record: time from the last blocked question to the incident, to the email,
  and from **Approve** to the kill in `status`.

## If something goes wrong

| Symptom | Do |
| --- | --- |
| Pre-flight `ask` answers "I encountered an issue …" | Don't start. Check `make kill-switch-status` for leftover kills, then the troubleshooting table in the [README](../../backend/kill_switch/README.md#troubleshooting). Look for "Kill switch state could not be read" in the logs: a service is failing closed |
| `engage` fails with `Unknown agent/model/route` | Typo. `python -m stss_kill_switch manifest` lists the valid IDs |
| `engage` fails with a 403 from ARM | The operator lacks API Management Service Contributor on `apim-stsspilot` |
| `verify` times out: `did not serve version N` | The operator's token is refused (403 from the platform access gate: in no agent user group or environment group) or stale. Check the `curl` in the README troubleshooting table. The kill is still engaged: APIM enforces it whether or not `verify` succeeds |
| `ask` or `agents` returns 403 "You do not have access …" | The signed-in user is in no agent user group or environment group, or was added after the token was issued. Check the people files, then `az login` again and re-export `TOKEN` |
| The second user's chatbot shows "You do not have access …" | They aren't in an agent user group. Use *STSS Demo C (researcher)*, or add them to `research.yaml` (pull request, then `make access-plan` and `make access-apply`) |
| `verify` probe returns 401 when it should be blocked | APIM hasn't applied it yet. Run `python -m stss_kill_switch verify` again a few seconds later |
| Act 1 answer still includes research | The replica caches the state for up to 5 s. Ask again. Also check that the router chose research (supervisor log) |
| The chatbot hangs on a question after Act 4 | The question was in progress when the kill landed. Expected (task stranded). Refresh the page after the release |
| Sentinel alert not there yet | Normal: up to about 10 min. Come back to it at the end |
| Act 3: no incident, no email, or a failed playbook run | See [If the email is late](#if-the-email-is-late) |
| Act 3: approved, but the job execution **Failed** | Open the execution's log. `refused` with "automatic kills in the last hour" means the rate limit (3 an hour) was reached, for example by the rehearsal: engage the kill by hand (`python -m stss_kill_switch engage route '*:web_search' --reason "..." --incident ...`) and say so. Any other error: the playbook run and the incident comment show it, and *Automatic containment failed* fires |
| Act 3: web questions still answered after the kill | The research specialist caches the state for up to 5 s: ask again. Check `status` shows `route *:web_search` |
| Anything unexpected while kills are engaged | `python -m stss_kill_switch release-all`, then `status`. That returns the system to normal within about 5 s. It also releases Act 3's automatic kill: automation never re-engages a released kill unless a new incident is approved |
| `kill-switch-state` broken (every APIM call errors) | Restore the empty state: `az apim nv update --named-value-id kill-switch-state --value eyJ2ZXJzaW9uIjowLCJ1cGRhdGVkX2F0IjoiIiwia2lsbHMiOltdfQ==` (with `-g rg-stss-architecture-design -n apim-stsspilot`) |
