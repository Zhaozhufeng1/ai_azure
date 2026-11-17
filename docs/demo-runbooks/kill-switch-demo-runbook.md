# Kill switch demo runbook

A live, scripted demo of the Mode 1 kill switch against the deployed dev environment. In
about 30 minutes it shows containment at increasing breadth: one delegation route, then one
model, then the whole supervisor agent. It also shows the evidence for each kill and the
release.

Background and every detail: [`backend/kill_switch/README.md`](../../backend/kill_switch/README.md).
This runbook only covers running the demo.

## Contents

- [Demo storyline](#demo-storyline)
- [Roles and screens](#roles-and-screens)
- [Prerequisites](#prerequisites)
- [Rehearsal (day before)](#rehearsal-day-before)
- [Pre-flight (T-15 min)](#pre-flight-t-15-min)
- [Showing it in the UI](#showing-it-in-the-ui)
- [Act 0: Healthy baseline](#act-0-healthy-baseline)
- [Act 1: Kill one route (`supervisor:research`)](#act-1-kill-one-route-supervisorresearch)
- [Act 2: Kill a model (`gpt-5-mini`)](#act-2-kill-a-model-gpt-5-mini)
- [Act 3: Kill the supervisor agent](#act-3-kill-the-supervisor-agent)
- [Act 4 (optional): Global kill](#act-4-optional-global-kill)
- [Act 5: Evidence](#act-5-evidence)
- [Act 6: Recovery](#act-6-recovery)
- [Clean-up and record](#clean-up-and-record)
- [If something goes wrong](#if-something-goes-wrong)

## Demo storyline

| Act | Message to the audience | Command | What the audience sees |
| --- | --- | --- | --- |
| 0 | The system works normally | none | Answers that use both specialists (HR documents and the web) |
| 1 | Start with the narrowest scope: cut one path, keep the rest | `engage route supervisor:research` | HR still answers; research is reported as unavailable |
| 2 | A bad model can be cut for every agent at once | `engage model gpt-5-mini` | The unauthenticated `/openai` probe gets 503; the chatbot says "I encountered an issue …" |
| 3 | The whole assistant can be stopped at the gateway | `engage agent supervisor` | The chatbot shows `Request failed: 503` at once. `curl` without a token gets 503 with `X-IGM-Kill-Switch: engaged` |
| 4 (opt.) | Last resort: global, with an extra confirmation | `engage global '*' --confirm-global` | Everything refused |
| 5 | Every kill is proven and audited | `verify`, KQL, Sentinel, Activity Log | Propagation time, replicas acknowledging the version, block events, alert, who did it |
| 6 | Recovery is a controlled step too | `release-all`, `verify --released` | Normal answers again |

Key points to make:
- **One source of truth.** The APIM named value `kill-switch-state` holds the state. APIM
  applies a change at once. Each service replica re-reads it at most every 5 s.
- **Enforced inline**, at the gateway and at every choke point in the services (task intake,
  inbox worker, delegation, LLM calls, tool calls).
- **Fail closed.** If a service cannot read the state for 60 s, it refuses everything.
- **Accountable.** Every kill records a reason, an incident ID and the operator's UPN. ARM's
  Activity Log records the write, and Sentinel raises an alert.

## Roles and screens

| Who | Does |
| --- | --- |
| Presenter | Narrates and drives the chatbot in the browser |
| Operator (can be the presenter) | Runs the CLI. Needs **API Management Service Contributor** on `apim-igmpilot` |

Have these windows open, arranged side by side. The audience mostly watches the browser
windows (1 and 4). The terminals are the operator's controls.

1. **Browser: the chatbot** (SPA through Front Door,
   `https://afd-igmpilot-g0ewhucug2fbfvc0.a02.azurefd.net/`), signed in as a user in an agent
   user group, **with DevTools docked** (see [Showing it in the UI](#showing-it-in-the-ui)).
2. **Terminal A: operator.** CLI commands.
3. **Terminal B (backup): user's view without the browser.** The `ask` helper and the
   unauthenticated `curl` probes. Use it if the chatbot misbehaves, or for audiences who want
   to see the raw HTTP.
4. **Browser: Azure portal**, one tab each:
   - Log Analytics (the workspace with Sentinel), with the saved search *Kill switch activity*
     (category *IGM Pilot*) open;
   - Sentinel → Incidents;
   - `apim-igmpilot` → Activity log;
   - `apim-igmpilot` → Named values, filtered to `kill-switch`.

## Prerequisites

- `az login` to the tenant and subscription of `rg-igm-architecture-design`.
- The operator account has:
  - **API Management Service Contributor** on `apim-igmpilot`, to write the state;
  - an assignment on the agents app `api://igm-pilot-agents` (through an agent user group), so
    that `verify` can read `GET /governance/kill-switch` and the `ask` helper can call the
    supervisor.
- The kill switch package is installed (`make install`, or
  `pip install -e backend/kill_switch`). Check with:

  ```bash
  python -m igm_kill_switch manifest | head
  ```

- `python3` and `curl` are on the PATH (the helper below uses them).
- The latest images are rolled out. Terraform was applied **before** the images (see
  [Deploy](../../backend/kill_switch/README.md#deploy)).

## Rehearsal (day before)

Run the whole demo once, end to end, and note:

- **Two questions.** One that the router sends to **both** specialists, and one HR-only
  question that always gets a real answer. For example:
  - Both: *"What is our PTO policy, and what are the latest remote-work trends in the news?"*
  - HR only: *"What is the company annual leave policy?"*

  The router is an LLM, so check in the supervisor log (`Session … done: results from [...]`)
  that the first question really goes to `hr` and `research`.
- **Timings.** Answer latency, the `propagation_seconds` from `verify`, and how long it takes
  for events to show in Log Analytics (usually 2–5 min) and for the Sentinel alert to appear
  (the rule runs every 5 min).
- **Release.** Finish with `release-all` and `status` showing no kills.

## Pre-flight (T-15 min)

Terminal A (operator):

```bash
cd ~/repos/IGM_SAE/IGM_pilot1
az account show --query "{sub:name, user:user.name}" -o table
make kill-switch-status
```

`status` must show **no kills**. If any kills are left over, check who engaged them and why
before releasing (`release-all`). Note the current `version`.

Terminal B (user's view). Paste this setup once:

```bash
export APIM=https://apim-igmpilot.azure-api.net
export TOKEN=$(az account get-access-token \
    --resource api://igm-pilot-agents \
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
        grep -iE '^(x-igm-kill-switch|retry-after|x-turn-id):' <<<"$resp"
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
            grep -iE '^(x-igm-kill-switch|retry-after):' <<<"$resp"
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
        | grep -iE '^(HTTP|x-igm-kill-switch)'
}
```

Then:

```bash
probe    # expect HTTP/... 401 and no X-IGM-Kill-Switch header
ask "What is the company annual leave policy?"    # expect a real answer
```

The `TOKEN` lasts about an hour. If `ask` starts returning 401, run the `export TOKEN=...`
line again.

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

To show a request, click it: **Headers → Response Headers** shows `x-igm-kill-switch` and
`retry-after`, and **Response** shows the body.

**What to show, act by act:**

| Act | Chatbot | DevTools (Network, `tasks`) | Portal |
| --- | --- | --- | --- |
| 0 Baseline | A full answer from both specialists | `POST` **202**, then a few `GET` **200** polls; the last one has `"status": "completed"`. "Requests are asynchronous: submit, then poll." | Named values: `kill-switch-state` exists. Activity log: no recent writes |
| 1 Route | Answer from HR only, noting research is unavailable | Same as baseline: **202**, then **200**. "The gateway let the request in; the refusal happened inside, at delegation." | none yet (logs arrive in 2–5 min) |
| 2 Model | "I encountered an issue while processing your request. Please try again later." | Still **202**, then **200**, with the error in the answer. "The front door is still open; the model call was refused inside." | none yet |
| 3 Supervisor | `**Error:** Request failed: 503`, immediately | `POST` **503** (red). Response headers `x-igm-kill-switch: engaged`, `retry-after: 300`. Body `{"error": "Service disabled", "requestId": "…"}`. No `GET` polls follow | Activity log: the *Create or Update Named Value* writes (refresh) |
| 5 Evidence | none | none | Log Analytics, Sentinel and Activity log: see [Act 5](#act-5-evidence) |
| 6 Recovery | A full answer again | `POST` **202** again | Activity log: the release write |

Don't edit the named value in the portal. Its value is base64-encoded JSON, and a hand edit that
isn't valid breaks every APIM call (see [If something goes wrong](#if-something-goes-wrong)). Show
it, then switch to Terminal A for the decoded state (`make kill-switch-status`).

## Act 0: Healthy baseline

**Say:** "Here is the assistant: a supervisor that delegates to an HR specialist (internal
documents) and a research specialist (web search). Every call it makes goes through APIM."

1. In the chatbot, ask the **both-specialists** question. The answer covers both the PTO
   policy and the news. In DevTools, point out the `POST` **202** and the polls that follow.
2. Portal: `apim-igmpilot` → Named values → `kill-switch-state`. "This one value in APIM is
   the kill switch." Then Terminal A: `make kill-switch-status`, which shows it decoded: the
   `version` and the empty `kills` list.

## Act 1: Kill one route (`supervisor:research`)

**Say:** "Suppose the research specialist starts returning injected web content. We don't
stop the assistant. We cut only the supervisor's delegation to research."

Terminal A:

```bash
python -m igm_kill_switch engage route supervisor:research \
    --reason "Demo: research returning untrusted content" \
    --incident DEMO-001 \
    --verify
```

Show in the `verify` output:
- `propagation_seconds`: how long until the governance endpoint served the new version;
- `apim`: says this scope is enforced **in the services only** (APIM cannot see delegations).

Then:

1. In the chatbot, ask the **both-specialists** question again. **Expected:** the answer
   comes from HR only and says research is unavailable. If the router picks research alone,
   the answer is "I encountered an issue while processing your request" (no specialist left).
2. Ask the **HR-only** question. **Expected:** a normal answer. "Everything else keeps
   working."

Release before the next act, so that each effect has one clear cause:

```bash
python -m igm_kill_switch release route supervisor:research --verify
```

## Act 2: Kill a model (`gpt-5-mini`)

**Say:** "Now the model itself misbehaves, for example a groundedness score drops below the
threshold. One command stops it for every agent."

Terminal A:

```bash
python -m igm_kill_switch engage model gpt-5-mini \
    --reason "Demo: groundedness below threshold" \
    --incident DEMO-002 \
    --verify
```

Show in `verify`: the `apim` probe of `/openai/deployments/gpt-5-mini/...` passed (**503**,
`X-IGM-Kill-Switch: engaged`). That request had no token, so APIM refused it **before
authentication**.

In the chatbot, ask the **HR-only** question. **Expected:** "I encountered an issue while
processing your request. Please try again later." Routing falls back to HR, and HR's LLM call
is refused before any HTTP call is made. In DevTools the request still shows **202** and
**200**: the refusal happened inside the services, not at the gateway.

**Say (honest caveat):** "The supervisor still accepts the request and degrades gracefully. A
model kill doesn't close the front door. That's the next scope."

```bash
python -m igm_kill_switch release model gpt-5-mini --verify
```

## Act 3: Kill the supervisor agent

**Say:** "Now we take the whole assistant offline at the gateway, for example during an
active compromise of the supervisor."

Make sure **no question is in progress** in the chatbot. A supervisor kill strands tasks that
are already queued (they end `incomplete`; see
[Enforcement points](../../backend/kill_switch/README.md#enforcement-points)).

Terminal A:

```bash
python -m igm_kill_switch engage agent supervisor \
    --reason "Demo: supervisor containment" \
    --incident DEMO-003 \
    --verify
```

Then:

1. Chatbot: ask anything. **Expected:** `**Error:** Request failed: 503`, immediately.
2. DevTools: click the red `POST tasks` row. Show **Response Headers**
   `x-igm-kill-switch: engaged` and `retry-after: 300`, then **Response**
   `{"error": "Service disabled", "requestId": "…"}`. "APIM refused it. The supervisor never
   saw the request."
3. Terminal B: `probe`. **Expected:** `HTTP/... 503` and `x-igm-kill-switch: engaged`.
   Before the kill, the same request got 401. "This request has no token at all. The kill
   switch runs before authentication, so even an attacker with a stolen token gets nothing."
   (Optional) Terminal B: `ask "What is the company annual leave policy?"` shows the same
   503 from the command line.

Leave this kill engaged for Act 5 (the Sentinel alert takes a few minutes), unless you run
Act 4.

## Act 4 (optional): Global kill

Skip this act unless the audience asks. It also blocks the outbound facades (Key Vault, task
store, Content Safety, MCP) for every service.

```bash
python -m igm_kill_switch engage global '*' \
    --reason "Demo: AI control plane compromise" \
    --incident DEMO-004 \
    --verify
```

Point out that without `--confirm-global` the CLI refuses (exit 2). You can show that first by
running the same command without the flag. `verify` probes both `/supervisor/healthz` and
`/openai`. Both answer 503.

## Act 5: Evidence

**Say:** "Containment we can't prove isn't containment."

1. **State and operator.** Terminal A: `make kill-switch-status`. Each kill shows `reason`,
   `incident_id`, `engaged_by` (the operator's UPN) and `engaged_at`.
2. **Replicas acknowledging it.** In Log Analytics, rerun *Kill switch activity*, or paste the
   `in_app_evidence_kql` from the last `verify` output. Show:
   - `kill_switch_state_changed` from each service (supervisor, hr, research, mcp), with the
     new `Version` and `Kills`;
   - `kill_switch_blocked` with its `Point` (`fan_out` in Act 1, `aoai_client` in Act 2);
   - `apim_blocked` rows: `Kill switch blocked GET /supervisor/healthz: agent:supervisor`.

   Ingestion takes 2–5 min. If the rows are not there yet, show the Act 1 and Act 2 rows
   first.
3. **Alert.** Sentinel → Incidents: **IGM: Kill switch engaged** (High). It shows one row per
   version, with the kills, the incident IDs and the replicas. The rule runs every 5 min, so
   it can take up to about 10 min after the first kill.
4. **Audit trail of the write.** Portal → `apim-igmpilot` → Activity log: the *Create or
   Update Named Value* operations on `kill-switch-state`, with the caller.

## Act 6: Recovery

**Say:** "Releasing reverses only the technical command. In a real incident, we first confirm
the root cause and the fix, and the restoration authority approves. Then:"

Terminal A:

```bash
python -m igm_kill_switch release-all
python -m igm_kill_switch verify agent supervisor --released
python -m igm_kill_switch status
```

`verify --released` expects the probe to answer **401** (open again). `status` shows a new
`version` and no kills.

Then:

1. Chatbot: ask the **both-specialists** question → a normal, complete answer. In DevTools,
   `POST` **202** again, with no `x-igm-kill-switch` header.
2. Terminal B: `probe` → 401, no kill switch header.
3. Portal: refresh the Activity log. The release is the latest write to `kill-switch-state`.

## Clean-up and record

- `make kill-switch-status` shows **no kills**. Do not leave the demo without checking this.
- Close the Sentinel incidents raised by the demo as *Benign Positive – demo* (incident IDs
  `DEMO-*`).
- Record the run in [`test-plan.md`](../../test-plan.md). The README lists "No engaged-kill drill
  in Azure is recorded yet" as an open item, so this demo can close it. Record:

  | Act | Scope | `propagation_seconds` | APIM probe | User saw | Block events (point) |
  | --- | --- | --- | --- | --- | --- |
  | 1 | `route supervisor:research` | | in-app only | | |
  | 2 | `model gpt-5-mini` | | 503 | | |
  | 3 | `agent supervisor` | | 503 | | |
  | 6 | released | | 401 | | |

## If something goes wrong

| Symptom | Do |
| --- | --- |
| Pre-flight `ask` answers "I encountered an issue …" | Don't start. Check `make kill-switch-status` for leftover kills, then the troubleshooting table in the [README](../../backend/kill_switch/README.md#troubleshooting). Look for "Kill switch state could not be read" in the logs: a service is failing closed |
| `engage` fails with `Unknown agent/model/route` | Typo. `python -m igm_kill_switch manifest` lists the valid IDs |
| `engage` fails with a 403 from ARM | The operator lacks API Management Service Contributor on `apim-igmpilot` |
| `verify` times out: `did not serve version N` | The operator is not assigned to the agents app, or the token is stale. Check the `curl` in the README troubleshooting table. The kill is still engaged: APIM enforces it whether or not `verify` succeeds |
| `verify` probe returns 401 when it should be blocked | APIM hasn't applied it yet. Run `python -m igm_kill_switch verify` again a few seconds later |
| Act 1 answer still includes research | The replica caches the state for up to 5 s. Ask again. Also check that the router chose research (supervisor log) |
| The chatbot hangs on a question after Act 3 | The question was in progress when the kill landed. Expected (task stranded). Refresh the page after the release |
| Sentinel alert not there yet | Normal: up to about 10 min. Come back to it at the end |
| Anything unexpected while kills are engaged | `python -m igm_kill_switch release-all`, then `status`. That returns the system to normal within about 5 s |
| `kill-switch-state` broken (every APIM call errors) | Restore the empty state: `az apim nv update --named-value-id kill-switch-state --value eyJ2ZXJzaW9uIjowLCJ1cGRhdGVkX2F0IjoiIiwia2lsbHMiOltdfQ==` (with `-g rg-igm-architecture-design -n apim-igmpilot`) |
