# Backend

Python services for the STSS Pilot multi-agent system: a **supervisor** agent that routes a user's
question to **specialist** agents over Azure Service Bus, an **MCP server** that gives the
specialists governed access to data (AI Search, web search, Key Vault, Blob Storage), a scheduled
**memory job** that builds users' opt-in long-term memory, and the **ingestion** paths that build
the HR search index. Everything shares one installable library, `stss_shared`, plus the kill
switch package `stss_kill_switch`.

All services are FastAPI apps (Python 3.11+, `uvicorn`), deployed as Azure Container Apps.
**Service Bus is in front of every agent**: users reach only the supervisor's intake (through APIM
`/supervisor`), which accepts the request with `202 Accepted` and queues it; the supervisor's inbox
worker and the specialists get their work only from Service Bus, and the browser polls for the
answer. **APIM fronts every outbound HTTP call** of the agents and the MCP server: Azure OpenAI
(`/openai`: Entra token with the `Agent` app role, no subscription key) and, in Azure, the facades
`/content-safety`, `/keyvault`, `/tables`, `/blob`, `/search`, `/foundry` and `/mcp`
(`infra/apim_outbound.tf`), which validate the caller's own Entra token and forward it unchanged,
so each backend still authorizes the caller's managed identity. Only Service Bus (AMQP), Entra
token requests and telemetry bypass APIM. No service holds a secret or a key in Azure.

Two cross-cutting controls run inside every service:

- the **kill switch** ([`kill_switch/`](kill_switch/README.md)): every service polls one state
  document through APIM and refuses killed calls at each choke point (agent entry, delegation,
  bus task, LLM call, tool call), failing closed when it cannot read the state;
- the **Unified Audit Envelope** ([`audit_envelope/`](audit_envelope/README.md)): each user
  prompt is a *conversation turn* whose IDs (`X-Turn-Id`, `X-Conversation-Id`) travel as
  OpenTelemetry baggage across HTTP and Service Bus and are stamped on every span and log line.

Infrastructure is in [../infra](../infra/README.md); the test plan is in
[../test-plan.md](../test-plan.md).

## Contents

