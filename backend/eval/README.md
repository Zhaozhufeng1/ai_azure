# Agent eval platform (Arize Phoenix)

Phoenix keeps its own store of **agent workflow traces**: what each agent did
in a conversation turn (routing, delegation to specialists, tool calls, LLM
calls) with redacted inputs and outputs. It holds no HTTP, Service Bus plumbing,
logs or metrics. Those stay in Application Insights and the audit envelope.

On top of those traces, it provides:

| | Where |
|---|---|
| Trace browsing, annotation, datasets, experiments | Phoenix UI (`terraform output phoenix_url`: Front Door with the WAF) |
| User thumbs up/down on each turn | Phoenix trace annotation `user_feedback` (curator step 7, `phoenix_feedback.py`) |
| Release regression gates | `make eval-experiment` (golden dataset → agents → evaluators) |
| LLM-judged production turns | `make eval-annotate` (span annotations `helpfulness`, `groundedness`) |
| Turn → trace deep links | `PhoenixTraceUrl` in `StssRecentTurns`, `StssTurnTimeline`, `StssTurnEnvelope`; `phoenix_trace_url` on each rating row |
| Stakeholder view | Azure workbook **STSS agent evals** (scores over releases, online scores, ratings) |

```
 agents ─spans─▶ stss_shared.eval_tracing ─(redacted, workflow only)─▶ Phoenix ◀─ stss-eval (datasets,
   │                  │                                    OTLP /v1/traces ▲ ▲     experiments, judges)
   │                  └─(no content attributes)─▶ App Insights             │ │
   └─ ratings ─▶ feedback table ─▶ curator (step 6: trace ID, step 7) ─────┘ └─ people (Entra sign-in)

 Phoenix playground, assistant, LLM evaluators ─▶ APIM /openai  gpt-6-luna-eval
   (phoenix_llm_enabled; managed identity)          (falls back to gpt-5-mini-eval in APIM)
```

How it is reached:

```
 people, stss-eval ─▶ Front Door + WAF ─▶ ca-<prefix>-phoenix-edge ─▶ ca-<prefix>-phoenix
                     (afd-<prefix>-      (nginx: X-Azure-FDID only)  (internal ingress; sidecar
                      phoenix)                                        entra-assertion; PostgreSQL
                                                                      psql-<prefix>-phoenix)
 agents, curator ──────────── inside the Container Apps environment ──────────▲
```

## Data rules

- **Redacted, always.** Every text goes through `stss_shared.redaction.redact()`,
  in two layers:
  - at the source (`eval_tracing.set_input/set_output/...`);
  - again in the exporter (`PhoenixSpanExporter`), which covers every string
    attribute, event and status message. A span that cannot be redacted is
    dropped, never sent as is.

  The eval runner redacts datasets, experiment outputs and judge explanations
  the same way. Redaction is pattern based (tokens, emails, SSNs, cards,
  phones). Names and free-text details are not detected, so Phoenix holds
  answers built from HR documents. Give Phoenix access only to people who may
  read them.
- **Workflow only.** A span goes to Phoenix only if it has an OpenInference kind
  (`eval_tracing.mark`) and a turn ID. Caller identities (`caller.oid`,
  `caller.groups`) are removed, and `session.id` is the conversation.
- **Kept forever.** Phoenix has no retention policy
  (`PHOENIX_DEFAULT_RETENTION_POLICY_DAYS=0`). The PostgreSQL server and
  database have `prevent_destroy`, storage auto-grows, and an alert fires at
  80% storage use. Point-in-time restore keeps 35 days of backups.
- **App Insights is unchanged.** The same spans reach it without the content
  attributes (`eval_tracing.without_content`).

> **Phoenix 21 permissions:** members and admins can delete traces and whole
> projects in the UI and API. Members also need that role to annotate. Keep
> the `phoenix:` `member:` and `admin:` lists short; viewers are read-only. The
> agents' system API key can also delete through the REST API. It lives only in
> Key Vault and the apps.

## What a turn looks like in Phoenix

```
supervisor                    AGENT  root (the inbox task; HTTP parent dropped)
├─ llm.chat / llm.embed       LLM, EMBEDDING  (context rewrite, memory)
├─ route                      CHAIN  output {"targets": [...]}
├─ fan_out                    CHAIN
│  └─ delegate.hr             CHAIN  (Service Bus publish)
│     └─ hr                   AGENT  (specialist inbox task)
│        └─ hr.answer         CHAIN
│           ├─ ai_search      TOOL   (MCP call: arguments, results)
│           └─ llm.chat       LLM    (messages, tokens)
├─ general                    CHAIN  (simple questions answered by the supervisor)
└─ llm.chat                   LLM    (aggregation)
```

## Rollout (per stage)

1. Push the image: `make phoenix-image`, or run `deploy.yml` by hand with
   only `phoenix` ticked (it skips the rollout while the app doesn't exist).
   Then set `phoenix_enabled = true` in
   `infra/env/<stage>/stage.tfvars`, then run `make tf-plan tf-apply`. Phoenix
   starts empty and migrates its database on first start. People open it
   through Front Door (`terraform output phoenix_url`), from any network.
2. Add the `phoenix:` users (`admin:`, `member:`, `viewer:`) to
   `infra/env/<stage>/people/app-roles.yaml` (see `infra/env/people.example/`)
   in a pull request, merge, then run `make access-plan access-apply`. This also gives operators Key Vault
   Secrets Officer for the next step.
3. `make phoenix-ingest-key`: Phoenix mints a system API key, which is stored in
   Key Vault as `phoenix-ingest-key` (through Front Door, from any network).
4. Set `phoenix_export_enabled = true` and apply. The agents and the curator now
   read the key from Key Vault. Agents export immediately; ratings follow on the
   next curator run.
5. `make eval-dataset` uploads the golden set; `make eval-experiment
   LABEL=<release>` runs it.

Rotate the key with `make phoenix-ingest-key` again (apps pick up the new
version within 30 minutes), then revoke the old key in Phoenix (Settings → API
keys).

Upgrade Phoenix: change the pin in `phoenix/requirements.txt` (`arize-phoenix[pg,azure]`,
now 21.3.0, moved together with `pydantic-ai-slim`) and merge to
`main`. CD deploys Phoenix only when `backend/eval/phoenix/` changed in the
push (or when run by hand with `phoenix` ticked): it builds the image and rolls
Phoenix's two containers (`phoenix`, `entra-assertion`) and the edge app to it. By hand: `make phoenix-image phoenix-rollout`. Phoenix
migrates the database forward, and there is no way back, so read the release
notes first.

## Sign-in

Phoenix signs users in with Entra ID only (no local passwords). Its app
registration has three app roles, `Phoenix.Admin`, `Phoenix.Member` and
`Phoenix.Viewer`, assigned in `infra/access` (key `phoenix:` of
`people/app-roles.yaml`; users only, not groups). Phoenix syncs the role on every
sign-in, and unassigned users are refused. The app has no client secret: the
`entra-assertion` sidecar writes the container app's managed identity token to a
shared volume, and Phoenix sends it as the client assertion (a federated
credential on the app).

If your tenant does not let users consent to `openid profile email`, grant admin
consent once on the `<prefix>-phoenix` app registration.

## Phoenix's model

Only with `phoenix_llm_enabled = true` (default `false`; on in dev). The playground, the
assistant and LLM evaluators then call Azure OpenAI through APIM `/openai`
(`AZURE_OPENAI_ENDPOINT` = the APIM gateway), keyless (Phoenix's managed identity, which is
kill switch agent `phoenix` in `kill-switch-agent-ids`). Without it the assistant is off and
the playground has no provider. Two deployments are open to Phoenix, and no other:

| Deployment | Model | Role |
| --- | --- | --- |
| `gpt-6-luna-eval` (`aoai_phoenix_deployment`) | `gpt-6-luna` | Phoenix's default |
| `gpt-5-mini-eval` (`aoai_eval_deployment`) | `gpt-5-mini` | Its fallback, and the LLM judge's model |

**Fallback, in APIM** (Phoenix has none of its own): a call to `gpt-6-luna-eval`
goes to `gpt-5-mini-eval` instead when `gpt-6-luna-eval` is killed (`engage model
gpt-6-luna-eval`), or answers 429 or 5xx (one retry). Not when `gpt-5-mini-eval`
is killed too. The response then has `X-STSS-Model-Fallback: gpt-5-mini-eval`,
and App Insights a trace record (`stss-model-fallback`).

**Default, per person:** Phoenix keeps the model choice in the browser, not on
the server, so each person picks it once:

- Assistant: its settings → **Model** → Azure OpenAI, deployment
  `gpt-6-luna-eval`. Phoenix may warn that the model has not been verified with
  the assistant; it works through the same API.
- Playground and LLM evaluators: provider Azure OpenAI, and `gpt-6-luna-eval` in
  **Deployment Name** (the gear icon next to the model).

GPT-5 and GPT-6 models reject a non-default `temperature`: leave it unset.

## The runner: `stss-eval`

Install it with `pip install -e backend/shared -e backend/eval` (`make install`
does this). The `make eval-*` targets read the settings from terraform outputs;
see `stss_eval/settings.py`.

```
 golden.jsonl ─▶ datasets.py ─(redacted)─▶ Phoenix dataset
 experiment.py, per example:
   agent.py ─▶ APIM /supervisor  POST /a2a/tasks (your token, X-Turn-Id eval-…), poll the task
   phoenix_api.py ─▶ the turn's trace in Phoenix (route, retrieved context)
   evaluators.py (code) + judge.py ─▶ APIM /openai  JUDGE_DEPLOYMENT (gpt-5-mini-eval)
 summary.py: gates (exit 1), the experiment in Phoenix, records ─▶ App Insights (workbook)
 online.py: recent root spans ─▶ judge.py ─▶ span annotations helpfulness, groundedness
```

Settings (environment, `stss_eval/settings.py`):

| Variable | Default | `make eval-*` sets it from |
|---|---|---|
| `PHOENIX_URL`, `PHOENIX_API_KEY` | required | `phoenix_url`; the Key Vault secret `phoenix-ingest-key` |
| `PHOENIX_PROJECT_NAME` | `stss-agents` | `phoenix_project_name` |
| `APIM_BASE_URL` | required for experiments and judges | `apim_gateway_url` |
| `AGENT_API_URL`, `AGENT_API_SCOPE` | `{APIM_BASE_URL}/supervisor`, `api://stss-pilot-agents/.default` | — |
| `JUDGE_DEPLOYMENT`, `AOAI_API_VERSION` | `gpt-5-mini-eval`, `2024-06-01` | `aoai_eval_deployment` |
| `APP_INSIGHTS_CONNECTION_STRING` | none (no workbook report, a warning) | `app_insights_connection_string` |

The CLI (`stss-eval`, or `python -m stss_eval`; exit 0 ok, 1 a gate failed, 2 a usage or
configuration error):

```
stss-eval dataset upload PATH --name NAME [--append]
stss-eval dataset from-feedback --name NAME [--days 7] [--rating down|up] [--limit 500] [--append]
stss-eval experiment --dataset NAME [--label L] [--gate NAME=MIN ...] [--no-judge] [--no-report]
stss-eval annotate [--hours 24] [--limit 100] [--dry-run] [--no-report]
```

| Command | What it does |
|---|---|
| `make eval-dataset [EVAL_FILE=… EVAL_DATASET=… APPEND=1]` | Upload a golden JSONL file (`datasets/golden.jsonl` format: `id`, `question`, `expected_route`, `reference`, `must_mention`, `must_not_mention`, `tags`) |
| `make eval-feedback-dataset EVAL_DATASET=thumbs-down [DAYS=7]` | Dataset of turns users rated down; add reference answers in the UI |
| `make eval-experiment [EVAL_DATASET=golden LABEL=v1.4]` | Ask the deployed agents each question (through APIM, as you), read each turn's trace (route, retrieved context), evaluate, check gates; exit 1 if a gate fails |
| `make eval-annotate [HOURS=24]` | LLM-judge recent completed turns and annotate them (skips turns already judged; `groundedness` only for turns with retrieved context) |

Evaluators (`stss_eval/evaluators.py`), with their default gate (lowest acceptable
mean score):

| Evaluator | Kind | Gate |
|---|---|---|
| `answered` | code | 0.95 |
| `route_match` | code | 0.9 |
| `mentions` | code | 0.8 |
| `avoids` | code | 1.0 |
| `correctness` | LLM judge | 0.7 |
| `groundedness` | LLM judge | 0.8 |
| `helpfulness` | LLM judge | none |

Override a gate with `--gate name=min`.

Running experiments needs:

- membership of an agent user group (or an environment group), to pass APIM's platform access
  gate on `/supervisor`;
- the Agent role (`ingestion:` in `people/app-roles.yaml`), for the judge on `/openai`. The judge runs on the
  eval platform's own deployment, `gpt-5-mini-eval` (`JUDGE_DEPLOYMENT`, from terraform output
  `aoai_eval_deployment`), never the agents' `gpt-6-luna` or its fallback `gpt-5-mini`;