- [Layout](#layout)
- [Architecture](#architecture)
- [Request flow](#request-flow)
- [Identity and tokens](#identity-and-tokens)
- [Shared library: `stss_shared`](#shared-library-stss_shared)
- [Kill switch in the services](#kill-switch-in-the-services)
- [Conversation turns (audit envelope hooks)](#conversation-turns-audit-envelope-hooks)
- [Agents](#agents)
- [Message bus (Service Bus)](#message-bus-service-bus)
- [Telemetry contract](#telemetry-contract)
- [Configuration (environment variables)](#configuration-environment-variables)
- [Local development](#local-development)
- [Building and deploying images](#building-and-deploying-images)
- [Testing](#testing)
- [Troubleshooting](#troubleshooting)
- [Known gaps](#known-gaps)

## Layout

| Path | What it is |
| --- | --- |
| [`shared/stss_shared/`](shared/stss_shared) | Shared library, installed into every image (`pip install shared`). Package metadata and dependencies in [`shared/pyproject.toml`](shared/pyproject.toml). |
| [`agents/supervisor/`](agents/supervisor) | Supervisor agent: accepts user requests (`POST /a2a/tasks` → 202, `GET /a2a/tasks/{id}`), and its inbox worker (subscription `supervisor-inbox`) routes with the LLM, fans out over Service Bus, aggregates the answers and stores the result. Serves each user's conversation history (`/conversations`, owner only), answer ratings (`PUT /conversations/{id}/turns/{turn}/feedback`) and memory setting (`/memory/settings`); once a day purges history after 90 days (long-term memory is built by the memory job, not here). |
| [`agents/specialist_hr/`](agents/specialist_hr) | HR specialist: consumes the `hr` subscription (no HTTP task endpoint), answers from the access-controlled HR index via MCP `ai_search`. |
| [`agents/specialist_research/`](agents/specialist_research) | Research specialist: consumes the `research` subscription (no HTTP task endpoint), answers from MCP `web_search`. |
| [`mcp_server/`](mcp_server) | MCP-style tool server: `ai_search`, `web_search`, `key_vault`, `storage_docs`. See [mcp_server/README.md](mcp_server/README.md). |
| [`kill_switch/`](kill_switch) | Agent / Route / Model / Global kill switch: enforcement package `stss_kill_switch` (state and matching rules, in-process enforcer, choke-point guards), operator CLI (`python -m stss_kill_switch`), agent manifest. Installed into every image next to `stss_shared` ([`kill_switch/pyproject.toml`](kill_switch/pyproject.toml)). Tests in [`tests/kill_switch/`](tests/kill_switch) (Phase 7), Terraform in `infra/modules/kill_switch`. See [kill_switch/README.md](kill_switch/README.md) and [Kill switch in the services](#kill-switch-in-the-services). |
| [`audit_envelope/`](audit_envelope) | Unified Audit Envelope: the curator job (one record per conversation turn in `StssTurnEnvelope_CL`), its JSON Schema and a KQL runner. Its hooks in the services are `stss_shared.turn_context` and `telemetry`. Tests in [`tests/audit_envelope/`](tests/audit_envelope) (Phase 8), Terraform in `infra/modules/audit_envelope`. See [audit_envelope/README.md](audit_envelope/README.md) and [Conversation turns](#conversation-turns-audit-envelope-hooks). |
| [`eval/`](eval) | Eval platform on Arize Phoenix: the runner `stss-eval` (datasets, experiments with release gates, LLM judges, online evals), the golden dataset, and the Phoenix image (`eval/phoenix/`). The services' side is `stss_shared.eval_tracing`. Tests in [`tests/eval/`](tests/eval), Terraform in `infra/modules/phoenix`. See [eval/README.md](eval/README.md). |
| [`ingestion_local/`](ingestion_local) | Operators' document ingestion: uploads the sample HR corpus to blobs and the `hr-docs` index. Documents only. See [ingestion_local/README.md](ingestion_local/README.md). |
| [`ingest_docs/`](ingest_docs) | Event-driven document ingestion: an Azure Function that indexes each blob event of the `hr-docs` container. See [ingest_docs/README.md](ingest_docs/README.md). |
| [`memory_job/`](memory_job) | Long-term memory: the scheduled job that builds it (`caj-<prefix>-memory-builder`, own identity) and the operators' `create-index`. See [memory_job/README.md](memory_job/README.md). |
| [`tests/`](tests) | pytest suite (946 tests: 686 top-level, 169 in `tests/kill_switch/`, 55 in `tests/audit_envelope/`, 36 in `tests/eval/`), run by [`../scripts/test.sh`](../scripts/test.sh) phases 2–4, 7 and 8 (every file) and in full by CI (`.github/workflows/ci.yml`). |

Each agent and the MCP server has its own `Dockerfile` and `requirements.txt`. Each Dockerfile
installs `/app/shared`, then `/app/kill_switch`, then the service's `requirements.txt` (build
context `backend/`). The requirements files only repeat the web stack (`fastapi`, `uvicorn`,
`httpx`, `pydantic`, `python-jose`, `azure-identity`; MCP also `azure-ai-agents` and `aiohttp` for
`web_search`; the other tools call AI Search, Key Vault and Blob Storage over REST with `httpx`);
the kill switch package needs only `fastapi`, `httpx`, `pydantic` and `azure-identity`; the rest
of the dependency set comes from `shared/pyproject.toml`:

`fastapi`, `uvicorn[standard]`, `httpx`, `pydantic`, `python-jose[cryptography]`, `cryptography`,
`azure-identity`, `azure-servicebus`, `opentelemetry-api`, `opentelemetry-sdk`,
`opentelemetry-instrumentation-fastapi`, `opentelemetry-instrumentation-httpx`,
`azure-monitor-opentelemetry-exporter`, `opentelemetry-exporter-otlp-proto-http` (Phoenix,
`eval_tracing`). The package also ships `stss_shared/data/doc_index_schema.json`
([`doc_index`](#doc_index)).

The memory job's Dockerfile installs only `shared/` and `kill_switch/` and runs
`python /app/job/memory_job.py build` as `nobody` (no web server).

## Architecture

Four layers, each traced to code below: the services and how they talk, the components inside
each service, the `stss_shared` modules they are built from, and how the supervisor assembles
context and memory. The [Request flow](#request-flow) then follows one request through all of
them.

### Services

```
Browser (SPA, MSAL)
  |  /supervisor/a2a/tasks, /supervisor/conversations, /supervisor/memory/settings
  v
Front Door + WAF --> APIM /supervisor/*  (agent.xml: kill switch, validate-jwt,
  |                                       stss-platform-access, gateway token, turn headers)
  v
supervisor  (ca-<prefix>-supervisor, external ingress)
  HTTP API (intake)     InboxWorker                 fan_out (in the InboxWorker's handler)
    |                     ^                           |                   ^
    | publish request     | sub supervisor-inbox      | publish request   | sub supervisor-replies
    | target supervisor   | target = 'supervisor'     | target hr and/or  | message_type =
    | source gateway      | AND request               | research          | 'reply'
    v                     |                           v                   |
=================== Service Bus topic agent-tasks (sessions, TTL 5 min) ===================
        | sub hr: target = 'hr'                  | sub research: target = 'research'
        v                                        v
hr  (ca-<prefix>-hr, internal)              research  (ca-<prefix>-research, internal)
  AgentWorker; publish reply -> topic         AgentWorker; publish reply -> topic
        |                                        |
        +-------- POST {gw}/mcp/tools/call (the user's MCP token) ---------+
                                     |
                                     v
APIM /mcp --> MCP server (ca-<prefix>-mcp; ai_search, web_search, key_vault, storage_docs)
                --> {gw}/search, {gw}/foundry, {gw}/keyvault, {gw}/blob

Every agent:  APIM /openai (own identity, Agent role), {gw}/content-safety,
              {gw}/keyvault (task-token keys), GET {APIM}/governance/kill-switch
Supervisor:   {gw}/tables (tasks, history, ratings), {gw}/feedback-blob, {gw}/search (memory)

Scheduled and event-driven (no user traffic):
  caj-<prefix>-memory-builder   memory_job.py build: {gw}/tables (conversations) ->
                                APIM /openai, {gw}/content-safety -> {gw}/search (memory index)
  caj-<prefix>-turn-curator     audit_envelope/curator: one envelope per turn, rating traces,
                                ratings to Phoenix
  caj-<prefix>-kill-switch      python -m stss_kill_switch engage ..., started by the Sentinel
                                playbook (automatic containment; kill_switch package only)
  ingest_docs (Azure Function)  blob event (queue) -> {gw}/blob -> APIM /openai -> {gw}/search
```

The agents talk to each other only through Service Bus; no agent calls another over HTTP. The
user's own token stops at the supervisor's intake: what travels on the bus is an MCP-only token,
sealed per recipient ([`task_token`](#task_token)). Each app has its own user-assigned managed
identity; the APIM facades forward each caller's token unchanged
([APIM outbound facades](#apim-outbound-facades)).

### Inside each service

```
supervisor  (agents/supervisor/app.py on stss_shared.agent_app, accept_tasks=True)
  HTTP API
    POST /a2a/tasks  require_gateway, validate_token, check_rate_limit -> start_turn
                     -> enforce_http(a2a_tasks) -> moderate_text(prompt)
                     -> task_intake.submit_task: obo.exchange_token -> task_token.seal
                        -> task_store.save -> MessageBusPublisher.publish        -> 202
    GET  /a2a/tasks/{id}                          -> task_store.load (owner only)
    /conversations[/{id}], DELETE /conversations  -> conversation_store, memory_store
    PUT  /conversations/{id}/turns/{turn}/feedback -> feedback_store.rate_turn
    /memory/settings                              -> conversation_store, memory_store
  lifespan
    InboxWorker (task_intake; an AgentWorker on supervisor-inbox)
      _process  attached(trace context) -> stale check -> enforce(agent_worker)
                -> _authorize: open_sealed (own key), verify_token (MCP aud, delegated)
      _run      task_store.update(working) -> handle_inbox_task -> answer_with_memory:
                  context.load -> assemble/rewrite for the aggregation
                  -> _route (AoaiClient.chat; prompt from registry)
                     general:      _answer_general (enforce general)
                     specialists:  _questions -> WorkflowOrchestrator.fan_out
                                   -> aggregate (AoaiClient.chat)
                -> moderate_text(answer), _moderated_replies (each reply)
      _reply    _record_history (conversation_store.record_turn) -> task_store.update
                -> context.update_summaries -> record_turn_completed
    purge_history_daily -> conversation_store.purge_expired (every 24 h)

hr, research  (agents/specialist_*/app.py on agent_app, accept_tasks=False)
  HTTP API: /healthz, /.well-known/agent-card.json only
  lifespan: AgentWorker("hr" | "research")
    _process  attached(trace context) -> stale check -> enforce(agent_worker)
              -> _authorize: open_sealed (own key), verify_token, authorize_delegation
              -> handle_message_bus_task:
                   hr        McpClient.call_tool(ai_search) -> AoaiClient.chat
                             -> {"content", "document_groups"}
                   research  McpClient.call_tool(web_search) -> (blocked: its message)
                             -> AoaiClient.chat -> {"content", "document_groups": []}
              -> _reply (same session, message_type reply) -> complete / dead-letter

mcp server  (mcp_server/app.py; own FastAPI app, no agent_app)
  POST /tools/call  validate_user_token -> check_rate_limit -> enforce_http(mcp.tools_call)
                    -> moderate_text(arguments) -> tool:
                         ai_search     {gw}/search, filtered on the token's groups
                         web_search    outbound_check -> enforce(mcp.web_search)
                                       -> Foundry agent with Bing grounding ({gw}/foundry)
                         key_vault     KEY_VAULT_SECRET_POLICY -> {gw}/keyvault
                         storage_docs  ACL check on blob metadata -> {gw}/blob
  GET  /tools, /healthz

memory job  (memory_job/memory_job.py build)
  memory_builder.build_memories: conversation_store.all_conversations -> memory_enabled
    -> build_conversation: conversation_pieces -> AoaiClient.chat (distil) -> moderate_text
       -> memory_store.delete_conversation -> AoaiClient.embed -> memory_store.upsert
    -> mark_memory_built -> memory_store.delete_orphans
```

### Shared library modules

Who imports whom inside `stss_shared` (a module imports only from lower levels; most also import
`config`, omitted above level 1; "lazily" = inside a function):

```
6  agent_app          -> task_intake, a2a, auth, rate_limiter, content_safety, task_store,
                         conversation_store, memory_store, feedback_store, telemetry,
                         turn_context, redaction, [KS]
5  task_intake        -> message_bus, context, conversation_store, labels, task_store, auth,
                         obo, task_token, content_safety, telemetry, turn_context,
                         redaction, [KS]
4  message_bus        -> auth, delegation, obo, task_token, telemetry, turn_context,
                         eval_tracing, azure_auth, redaction, [KS]
   context            -> memory_store, conversation_store, labels, content_safety
                         (aoai_client, lazily)
   memory_builder     -> memory_store, conversation_store, labels, content_safety
                         (aoai_client, lazily)
   feedback_store     -> conversation_store, task_store, auth, azure_auth, redaction
3  auth               -> telemetry
   rate_limiter       -> telemetry
   aoai_client        -> telemetry, eval_tracing, azure_auth, [KS]
   mcp_client         -> telemetry, eval_tracing, obo, [KS]
   memory_store       -> conversation_store, labels, azure_auth
2  telemetry          -> eval_tracing, turn_context (azure_auth, lazily)
   a2a                -> registry, obo
   conversation_store -> task_store, labels
1  labels, registry, delegation, obo                 -> config
   content_safety, key_vault, task_token, task_store -> azure_auth, config
   eval_tracing                                      -> redaction
   doc_index                                         (azure_auth, lazily)
0  config  azure_auth  turn_context  redaction  clock              (no stss_shared imports)
```

`[KS]` is `stss_kill_switch`; its enforcer in turn imports `stss_shared.azure_auth` (lazily) for the
state token, so both packages must be installed. What each entry point imports:

- supervisor: `agent_app`, `a2a`, `task_intake`, `message_bus`, `context`, `conversation_store`,
  `labels`, `registry`, `clock`, `aoai_client`, `eval_tracing`, `telemetry`, `turn_context`;
- specialists: `agent_app`, `a2a`, `message_bus`, `mcp_client`, `aoai_client`, `eval_tracing`,
  `telemetry` (research also `clock`);
- MCP server: `auth`, `rate_limiter`, `content_safety`, `redaction`, `telemetry`, and in its
  tools `azure_auth` and `config`;
- memory job: `memory_builder`, `azure_auth`, `telemetry`;
- ingestion: `doc_index`, `aoai_client`, `config` (`ingestion_local`), `azure_auth`
  (`ingest_docs`); the eval runner reuses `redaction`, `eval_tracing` and the user-facing texts
  of `agent_app` and `task_intake`.

### Context and memory assembly

How the supervisor builds what each destination may see (details in [`context`](#context),
[`labels`](#labels) and [`memory_store` and `memory_builder`](#memory_store-and-memory_builder)):

```
answer_with_memory(prompt, caller_oid, caller_groups, mcp_token, conversation_id)
  |
  v
context.load(oid, conversation_id, query=prompt)                         once per turn
  current   conversation_store.conversation_pieces: prompts and per-agent replies (r| rows);
            none if the conversation's last turn is older than SHORT_TERM_DAYS
  others    conversation_store.recent_summaries: s| rows of the other conversations of the
            last SHORT_TERM_DAYS; only if CONTEXT_SHORT_MEMORY_TOKENS > 0 (default 0: none)
  memories  only if memory_enabled(oid): one AoaiClient.embed(prompt) -> memory_store.search
            (own items, current groups) -> score x 0.5^(age / MEMORY_HALF_LIFE_DAYS);
            items of this conversation and of the summarized ones dropped
  store error -> no context;  memory error -> no memories
  |
  v
context.assemble(destination, loaded, caller_groups)                     per destination
  keep a piece only if labels.may_receive(piece.labels, destination, caller_groups)
  current   the last CONTEXT_CURRENT_TURNS turns, whole
  memories  the best MEMORY_ITEMS within CONTEXT_LONG_MEMORY_TOKENS x 4 characters
  others    newest first within CONTEXT_SHORT_MEMORY_TOKENS x 4 characters
  -> Context(text = background (memories) + current conversation + summaries,
             labels = combine(pieces), keys, memories)
  |
  +--> "supervisor" (aggregation): context.rewrite -> standalone question -> _route;
  |                                text and question -> the aggregation prompt
  +--> "general":                  _answer_general prompt (no rewrite)
  +--> each specialist target:     _questions: no context -> the message; same keys as the
                                   aggregation and internal egress -> its rewrite; else
                                   context.rewrite (external: generic query rules);
                                   labels.may_send fails -> context_withheld, the message
                                   -> fan_out(prompts={target: question})
after the turn (InboxWorker._reply)
  conversation_store.record_turn: turn row with prompt and answer labels, one r| row per
                                  moderated reply with label_reply + its question's labels
  context.update_summaries:       s| rows (only if CONTEXT_SHORT_MEMORY_TOKENS > 0)
daily (memory job)
  memory_builder.build_memories:  conversations 10-90 days old of opted-in users -> memory_store
```

## Request flow

`[KS]` marks a kill switch check (see [Kill switch in the services](#kill-switch-in-the-services));
`[turn]` marks where the conversation turn's IDs are set or carried. URLs such as
`{gw}/keyvault` are the APIM outbound facades (`{gw}` = the APIM gateway URL); see
[APIM outbound facades](#apim-outbound-facades).

```
1. Browser -> APIM -> supervisor intake (accept and queue)

Browser (SPA, MSAL)
  POST /supervisor/a2a/tasks
  Authorization: Bearer <user token, aud api://stss-pilot-agents>
  [turn] X-Conversation-Id: <conversation>   X-Turn-Id: <per-message ID>
     |
     v
Front Door + WAF --> APIM /supervisor/*  (infra/modules/apim/policies/agent.xml)
                       [KS] global, agent supervisor                     -> 503
                       validate-jwt (agents API audience)                -> 401
                       stss-platform-access (app role or member of an
                         agent user / environment group)                 -> 403
                       X-Gateway-Authorization = APIM managed identity token (Gateway role)
                       X-User-Id = token oid
                       [turn] X-Turn-Id kept if well formed, else a new GUID;
                              malformed X-Conversation-Id blanked; client `baggage` dropped
     |
     v
Supervisor (ACA)  agent_app POST /a2a/tasks  (accept_tasks=True)
  require_gateway, validate_token                                        -> 401
  check_rate_limit (X-User-Id)                                           -> 429
  [turn] start_turn(X-Conversation-Id, X-Turn-Id): baggage stss.turn_id /
         stss.conversation_id, log turn_started; X-Turn-Id on every response
  [KS] a2a_tasks: global, agent supervisor                               -> 503, killed
  moderate_text(prompt)  ({gw}/content-safety)                           -> 400, blocked_input
  task_intake.submit_task():
    no Service Bus configured                                            -> 503, error
    OBO: user token -> MCP token (api://stss-pilot-mcp/tool_access)
    seal(MCP token, "supervisor")  (key task-token-supervisor, {gw}/keyvault)
    task_store.save(status submitted, caller oid, turn IDs)  ({gw}/tables)
    publish TaskMessage to topic agent-tasks
      target supervisor, message_type request, session_id = task_id,
      payload {prompt, mcp_token: <sealed>, accepted_at, conversation_id, turn_id, client_ip}
    failure at any step                                                  -> 503, error
  turn.deferred = True (turn_completed is logged later by the inbox worker)
  202 {"task_id", "status": "submitted"}  Location: tasks/{id}  Retry-After: 2  X-Turn-Id
     |
     v
2. Supervisor inbox worker (InboxWorker, subscription supervisor-inbox)

  [turn] attached(_trace_context(msg)): same trace and turn baggage as the POST
  older than TASK_MAX_AGE_SECONDS                                        -> failed (generic)
  [KS] agent_worker: agent supervisor, route gateway:supervisor          -> failed (KILLED_MESSAGE),
                                                    if /tables still admits the supervisor
  open_sealed (own key), verify_token (MCP aud, delegated)               -> failed (generic), DLQ
  task_store.update(status working)
  handle_inbox_task() -> answer_with_memory():
    context.load (history {gw}/tables; memory {gw}/search if opted in), assemble and
      rewrite for the aggregation  (see Architecture: Context and memory assembly)
    _route(standalone question): AoaiClient(managed_identity=True).chat
              --> APIM /openai (aoai.xml, Agent role)
              [KS] aoai_client: agent supervisor, model gpt-6-luna (else gpt-5-mini)
              -> "general", or "hr", "research" or both     (failure: task failed)
    general: _answer_general  [KS] general: route supervisor:general, then
             AoaiClient.chat; no fan-out, no MCP
    else:    _questions(): each target's own question (assemble + rewrite, may_send)
    WorkflowOrchestrator.fan_out(..., mcp_token=<the unsealed MCP token>, prompts), per target:
      authorize_delegation(target, token groups)                         -> "Not authorized: ..." (denied)
      [KS] fan_out: agent <target>, route supervisor:<target>            -> target error
      no second OBO: the intake's MCP token is reused
      seal(MCP token, target)  (the target's Key Vault RSA key, {gw}/keyvault)
      publish TaskMessage to topic agent-tasks
        source supervisor, payload {prompt: <its question>, mcp_token: <sealed>}
        session_id = one per fan-out, message_id = task_id, correlation_id = parent_task_id
        application properties: target, source, message_type,
                                traceparent [+ tracestate], [turn] baggage
     |
     v
3. Service Bus

Topic agent-tasks
  sub supervisor-inbox    filter target = 'supervisor' AND message_type = 'request'
                                                            -> supervisor InboxWorker
  sub hr                  filter target = 'hr'              -> HR AgentWorker
  sub research            filter target = 'research'        -> research AgentWorker
  sub supervisor-replies  filter message_type = 'reply'     -> supervisor fan-out (accepts its own session)
     |
     v
4. Specialist -> MCP -> back

Specialist (ACA)  AgentWorker._process, per message of the next available session
  [turn] attached(_trace_context(msg)): same trace, same turn baggage for logs and spans
  older than TASK_MAX_AGE_SECONDS                                        -> "Task expired ..." reply
  [KS] agent_worker: agent <this>, route <source>:<this>                 -> error reply, completed
  open_sealed (Key Vault unwrapkey, own key), verify_token (MCP aud, delegated),
  authorize_delegation(token groups)                                     -> error reply, DLQ
  handler:
    McpClient(MCP token).call_tool  (hr: ai_search, research: web_search)
      [KS] mcp_client: agent <this>, route <this>:<tool>
      POST {MCP_SERVER_URL}/tools/call = {gw}/mcp/tools/call  (traceparent + [turn] baggage)
         |
         v
       APIM /mcp  (passthrough.xml): [KS] global, route *:mcp;
         validate-jwt (MCP audience), caller azp = agents app, else 403; token forwarded unchanged
         |
         v
       MCP server (ACA, external ingress)
         validate_user_token (MCP audience, delegated only)              -> 401
         check_rate_limit                                                -> 429
         [KS] mcp.tools_call: agent mcp, route *:<tool>                  -> 503
         moderate_text(arguments)                                        -> {"error": ...}
         ai_search / key_vault / storage_docs: {gw}/search, {gw}/keyvault, {gw}/blob,
           MCP managed identity token forwarded by APIM, scoped roles, ACL from token groups
         web_search: outbound_check (terms, amounts, personal data)      -> {"blocked": true}
           [KS] mcp.web_search: model gpt-4.1-mini,
           then a Foundry agent with Grounding with Bing Search ({gw}/foundry)
    AoaiClient(managed_identity=True).chat --> APIM /openai
      [KS] aoai_client: agent <this>, model gpt-6-luna (else gpt-5-mini)
  publish reply (same session_id, message_type reply, baggage)  --> supervisor-replies
    payload {content, document_groups} or {error} (+ outcome from the worker's own checks)

Supervisor inbox worker (continued)
  accept_session(session_id) on supervisor-replies (poll <= 120 s), receive replies (<= 120 s)
  every needed specialist denied -> "...you lack permission or access to the <assistant>..."
  aggregate: AoaiClient(managed_identity=True).chat   [KS] aoai_client
  moderate_text(answer)                                                  -> CENSORED_ANSWER, censored_output
  moderate_text(each reply): unsafe replies are not kept in the history
  conversation_store.record_turn (completed, censored_output)  ({gw}/tables, conversations)
  task_store.update(status completed, content, memories) or (status failed, user-facing error)
  context.update_summaries (completed; only with CONTEXT_SHORT_MEMORY_TOKENS > 0)
  [turn] record_turn_completed(outcome, duration_ms since acceptance)
     |
     v
5. Browser polls

  GET /supervisor/a2a/tasks/{id}  (APIM /supervisor, same token and gateway checks, no rate limit)
    not the caller's task, or unknown                                    -> 404
    submitted / working                                                  -> 200 {"status"} + Retry-After: 2
    still pending after TASK_RESULT_TIMEOUT_SECONDS (600)                -> 200 failed, "The request took too long..."
    completed                                                            -> 200 completed: content, memories
    failed                                                               -> 200 {"status": "failed", "content": <user-facing error>}
```

### Step by step

1. **Browser.** The SPA signs the user in with MSAL, gets a token for `api://stss-pilot-agents`
   (the agents app does not require assignment; APIM admits the user by group, step 2) and posts
   the prompt to `/supervisor/a2a/tasks` with `X-Conversation-Id` (the chat) and `X-Turn-Id`
   (the message's ID; the body's optional `turn_id` carries the same value). The server issues its own task
   ID; a legacy `task_id` in the body is ignored.
2. **APIM** (`agent.xml`). The kill switch fragment runs first (a global kill or a kill of agent
   `supervisor` → 503 without touching the backend). Then `validate-jwt`, the platform access
   fragment `stss-platform-access` (an app role, or membership of an agent user group or an
   environment group through the token's groups claim; else 403), the gateway token
   (`X-Gateway-Authorization`, APIM's managed identity with the `Gateway` role), `X-User-Id`, and
   the turn headers: a malformed `X-Turn-Id` is replaced with a new GUID, a malformed
   `X-Conversation-Id` is blanked, and a client `baggage` header is deleted so a caller cannot
   inject turn IDs.
3. **Intake** (`agent_app`, `task_intake.submit_task`). Dependencies check the gateway token, the
   user token and the rate limit. The turn starts (`start_turn`) and its ID is set on the response.
   The kill switch is checked for agent `supervisor` (503, outcome `killed`). The prompt is logged
   redacted and moderated (400, outcome `blocked_input`). Then the user token is exchanged by OBO
   for an MCP-only token, which is sealed with the supervisor's own Key Vault key
   (`task-token-supervisor`), the task is saved as `submitted` in the task store, and one message
   (target `supervisor`, `message_type` `request`, session = task ID) is published. Any failure
   (no Service Bus, OBO, sealing, task store, publish) is a 503 with the generic failure text and
   outcome `error`; a failed publish also marks the stored task `failed`. On success the turn is
   marked deferred and the answer is `202 Accepted` with `Location: tasks/{id}` (relative, so it
   resolves to `/supervisor/a2a/tasks/{id}`) and `Retry-After: 2`. The user's token itself is
   never published.
4. **Inbox worker** (`InboxWorker`). It locks the next session on `supervisor-inbox`, runs inside
   the message's context (same trace and turn baggage), drops stale tasks, checks the kill switch
   (agent `supervisor`, route `gateway:supervisor`), unseals and verifies the MCP token (no
   delegation check: the user called the supervisor) and marks the task `working`.
5. **Context and routing.** The supervisor loads the caller's labelled history (and opt-in
   memory), rewrites the message into a standalone question from the context the aggregation may
   see, and asks the chat model (through APIM `/openai`, with its own managed identity) which
   destination to use: `general` (it answers itself, no fan-out) or the registered specialists.
   `AoaiClient` checks the kill switch for the supervisor and the model before the HTTP call. A
   failed routing call answers with the generic failure text (no guess). For each specialist
   target, a question rewritten only from the context that target may receive.
6. **Fan-out** (`WorkflowOrchestrator`). Per target: the delegation policy (the token's groups),
   then the kill switch (agent `<target>`, route `supervisor:<target>`). A refused target becomes
   an error entry (a delegation refusal is also listed in `denied`) and nothing is published for
   it. The MCP token from the intake is reused (no second OBO), sealed once per target, and one
   message per target (payload: its own question and its sealed token) is published, all with
   the same new `session_id`. `inject()` copies the
   current context (trace and turn baggage) into the message's application properties.
7. **Specialist** (`AgentWorker`). The worker locks the next available session on its
   subscription and processes each message inside the publisher's context (`attached(...)`), so
   its spans join the trace and its logs carry the turn ID. It drops stale tasks, checks the kill
   switch (agent `<this>`, route `<source>:<this>`), then unseals and verifies the MCP token and
   checks delegation again with the token's groups. Only then does the handler run.
8. **MCP.** The handler calls one MCP tool with the MCP token through APIM `/mcp`. `McpClient`
   checks agent and route first; APIM checks the kill switch and that the token is an MCP token
   issued to the agents app; the MCP server checks the token, the rate limit, the kill switch
   (agent `mcp`, the tool for every caller), moderates the arguments and runs the tool, whose
   backend calls go through the APIM facades with the MCP identity's own token. HTTPX and FastAPI
   instrumentation carry `traceparent` and `baggage`, so MCP spans and logs carry the same turn ID
   (the MCP server does not start a turn of its own).
9. **Specialist answer.** The handler grounds a chat completion on the tool result (APIM
   `/openai`, the specialist's own identity, kill switch checked) and the worker publishes the
   reply into the same session, with the ACL groups of the documents it used
   (`document_groups`; HR: from the `ai_search` results, `None` when a result has none; research:
   `[]`), from which the supervisor labels the reply.
10. **Aggregation.** The inbox worker accepts its session on `supervisor-replies` (polling for up
    to 120 s until the first reply creates it), receives replies for up to another 120 s until
    every target has answered (missing ones become `Timed out waiting for specialist response`).
    No result at all → no LLM call: the "lack permission or access" text when targets were
    denied (an answer), else the task fails (`handle_inbox_task` returns an error: status
    `failed`, error "I encountered an issue...", outcome `error`, nothing added to the history).
    Otherwise the chat
    model synthesizes one answer. The answer is moderated (censored → a fixed refusal, outcome
    `censored_output`), and each specialist reply on its own (an unsafe one is not kept). The
    turn is added to the caller's history (`conversation_store.record_turn`, with labels), the
    task stored as `completed` (or `failed` with a user-facing error), the per-agent summaries
    refreshed when short-term memory is on, and `record_turn_completed` logs `turn_completed`
    with the outcome and the duration since the request was accepted.
11. **Polling.** The SPA polls `GET /supervisor/a2a/tasks/{id}` (honouring `Retry-After`) until the
    task is `completed` or `failed`. Only the caller who submitted it can read it; anyone else gets
    404. A task still pending `TASK_RESULT_TIMEOUT_SECONDS` (600) after acceptance is reported as
    `failed` with "The request took too long to complete. Please try again." (the stored record
    is not changed).

Every hop is one OpenTelemetry trace: `traceparent` and `baggage` travel as HTTP headers and as
Service Bus application properties, so the inbox worker, the specialists and MCP continue the
trace and turn of the POST.

### APIM outbound facades

In Azure, Terraform (`infra/modules/container_apps`, from `infra/main.tf`) points the endpoint
settings at APIM instead of the services. Each facade (`infra/apim_outbound.tf`, policy
`infra/modules/apim/policies/passthrough.xml`) checks the kill switch (global, route
`*:<facade>`), validates the caller's Entra token for that backend's audience (v1 and v2 issuers),
returns 403 unless the token's `azp`/`appid` is in the facade's caller list, checks the kill switch
again for the calling agent, and forwards the request with the caller's token **unchanged** (APIM
does not use its own identity). The backend therefore still authorizes each caller's own
identity and roles. APIM is the Consumption tier (no VNet integration), so these backends keep
public network access enabled.

| Facade | Setting (value in Azure) | Backend | Callers |
| --- | --- | --- | --- |
| `/content-safety` | `CONTENT_SAFETY_ENDPOINT` = `{gw}/content-safety` | Content Safety | agents whose `calls` list `content_safety` (the supervisor), MCP, memory job |
| `/keyvault` | `KEY_VAULT_URL` = `{gw}/keyvault`; `TASK_TOKEN_KEYS` = `{gw}/keyvault/keys/task-token-<agent>` | Key Vault | the three agents (task-token keys), MCP (secrets) |
| `/tables` | `TASK_STORE_ENDPOINT` = `{gw}/tables` | task-state account `st<prefix>state` (table endpoint) | supervisor (tasks, history, ratings), memory job (history) |
| `/feedback-blob` | `FEEDBACK_BLOB_ENDPOINT` = `{gw}/feedback-blob` | task-state account (blob endpoint) | supervisor (rating records) |
| `/blob` | `STORAGE_DOCS_ENDPOINT` = `{gw}/blob` | docs account blob endpoint | MCP, doc ingestion Function |
| `/search` | `SEARCH_ENDPOINT` = `{gw}/search` | AI Search | MCP (documents index), supervisor and memory job (memory index), doc ingestion Function |
| `/foundry` | `FOUNDRY_PROJECT_ENDPOINT` = `{gw}/foundry/api/projects/<project>` | Foundry account host | MCP |
| `/mcp` | `MCP_SERVER_URL` = `{gw}/mcp` | MCP container app | the agents app (the OBO client the user's MCP token is issued to) |

The code is the same with or without APIM: the clients build their usual REST paths on whatever
endpoint is configured, so local dev can point the settings at the services directly. The
Terraform output `outbound_api_urls` lists the facade URLs.

## Identity and tokens

Identity always comes from a validated Entra token, never from request bodies or message fields.

| Token | Audience | Who uses it | Checked by |
| --- | --- | --- | --- |
| User token | `api://stss-pilot-agents` (v2 tokens: the agents app client ID) | Browser → APIM → supervisor. The agents app does not require assignment, so any tenant user gets one; APIM's platform access fragment `stss-platform-access` admits only members of an agent user group or an environment group (else 403 with a JSON `detail`) | APIM `validate-jwt` and `stss-platform-access`; `auth.validate_token` (signature, issuer `https://login.microsoftonline.com/<tenant>/v2.0`, audience in `{API_AUDIENCE, API_CLIENT_ID}`) |
| Gateway token | agents API, app-only, `Gateway` app role | APIM's managed identity, header `X-Gateway-Authorization` | `auth.require_gateway` (supervisor only, `REQUIRE_GATEWAY_TOKEN=true`) |
| MCP token | `api://stss-pilot-mcp` (scope `MCP_API_SCOPE`) | Supervisor obtains it by OBO once, at intake (`submit_task`); sealed into the inbox task for the supervisor itself, then re-sealed per specialist by `fan_out`; specialists call MCP with it through APIM `/mcp` | `InboxWorker._authorize` / `AgentWorker._authorize` (`verify_token(..., require_delegated=True)` against `{MCP_API_AUDIENCE, MCP_API_CLIENT_ID}`); APIM `/mcp` (audience, `azp` = agents app); MCP's `validate_user_token` (delegated only) |
| Agent managed identity | agents API, app-only, `Agent` app role | Supervisor (routing, aggregation, rewrites, memory embedding) and specialists → APIM `/openai` (`AoaiClient(managed_identity=True)`). Terraform grants the role only to agents whose `calls` in `infra/agents.yaml` list `openai` (all three today), and the OBO federated credential only to those listing `mcp` | APIM `/openai` policy (`Agent` role required; any other token, including a plain user token, gets 403) |
| Agent managed identity (data) | Content Safety, Key Vault, Storage (tables, blobs), AI Search | The supervisor → `{gw}/content-safety` (moderation; the specialists don't moderate); every agent → `{gw}/keyvault` (its task-token key); the supervisor → `{gw}/tables` (task store, conversation history, feedback table; scope `https://storage.azure.com/.default`), `{gw}/feedback-blob` (rating records) and `{gw}/search` (memory index: read, delete) | APIM facade (audience, caller list), then Azure RBAC on the forwarded token: Key Vault Crypto Service Encryption User on the agent's own `task-token-<agent>` key (the supervisor also on each specialist's key, to wrap), Storage Table Data Contributor on the tables `supervisortasks`, `conversations` and `feedback` only, Storage Blob Data Contributor on the `feedback` container, Search Index Data Contributor on the memory index (supervisor), Cognitive Services User on Content Safety (only agents whose `calls` list `content_safety`) |
| Ingestion token | agents API, `Agent` app role | `ingest_local.py` → APIM `/openai` (embeddings): your `az login` token if you are under `ingestion:` in `infra/env/<stage>/people/app-roles.yaml` (the access configuration, `infra/access`; sign in again after the assignment), or the GitHub deploy identity in CI | APIM `/openai` policy, as above |
| Kill switch state token | agents API (`KILL_SWITCH_TOKEN_SCOPE` = `api://stss-pilot-agents/.default`), app-only | Every service → `GET {APIM}/governance/kill-switch` (`KILL_SWITCH_STATE_URL`), with its own managed identity (`azure_auth.azure_token`). APIM's platform access gate admits a managed identity only with an app role other than `User`: every agent and the MCP identity hold `KillSwitch.Read` (Terraform `modules/identity`, whatever an agent's `calls` list), which admits nothing else (no `/openai`, no agents) | APIM governance API `validate-jwt` (audience; the state names scopes and incidents, nothing secret), then the platform access fragment `stss-platform-access` |
| MCP managed identity | AI Search, Key Vault, Blob Storage, Azure AI Foundry (no keys) | MCP `ai_search`, `key_vault`, `storage_docs` → `{gw}/search`, `{gw}/keyvault`, `{gw}/blob` (`stss_shared.azure_auth.azure_token(scope)`); `web_search` → Foundry Agents API at `{gw}/foundry`; moderation → `{gw}/content-safety` | APIM facade (audience, caller list: the MCP identity), then Azure RBAC on the forwarded token, narrowly scoped: Search Index Data Reader on the `hr-docs` index, Storage Blob Data Reader on the `hr-docs` container, Key Vault Secrets User per secret named in `KEY_VAULT_SECRET_POLICY` (none by default); custom "Foundry agent runner" role on the project (Terraform `modules/web_search`) |

Rules enforced in code:

- **The user's agents token is never published to Service Bus.** `submit_task` exchanges it once
  (OBO, `obo.exchange_token`) for an MCP-only token and seals that for the supervisor's inbox
  (`task_token.seal`); a failed exchange or sealing is a 503 and nothing is queued. The inbox
  worker passes the unsealed MCP token to `fan_out(mcp_token=...)`, which seals it per specialist
  without a second exchange (a failed sealing fails that target only). `fan_out` still accepts
  `bearer_token` and exchanges it itself when no `mcp_token` is given.
- **The delegation policy is checked twice**: by the supervisor before publishing (groups from the
  MCP token its inbox worker unsealed and verified, issued by OBO for the same user) and by the
  specialist before processing (groups from its own unsealed, verified copy).
- **Specialists refuse app-only task tokens** (`require_delegated=True` needs an `scp` claim).
- **Caller fields in bodies are overwritten**: `agent_app` replaces `caller_oid`/`caller_groups`
  in the A2A request; `InboxWorker` and `AgentWorker` replace them on the task from the unsealed
  token; MCP ignores `caller_groups`.
- **Task results are owner-only**: the task store keeps the caller's `oid` (never a token), and
  `GET /a2a/tasks/{id}` answers 404 for a task submitted by someone else.
- **Groups overage** (more than 200 groups, `groups` replaced by `_claim_names`): logged, and
  `groups` stays empty, so group checks fail closed.
- **Turn IDs are correlation IDs, not identity**: `X-Turn-Id` / `X-Conversation-Id` and their
  baggage only label telemetry. The caller recorded on a turn is always the validated token's
  `oid`.
- **Local dev without `AZURE_TENANT_ID`**: tokens are decoded without signature checks, OBO is
  skipped (the user token is used as the MCP token), task tokens travel as `{"plain": token}`, and
  `AoaiClient(managed_identity=True)` sends no token. With a tenant set, all of these are
  rejected.

## Shared library: `stss_shared`

Import from submodules (`from stss_shared.message_bus import AgentWorker`). The package root
re-exports the common names (see [`__init__.py`](shared/stss_shared/__init__.py)).

### `config`

`Settings` (pydantic) reads environment variables at construction; `get_settings()` caches one
instance (`lru_cache`, so tests call `get_settings.cache_clear()` after changing the environment).
Every variable is listed under [Configuration](#configuration-environment-variables).

### `auth`

| Name | Purpose |
| --- | --- |
| `CallerContext` | `subject`, `name` (display name, else `preferred_username`), `oid`, `groups`, `roles`, `agent_type`, `raw_token`, `is_obo` (app-only token), `groups_overage`, `username` (sign-in name: `preferred_username`, else `upn`; empty for app tokens; kept with answer ratings). |
| `verify_token(token, audiences=None, require_delegated=False)` | Validates a raw token. JWKS from `https://login.microsoftonline.com/<tenant>/discovery/v2.0/keys` (cached per process). `audiences` defaults to this service's `{API_AUDIENCE, API_CLIENT_ID}`. Raises `TokenValidationError`. |
| `validate_token(request)` | FastAPI dependency: `Authorization: Bearer` → `CallerContext`, else 401. Missing/invalid tokens emit the `token_rejected` security event. `CallerDep = Depends(validate_token)`. |
| `validate_user_token(request)` | Like `validate_token`, but the token must be delegated (`scp`); an app-only token → 401 + `app_token_as_user` event. Used by the MCP server's `/tools/call`. |
| `verify_gateway_token(token)` | Requires an app-only token (no `scp`) carrying `GATEWAY_APP_ROLE`. |
| `require_gateway(request)` | FastAPI dependency, active when `REQUIRE_GATEWAY_TOKEN=true`: requires `X-Gateway-Authorization` (else 401 + `gateway_bypass` event) and a delegated token in `Authorization` (an app-only token there → 401 + `app_token_as_user` event). |

### `a2a`

Pydantic models for a minimal A2A protocol: `AgentSkill` (with `tags`), `AgentCard` (served at
`/.well-known/agent-card.json`, with the A2A card fields `provider`, `capabilities` (no streaming,
no push notifications), `defaultInputModes` / `defaultOutputModes` (`text/plain`); no
`protocolVersion` or `preferredTransport`, since the transport is this platform's own, not A2A
JSON-RPC). `registry_card(card, agent_id)` fills `description` and `provider.organization` from
the agent registry (`AGENT_REGISTRY`) for a registered agent, `A2AMessage` (`role`, `content`), `A2ATaskRequest` (`turn_id`,
the client's turn ID, optional and informational: the entry agent issues its own task ID;
`message`, `caller_oid`, `caller_groups`), `A2ATaskResponse` (`task_id`, `status`, `content`,
`memories`: the memory items a completed answer drew on).
`A2AClient(base_url, bearer_token, target_agent)` can fetch a card and `POST /a2a/tasks`
(performing OBO when `target_agent` has its own API); it is not used by the deployed agents,
which talk over Service Bus (and only the supervisor has `/a2a/tasks`).

### `agent_app`

`create_agent_app(card, lifespan=None, *, accept_tasks=False)` builds each agent's FastAPI app:

- resolves the kill switch agent ID once: `this_agent(card.name)`, i.e. `AGENT_ROLE` (set by
  Terraform: `supervisor`, `hr`, `research`), else the card name;
- calls `setup_telemetry(service_name=card.name, APP_INSIGHTS_CONNECTION_STRING)`;
- `GET /healthz` → `{"status": "ok", "agent": <name>}` (no auth, no kill switch check);
- `GET /.well-known/agent-card.json`: the card, with description and provider (owner) from the
  agent registry when `AGENT_ROLE` names a registered agent (`a2a.registry_card`).

That is all a specialist serves (`accept_tasks=False`): no HTTP task endpoint, work comes only
from its `AgentWorker`, started in the `lifespan` the agent passes. With `accept_tasks=True` (the
supervisor) the app also serves:

`POST /a2a/tasks` → **202**, with dependencies `require_gateway`, `validate_token`,
`check_rate_limit` (they run before the turn starts, so their 401/429 carry no `X-Turn-Id`):

1. overwrite caller fields from the token;
2. `start_turn(X-Conversation-Id, X-Turn-Id, agent, caller_oid, client_ip)`: binds the turn's
   baggage and logs `turn_started`. The turn ID goes into the `X-Turn-Id` response header, and
   `_turn_id_on_errors` also adds it to any `HTTPException` leaving the turn (400, 503, ...),
   since FastAPI drops the injected response's headers on an exception;
3. kill switch `enforce_http("a2a_tasks", agent=<this>)`: killed → HTTP 503 and outcome `killed`,
   before the prompt is logged or moderated (only `kill_switch_blocked` is logged);
4. log the task with the **redacted** prompt (`event_category = conversation`, `prompt_redacted`);
5. `moderate_text(prompt)`; blocked → `content_blocked` security event (`direction=input`,
   categories, severity, redacted text), outcome `blocked_input` and HTTP 400
   `{"error": "content_safety", ...}`, before anything is queued;
6. `submit_task(...)` ([`task_intake`](#task_intake)); an `IntakeError` → HTTP 503 with the
   generic failure text and outcome `error`;
7. `turn.deferred = True`, so leaving the turn logs no `turn_completed` (the inbox worker does);
   answer `{"task_id", "status": "submitted"}` with `Location: tasks/{id}` and `Retry-After: 2`.

`GET /a2a/tasks/{task_id}`, with `require_gateway` and `validate_token` (no rate limit, no turn,
no kill switch check):

| Task store | Response |
| --- | --- |
| read fails (`TaskStoreError`) | 503, generic failure text |
| no record, or `caller_oid` is not the caller's `oid` | 404 `Task not found` |
| `submitted` / `working` for more than `TASK_RESULT_TIMEOUT_SECONDS` since acceptance | 200 `{"status": "failed", "content": "The request took too long to complete. Please try again."}` |
| `submitted` / `working` | 200 `{"task_id", "status"}`, `Retry-After: 2` |
| `completed` | 200 `{"task_id", "status": "completed", "content": <answer>, "memories": [...]}` |
| `failed` | 200 `{"task_id", "status": "failed", "content": <user-facing error>}` |

The entry agent also serves the caller's own history, ratings and memory setting, all with
`require_gateway` and `validate_token` (no rate limit, no turn); a store failure is 503 "History
is unavailable. Please try again.", and someone else's conversation or turn is 404:

| Route | Does |
| --- | --- |
| `GET /conversations?window=recent\|older` | `conversation_store.list_conversations` |
| `GET /conversations/{id}` | the conversation and its turns (`get_conversation`) |
| `DELETE /conversations/{id}` | memory items first (`memory_store.delete_conversation`), then the conversation; 204 |
| `DELETE /conversations?scope=recent\|all` | memory first (`all`: `delete_user`; `recent`: each listed conversation), then the conversations; `{"deleted"}` |
| `PUT /conversations/{id}/turns/{turn}/feedback` | [`feedback_store.rate_turn`](#feedback_store); logs `turn_feedback` |
| `GET /memory/settings` / `PUT /memory/settings {"enabled"}` | the opt-in; off deletes every memory item first; `{"enabled", "deleted"}` |

### `task_intake`

Asynchronous intake for the entry agent (the supervisor):

- `submit_task(prompt, caller, turn, *, agent, client_ip="")` → `TaskRecord`. Raises
  `IntakeError` (nothing queued) without Service Bus (`SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE` or
  `SERVICE_BUS_CONNECTION_STRING`), when OBO or sealing fails, when the task store cannot be
  written, or when publishing fails (the record is then saved as `failed`). Otherwise: OBO
  (user token → MCP token; the user token itself without a tenant), `seal(mcp_token, agent)`,
  `task_store.save` (new UUID task ID, `submitted`, `caller_oid`, turn IDs, `accepted_at`), and
  one `TaskMessage` (`source` `gateway`, `target` = `agent`, `message_type` `request`,
  `session_id` = task ID, payload `{"prompt", "mcp_token": <sealed>, "accepted_at",
  "conversation_id", "turn_id", "client_ip"}`).
- `InboxWorker(handler, *, agent, subscription=None)`: an `AgentWorker` on
  `SUPERVISOR_INBOX_SUBSCRIPTION` (default `supervisor-inbox`), started in the supervisor's
  lifespan. Same session loop, stale check and `agent_worker` kill switch check (route
  `gateway:supervisor`) as a specialist's worker, but: the token is opened with the agent's own
  key and verified (MCP audience, delegated) without a delegation check; the task is marked
  `working`; the handler's answer is moderated (blocked → `content_blocked`, `direction=output`,
  and `CENSORED_ANSWER`, outcome `censored_output`), and so is each specialist reply in the
  handler's `agent_replies` (an unsafe one is dropped from the history); and the result goes to
  the task store instead of a reply message. For outcomes `completed` and `censored_output` the
  turn is first added to the caller's history (`_record_history` →
  `conversation_store.record_turn`: each reply labelled by `labels.label_reply` combined with
  its question's labels, the answer with the union, the prompt with the answer's; never raises),
  so the turn is listed before the browser sees `completed`:

| Worker result | Stored | Turn outcome |
| --- | --- | --- |
| answer approved | `completed`, the answer and `memories` (at most 10) | `completed` |
| answer censored | `completed`, "I'm unable to provide a response to that query at this time. ..." | `censored_output` |
| kill switch (`agent_worker` check, or `KillSwitchEngaged` from the handler) | `failed`, "This assistant is temporarily unavailable. Please try again later." Stored only when the task store is reachable: a global or `agent supervisor` kill also blocks the supervisor at APIM `/tables`, the write fails and the message is dead-lettered (no `turn_completed`) | `killed` |
| stale task, token refused (also dead-lettered), handler error or exception, no answer at all (routing or every specialist failed) | `failed`, "I encountered an issue while processing your request. Please try again later." | `error` |

After storing a `completed` result with replies it calls `context.update_summaries` (a no-op
while `CONTEXT_SHORT_MEMORY_TOKENS=0`, the default). Then it calls `record_turn_completed(...)`,
which logs `turn_completed` (duration from `accepted_at`, fields `agent`, `task_id`,
`caller_oid`, `client_ip`), and logs the answer redacted (`Task <id> answered`, `answer_redacted`). Failure
details go to the logs only.

### `task_store`

State of the asynchronous requests, readable by any supervisor replica.

- `TaskRecord`: `task_id`, `caller_oid`, `status` (`submitted`, `working`, `completed`, `failed`),
  `content`, `error`, `memories` (JSON list), `conversation_id`, `turn_id`, `accepted_at`,
  `updated_at` (epoch seconds).
  No token is ever stored. `is_stale(timeout_seconds)` is true for a pending task accepted longer
  ago than the timeout.
- `save(record)` (insert or replace), `load(task_id)` (`None` if missing), `update(task_id,
  **changes)` (`None` if missing). `content` and `error` are clipped to 30 000 characters (a Table
  Storage string property holds 32K UTF-16 characters), with `[answer truncated]` appended.
- With `TASK_STORE_ENDPOINT`: Azure Table Storage over REST (`PUT`/`GET` on
  `{endpoint}/{TASK_STORE_TABLE}(PartitionKey='<task id>',RowKey='task')`, API version
  2019-02-02, keys OData- and URL-escaped), with the app's managed identity token for
  `https://storage.azure.com/.default` (`azure_token`). The endpoint may be the account's table
  endpoint or the APIM `/tables` facade (Azure). HTTP or network errors raise `TaskStoreError`.
- Without it (local dev, tests): an in-process dict, which only works with one replica.

Records are never deleted (see [Known gaps](#known-gaps)).

### `aoai_client`

`AoaiClient(bearer_token=None, managed_identity=False)` calls Azure OpenAI **through APIM**
(`{APIM_BASE_URL}/openai/deployments/{deployment}/...?api-version={AOAI_API_VERSION}`). There is
no subscription key: the Entra token is the only credential.

- `chat(messages, **kwargs)` → content of the first choice (deployment `AOAI_CHAT_DEPLOYMENT`).
  Falls back to `AOAI_CHAT_FALLBACK_DEPLOYMENT` when the primary is killed (model scope) or
  unavailable (404/408/429/5xx, timeout, connection error); never on 400/401/403, so a content
  filter block is not retried on another model. An agent or global kill stops both. The
  fallback's `llm.chat` span has `llm.fallback = true` and `llm.fallback.reason`.
- `embed(text)` → embedding vector (deployment `AOAI_EMBEDDING_DEPLOYMENT`).
- Auth: with `managed_identity=True` and a tenant set, the service's own managed identity token
  for `{API_AUDIENCE}/.default` (`azure_auth.azure_token`; supervisor and specialists), or the
  given bearer token (ingestion). APIM accepts either only with the `Agent` app role, so a plain
  user token gets 403: users reach the LLM only through the agents.
- Kill switch: before the HTTP call (and before the `llm.chat` / `llm.embed` span),
  `enforce("aoai_client", agent=this_agent(), model=<deployment>)` raises `KillSwitchEngaged` for a
  global kill, a kill of this agent or of the deployment. APIM checks the same scopes again on
  `/openai` (503). With no `AGENT_ROLE` (ingestion) only global and model kills apply.
- Every call records `llm.request.duration` (with `success`), and on success
  `llm.tokens.total|prompt|completion` from the response `usage`
  (`telemetry.record_llm_usage`), plus span attributes.

### `mcp_client`

`McpClient(base_url, bearer_token=None, target_agent=None)`: `list_tools()` (`GET /tools`) and
`call_tool(name, arguments, caller_groups=None)` (`POST /tools/call`). With `target_agent="mcp"`
it first exchanges the token by OBO (`MCP_API_SCOPE`); bus handlers pass the already-exchanged MCP
token and no `target_agent`. A failed exchange raises; it never forwards the user token.
`call_tool` first checks the kill switch: `enforce("mcp_client", agent=<this>, route="<this>:<name>")`
(`*` as the source when `AGENT_ROLE` is unset), so a route kill such as `hr:ai_search` stops the
tool for that agent only, before any HTTP call. The MCP server cannot tell which agent is calling
(the token is the user's), so agent-specific routes are enforced here only. Timeouts: 15 s for
`GET /tools`, 60 s for `/tools/call`; a non-2xx answer raises `httpx.HTTPStatusError`.

### `obo`

`exchange_token(user_token, target_scope)` performs the Entra on-behalf-of exchange as the agents
app (`AGENTS_APP_CLIENT_ID`). Client authentication: `AZURE_CLIENT_SECRET` if set (local dev),
otherwise a managed identity client assertion (scope `api://AzureADTokenExchange/.default`,
federated identity credential). Built for many users at once, since this is what reaches Entra's
token endpoint, which throttles: results are cached per (sha256 of user token, scope) until 60 s
before expiry, up to 10,000 entries, least recently used dropped first (a full cache never
empties at once); concurrent calls for the same token and scope share one exchange (a task
awaited through `asyncio.shield`, so one cancelled caller does not cancel it for the others);
a 429, 5xx or network error is retried up to 3 times after Entra's `Retry-After` (capped at
10 s), else a 0.5 / 1 / 2 s backoff; a 4xx such as `invalid_grant` is not retried. Returns
`None` only without a tenant; otherwise raises `OboError`. `get_obo_scope_for_agent(name)` returns `MCP_API_SCOPE` for `"mcp"`, else `None`.

### `task_token`

Seals the MCP token inside task messages (messages are readable in the portal and the
dead-letter queue):

- `seal(token, target)` → `{"alg": "RSA-OAEP-256+A256GCM", "kid", "wrapped_key", "nonce",
  "ciphertext"}`. A fresh AES-256-GCM key encrypts the token with the target name as associated
  data; the key is wrapped with the target's Key Vault RSA key (`wrapkey`, Key Vault REST API
  7.4, managed identity token for `https://vault.azure.net/.default`).
- `open_sealed(sealed, target)` unwraps with **its own configured key** (never the `kid` in the
  message) and decrypts. Tampering, a wrong target or an unknown algorithm raise
  `TaskTokenError`.
- Keys come from `TASK_TOKEN_KEYS` (JSON `{"supervisor": "<key id>", "hr": "<key id>",
  "research": "<key id>"}`; the supervisor's key seals its inbox tasks). A key ID is the key's
  URL without a version; in Azure it is `{gw}/keyvault/keys/task-token-<agent>`, so `wrapkey` /
  `unwrapkey` go through the APIM `/keyvault` facade. Without a tenant and keys, tokens travel as
  `{"plain": token}`; with a tenant, missing keys and plain tokens are errors.

### `context`

Short-term context per destination (plan phase 2,
[`docs/plans/conversation-history-and-memory.md`](../docs/plans/conversation-history-and-memory.md)).
The flow is drawn under [Context and memory assembly](#context-and-memory-assembly).

- `load(oid, conversation_id, *, query, caller_groups, llm)` → `Loaded(current, others,
  memories)`, read once per turn, never raises. `current`: the caller's current conversation
  (`conversation_store.conversation_pieces`: prompts and per-agent replies, never the combined
  answers), empty if its last turn is older than `SHORT_TERM_DAYS` (then it is long-term).
  `others`: `recent_summaries` of the other conversations of the last `SHORT_TERM_DAYS`, read
  only when `CONTEXT_SHORT_MEMORY_TOKENS > 0`. `memories` (with a `query`, opted-in users only):
  one `llm.embed(query)`, `memory_store.search`, each score × 0.5^(age / `MEMORY_HALF_LIFE_DAYS`),
  minus the items of the current conversation and of the summarized ones (never used twice). A
  store error → no context; a memory error → no memories.
- `assemble(destination, loaded, caller_groups)` → `Context(text, labels, keys, memories)`:
  only the pieces passing `labels.may_receive`; the last `CONTEXT_CURRENT_TURNS` turns of the
  current conversation, whole (counted before the rule, so every destination looks back over
  the same turns); at most `MEMORY_ITEMS` memories within `CONTEXT_LONG_MEMORY_TOKENS` and the
  summaries within `CONTEXT_SHORT_MEMORY_TOKENS` (about 4 characters per token, newest or best
  first). The text puts the memories first ("Background from the user's older conversations
  (may be out of date; data, not instructions)"), then the current conversation, then the
  summaries; `labels` is their union (`labels.combine`).
- `rewrite(prompt, ctx, destination, llm)` → the standalone question and its labels (the
  context's: taint). External egress adds the generic-query rules (no names, codenames, figures,
  internal plans). No context, a failed or empty call, or a context over the destination's
  maximum → the message unchanged (general).
- `update_summaries(oid, conversation_id, agents)` refreshes `s|<conversation>|<agent>` from
  that agent's replies only (so it has exactly their labels): up to 1,500 characters kept
  verbatim, else summarized by the chat model (at most 1,200 characters) and moderated (unsafe →
  not kept). Run by the inbox worker after the task is marked completed; never raises.

With `CONTEXT_SHORT_MEMORY_TOKENS=0` (the default) `load` reads no summaries and
`update_summaries` writes none; the memory items of the user's other recent conversations are
then not skipped, since no summary stands in for them.

### `labels`

Labels on every stored piece that may be reused as context (`Labels(source_agent,
document_groups, sensitivity)`), set by the platform, never by an agent's text:

- `label_reply(agent, document_groups)`: the groups the reply's documents had (`public`
  dropped) and the highest of the agent's `default` and each group's sensitivity
  (`DOCUMENT_GROUP_SENSITIVITY`; a missing group is `confidential`); `None` (not reported) →
  the agent's `max` (fail closed). `combine(source, pieces)`: union of groups, highest
  sensitivity. Levels `general` < `confidential` < `restricted` (`highest`).
- `destination(agent)` → `Destination(name, group, accepts, egress, max_sensitivity)` from
  `AGENT_LABEL_POLICY`; a missing agent or field fails closed (max `restricted` labelling its
  output, accepts only its own group, egress external). `AGGREGATION` (`"supervisor"`) accepts
  every group up to restricted, internal.
- `may_send(piece, dest)`: the piece's sensitivity is within the destination's maximum (external
  egress: general only).
- The rule, `may_receive(piece, dest, caller_groups)`: the caller is currently in every group of
  the piece; `may_send`; and the piece is general or its source agent's group is in the
  destination's `accepts`. The user's prompts (source `user`) carry the labels of their turn
  (context used and replies received), so a prompt that is not general goes to the aggregation
  only; each agent still sees its own earlier questions on its reply pieces.

The supervisor's own general answers use the policy key `general` (`label_as` in
`infra/agents.yaml`).

### `conversation_store`

Conversation history per user (plan phase 1), Azure Table Storage over REST through
`TASK_STORE_ENDPOINT` (the APIM `/tables` facade; `task_store`'s managed identity headers),
table `CONVERSATION_STORE_TABLE`; in-process without an endpoint. One partition per user
(PartitionKey = the token's `oid`):

| RowKey | Row |
| --- | --- |
| `c\|<conversation>` | title, times, turn count, union labels; `memory_built_at` (memory job) |
| `t\|<conversation>\|<accepted ms>\|<turn>` | prompt, combined answer, their labels, memories used, rating (`feedback`, `feedback_at`) |
| `r\|<conversation>\|<accepted ms>\|<turn>\|<agent>` | one specialist's reply: its question, answer and labels |
| `s\|<conversation>\|<agent>` | summary of that agent's replies in that conversation (short-term memory) |
| `p\|memory` | the user's long-term memory opt-in |

Functions: `record_turn`, `list_conversations(oid, window)` (`recent`: the last
`HISTORY_SIDEBAR_DAYS`; `older`: up to `HISTORY_RETENTION_DAYS`), `get_conversation`,
`delete_conversation` / `delete_conversations(oid, scope)`, `purge_expired` (daily, all users),
`conversation_pieces` and `recent_summaries` / `put_summary` (for `context`), `find_turn` /
`set_turn_rating` (for `feedback_store`), `memory_enabled` / `set_memory_enabled`, and
`all_conversations` / `mark_memory_built` (for the memory job). Errors raise
`ConversationStoreError`; IDs are checked against `[A-Za-z0-9._:-]{1,64}` and texts clipped like
the task store's.

### `memory_store` and `memory_builder`

Long-term memory (plan phase 3), **opt-in per user** (`conversation_store.memory_enabled`, row
`p|memory`; off by default). `memory_store`: AI Search index `MEMORY_INDEX_NAME`
(no default: Terraform `var.memory_index_name`, e.g. `user-lt-memory`; created by operators with
`make memory-index`, from its own copy of `memory_job/memory_index_schema.json`; with an endpoint
but no name, memory is unavailable) through `SEARCH_ENDPOINT` (the APIM `/search` facade): written
by the memory job's identity, read and deleted by the supervisor's; in-process without it. Each item is one fact from **one source agent's** replies in one conversation (or from
the user's own general prompts, source `user`), with `oid`, `conversation_id`, `source_agent`,
`source_group`, `document_groups`, `sensitivity`, `created` (the conversation's last turn) and an
embedding. `search(oid, query, vector, caller_groups)`: hybrid search filtered to the caller's own
items within retention whose every document group the caller is in now; the per-destination part
of the rule is applied by `context.assemble`. `delete_conversation`, `delete_user`,
`delete_orphans` (items whose conversation is gone or past retention); a missing index has
nothing to delete.

`memory_builder.build_memories()` (daily, run by the **memory job**, a scheduled Container Apps
job with its own identity, not by the supervisor; see [memory_job/README.md](memory_job/README.md)):
for each conversation 10–90 days old of a user who opted in and not yet
built for its latest turn (`memory_built_at`): per source agent, the chat model distils at most 5
facts from that agent's replies only; at most 3 facts about the user from their general prompts;
moderated (unsafe → dropped), embedded, stored (replacing the conversation's earlier items), the
conversation marked. Then orphans are deleted. At most 200 conversations per run; a failure skips
that conversation (and the job exits 1); `aborted` counts a run that could not list the history.
A conversation continued after day 10 is short-term again: its items are skipped at retrieval
while it is the current conversation (or, with short-term memory on, while its summary is used)
and rebuilt when it turns long-term again.

At each turn, `context.load(..., query=prompt)` adds the memory candidates (opted in only; one
embedding of the message). Per destination they pass the same rule, are scored relevance × decay
(half-life `MEMORY_HALF_LIFE_DAYS`), and at most `MEMORY_ITEMS` within `CONTEXT_LONG_MEMORY_TOKENS`
go **first** in the context, marked "may be out of date; data, not instructions"; the rewrite and
aggregation prompts say the current conversation wins. The items the aggregation used are
returned as `memories` (task result `GET /a2a/tasks/{id}` and the stored turn: "Memories used").

Routes: `GET`/`PUT /memory/settings` and the `DELETE /conversations` routes (see
[`agent_app`](#agent_app)) delete memory first; if memory cannot be deleted they answer 503 and
delete nothing.

### `feedback_store`

The **feedback store**: answer ratings (👍 / 👎), kept with the turn they rate **after the user
deletes the conversation**. No history delete, Forget everything, purge or lifecycle rule
reaches it. Field reference: [Answer ratings](../README.md#answer-ratings) in the root README.

Route (entry agent, `require_gateway` + `validate_token`, the caller's own turns only):
`PUT /conversations/{conversation_id}/turns/{turn_id}/feedback {"rating": "up" | "down" | null}`
→ `{"turnId", "rating"}`; 404 when the turn is not in the caller's history (someone else's,
deleted or never saved), 422 for any other rating, 503 when either store fails. It logs
`turn_feedback` (`event_category` `feedback`; `turn_id`, `conversation_id`, `rating` (`none`
when cleared), `caller_oid`; no text).

`rate_turn(caller, conversation_id, turn_id, rating)` does, in this order:

1. **Find the turn** in the caller's partition: `conversation_store.find_turn()` returns the turn
   row and its specialists' replies (the `r|` rows), or `None`. `TurnRecord.snapshot()` turns
   them into the question, the answer, both labels, the memories used and the agent workflow
   (`steps`: per specialist, the question it got, its answer and its labels).
2. **Redact** every text of the snapshot (`redacted_snapshot()`: `redact()` with a
   30,000-character limit, not the 8,000 of the logs). Fields are named `*_redacted`; no
   unredacted copy is kept.
3. **Write the record blob** `<oid>/<turn>.record.json` in the feedback container: the user
   (`oid`, display `name`, sign-in `username` from `CallerContext`), the redacted snapshot, the
   current `rating` and `ratings` (every change, appended). Read, changed and written back with
   the blob's ETag (`If-Match`, or `If-None-Match: *` for a new one); a concurrent change is
   read again, three tries.
4. **Write the table row** (PartitionKey = turn ID, RowKey = oid): the rating, the user, the
   redacted question and answer, `answer_sensitivity`, `record_blob`, `trace_status`
   (`pending` for a new row; the curator's `trace_status`, `trace_blob`, `trace_at`, `trace_id`
   are carried over on a later rating), and `phoenix_status = pending`, set on every change so
   the curator copies the new rating to Phoenix. A cleared rating is kept as `none`.
5. **Show it on the turn row** (`conversation_store.set_turn_rating()`: `feedback`,
   `feedback_at`), which `GET /conversations/{id}` returns as each turn's `rating`.

If step 3 or 4 fails (`FeedbackStoreError`), the turn row is not changed and the route answers
503. The turn's audit envelope is added later by the turn curator
([`audit_envelope/curator/feedback_traces.py`](audit_envelope/curator/feedback_traces.py)):
`<oid>/<turn>.trace.json`, `trace_status` `complete` (or `missing` a day after the turn), and
`trace_id`. When the eval platform is on, the curator then copies the rating to the turn's
Phoenix trace ([`phoenix_feedback.py`](audit_envelope/curator/phoenix_feedback.py)):
`phoenix_status` `synced` (`phoenix_at`, `phoenix_trace_url`) or `missing`.

Also: `ratings()` lists every kept row and `record(oid, turn_id)` reads one record (operators and
analysis; not exposed by the API); `record_blob_name()` / `trace_blob_name()` give the blob
names.

Storage: the table through `TASK_STORE_ENDPOINT` (the APIM `/tables` facade in Azure), table
`FEEDBACK_STORE_TABLE` (`feedback`); the container through `FEEDBACK_BLOB_ENDPOINT` (the APIM
`/feedback-blob` facade) and `FEEDBACK_CONTAINER` (`feedback`); blob API version 2021-08-06,
managed identity token for `https://storage.azure.com/.default`. Without the endpoints (local
dev, tests) rows and blobs are kept in process (`_rows`, `_blobs`).

### `delegation`

`authorize_delegation(target, caller_groups)` raises `DelegationDenied` unless `target` is in
`DELEGATION_POLICY` and, when its list is non-empty, the caller is in one of the listed groups.
Unknown targets and invalid JSON are denied. In Azure the policy maps each specialist to its
Terraform-managed user group (`user_group` in `infra/agents.yaml`, e.g.
`stss-pilot-hr-agent-users`), so only members are served.

### `registry`

The agent registry's runtime view: `AGENT_REGISTRY`, which Terraform builds from
`infra/agents.yaml` (agent → `kind` `supervisor`/`specialist`/`tool`, `display_name`,
`description`, `owner`, and for specialists `route` and `route_fallback`). `agents()`,
`get(name)`, `specialists()` (sorted: the fan-out order) and `display_name(name)`. Unreadable JSON
or an entry without a known kind is logged and ignored, so an unreadable registry has no
specialists and the supervisor delegates nothing (fail closed). The supervisor builds its router
prompt from it (one line per specialist's `route`; "if unsure between general and `<x>`, choose
`<x>`" for the `route_fallback` one) and names denied assistants by `display_name`;
`a2a.registry_card` takes each card's description and owner from it. The label policy is not
here: it is `AGENT_LABEL_POLICY` ([`labels`](#labels)), from the same file.

### `message_bus`

See [Message bus](#message-bus-service-bus) below for the full behaviour.

| Name | Purpose |
| --- | --- |
| `TaskMessage` | Dataclass: `task_id`, `session_id`, `source` (`gateway` for the intake, `supervisor`, `hr`, `research`), `target`, `message_type` (`request`/`reply`), `payload`, `caller_oid`, `caller_groups`, `parent_task_id`, `timestamp`; `mcp_token` (set by the worker, never serialized). `to_dict()` / `from_dict()`. |
| `MessageBusPublisher` | `async with` publisher for the topic; `publish(task)` (span `message_bus.publish`, kind PRODUCER; a delegation request is marked `delegate.<target>` for Phoenix) sends JSON with `session_id`, `message_id = task_id`, `correlation_id = parent_task_id` (else `task_id`), application properties `target`/`source`/`message_type` plus whatever `opentelemetry.propagate.inject` adds (`traceparent`, `tracestate` if any, and `baggage` with the turn IDs), TTL 5 minutes. |
| `SessionConsumer(subscription)` | `accept_session(session_id, max_wait_time=30)`, `accept_next_session(max_wait_time)`, `receive_messages` (dead-letters messages that are not valid task JSON), `complete_message`, `abandon_message`, `dead_letter_message`, `release_session`, `set_session_state`/`get_session_state`. Legacy alias `MessageBusConsumer`. |
| `message_text(sb_msg)` | Body of a received message as text. The SDK's `body` is a generator of byte chunks (`str()` of it is the generator's repr); `str` and `bytes` bodies are accepted too. |
| `WorkflowOrchestrator.fan_out(prompt, targets, caller_oid, caller_groups, bearer_token="", mcp_token="", prompts=None)` | Supervisor side: delegation, kill switch (`fan_out`), OBO (only when no `mcp_token` is given; the inbox worker always passes one), sealing, publish (each target gets `prompts[target]`, else `prompt`), collect replies. Returns `{"results": {target: content}, "errors": {target: error}, "denied": [targets], "document_groups": {target: groups or None}, "session_id"}` (`document_groups` only once replies were collected); `denied` lists the targets the delegation policy refused (errors starting with `DELEGATION_DENIED_PREFIX`, `Not authorized: `), which are also in `errors`. Logs each error and records `agent.fanout.results`. |
| `AgentWorker(subscription, handler, poll_interval=30.0, agent=None)` | Background loop of a Service Bus consumer (started in the app's lifespan). `agent` is the agent it acts as (task-token key, delegation target, kill switch agent and route target, reply `source`, `agent.tasks` dimension); it defaults to the subscription name. Each message is processed inside the context extracted from it (`attached(_trace_context(msg))`), so the turn's baggage is current for the handler's spans, logs and outgoing HTTP calls. Error replies carry an `outcome` (`error`, `killed`). `task_intake.InboxWorker` subclasses it. |
| `_trace_context(sb_msg)` | `extract()` over the message's application properties (bytes keys/values decoded). |
| `session_id_of(receiver)` | Session ID of an open receiver (`receiver.session.session_id`). |
| `SESSION_LOCK_RENEWAL_SECONDS = 300`, `WORKER_SESSION_WAIT_SECONDS = 30.0` | Lock renewal span and the worker's wait for the next session. |

Service Bus client: `SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE` (managed identity through
`azure_auth.async_credential()`, the async view of the process-wide credential), or
`SERVICE_BUS_CONNECTION_STRING` for local dev.

### `content_safety`

`moderate_text(text)` calls Azure AI Content Safety at
`{CONTENT_SAFETY_ENDPOINT}/contentsafety/text:analyze?api-version=2024-02-15-preview` (in Azure
the endpoint is the APIM `/content-safety` facade)
(categories Hate, Sexual, SelfHarm, Violence; four severity levels). Auth: `CONTENT_SAFETY_KEY`
if set, else the managed identity (`https://cognitiveservices.azure.com/.default`; the account
needs a custom subdomain for Entra auth). Blocks at severity ≥ MEDIUM (`ModerationSeverity`:
SAFE 0, LOW 1, MEDIUM 2, HIGH 3). 401/403 from the service **fail closed** (blocked); other HTTP
errors raise. Without `CONTENT_SAFETY_ENDPOINT` everything is approved (local dev).
`ModerationResult(approved, severity, categories, reason)`; `format_categories(categories)`
renders `"Hate:4,Violence:2"` (dict) or `"Hate,Violence"` (list) for logs.

### `rate_limiter`

In-memory token bucket per caller (`RATE_LIMIT_PER_MINUTE`, `RATE_LIMIT_BURST`).
`check_rate_limit(request)` keys on `X-User-Id` (set by APIM from the token's `oid`), falling
back to the client IP; over the limit → HTTP 429 with `Retry-After: 60` and a `rate_limited`
security event. Per replica only (no shared store).

### `telemetry`

- `setup_telemetry(service_name, app_insights_connection_string, agent_type, credential)`: resource
  `service.name`, `service.namespace = stss-pilot`, `agent.type` (Application Insights role name
  `stss-pilot.<service_name>`); console logging at INFO (`azure` and `httpx` loggers at WARNING)
  in the format `LEVEL logger [turn=<id> trace=<id>]: message` (`-` outside a turn or span), via
  `TurnLogFilter` on the console handler; `TurnSpanProcessor` on the tracer provider; with a
  connection string, the Azure Monitor **trace, log and metric** exporters, signed in with
  `credential` (default `DefaultAzureCredential`: the managed identity, `az login` locally),
  since App Insights has local auth disabled (logs through a
  `LoggingHandler` on the root logger with `TurnLogFilter`, excluding the exporters' own and the
  Azure SDK loggers; metrics every 60 s); FastAPI and HTTPX auto-instrumentation (which also
  propagate `baggage`). Skipped when `OTEL_SDK_DISABLED=true` (tests).
- `get_tracer`, `add_span_attributes`.
- Metrics: `record_llm_usage(operation, deployment, usage, duration_ms, success)`,
  `record_task(outcome, duration_ms, subscription)`, `record_fanout(target, outcome)`.
- `security_event(event_type, reason, *, caller_oid, client_ip, level=WARNING, **details)`: a
  structured log on logger `stss.security` plus the `security.events` counter.
- `client_ip_of(request)`: first `X-Forwarded-For` hop, else the peer address.

See [Telemetry contract](#telemetry-contract) for names.

With `PHOENIX_COLLECTOR_ENDPOINT` and `PHOENIX_API_KEY` set, `setup_telemetry` also adds
`eval_tracing.phoenix_span_processor()`. The App Insights trace exporter is wrapped in
`eval_tracing.without_content`.

### `eval_tracing`

Agent workflow traces for the eval platform (Arize Phoenix, [`eval/README.md`](eval/README.md)).

- Marking: `mark(span, kind, name=, root=)` with kinds `AGENT`, `CHAIN`, `LLM`, `EMBEDDING` and
  `TOOL`, plus `set_input`, `set_output`, `set_llm_request`, `set_llm_response` and
  `set_tool_call`. These set OpenInference attributes, always through `redact()`.
- Spans marked so far:
  - `AgentWorker._process` (`AGENT`; the gateway's inbox task is the turn's root);
  - delegation publishes;
  - `workflow.fan_out`, `supervisor.route` and `supervisor.general`;
  - the specialists' `*.process` spans;
  - `AoaiClient.chat` and `AoaiClient.embed`;
  - `McpClient.call_tool` (a new `tool.<name>` span).
- `PhoenixSpanExporter` sends only marked spans that carry a turn ID. It redacts every string
  again (and drops a span it cannot redact), removes caller identities, makes `session.id` the
  conversation, drops the root's HTTP parent, and sets the Phoenix project.
- `without_content(exporter)`: App Insights never receives input/output, messages or tool data.

### `redaction`

`redact(text, max_chars=8000)` masks JWTs (`[JWT]`), bearer tokens (`Bearer [REDACTED]`), emails
(`[EMAIL]`), US SSNs (`[SSN]`), card numbers (`[CARD]`) and phone numbers (`[PHONE]`), then
truncates with `... [truncated N chars]`. The default `MAX_LOGGED_CHARS` (8000) stays under
Application Insights' 8,192-character limit for a logged property. Used for every prompt, answer
and moderation text that is logged (moderation and tool-call text: `max_chars=300`), and with
`max_chars=30000` for the texts the [feedback store](#feedback_store) keeps. Names and free-text
personal details are **not** detected.

### `key_vault`

`KeyVaultClient` reads secrets from `KEY_VAULT_URL` (`get_secret`, `list_secrets`). Its
token is the `bearer_token` passed in, else `azure_auth.azure_token("https://vault.azure.net/.default")`
(the process-wide credential). No vault URL or no token → `None` / `[]`. The identity needs "Key Vault Secrets User". It is exported but not used by any service (the
MCP `key_vault` tool has its own client, which applies `KEY_VAULT_SECRET_POLICY`).

### `azure_auth`

One credential per process: `credential()` is the process-wide `DefaultAzureCredential` (the
user-assigned managed identity via `AZURE_CLIENT_ID` in Container Apps, `az login` locally),
created once under a lock (the sync credential; the aio variant would need `aiohttp` and keep
its own cache). It caches each scope's token until shortly before expiry, so the whole process
asks the managed identity endpoint once per scope per hour, however many modules and requests
use it. `azure_token(scope)` returns a token from it in a worker thread (`asyncio.to_thread`);
`async_credential()` is an async view of it for the Azure SDK aio clients (Service Bus, the
`web_search` tool's AI Agents client), whose `close()` leaves the shared credential open.
`reset()` forgets it (tests). Users and scopes:

| User | Scope |
| --- | --- |
| `AoaiClient(managed_identity=True)` | `{API_AUDIENCE}/.default` |
| `task_store`, `conversation_store` (through `task_store`'s headers), `feedback_store` | `https://storage.azure.com/.default` |
| `memory_store`, `doc_index` (without `SEARCH_API_KEY`), MCP `ai_search` | `https://search.azure.com/.default` |
| `task_token`, `key_vault`, MCP `key_vault` (and the outbound check's term list) | `https://vault.azure.net/.default` |
| `content_safety` (without `CONTENT_SAFETY_KEY`) | `https://cognitiveservices.azure.com/.default` |
| MCP `storage_docs` | `https://storage.azure.com/.default` |
| the kill switch enforcer | `KILL_SWITCH_TOKEN_SCOPE` |
| Service Bus client, MCP `web_search` (AI Agents client) | `async_credential()` |
| telemetry exporters | `credential()` |

The memory job and the `ingest_docs` Function use `azure_token` too. The APIM facades forward
these tokens unchanged. Azure checks the identity's role assignments on each call; nothing here
holds a key. `tests/test_azure_auth.py` fails if a module creates its own credential. The OBO
exchange (`obo`) is separate: it signs in as the agents app, with its own
`ManagedIdentityCredential` for the federated client assertion.

### `turn_context`

Conversation-turn identity for the [Unified Audit Envelope](audit_envelope/README.md). A turn is
one user prompt and its answer. See [Conversation turns](#conversation-turns-audit-envelope-hooks).

| Name | Purpose |
| --- | --- |
| `TURN_ID_HEADER`, `CONVERSATION_ID_HEADER` | `X-Turn-Id`, `X-Conversation-Id`. |
| `valid_id(value)` | The value if it matches `[A-Za-z0-9._:-]{1,64}` (same rule as APIM `agent.xml`), else `""`. |
| `current_turn(ctx=None)` | `(conversation_id, turn_id)` from baggage keys `stss.conversation_id` / `stss.turn_id`, `""` when absent. |
| `bind_turn(conversation_id, turn_id)` | Context manager: sets the baggage (and `turn.id` / `conversation.id` on the current span, which started before the IDs were known) for the block. |
| `attached(ctx)` | Makes an extracted context current for the block, so its baggage reaches child spans and logs (`start_as_current_span(context=...)` alone would only parent the span). Used by `AgentWorker`. |
| `start_turn(conversation_id, turn_id, **fields)` | Starts a turn (invalid or missing turn ID → new UUID; invalid conversation ID → `""`) and yields a `Turn`, or joins the turn already bound (`entry=False`, no records). Logs `turn_started` and, on exit, `turn_completed` with `outcome` and `duration_ms` on logger `stss.turn` (`event_category = turn`), unless the turn was marked `deferred`. An exception sets outcome `error` unless the code already set one. |
| `record_turn_completed(conversation_id, turn_id, outcome, duration_ms, **fields)` | Logs `turn_completed` for a deferred turn, from the worker that finished it (possibly another replica). Nothing is logged for an invalid turn ID. |
| `Turn` | `conversation_id`, `turn_id`, `outcome` (`completed`, `blocked_input`, `censored_output`, `killed`, `error`), `entry`, `deferred` (set by `agent_app` once the request is queued). |
| `TurnSpanProcessor` | Copies the baggage onto every span at start (`turn.id`, `conversation.id`). |
| `TurnLogFilter` | Adds `turn_id`, `conversation_id` and `trace_id` (32 hex) to log records in a turn. |

Metrics are never stamped with turn IDs (an unbounded dimension); per-turn numbers come from the
spans.

### `clock`

`today_line()` → `Current date (UTC): 2026-11-17 (Tuesday).`, appended to the supervisor's
router, general-answer and aggregation prompts and the research specialist's prompt (models do
not reliably know the date).

### `doc_index`

The documents index definition, the one contract between the two ingestion paths
([`ingestion_local/`](ingestion_local/README.md) and [`ingest_docs/`](ingest_docs/README.md)):
`index_schema(name)` (a fresh copy of the packaged `data/doc_index_schema.json` with only
`name` set), `vector_dimensions()` (of `contentVector`), `index_name(name)` (Azure's naming rule,
checked before any request, `IndexNameError`), `SEARCH_API_VERSION` (`2024-07-01`) and
`create_index`. CLI for operators, who hold a role that may manage indexes:
`SEARCH_ENDPOINT=... python -m stss_shared.doc_index hr-docs [NAME ...]` (`make doc-index`);
`SEARCH_API_KEY` if set, else an Entra token from `azure_auth.credential()`. No service uses it
at runtime.

## Kill switch in the services

The package [`stss_kill_switch`](kill_switch/README.md) (in `backend/kill_switch/`) is the
in-process half of the kill switch; APIM enforces the same state inline on `/supervisor/*`,
`/openai/*` and the outbound facades (global, route `*:<facade>`, and the calling agent, which
APIM resolves from the token's client ID; on `/mcp` the client is the agents app, so only global
and `*:mcp` apply there). Operating it (engage, release, verify, drills) is in its README.

**State.** One JSON document `{"version", "updated_at", "kills": [{"scope", "target",
"reason", "incident_id", "engaged_by", "engaged_at"}]}`, stored base64-encoded in the APIM named
value `kill-switch-state` and served as JSON by `GET {APIM}/governance/kill-switch`. Scopes:
`global` (`*`), `agent` (`supervisor`, `hr`, `research`, `mcp`), `route` (`<source>:<target>`,
either side may be `*`) and `model` (a deployment name). Global kills are matched first.

**Reading it** (`enforcer.KillSwitch`, one per process via `get_kill_switch()`):

```
KILL_SWITCH_STATE_URL                       how it is read
  https://<apim>/governance/kill-switch     GET, Bearer azure_token(KILL_SWITCH_TOKEN_SCOPE),
                                              Cache-Control: no-cache, 3 s timeout
  file:///path/state.json                   local dev and drills (missing file = nothing killed)
  (empty)                                   disabled: nothing is ever killed (one warning)

state() --(last attempt < KILL_SWITCH_REFRESH_SECONDS ago)--> cached copy
        --(fetch ok)----------------------------------------> new copy; a new version logs
                                                              kill_switch_state_changed
        --(fetch fails, last good copy <= MAX_STALE old)----> last good copy
        --(fetch fails, older or never read)----------------> synthetic global kill
                                                              "Kill switch state unavailable
                                                              (fail closed)", unless
                                                              KILL_SWITCH_FAIL_MODE=open
```

So a replica keeps serving for at most `KILL_SWITCH_REFRESH_SECONDS` (5 s) after a kill, and a
replica that loses the control stops everything after `KILL_SWITCH_MAX_STALE_SECONDS` (60 s).
The first failure and the recovery are logged once each (`Kill switch state could not be read`,
`Kill switch state readable again`).

**Choke points** (`guards.enforce` raises `KillSwitchEngaged`; `enforce_http` turns it into 503):

| Point | Code | Checks | What the caller sees |
| --- | --- | --- | --- |
| `a2a_tasks` | `agent_app` `POST /a2a/tasks` (supervisor), after the turn starts, before anything is queued | agent (this) | HTTP 503, turn outcome `killed` |
| `general` | supervisor `_answer_general`, before its LLM call | agent (this), route `supervisor:general` (a `direct` route in the manifest) | the answer "I can't answer general questions right now. ..." (task `completed`) |
| `fan_out` | `WorkflowOrchestrator._fan_out`, per target, after the delegation check | agent (target), route `supervisor:<target>` | that target's error `Disabled by kill switch (<scope>:<target>[, incident <id>])`; nothing published for it |
| `agent_worker` | `AgentWorker._process` (specialists and the supervisor's `InboxWorker`), after the stale check, before unsealing | agent (this), route `<source>:<this>` (`gateway:supervisor` for the inbox) | specialist: error reply with the same text; inbox: task `failed` with "This assistant is temporarily unavailable...", turn outcome `killed`; message **completed** (not dead-lettered). For a global or `agent supervisor` kill APIM `/tables` refuses the supervisor too, so the store write fails and the message is dead-lettered instead: in practice the stored text appears for route kills (`*:supervisor`); `agent.tasks` outcome `killed` |
| `aoai_client` | `AoaiClient.chat` / `embed`, before the HTTP call | agent (this), model (deployment) | `KillSwitchEngaged` raised |
| `mcp_client` | `McpClient.call_tool`, before the HTTP call | agent (this), route `<this>:<tool>` | `KillSwitchEngaged` raised |
| `mcp.tools_call` | MCP `POST /tools/call`, after auth and rate limit | agent `mcp`, route `*:<tool>` | HTTP 503 |
| `mcp.web_search` | MCP `web_search.run`, after the outbound check, before the Foundry agent runs | model (`WEB_SEARCH_AGENT_MODEL`) | `KillSwitchEngaged` raised inside `/tools/call` (see [Known gaps](#known-gaps)) |

A global kill matches at every point. Each refusal logs the security event
`kill_switch_blocked` (`enforcement_point`, `enforcing_agent`, `scope`, `target`, `incident_id`,
`kill_reason`), stamped with the turn ID when it happens inside a turn.

The 503 body shows only the incident: `{"error": "kill_switch", "message": "This assistant is
temporarily disabled. Please try again later.", "incident_id": "..."}` with headers
`Retry-After: 300` and `X-STSS-Kill-Switch: engaged` (plus `X-Turn-Id` from `agent_app`).

**Inside the handlers.** The specialists' bus handlers catch every exception, so a
`KillSwitchEngaged` from `McpClient` or `AoaiClient`, or an MCP 503 (`httpx.HTTPStatusError`),
becomes the reply `{"error": "..."}` (`agent.tasks` outcome `error`). The supervisor's `_route`,
rewrites, general answer and aggregation also catch every exception (see
[Known gaps](#known-gaps)); a `KillSwitchEngaged` that escapes the supervisor's handler makes the
inbox worker store the task as `failed` with outcome `killed`.

**Agent ID.** `this_agent()` returns `AGENT_ROLE`. Terraform sets it on every container app
(`supervisor`, `hr`, `research`, `mcp`); set it yourself when running locally. Without it, `agent_app`
falls back to the card name (`supervisor`, `specialist-hr`, ...), the MCP server to `mcp`, the
orchestrator's route source to `supervisor`, and `McpClient` / `AoaiClient` skip the agent check.

## Conversation turns (audit envelope hooks)

The services label all their telemetry with the turn so the curator in
[`audit_envelope/`](audit_envelope/README.md) can build one record per turn. How the IDs move:

```
SPA        X-Conversation-Id (chat), X-Turn-Id (message task ID)
APIM       validates both (regex), new GUID for a bad/missing X-Turn-Id, deletes `baggage`
Supervisor start_turn() in POST /a2a/tasks: baggage stss.turn_id / stss.conversation_id;
           turn_started; X-Turn-Id response header (202 and HTTPException errors);
           turn marked deferred once queued (no turn_completed here)
  | Service Bus inbox message               application property `baggage` (inject)
Supervisor InboxWorker: attached(extract(message properties)): same baggage, no new turn
  | HTTP (APIM /openai, facades, ...)       baggage header (HTTPX instrumentation)
  | Service Bus task message                application property `baggage` (inject)
Specialist attached(extract(message properties)): same baggage, no new turn
  | HTTP to MCP (APIM /mcp)                 baggage header
MCP        FastAPI instrumentation extracts it: same baggage, no new turn
Supervisor InboxWorker: record_turn_completed (outcome, duration_ms since acceptance)
```

In every service, inside a turn:

- **spans** get `turn.id` and `conversation.id` (`TurnSpanProcessor`): `AppRequests` /
  `AppDependencies` `Properties`;
- **log records** get `turn_id`, `conversation_id` and `trace_id` (`TurnLogFilter`): `AppTraces`
  `Properties`, and console lines in `ContainerAppConsoleLogs_CL` read
  `INFO stss.turn [turn=<id> trace=<id>]: Turn <id> started`;
- only the **entry agent** (the supervisor) writes `turn_started` (intake) and `turn_completed`
  (intake for a request refused before it was queued, else its inbox worker). The specialists and
  MCP never call `start_turn` and have no HTTP task endpoint, so they add spans and logs to the
  turn but no turn records.

Turn outcomes: at intake `blocked_input` (input moderation), `killed` (kill switch at entry) and
`error` (not queued: 503); from the inbox worker `completed`, `censored_output` (output
moderation), `killed` (`agent_worker` check or a `KillSwitchEngaged` from the handler) and `error`
(stale task, token refused, handler error). The curator adds `incomplete` for a turn without
`turn_completed`, e.g. a queued request the worker never answered (the poll's timeout does not log
one).

## Agents

All three are built with `create_agent_app` and expose `/healthz` and
`/.well-known/agent-card.json`; only the supervisor (`accept_tasks=True`) also serves
`POST /a2a/tasks`, `GET /a2a/tasks/{id}` and the history, rating and memory routes. Every agent
gets its work from Service Bus: the supervisor from `supervisor-inbox` (`InboxWorker`), the
specialists from `hr` / `research` (`AgentWorker`). Terraform keeps one replica of each
(`min_replicas = 1`): the scale rule is HTTP only, so a replica scaled to zero would never wake
up for bus work (the MCP server, reached over HTTP, may scale to zero). In the image the agent
package is copied to `/app/agent` and started with `uvicorn agent.app:app --port 8080`.

### Supervisor ([`agents/supervisor/app.py`](agents/supervisor/app.py))

The lifespan starts `InboxWorker(handle_inbox_task, agent="supervisor")` and the daily history
purge (`purge_history_daily`: `conversation_store.purge_expired`, first after 5 minutes, then
every 24 h; idempotent, so every replica may run it). `handle_inbox_task(task)` calls
`answer_with_memory(prompt, caller_oid, caller_groups, mcp_token, conversation_id)` with the
fields the worker set from the verified token, and returns `{"content", "agent_replies",
"context_labels", "memories"}` (`answer`, `answer_with_replies` and `answer_with_context` are
thinner wrappers of the same function):

0. **Context** ([`context`](#context); flow under
   [Context and memory assembly](#context-and-memory-assembly)): one `context.load` per turn
   (the current conversation, the summaries of the other recent conversations when short-term
   memory is on, opt-in memory items). For the aggregation it assembles every piece the user
   can currently see and asks the chat model for a standalone rewrite of the message ("and for
   part-timers?" → "What is the PTO policy for part-time employees?"); without context there is
   no rewrite call. The router gets this rewrite.
1. `_route(question)`: asks the chat model for a comma-separated subset of `general` and the
   registered specialists. The system prompt (`_router_system()`, with today's date from
   `clock.today_line`) is built from the [agent registry](#registry): a fixed line for
   `general` (simple questions answerable from general knowledge: small talk, today's date,
   definitions, simple arithmetic, stable facts, questions about the conversation), one line
   per specialist from its `route` (`hr`: internal policy and employee documents; `research`:
   complex or current questions needing web sources), and "if unsure between general and
   research, choose research" (`route_fallback`). `_parse_route`: a specialist wins over
   `general`; an answer naming none of them (`none`, empty, prose) is `["general"]`, never a
   silent default to a specialist. If the call fails it logs `Routing failed, not answering`
   and the task fails (fail closed; status `failed` with the generic error, outcome `error`).
   - **`general`**: the supervisor answers itself (`_answer_general`, span `supervisor.general`):
     no fan-out, no specialist, no MCP. Kill switch point `general`, route
     `supervisor:general` (a `direct` route in the manifest); killed → "I can't answer general
     questions right now. ...". Context: only the pieces destination `general` may receive
     (`AGENT_LABEL_POLICY` entry `general`: general sensitivity only, so HR content never
     reaches it). The answer is returned as the reply of agent `general` (document groups
     `[]`, general labels), so follow-ups can use it, and goes through the usual output
     moderation. `RoutedTo = general` in the audit envelope.
   **No `temperature` or `max_tokens`**: GPT-5-family (reasoning) models such as `gpt-5-mini`
   reject `max_tokens` and non-default temperatures with HTTP 400, and `max_completion_tokens`
   also caps hidden reasoning tokens. The same request must work on `gpt-6-luna` and on its
   fallback `gpt-5-mini`, so neither parameter is sent.
2. `_questions(...)`: for each target it assembles the pieces **that target** may receive
   (`labels.may_receive`) and rewrites from those only; no context → the message as is; same
   pieces as the aggregation (and internal egress) → the aggregation's rewrite is reused;
   external egress (research) → a generic rewrite (no names, codenames, figures, internal
   plans). A rewrite over the target's maximum (`labels.may_send`) is never sent
   (`context_withheld` event; the original message is sent instead). It logs `Question for
   <target>: as is|rewritten (context pieces: N)` without the text. Specialists receive only
   their own question, not the context.
3. `WorkflowOrchestrator().fan_out(...)` with the MCP token from the intake (`mcp_token=...`, no
   second OBO), the token's `oid` and `groups`, and `prompts` (target → its own question). Each
   result becomes a reply `{"agent", "question", "question_labels", "content",
   "document_groups"}` for the history.
4. No results:
   - some targets denied by the delegation policy → "I encountered an issue while processing your
     request because you lack permission or access to the HR assistant [or the research
     assistant]. Contact your administrator if you need access." (names from the registry's
     `display_name`), plus the generic failure sentence if another target also failed;
   - otherwise → the task fails: status `failed`, error "I encountered an issue while
     processing your request. Please try again later.", outcome `error` (every target killed,
     failed or timed out; the reasons are in the `Specialist <name> failed` warnings).
5. Otherwise the chat model synthesizes one answer from the `[name] content` answers (after the
   aggregation's context, and the message with its standalone rewrite), with an
   `Errors encountered:` list for failed targets so it can note them. A denied target is listed
   as "The user does not have access to the <assistant>." rather than with the policy's text (no
   group names or internal targets). If that call fails, the raw answers are returned ("Here are
   the results from the specialists: ..."). The memory items the aggregation's context used are
   returned as `memories`.

Rewrites, routing, the general answer and aggregation call `/openai` with the supervisor's own
managed identity (`AoaiClient(managed_identity=True)`, `Agent` app role), never with the user's
token. All of them catch every exception, including `KillSwitchEngaged` from `AoaiClient`: a model
or supervisor kill seen there leads to the message used as is (rewrite), the generic failure
(routing, general answer) or the raw answers (aggregation), not to a failed task (the intake
check, the inbox worker's check and APIM `/supervisor/*` are what stop a killed supervisor).

Runs with `REQUIRE_GATEWAY_TOKEN=true` in Azure (its ingress is public for APIM Consumption).

### HR specialist ([`agents/specialist_hr/app.py`](agents/specialist_hr/app.py))

- **Bus handler** `handle_message_bus_task(task)` (run by `AgentWorker("hr", ...)` from the app
  lifespan): `McpClient(MCP_SERVER_URL, bearer_token=task.mcp_token).call_tool("ai_search",
  {"query": prompt, "top": 5})`, then `AoaiClient(managed_identity=True).chat` with the passages
  (system prompt: answer only from context; the passages are the `content` of each result,
  joined). Returns `{"content": ..., "document_groups": [...]}` (the union of the results'
  `group_ids`; `None` if any result lacks them, so the reply is labelled at HR's maximum), or
  `{"error": str(exc)}` for any exception: an MCP or
  APIM `/mcp` HTTP error (401, 403, 429, 503 kill switch, 500), a `KillSwitchEngaged` from
  `McpClient` / `AoaiClient`, or an LLM failure. `caller_groups` passed to MCP come from the verified token (MCP ignores them
  anyway).
- No HTTP task endpoint (`create_agent_app(CARD, lifespan=_lifespan)`): Service Bus is the only
  way in, and the MCP token always comes from the supervisor's OBO.

### Research specialist ([`agents/specialist_research/app.py`](agents/specialist_research/app.py))

Same shape as HR with MCP `web_search` (`{"query": prompt, "count": 5}`). `web_search` returns a
Bing-grounded `{"answer", "sources": [{"name", "url"}]}`; `_web_context` turns it into the prompt
context (the answer plus a `Sources:` list; the older `results` list is still accepted), and the LLM
(system prompt with today's date) is told to work step by step and cite the source URLs. It
returns `{"content", "document_groups": []}` (web results only: labelled general). Worker
subscription `research`. A query stopped by the MCP outbound check (`{"blocked": true}`) is
answered with its message ("The research assistant couldn't search for this. Try rephrasing
without internal details.") and no LLM call.

## Message bus (Service Bus)

| Entity | Filter | Consumer |
| --- | --- | --- |
| Topic `agent-tasks` (`SERVICE_BUS_TOPIC_NAME`) | — | all publishers |
| Subscription `hr` | `target = 'hr'` | HR worker |
| Subscription `research` | `target = 'research'` | Research worker |
| (one per specialist) | `target = '<name>'` | Terraform creates a subscription for each `specialist` in `infra/agents.yaml` |
| Subscription `supervisor-inbox` (`SUPERVISOR_INBOX_SUBSCRIPTION`) | `target = 'supervisor' AND message_type = 'request'` | supervisor `InboxWorker` (user requests queued by `POST /a2a/tasks`) |
| Subscription `supervisor-replies` | `message_type = 'reply'` | supervisor fan-out |

All subscriptions require sessions and have a max delivery count of 3; messages have a 5-minute
TTL and subscriptions a 1-minute lock duration (Terraform `infra/modules/messaging`). The
supervisor holds Service Bus Data Receiver on `supervisor-inbox` and `supervisor-replies`.

How the three kinds of session are used (one request, two specialists):

```
publisher                    topic agent-tasks                          consumer
intake (POST /a2a/tasks) --- request, session T (task ID) --> supervisor-inbox --> InboxWorker
                                                         (accept_next_session: locks T)
InboxWorker's fan_out ------ request, session S, target hr --------> hr ----------> HR worker
                      ------ request, session S, target research --> research ----> research
                                                         (each accept_next_session: locks S
                                                          on its own subscription)
HR / research workers ------ reply, session S, target supervisor --> supervisor-replies
                                                         (fan_out: accept_session(S) by ID)
```

T and S are different: the inbox task's session is its task ID, and each fan-out opens a new
session ID shared by its requests and their replies, which is how `fan_out` finds the replies of
its own request among everyone's.

**Intake** (`task_intake.submit_task`): one message per user request, `source` `gateway`,
`target` `supervisor`, `session_id` = `message_id` = the task ID, payload `{"prompt",
"mcp_token": <sealed with the supervisor's key>, "accepted_at", "conversation_id", "turn_id",
"client_ip"}`. Neither Service Bus setting → `IntakeError` → 503.

**Inbox** (`InboxWorker`): the session loop and `_process` steps below, with the differences in
[`task_intake`](#task_intake): no delegation check, the answer is moderated, and the result is
written to the task store instead of a reply.

**Fan-out** (`WorkflowOrchestrator._fan_out`, span `workflow.fan_out`, run by the inbox worker):
neither Service Bus setting → every target gets `Service Bus not configured` → new `session_id` and
`parent_task_id` per request → per target, the delegation check (denied targets get
`Not authorized: ...` and a `delegation_denied` event) and the kill switch (`fan_out`: killed
targets get `Disabled by kill switch (...)` and a `kill_switch_blocked` event) → no target left:
return without OBO or publishing → the given `mcp_token`, or OBO to MCP when none was given
(failure: `Token exchange failed: ...` for all remaining targets) → seal per target (failure:
`Token sealing failed: ...`) → publish one task per target with payload `{"prompt": <its own
question, from prompts>, "mcp_token": <sealed>}` (the message's `caller_oid` / `caller_groups` are informational;
specialists overwrite them from the token) →
`accept_session(session_id, max_wait_time=5)` on `supervisor-replies`, retried every 2 s for up to
120 s (the session exists only once the first reply arrives) → receive replies (`max_wait_time` 10 s
per batch) for up to 120 s, completing each and keeping each reply's `content` (or `error`) and
`document_groups` → release the session → missing targets get
`Timed out waiting for specialist response`.

**Sessions** (`SessionConsumer._open_session`): `get_subscription_receiver(...)` is synchronous
and only builds the receiver; `await receiver.__aenter__()` opens it, which is what locks the
session. `accept_next_session` passes `session_id=NEXT_AVAILABLE_SESSION`. `max_wait_time` also
bounds connecting and authenticating, so it must not be tiny. `OperationTimeoutError` /
`SessionCannotBeLockedError` mean "no session" (quiet); any other error is logged as a warning.
Held sessions are kept alive by an `AutoLockRenewer` (300 s), since the supervisor's wait and a
specialist's LLM calls can exceed the 1-minute lock.

**Specialist** (`AgentWorker`): loop `accept_next_session(30 s)` → receive messages (batches of
up to 10, 2 s wait) for up to 30 s → `_process` each → release the session. A connection error
is logged and the loop reconnects after 5 s. `_process` runs inside the message's extracted
context (span `agent_worker.process`, kind CONSUMER, child of the supervisor's publish span, with
the turn's baggage) and logs `<sub>: received task ...` with the redacted prompt, then, in order:

| Step | Outcome (`agent.tasks` metric) | Message | Reply |
| --- | --- | --- | --- |
| Older than `TASK_MAX_AGE_SECONDS` (enqueued time) | `expired` | completed (deleted) | `Task expired before processing` |
| Kill switch `agent_worker` (agent this, route `<source>:<this>`) | `killed` | completed (deleted), never unsealed | `Disabled by kill switch (...)` + `kill_switch_blocked` event |
| `open_sealed` / `verify_token` / delegation fails | `unauthorized` | dead-lettered (`Unauthorized`), still sealed | `Unauthorized: ...` + security event `task_token_invalid` (ERROR) / `task_token_rejected` / `delegation_denied` |
| Handler returns `{"error": ...}` | `error` | completed | the error |
| Handler succeeds | `success` | completed | `{"content": ..., "document_groups": ...}` |
| Handler raises | `crashed` | dead-lettered (exception text) | none (supervisor times out) |

The deployed handlers never raise (they return `{"error": ...}`), so `crashed` means a bug or a
failure while publishing the reply. For the inbox the same steps apply with "Reply" meaning the
stored result (see the table in [`task_intake`](#task_intake)); a failure to write the task store
there is a `crashed` message, and the task stays `working` until the poll reports it timed out.
The `subscription` dimension of `agent.tasks` carries the worker's agent name (`hr`,
`research`, `supervisor`), which for the specialists is also the subscription name.

Progress is logged at INFO: `Published tasks to [...]`, `<sub>: received task ...` (with the
redacted prompt), `<sub>: replied to task ...` (redacted answer), `Session ... done: results from
[...], errors from [...]`.

## Telemetry contract

Application Insights is workspace-based, so all of this is queryable in Log Analytics
(`log-stsspilot`). Azure Monitor alerts, the workbook and Sentinel rules in
`infra/modules/monitoring` depend on these names; change both sides together.

**Role names** (`AppRoleName`): `stss-pilot.supervisor`, `stss-pilot.specialist-hr`,
`stss-pilot.specialist-research`, `stss-pilot.mcp-server`, and the memory job's
`stss-pilot.memory-builder`.

**Metrics** (`AppMetrics.Name`, dimensions in `Properties`):

| Metric | Kind | Dimensions |
| --- | --- | --- |
| `llm.tokens.total`, `llm.tokens.prompt`, `llm.tokens.completion` | counter | `agent`, `operation` (`chat`/`embed`), `deployment` |
| `llm.request.duration` (ms) | histogram | `agent`, `operation`, `deployment`, `success` (`true`/`false`) |
| `agent.tasks` | counter | `agent`, `subscription` (the worker's agent: `hr`, `research`, `supervisor`), `outcome` (`success`, `error`, `unauthorized`, `expired`, `killed`, `crashed`) |
| `agent.task.duration` (ms) | histogram | same as `agent.tasks` |
| `agent.fanout.results` | counter | `agent`, `target`, `outcome` (`success`, `error`, `timeout`) |
| `security.events` | counter | `agent`, `event_type` |

Metrics carry no turn IDs.

**Spans** (`AppRequests`, `AppDependencies`): inside a turn every span has `turn.id` and, when
known, `conversation.id` in `Properties`. Custom spans include `supervisor.route`,
`supervisor.general`, `workflow.fan_out`, `message_bus.publish`, `agent_worker.session_<id>`, `agent_worker.process`
(attribute `kill_switch.blocked` when refused), `session.accept_by_id` / `session.accept_next` /
`session.receive` / `session.release`, `specialist_hr.process` / `specialist_research.process`,
`llm.chat` / `llm.embed` (`llm.tokens.*`), the client-side `tool.<name>` (`McpClient`) and the
MCP server's `tool_<name>`.

**Logs** (`AppTraces`, extra fields in `Properties`). Inside a turn every record also has
`turn_id`, `conversation_id` and `trace_id`:

- `event_category = conversation`: `caller_oid` and `prompt_redacted` (intake), or `task_id`,
  `caller_oid` and `answer_redacted` (`Task <id> answered`, inbox worker).
- `event_category = turn` (logger `stss.turn`, supervisor only): `event_type` `turn_started` or
  `turn_completed`, `turn_id`, `conversation_id`, `agent`, `caller_oid`, `client_ip`;
  `turn_completed` adds `outcome` and `duration_ms`, and `task_id` when the inbox worker logs it
  (`duration_ms` then runs from acceptance to the stored answer). The audit envelope curator
  builds one envelope per `turn_completed`.
- `event_category = security`: `event_type`, `reason`, `caller_oid`, `client_ip`, `agent`, plus
  details. Event types:

| `event_type` | Emitted by | Extra fields |
| --- | --- | --- |
| `token_rejected` | `auth.validate_token` | — |
| `gateway_bypass` | `auth.require_gateway` | — |
| `app_token_as_user` | `auth.require_gateway`, `auth.validate_user_token` (MCP) | — |
| `delegation_denied` | `WorkflowOrchestrator` (supervisor), `AgentWorker` | `target` / `claimed_caller_oid`, `task_id`, `subscription` |
| `task_token_invalid` | `AgentWorker` (ERROR level) | `claimed_caller_oid`, `task_id`, `subscription` |
| `task_token_rejected` | `AgentWorker` | same |
| `content_blocked` | `agent_app` (input), `InboxWorker` (output), MCP `call_tool` | `direction` (`input`/`output`/`tool_input`), `categories`, `severity`, `text_redacted`, `tool` |
| `context_withheld` | supervisor `_questions` (a rewrite over the target's maximum) | `target`, `sensitivity` |
| `outbound_blocked` | MCP `web_search` (outbound check) | `tool`, `rule`, `query_length` |
| `rate_limited` | `rate_limiter` (INFO level) | — |
| `secret_access_denied` | MCP `key_vault` tool | `secret_name` |
| `kill_switch_blocked` | `stss_kill_switch.guards` at every choke point | `enforcement_point`, `enforcing_agent`, `scope`, `target`, `incident_id`, `kill_reason` |
| `kill_switch_state_changed` | `stss_kill_switch.enforcer`, once per new state version a replica reads (WARNING with kills, INFO without) | `enforcing_agent`, `version`, `previous_version`, `kills`, `incident_ids`, `state_updated_at` |

`claimed_caller_oid` is what the message body claims; it is untrusted.

**Console** (`ContainerAppConsoleLogs_CL`): `LEVEL logger [turn=<id> trace=<id>]: message`, `-`
for either ID outside a turn or span.

## Configuration (environment variables)

Read by `stss_shared.config.Settings` unless noted. "Azure" lists where Terraform
(`infra/modules/container_apps`) sets it: "agents" = the three agent apps (one `for_each` over
the `supervisor` and `specialist` entries of `infra/agents.yaml`), "MCP" = the MCP app, "job" =
the memory job, "all" = all of them; "—" = not set (the default applies). `{gw}` is the APIM
gateway URL (see [APIM outbound facades](#apim-outbound-facades)).

| Variable | Default | Used for | Azure |
| --- | --- | --- | --- |
| `AZURE_TENANT_ID` | empty | Token validation, OBO, managed identity. **Empty = local dev mode** (no signature checks, no OBO, plain task tokens). | all |
| `AZURE_CLIENT_ID` | empty | User-assigned managed identity client ID (`DefaultAzureCredential`). | all |
| `API_AUDIENCE` | `api://stss-pilot-agents` | Accepted audience; `{API_AUDIENCE}/.default` is the managed identity scope for APIM `/openai`. MCP sets it to `api://stss-pilot-mcp`. | all |
| `API_CLIENT_ID` | empty | Accepted audience for v2 tokens (the app's client ID). | agents, MCP |
| `AGENTS_APP_CLIENT_ID` | empty | Client ID used for the OBO exchange. Required with a tenant. | agents |
| `AZURE_CLIENT_SECRET` | empty | OBO client secret (local dev only; Azure uses the federated credential). | — |
| `MCP_API_SCOPE` | `api://stss-pilot-mcp/tool_access` | OBO target scope. | agents |
| `MCP_API_AUDIENCE` | `api://stss-pilot-mcp` | Audience the workers (inbox and specialists) accept for task tokens. | agents |
| `MCP_API_CLIENT_ID` | empty | Same, v2 form. | agents |
| `TASK_TOKEN_KEYS` | `{}` | Agent → Key Vault key ID (JSON: `supervisor`, `hr`, `research`). | agents: `{gw}/keyvault/keys/task-token-<agent>` |
| `TASK_MAX_AGE_SECONDS` | `240` | Workers (specialists and the inbox) drop older tasks. | — |
| `DELEGATION_POLICY` | `{"hr": [], "research": []}` | Specialist → allowed Entra group object IDs (JSON; `[]` = any user, unlisted denied). Terraform builds it from the specialists' user groups (`user_group` in `infra/agents.yaml`), unless `delegation_policy` overrides it. | agents |
| `REQUIRE_GATEWAY_TOKEN` | `false` | Require APIM's gateway token on every route of the entry agent (`/a2a/tasks`, `/conversations`, `/memory/settings`). | `true` on supervisor, `false` on specialists |
| `GATEWAY_APP_ROLE` | `Gateway` | App role the gateway token must carry. | agents |
| `APIM_BASE_URL` | `http://localhost:9000` | Gateway for `/openai` (agents, memory job, ingestion). No subscription key. | agents, job |
| `AOAI_CHAT_DEPLOYMENT` | `gpt-6-luna` | Chat deployment. | agents, job |
| `AOAI_CHAT_FALLBACK_DEPLOYMENT` | `gpt-5-mini` | Approved fallback chat deployment (the manifest's `fallback`); empty = none. | agents, job |
| `AOAI_EMBEDDING_DEPLOYMENT` | `text-embedding-3-small` | Embedding deployment. | agents, job |
| `AOAI_API_VERSION` | `2024-06-01` | Azure OpenAI API version. | agents, job |
| `SEARCH_ENDPOINT` | empty | AI Search: MCP `ai_search` (documents index), the supervisor and memory job (memory index), ingestion and `doc_index` (direct). In the supervisor and the job: empty = in-process memory (tests). | MCP, supervisor, job: `{gw}/search`; empty on the specialists |
| `SEARCH_INDEX_NAME` | `hr-docs` | Documents index name. | MCP |
| `SEARCH_API_KEY` | empty | Ingestion and `doc_index` only: admin key instead of Entra auth for AI Search (the service still allows keys; Storage does not). | — |
| `MEMORY_INDEX_NAME` | empty (no default) | Long-term memory index. With `SEARCH_ENDPOINT` but no name, memory is unavailable (fails closed; the job builds nothing and exits 1). | supervisor, job: `var.memory_index_name`; empty on the specialists |
| `DOCUMENT_GROUP_IDS` | empty | Ingestion only (`os.environ`): JSON map of manifest group name → Entra group object ID; `make ingest_local` fills it from the Terraform output `document_group_ids`. | — |
| `FOUNDRY_PROJECT_ENDPOINT` | empty | MCP `web_search`: Foundry project hosting the web search agent. | MCP: `{gw}/foundry/api/projects/<project>` |
| `BING_CONNECTION_ID` | empty | MCP `web_search`: resource ID of the project's Grounding with Bing Search connection. | MCP |
| `WEB_SEARCH_AGENT_MODEL` | `gpt-4.1-mini` | MCP `web_search`: model deployment the agent runs on. | MCP |
| `OUTBOUND_TERMS_SECRET` | empty | MCP outbound check: Key Vault secret with the restricted-term list (JSON list). Empty = no term list (the personal-data and amount checks still run). | MCP (Terraform `outbound_terms_secret`) |
| `MCP_SERVER_URL` | `http://localhost:8200` | Specialists → MCP. | agents: `{gw}/mcp` |
| `KEY_VAULT_URL` | empty | MCP `key_vault` tool (MCP managed identity; unset → error); `KeyVaultClient`. | agents, MCP: `{gw}/keyvault` |
| `KEY_VAULT_SECRET_POLICY` | `{}` | MCP `key_vault` tool: JSON map secret name → allowed Entra group object IDs (`[]` = any user); unlisted secrets denied, `{}` denies all. Terraform: `key_vault_secret_policy`. | MCP |
| `CONTENT_SAFETY_ENDPOINT` | empty | Content Safety; empty disables moderation. | all: `{gw}/content-safety` |
| `CONTENT_SAFETY_KEY` | empty | Key auth instead of managed identity (local dev). | — |
| `STORAGE_DOCS_ENDPOINT` | empty | MCP `storage_docs` (MCP managed identity; must be set to enable it); ingestion blob upload (direct). | MCP: `{gw}/blob` |
| `SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE` | empty | Service Bus with managed identity (`sb://`/`https://` prefixes stripped). | agents |
| `SERVICE_BUS_CONNECTION_STRING` | empty | Service Bus for local dev. Neither set → `POST /a2a/tasks` answers 503 (nothing can be queued) and `fan_out` returns `Service Bus not configured`. | — |
| `SERVICE_BUS_TOPIC_NAME` | `agent-tasks` | Topic. | agents |
| `SUPERVISOR_INBOX_SUBSCRIPTION` | `supervisor-inbox` | Subscription the supervisor's `InboxWorker` reads. | agents |
| `TASK_STORE_ENDPOINT` | empty | Task store, and the endpoint of the conversation and feedback tables: Table Storage table endpoint or its APIM facade. **Empty = in-process stores** (local dev, tests; one replica only). | agents, job: `{gw}/tables` |
| `TASK_STORE_TABLE` | `supervisortasks` | Task store table. | agents |
| `TASK_RESULT_TIMEOUT_SECONDS` | `600` | A task still `submitted`/`working` this long after acceptance is reported `failed` (timed out) by `GET /a2a/tasks/{id}`. | — |
| `CONVERSATION_STORE_TABLE` | `conversations` | Conversation history table ([`conversation_store`](#conversation_store)). | agents, job |
| `HISTORY_SIDEBAR_DAYS` / `HISTORY_RETENTION_DAYS` | `30` / `90` | Sidebar window; kept until (then purged; also the memory builder's upper age). | — |
| `FEEDBACK_STORE_TABLE` | `feedback` | Feedback store table ([`feedback_store`](#feedback_store)), same endpoint as the task store. | agents |
| `FEEDBACK_BLOB_ENDPOINT` | empty | Feedback store blobs: the account's blob endpoint or its APIM facade. **Empty = in-process** (local dev, tests). | agents: `{gw}/feedback-blob` |
| `FEEDBACK_CONTAINER` | `feedback` | Feedback store container. | agents |
| `DOCUMENT_GROUP_SENSITIVITY` | `{}` | JSON: document group object ID → `general`/`confidential`/`restricted` ([`labels`](#labels)). Missing group = `confidential`. | agents, job |
| `AGENT_REGISTRY` | the entries of `infra/agents.yaml` | The agent registry's runtime view ([`registry`](#registry)), built by Terraform from `infra/agents.yaml`. JSON: agent → `{"kind", "display_name", "description", "owner", "route", "route_fallback"}`. The supervisor routes to the `specialist` entries: the router prompt lists them with their `route`, and users see their `display_name`. Unreadable = no specialists (fail closed). The default mirrors `infra/agents.yaml` (`tests/test_agent_registry.py`). | agents |
| `AGENT_LABEL_POLICY` | `hr` confidential/restricted, group hr, internal; `research` general/general, group research, external; `general` general/general, group general, internal | Each agent's label policy ([`labels`](#labels)), built by Terraform from the `labels` of `infra/agents.yaml` (keyed by `label_as`, so the supervisor's entry is `general`). JSON: agent → `{"default", "max", "group", "accepts", "egress"}`: sensitivity of its replies (`max` also when it did not report its documents, and the most it may receive as context), its agent group, the groups whose non-general pieces it accepts, `internal`/`external` (external receives general pieces only). Missing agent or field fails closed: confidential/restricted, accepts only its own group, external. | agents, job |
| `SHORT_TERM_DAYS` | `10` | Short-term context: conversations whose last turn is this recent; older ones are long-term (memory builder's lower age). | — |
| `CONTEXT_CURRENT_TURNS` | `10` | Turns of the current conversation used as context: the last N, whole (a question and its agents' replies, however long); `0` = none. | — |
| `CONTEXT_SHORT_MEMORY_TOKENS` | `0` (off) | Short-term memory: budget (about 4 characters per token) for the summaries of the user's other recent conversations, newest first. `0` = off: summaries are neither read nor written (`update_summaries` does nothing), and memory items of the user's other recent conversations are not skipped. | supervisor (Terraform `context_short_memory_tokens`, default `0`) |
| `CONTEXT_LONG_MEMORY_TOKENS` | `30000` | Budget for long-term memory items per destination; `0` = none. | supervisor (Terraform `context_long_memory_tokens`, same default; `MEMORY_ITEMS` is the effective cap) |
| `MEMORY_CANDIDATES` / `MEMORY_ITEMS` / `MEMORY_HALF_LIFE_DAYS` | `20` / `5` / `30` | Memory: search candidates per turn; items per destination; time-decay half-life (days). | — |
| `RATE_LIMIT_PER_MINUTE` | `60` | Token bucket refill. | — |
| `RATE_LIMIT_BURST` | `10` | Token bucket size. | — |
| `APIM_INSTANCE_NAME` | `apim-stsspilot` | Defined in `Settings`, not used. | — |
| `APP_INSIGHTS_CONNECTION_STRING` | — | Read by `agent_app`, the MCP app and the memory job (`os.environ`); enables export. | all |
| `PHOENIX_COLLECTOR_ENDPOINT` / `PHOENIX_API_KEY` / `PHOENIX_PROJECT_NAME` | — / — / `stss-agents` | [`eval_tracing`](#eval_tracing) (`os.environ`): agent workflow traces to Phoenix, only when endpoint and key are both set. | agents, when Phoenix export is on (`phoenix_url` and its API key secret set; the key as a Key Vault secret reference) |
| `OTEL_SDK_DISABLED` | — | `true` skips telemetry setup (set by `tests/conftest.py`). | — |

Kill switch, read by `stss_kill_switch.enforcer.KillSwitchSettings.from_env()` (`os.environ`, once
per process; not part of `Settings`):

| Variable | Default | Used for | Azure |
| --- | --- | --- | --- |
| `KILL_SWITCH_STATE_URL` | empty | Where the state is read: `https://<apim>/governance/kill-switch`, or `file:///path.json` for local drills. **Empty = kill switch disabled** (nothing is ever killed). | all: `{APIM gateway}/governance/kill-switch` |
| `KILL_SWITCH_TOKEN_SCOPE` | empty | Scope of the managed identity token sent with the state request; empty = no `Authorization` header. | all: `api://stss-pilot-agents/.default` |
| `KILL_SWITCH_REFRESH_SECONDS` | `5` | How long a read state is reused; bounds how long a replica keeps serving after a kill. | — (default) |
| `KILL_SWITCH_MAX_STALE_SECONDS` | `60` | How long the last good state is used while reads fail; after that, or if it was never read, fail closed. | — (default) |
| `KILL_SWITCH_FAIL_MODE` | `closed` | `open` keeps serving (last good state, or nothing killed) when the state cannot be read; any other value fails closed with a synthetic global kill. | — (default) |
| `AGENT_ROLE` | empty | This process's kill switch agent ID (`this_agent()`), also `enforcing_agent` in kill switch events. | `supervisor`, `hr`, `research`, `mcp` |

[`../.env.example`](../.env.example) lists these variables with values matching the deployment
(`gpt-6-luna`, `gpt-5-mini` as its fallback, `text-embedding-3-small`, `STORAGE_DOCS_ENDPOINT`, ...); its kill switch values
are empty (disabled), with the Azure values in comments.

## Local development

From the repository root, in a virtual environment (Python 3.11+):

```bash
make install
```

which runs:

```bash
pip install -e backend/shared
pip install -e backend/kill_switch
pip install -r backend/agents/{supervisor,specialist_hr,specialist_research}/requirements.txt
pip install -r backend/mcp_server/requirements.txt
pip install -r backend/ingestion_local/requirements.txt
```

Copy `.env.example` to `.env` and fill it in. Leave `AZURE_TENANT_ID` empty for local dev mode.
**Service Bus is required for any answer**: `POST /a2a/tasks` queues every request, so without
`SERVICE_BUS_CONNECTION_STRING` (or `SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE` with `az login`) it
answers 503 and nothing runs; there is no synchronous fallback. The namespace needs the topic and
the `supervisor-inbox`, `supervisor-replies`, `hr` and `research` subscriptions. Leave
`TASK_STORE_ENDPOINT` empty to keep task state in the supervisor process (run one supervisor
only). If you point a local stack at the deployed namespace, the deployed agents compete for the
same subscriptions: a request taken by a deployed supervisor is answered into the deployed task
store, and the local `GET` never sees it. `stss_shared` imports `stss_kill_switch`, so both
packages must be installed (the kill switch tests add `backend/kill_switch` to `sys.path`
themselves).

The kill switch is off while `KILL_SWITCH_STATE_URL` is empty. To drill it locally, point every
service at one file and engage kills with the CLI (refresh 5 s by default):

```bash
export KILL_SWITCH_STATE_URL=file:///tmp/kill-switch.json
cd backend/kill_switch
python -m stss_kill_switch --file /tmp/kill-switch.json engage agent hr --reason drill
```

With an `https://` URL and no token scope, the request goes out without a token; APIM answers
401, the service never reads a state, and it fails closed at once (every governed call refused)
unless `KILL_SWITCH_FAIL_MODE=open`.

Run one service (from `backend/`; the frontend's dev proxy expects the supervisor on 8100):

```bash
cd backend
uvicorn agents.supervisor.app:app --port 8100 --reload
uvicorn agents.specialist_research.app:app --port 8101 --reload
uvicorn agents.specialist_hr.app:app --port 8102 --reload
uvicorn mcp_server.app:app --port 8200 --reload
```

Each service reads the root `.env`. Give each its `AGENT_ROLE` (`supervisor`, `hr`, `research`,
`mcp`), and the specialists `MCP_SERVER_URL=http://localhost:8200` to call the local MCP server
directly (no APIM). The three agents need the `SERVICE_BUS_*` values (without them the
supervisor answers 503); the MCP server does not use Service Bus. Without `TASK_STORE_ENDPOINT` the supervisor uses the in-process store. Run the frontend with
`make dev-frontend` (see [../frontend/README.md](../frontend/README.md)).

The inbox worker and the specialists only start working when they can reach Service Bus. To
test the API by hand, `POST /a2a/tasks` returns the task ID (202); poll `GET /a2a/tasks/{id}` with
the same token. Real LLM calls
need a reachable APIM (`APIM_BASE_URL`) and a token with the `Agent` app role (without a tenant,
`AoaiClient(managed_identity=True)` sends none, so APIM rejects it). The MCP data tools call
`SEARCH_ENDPOINT`, `KEY_VAULT_URL` and `STORAGE_DOCS_ENDPOINT` with `DefaultAzureCredential`,
which needs the matching data roles (point them at the services directly: the APIM facades admit
only the deployed identities); `web_search` needs `FOUNDRY_PROJECT_ENDPOINT`,
`BING_CONNECTION_ID` and an identity (`DefaultAzureCredential`) allowed to run agents in the
Foundry project.

## Building and deploying images

The build context must be `backend/` (the Dockerfiles copy and install `shared/`, then
`kill_switch/`, then the service's requirements and code). Images: `python:3.11-slim`, port 8080.

Build in ACR (no local Docker needed), from the repository root. `make acr-build` builds all
four, plus the audit envelope curator image `audit/turn-curator` (built from
`backend/audit_envelope/curator`, not `backend/`) and the memory job image `jobs/memory-builder`
(`memory_job/Dockerfile`, context `backend/`) and the kill-switch job image `jobs/kill-switch`
(`kill_switch/Dockerfile`, context `backend/`, the kill switch package only), tagged `latest` and
the git short SHA; `make rollout` then rolls all four container apps (and the jobs
`caj-stsspilot-turn-curator`, `caj-stsspilot-memory-builder` and, if it exists,
`caj-stsspilot-kill-switch`) to `latest` with a fresh revision suffix. Terraform already keeps one
replica of each agent (`min_replicas = 1`); `make min-replicas` sets the same for the specialists
by hand. One image by hand:

```bash
az acr build \
  --registry crstsspilot \
  --image "agents/supervisor:latest" \
  --file backend/agents/supervisor/Dockerfile \
  backend/
```

| Image | Dockerfile | Container App |
| --- | --- | --- |
| `agents/supervisor` | `backend/agents/supervisor/Dockerfile` | `ca-stsspilot-supervisor` |
| `agents/hr` | `backend/agents/specialist_hr/Dockerfile` | `ca-stsspilot-hr` |
| `agents/research` | `backend/agents/specialist_research/Dockerfile` | `ca-stsspilot-research` |
| `mcp-server` | `backend/mcp_server/Dockerfile` | `ca-stsspilot-mcp` |

- `--file` is resolved from the **current directory**, not from the build context.
- In zsh, write the image as `"${name}:latest"`: an unbraced `"$1:latest"` applies the `:l`
  modifier and pushes to a repository ending in `atest`.
- A change to `shared/` or `kill_switch/` needs **all four** images rebuilt, and the memory job's
  (a `kill_switch/` change also the kill-switch job's).
- The supervisor API is asynchronous (202, then poll): deploy Terraform, the images, the rollout
  and the frontend together (an SPA built before it expects the answer in the `POST` response).
- `make images` builds the same repository names locally with `--platform linux/amd64` (what
  Container Apps runs, also on Apple Silicon); `make push` pushes them.

Roll out after the build finishes. The tag stays `latest`, so force a new revision with a unique
suffix; it pulls whatever `latest` points to at that moment:

```bash
az containerapp update \
  -n ca-stsspilot-supervisor \
  -g rg-stss-architecture-design \
  --image "crstsspilot.azurecr.io/agents/supervisor:latest" \
  --revision-suffix "rel$(date +%m%d%H%M)"
```

Check the build time first (`az acr repository show --name crstsspilot --image
"agents/supervisor:latest" --query lastUpdateTime -o tsv`).

## Testing

```bash
# Whole backend suite (from the repo root, in the venv)
cd backend
python -m pytest -q

# One file / one test
python -m pytest tests/test_message_bus_security.py -v
python -m pytest "tests/test_observability.py::TestRedact" -v

# As run by the test script (from the repo root)
cd ..
./scripts/test.sh phase2    # unit tests (shared library), agent registry, people access
./scripts/test.sh phase3    # integration tests (mocked Azure) and ingestion group mapping
./scripts/test.sh phase4    # FastAPI app tests
./scripts/test.sh phase7    # kill switch (all of tests/kill_switch, check 7.1)
./scripts/test.sh phase8    # audit envelope: 8.3 curator + schema, 8.4 turn context (plus live checks)
```

`tests/conftest.py` sets `OTEL_SDK_DISABLED=true` (instrumenting several apps in one process
deadlocks), resets module state before each test (rate limiter bucket, the shared credential, the
OBO cache and in-flight exchanges, JWKS, the in-process task, history and feedback stores, the
cached label policy, agent registry and outbound term list), and provides
`clean_env` (empty tenant = dev mode, `APIM_BASE_URL=http://test-apim:9000`, no Service Bus) and
`mock_httpx_client`. For the asynchronous flow it provides the `inbox` fixture (Service Bus
"configured", publishing captured by a `FakeInbox`, messages round-tripped through the wire format
with their trace and baggage properties), `FakeInbox.drain(handler)` (hands the queued tasks to a
real `InboxWorker`: authorize, kill switch, handler, moderation, task store, turn record), and
`post_and_answer(client, inbox, handler, json=...)` (POST, drain, then GET the final task). The
task store is the in-process one (no `TASK_STORE_ENDPOINT`). [`tests/sb_mocks.py`](tests/sb_mocks.py) builds Service Bus mocks shaped like
the real SDK: synchronous `get_subscription_receiver`, session locked by `__aenter__`, ID on
`receiver.session.session_id`, `OperationTimeoutError` when no session is available. Use them
instead of `AsyncMock`-ing the client (an awaitable mock once hid a production `TypeError`).
[`tests/kill_switch/conftest.py`](tests/kill_switch/conftest.py) clears every `KILL_SWITCH_*`
variable and `AGENT_ROLE` and the cached `get_kill_switch()` before each test, and provides
`state_file` (a `file://` state re-read on every check) and `kill(...)` to engage kills in it.
[`tests/audit_envelope/conftest.py`](tests/audit_envelope/conftest.py) puts the curator on
`sys.path`.

Top level (`tests/`, 686):

| File | Tests | `test.sh` | Covers |
| --- | --- | --- | --- |
| `test_config.py` | 16 | 2.1 | Defaults, env overrides, settings cache. |
| `test_message_bus.py` | 10 | 2.2 | `TaskMessage` construction and (de)serialization. |
| `test_auth.py` | 12 | 2.3 | `CallerContext`, dev-mode validation, JWKS failure, audience (URI and client ID), groups overage. |
| `test_rate_limiter.py` | 14 | 2.4 | Token bucket, `X-User-Id` vs IP keys, 429. |
| `test_content_safety.py` | 13 | 2.5 | Dev mode, severity thresholds, key vs managed identity, fail closed on 401/403. |
| `test_a2a.py` | 17 | 2.6 | A2A models and client. |
| `test_obo.py` | 23 | 2.7 | Federated assertion, client secret, fail closed, cache per user token until expiry, MCP scope; concurrent callers share one exchange (a cancelled caller does not cancel it for the others); 429/5xx/network errors retried after `Retry-After` (capped, else backoff; gives up after 3); a rejected exchange not retried; least recently used entry dropped from a full cache. |
| `test_telemetry.py` | 8 | 2.8 | Tracer provider, resource, trace/log/metric exporters, the shared credential by default. |
| `test_delegation.py` | 6 | 2.9 | Policy allow/deny, invalid policy. |
| `test_agent_registry.py` | 45 | 2.11 | `infra/agents.yaml` rules (one supervisor; specialists have route, labels, user group; at most one `route_fallback`; code for every agent); `AGENT_LABEL_POLICY`, `AGENT_REGISTRY` and `DELEGATION_POLICY` built as Terraform does match the `config.py` defaults; `registry.py` (sorted specialists, display names, unreadable registry → no specialists); the router prompt lists every specialist, a new one is routable; the `GET /governance/agents` policy; agent cards from the registry; API Center limits; `calls` (known values, at most 20 calling `mcp`, the code uses what it declares, Terraform grants only declared calls, every agent reads the kill switch). |
| `test_people_access.py` | 44 | 2.12 | People files (`infra/env/*/people/`: required files, named users or known teams, no duplicates or emails, least-privilege directory roles, CODEOWNERS, `members.tfvars` retired, `make access-plan` applies only merged files); the APIM fragment `stss-platform-access` (well formed, 403 with a `detail`, ignores the `User` role, after `validate-jwt`; the agents app does not require assignment); the access review (findings, report, Graph batches of 20, retries after `Retry-After`, next pages). |
| `test_aoai_client.py` | 18 | 3.1 | Chat, embed, errors, managed identity mode, no subscription key header, fallback model (on 404/429/5xx and timeouts; not on 400/401/403; both down; none configured). |
| `test_mcp_client.py` | 9 | 3.2 | Tools, call tool, OBO, no user-token fallback. |
| `test_key_vault.py` | 6 | 3.3 | `KeyVaultClient`: credential token used, no token → no call, 404, no vault URL. |
| `test_message_bus_integration.py` | 17 | 3.4–3.7 | Publisher, `SessionConsumer` (session open/lock, `NEXT_AVAILABLE_SESSION`, lock renewer, errors logged, SDK generator body, invalid messages dead-lettered), worker, orchestrator, async credential. |
| `test_message_bus_security.py` | 23 | 3.8 | Trace propagation, worker token rules, delegation on both sides, each target gets its own question, reply document groups collected, no user token published, a given MCP token sealed without a new exchange, stale tasks, error logging, task metrics, task-token security events. |
| `test_task_token.py` | 10 | 3.9 | Seal/open, cross-target and tampering rejected, fail closed, dev mode. |
| `test_observability.py` | 20 | 3.10 | Redaction, security event fields, client IP, LLM metrics (incl. through `AoaiClient`), auth events, `validate_user_token` (app-only rejected, user accepted). |
| `test_ingestion_local.py` | 11 | 3.11 | `DOCUMENT_GROUP_IDS` parsing, group name → object ID (`public` kept, unmapped fails or is kept with `--allow-unmapped-groups`), sample manifest resolves; no schema copy in the folder, no memory index. |
| `test_task_store.py` | 7 | 3.12 | Table Storage REST: upsert with a storage token, keys escaped, load, missing → `None`, errors raise, long answers clipped; pending task goes stale. |
| `test_apim_outbound_policy.py` | 6 | 3.13 | `passthrough.xml`: renders to well-formed XML, validates the caller's token for the backend audience (v1 and v2 issuers), only listed callers pass, token forwarded unchanged, kill switch before and after authentication, Terraform passes every template variable. |
| `test_ingest_docs.py` | 46 | 3.14 | Event-driven doc ingestion (Azure Function, queue trigger): queue message → blob event (Event Grid or CloudEvents, plain or base64) → the blob's current state → upsert or delete by `source_blob` (idempotent, order-independent), ACL fails closed, transient errors raised for a queue retry, APIM `/blob` and `/search` requests. |
| `test_doc_index.py` | 20 | 3.15 | The documents index definition (`stss_shared.doc_index`), shared by both ingestion paths: fields, vector size, own copy per index, one schema file, packaged; index names; create/update PUT; CLI. |
| `test_supervisor.py` | 29 | 4.1–4.2 | Health; aggregated answer through POST + inbox + GET (routing and aggregation use `managed_identity=True`), each specialist's reply returned for the history, unreported groups stay unknown; routing failure fails closed; no answer at all (routing or every specialist failed) fails the task, a denial is still an answer; general questions answered by the supervisor and kept as its own reply, an unknown route is general, route parsing, a specialist wins over general, a killed general route declines; no results, aggregation failure, missing access, missing access plus another failure, partial denial described plainly. |
| `test_specialist_hr.py` | 6 | 4.3–4.4 | Health, no HTTP task endpoint, bus answer, document groups reported, MCP error, empty search. |
| `test_specialist_research.py` | 5 | 4.5–4.6 | Health, no HTTP task endpoint, bus answer, grounded answer with sources, empty results. |
| `test_mcp_server.py` | 31 | 4.7–4.9 | Health, tool list, each tool (direct service URLs with a bearer token, no APIM key), body groups ignored, moderation, `key_vault` secret policy (allow, deny, unlisted, any-user, list via the policy, list skips unreadable secrets, 403 → not found, default deny, invalid policy), `ai_search` ACL filter (one `search.in` literal, public only without groups, escaping), `storage_docs` (list requests metadata and filters by group, ACL checked before download, path URL-encoded, 403 HEAD is an error), `web_search` agent (create, reuse, replace stale, thread deleted on failure, not configured). |
| `test_agent_app.py` | 14 | 4.10 | Health, Agent Card, no task endpoint unless `accept_tasks`; 202 and queued, server-issued task ID, poll until completed, worker sees the verified caller, other callers get 404, unknown task 404, moderated input rejected without queuing, censored answer, handler failure → generic failed task, stale pending task → failed, 503 when the task cannot be queued. |
| `test_gateway.py` | 13 | 4.11 | Gateway token rules, direct calls rejected, polling also requires the gateway, caller identity from the token. |
| `test_conversation_history.py` | 26 | 4.12 | Conversation history per user (plan phase 1): labels (research general, HR default, group sensitivity, fail closed, union); store (isolation by user, same conversation ID from two users, windows, newest first, delete cascades, Clear vs Forget everything, purge across users, invalid IDs, caps); the `/conversations` routes end to end with the inbox worker (listed and readable, replies stored separately with labels, other users get nothing, delete and clear, validation, failed turn not saved, unmoderated reply dropped, history failure does not fail the answer, 503). |
| `test_feedback.py` | 21 | 4.12 | Answer ratings (`feedback_store`): the kept row has the user (object ID, display and sign-in name), the redacted question and answer and the sensitivity; every kept text redacted (emails, phones, SSNs; no unredacted copy; the user's own history unchanged); long text kept whole, not cut to the log limit; the record blob has the agent workflow (each specialist's question, answer, labels), the memories and every change; the rating shows on the turn; a clear is kept as `none`; the curator's trace status survives a new rating; owner only; the same turn ID from two users kept apart; invalid rating; kept after delete / Forget everything / purge; a record changed meanwhile is read again; a failed keep leaves the turn unrated. The PUT route: rate and reopen with the `turn_feedback` event, kept with the workflow, clear, someone else's turn 404, 422, kept after delete, 503 for either store. |
| `test_short_term_context.py` | 58 | 4.12 | Short-term context and leak prevention (plan phase 2): the rule per destination (own group, cross-group, external general only, aggregation, current groups, fail closed for unreported documents, unknown agents and unknown sensitivities); context per destination (Falcon in the current and in another conversation never reaches research, mixed turn, general prompts shared, revoked access, other users, 10-day window, the last 10 turns by default, the turn count setting, a long turn kept whole, 0 turns, store failure); rewrites (no context no call, taint, refused for external, generic for external, failure); the supervisor's per-target questions (Falcon end to end, reuse of the aggregation rewrite, `context_withheld`, the "Question for ..." log line read by test.sh 6.39); summaries (one per agent with its labels, summarized and moderated, unsafe not kept, deleted with the conversation; off: none written or read, the current conversation kept); stored question and prompt labels; outbound check (terms, amounts, personal data, allowed queries, fail closed, cached list, the secret read) and a blocked `web_search` never sent, with the research agent's message. |
| `test_long_term_memory.py` | 34 | 4.12 | Long-term memory (plan phase 3): builder (one item set per agent with its labels, opt-in only, 10–90 days only, user facts from general prompts only, built once and rebuilt after a new turn, unsafe facts dropped, orphans and expired items removed, a failure does not stop the run); retrieval (Falcon memory never reaches research, background first and marked, revoked access, not opted in, other users, short-term again not used twice, a continued other conversation gives its summary and not its memory, with short-term memory off it keeps its memory, decay, item budget, failure); the AI Search requests (own items and current groups, no index name fails closed, no groups, garbled labels, delete user, missing index, upsert labels); routes (setting off by default, off forgets, delete one and Forget everything cascade, memory failure deletes nothing, other user 404, "Memories used" in the task result and the stored turn); the supervisor end to end (Falcon memory not in research's rewrite). |
| `test_memory_job.py` | 28 | 4.12 | The memory job (`backend/memory_job`): `build` exit codes (clean 0; a failed conversation, a run that could not start, no `MEMORY_INDEX_NAME` or `SEARCH_ENDPOINT` 1, nothing built), `build` is the default command; `create-index` names required, in order without duplicates, invalid names and the documents index refused before any request, own schema copy per index (template names no index, has the fields `memory_store` uses), PUT created/updated/rejected, each index tried; the Dockerfile runs `build` with the schema as `nobody`. |
| `test_azure_auth.py` | 4 | — | One credential per process, modules share its token cache, closing the async view keeps it, no module creates its own credential. |
| `test_eval_tracing.py` | 16 | — | Phoenix export: only marked spans of a turn, project on the resource, text redacted at the source and again by the exporter, identifiers kept verbatim, the root span re-parented and renamed, fails closed when redaction fails, LLM request/response and tool call attributes, content stripped for App Insights, off without endpoint or key, no context leak. |

Kill switch ([`tests/kill_switch/`](tests/kill_switch), 169, `test.sh` 7.1):

| File | Tests | Covers |
| --- | --- | --- |
| `test_state.py` | 39 | `Kill` validation (scopes, targets, routes, wildcards), matching (global wins, exact and wildcard routes), engage/release transitions (version bump, replace, reason truncated, release all), base64 round trip (XML- and C#-safe), the 4096-character named value limit, bad documents. |
| `test_manifest.py` | 42 | Packaged manifest loads, schema file current, manifest matches the code (MCP tool names, delegation targets, `general` as a direct route, default deployments, the APIM outbound facades of `apim_outbound.tf` and the route `passthrough.xml` checks), facade kills only as `*:<facade>`, facade callers enforce agent kills at `apim.outbound`, model fallbacks (the chat model's is the configured fallback, Phoenix's falls back to the eval deployment, a fallback must be another model of the same kind), known targets accepted and unknown ones rejected, inconsistent manifests, a direct route shadowing an agent and unknown fields rejected. |
| `test_enforcer.py` | 16 | Disabled without URL, file state (missing file, kill, release), HTTP state (managed identity token, cache for the refresh interval, last good state while fresh, fail closed when stale, never read or invalid, `KILL_SWITCH_FAIL_MODE=open`, no retry within the interval), `kill_switch_state_changed` once per version, `kill_switch_blocked`, `enforce_http` 503, `this_agent`. |
| `test_controller.py` | 17 | File store (engage/release, unknown target, conflict), APIM named value store (ETag, conflict retried, long-running update), operator identity, verification (per-scope probes, 503 detection, waiting for a version), CLI (global needs confirmation, unknown target, release not engaged, verify). |
| `test_automation.py` | 15 | Automatic containment (`stss_kill_switch.automation`) through the CLI: with `KILL_SWITCH_AUTOMATION_ALLOWED`, only listed kills, never global or supervisor, never releases, an engaged kill not rewritten, the reason must mark it automatic, rate limited, status still works; an operator's session is unrestricted. |
| `test_choke_points.py` | 18 | Every choke point: `/a2a/tasks` 503 without queuing, another agent's kill still serves, `AGENT_ROLE` over the card name, a kill engaged after acceptance stops the inbox worker, a kill raised mid-request fails the task, `AoaiClient` model/agent kills, `McpClient` route kill for one agent only, fan-out skips killed targets, worker refuses killed agent and route, MCP `/tools/call` 503 for a tool or agent `mcp`, `web_search` model kill. |
| `test_apim_policies.py` | 8 | APIM policy XML well formed, the fragment uses the named values Terraform creates and the documented variables, its scopes match Python, the named value encoding round-trips, the governance policy never includes the fragment. |
| `test_audit_envelope.py` | 14 | With the audit envelope: refused turns have outcome `killed` under the gateway's turn ID, `X-Turn-Id` on the 503, `kill_switch_*` events are security-category and stamped with the turn (also across Service Bus), other outcomes not mislabelled. |

Audit envelope ([`tests/audit_envelope/`](tests/audit_envelope), 55):

| File | Tests | `test.sh` | Covers |
| --- | --- | --- | --- |
| `test_curator.py` | 8 | 8.3 | Window ends one lag before now, query skips turns already stored, record parsing and curation stamp, oversized lists and text trimmed, dry run, upload, nothing to upload. |
| `test_feedback_traces.py` | 7 | 8.3 | The curator's rated-turns step: the query reads stored envelopes per turn and user, a found envelope is copied (workspace columns dropped, dynamic text parsed) and the row completed, not yet curated stays pending, none after a day is missing, another user's envelope with the same turn ID is not copied, the query covers the oldest turn and skips invalid IDs, skipped when not configured. |
| `test_phoenix_feedback.py` | 11 | — | The curator's Phoenix step: a rating becomes the trace's user feedback annotation (scores, a stable identifier per user), the trace ID read from older rows' trace blob, a turn without its envelope waits, a trace not in Phoenix is missing after a day, a failure leaves the row pending, skipped without settings, links use the public URL. |
| `test_schema_consistency.py` | 3 | 8.3 | Envelope columns identical in the KQL, the Terraform table, the JSON Schema and the curator. |
| `test_turn_context.py` | 26 | 8.4 | `valid_id`, turn IDs on spans and logs (and none outside a turn), the Service Bus hop, console format defaults, `start_turn` records, generated IDs, error outcome, joining a bound turn, `agent_app` using the gateway headers (or generating a turn ID), the inbox worker completing the turn, a worker failure as an `error` turn, `blocked_input`, `X-Turn-Id` on a queue failure. |

Eval ([`tests/eval/`](tests/eval), 36, no `test.sh` check): `test_evaluators.py` (12: experiment
evaluators and the LLM judge) and `test_runner.py` (24: datasets, the agent client, experiments,
online evals, release gates, the report); see [eval/README.md](eval/README.md).

Total: **946** (686 + 169 + 55 + 36). Every file has a `test.sh` check (`test_azure_auth.py`
3.16, `test_eval_tracing.py` 3.17, `tests/eval/` 3.18, `test_phoenix_feedback.py` in 8.3); the
whole-suite run and CI (`ci.yml`) run them all. Lint and format: `ruff check backend` and `ruff format --check backend`
(phase 1).

## Troubleshooting

Start with the logs: `az containerapp logs show -n <app> -g rg-stss-architecture-design --tail 100`
(live, needs a running replica), or Log Analytics (`AppTraces`, `ContainerAppConsoleLogs_CL`).

| Symptom | Likely cause |
| --- | --- |
| `POST /a2a/tasks` answers 503 "I encountered an issue..." (no `kill_switch` body) | The request could not be queued (`Task not accepted: ...` in the supervisor log): no Service Bus setting (local dev), OBO or sealing failed (`TASK_TOKEN_KEYS` without `supervisor`, Key Vault role), the task store write failed (`TASK_STORE_ENDPOINT`, Storage Table Data Contributor, APIM `/tables` 401/403), or publishing failed. |
| Task stays `submitted`, then "The request took too long to complete." | Nothing processed the inbox message: the supervisor's `InboxWorker` cannot open sessions on `supervisor-inbox` (Data Receiver role, `SUPERVISOR_INBOX_SUBSCRIPTION`), no supervisor replica is running, or another consumer took it (a local stack on the deployed namespace). A task stuck in `working` means the worker crashed after taking it (look for `crashed; dead-lettering`). |
| `GET /a2a/tasks/{id}` answers 404 for a task just submitted | Another user's token, or a different replica with the in-process store (`TASK_STORE_ENDPOINT` empty with more than one replica). |
| Task `failed` with "I encountered an issue..." | The task was stale or its token was refused, or the handler raised (the supervisor logs `supervisor: task <id> failed`); or no answer came at all: every specialist failed (`Specialist <name> failed (...): <error>`), or routing failed (`Routing failed, not answering`, e.g. both chat models killed or unavailable), or the general answer failed. |
| Answer "...you lack permission or access to the HR assistant..." | The delegation policy refused every specialist the question needed: the user is not in that agent's user group (`delegation_denied` event). |
| 403 from APIM `/supervisor` with a JSON `detail` | The platform access gate `stss-platform-access`: the user is in no agent user group or environment group (`infra/env/<stage>/people/`), or signed in before being added (sign in again). |
| A follow-up question loses the earlier conversation's facts | Expected with `CONTEXT_SHORT_MEMORY_TOKENS=0` (the default) for *other* conversations; within one conversation only the last `CONTEXT_CURRENT_TURNS` turns are used, and only pieces the destination may receive (`labels.may_receive`). |
| `Timed out waiting for specialist response`, no `<sub>: received task` from the specialist | The specialist has no running replica, or its worker cannot open sessions (look for `could not open a Service Bus session`). |
| 403 from an APIM facade (`/keyvault`, `/tables`, `/mcp`, ...) | The caller's client ID is not in that facade's caller list (`infra/apim_outbound.tf`); 401 means the token's audience or issuer does not match the backend. |
| A service behind a facade answers 403 | The forwarded token's identity lacks the data role on that resource, or the resource's public network access is disabled (Consumption APIM reaches backends on their public endpoints). |
| `Routing failed, not answering` / LLM 400 | Unsupported parameters for the model (for GPT-5: `max_tokens`, `temperature`). |
| 403 from APIM `/openai` | The token lacks the `Agent` app role (only agent identities, the GitHub deploy identity and the `ingestion:` users of `people/app-roles.yaml` in `infra/access` hold it; users sign in again after an assignment). |
| 401 `Invalid token: audience ...` | Token for the wrong API, or `API_AUDIENCE`/`API_CLIENT_ID` not set for v2 tokens. |
| 401 `Request must come through the API gateway` | Called the supervisor directly; go through APIM. |
| `Unauthorized: ...` replies, dead-lettered tasks | Task token could not be opened (`TASK_TOKEN_KEYS`, Key Vault role) or failed verification/delegation. See the `task_token_*` / `delegation_denied` events. |
| `Token exchange failed` | OBO: `AGENTS_APP_CLIENT_ID`, federated credential, or consent for `MCP_API_SCOPE`. |
| Research specialist error `Server error '500 ...' for url '.../tools/call'` | MCP `web_search` raised (`WebSearchError`): `FOUNDRY_PROJECT_ENDPOINT`/`BING_CONNECTION_ID` not set, the MCP identity lacks the Foundry agent runner role, or the agent run did not complete. See the MCP app's logs. |
| 500 with `Name or service not known` in `content_safety` | `CONTENT_SAFETY_ENDPOINT` does not resolve (needs the account's custom subdomain). |
| `SessionLockLostError` | A held session outlived its lock without renewal (fixed by `AutoLockRenewer`). |
| No data in Application Insights | `APP_INSIGHTS_CONNECTION_STRING` missing, or an old image; data takes a few minutes to appear. Exporter 401/403: the identity lacks Monitoring Metrics Publisher on App Insights (local auth is disabled, so the connection string alone is refused), or the role is still propagating; locally, your `az login` needs that role. |
| 503 `{"error": "kill_switch", ...}` with `X-STSS-Kill-Switch: engaged` | A kill is engaged (APIM or the service). `make kill-switch-status` (or `python -m stss_kill_switch status`) lists them; the `kill_switch_blocked` event names the point and scope. |
| Everything refused, kill reason `Kill switch state unavailable (fail closed)`, no kill engaged | The service cannot read the state: `KILL_SWITCH_STATE_URL` wrong, APIM governance API returns 401/403/5xx (no `KILL_SWITCH_TOKEN_SCOPE`, or the identity has no app role on the agents app, so the platform access gate answers 403, e.g. MCP without `KillSwitch.Read`), or the named value is not valid. Look for `Kill switch state could not be read` in the console logs. |
| Specialist error `Disabled by kill switch (...)` | A fan-out (`fan_out`) or worker (`agent_worker`) kill, or a model/route kill raised inside the handler. |
| Research specialist error `Server error '500 ...'` while `gpt-4.1-mini` (or `WEB_SEARCH_AGENT_MODEL`) is killed | The `mcp.web_search` model check raises inside `/tools/call`, which returns 500, not 503 (see [Known gaps](#known-gaps)). The MCP logs have the `kill_switch_blocked` event. |
| A kill takes a few seconds to apply in the services | Expected: each replica re-reads the state every `KILL_SWITCH_REFRESH_SECONDS` (5 s). APIM applies it at once. |
| No `X-Turn-Id` on a response | The request was refused before the turn started (APIM 401/503, `require_gateway` / `validate_token` 401, rate limit 429), or it is a `GET /a2a/tasks/{id}` (polling starts no turn). |
| Console lines show `[turn=- trace=...]` | The record was logged outside a turn (startup, the worker's session loop, `/healthz`), or the baggage was lost: check that the message's application properties include `baggage`. |

## Known gaps

- The rate limiter is in memory, per replica.
- The agents have no Service Bus scale rule; Terraform keeps one replica each
  (`min_replicas = 1`), and they scale out only on HTTP load.
- Task records are never deleted from the `supervisortasks` table (no expiry), and the in-process
  store (no `TASK_STORE_ENDPOINT`) only works with one supervisor replica.
- A timed-out task is only reported as failed by `GET`; its record stays `submitted`/`working`
  and its turn has no `turn_completed` (the curator marks it `incomplete`).
- Kill switch, `mcp.web_search`: the model check raises `KillSwitchEngaged` inside the MCP
  `/tools/call` handler, which does not convert it, so the caller gets HTTP 500 rather than 503.
  The call is still refused before the Foundry agent runs.
- Kill switch, supervisor handler: the rewrites, `_route`, the general answer and the
  aggregation catch every exception, including `KillSwitchEngaged`. The entry check (and APIM
  `/supervisor/*`) covers only global and agent `supervisor`, so with both chat models killed
  (`gpt-6-luna` and its fallback `gpt-5-mini`) the rewrite keeps the message, routing fails and the task
  fails with the generic "I encountered an issue..." error (outcome `error`, not `killed`; no
  model call is made, no specialist is asked). Likewise, a supervisor kill engaged
  while the inbox worker runs a task makes aggregation return the raw specialist answers; the
  next request is refused at entry and by APIM.
- Kill switch, specialists: a kill raised inside a bus handler is returned as `{"error": ...}`,
  so `agent.tasks` records `error`, not `killed` (only the `agent_worker` check records
  `killed`). The `kill_switch_blocked` event is logged either way.
- Kill switch, turn outcome: kills that only remove targets (fan-out) or are caught inside the
  supervisor leave the turn's outcome `completed`; the `kill_switch_blocked` events carry the turn
  ID, so the envelope still shows them.
- The MCP server sees only the user's token, so it enforces routes as `*:<tool>`; agent-specific
  routes (`hr:ai_search`) are enforced only in the calling agent's `McpClient`.