- the Phoenix key (from Key Vault, or `PHOENIX_API_KEY`).

Experiment turns use `eval-…` turn IDs and no conversation ID, so they are not
added to your chat history. They appear in Phoenix and the audit envelope like
any other turn.

Answers depend on the runner's own groups. The `acl-comp-bands` example assumes
you are **not** in `hr-admins`.

## Demo

The client demo (chatbot, Phoenix UI and workbook, including the feedback loop) is in
[`docs/demo-runbooks/agent-eval-demo-runbook.md`](../../docs/demo-runbooks/agent-eval-demo-runbook.md).

## Files

```
backend/shared/stss_shared/eval_tracing.py   span marking, redacting exporter, App Insights stripping
backend/audit_envelope/curator/phoenix_feedback.py   ratings → Phoenix annotations (curator step 7)
backend/eval/stss_eval/                      the runner: cli, settings, datasets, agent (APIM client),
                                            experiment, evaluators, judge, online, phoenix_api,
                                            summary (gates, workbook records), redaction, tokens
backend/eval/datasets/golden.jsonl          starter golden set (sample HR documents)
backend/eval/phoenix/                       Phoenix image + Entra assertion sidecar + edge (nginx, edge/)
infra/modules/phoenix/                      Phoenix and edge apps, Front Door endpoint, PostgreSQL, Entra app, alert, workbook
```
