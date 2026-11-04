# Backend

Python services for the IGM Pilot multi-agent system: a **supervisor** agent that routes a user's
question to **specialist** agents over Azure Service Bus, an **MCP server** that gives the
specialists governed access to data (AI Search, web search, Key Vault, Blob Storage), and an
**ingestion** script that builds the HR search index. Everything shares one installable library,
`igm_shared`, plus the kill switch package `igm_kill_switch`.

All services are FastAPI apps (Python 3.11+, `uvicorn`), deployed as Azure Container Apps, and call
Azure OpenAI only through the APIM gateway (`/openai`: Entra token with the `Agent` app role, no
subscription key). Everything else is called directly with managed identities and no keys: the MCP
server reads AI Search, Key Vault secrets and Blob Storage with narrowly scoped roles, and Service
Bus, Content Safety, task-token Key Vault keys and the web search Foundry agent are called directly
too. No service holds a secret or a key in Azure.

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
- [Request flow](#request-flow)
- [Identity and tokens](#identity-and-tokens)
- [Shared library: `igm_shared`](#shared-library-igm_shared)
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
| [`shared/igm_shared/`](shared/igm_shared) | Shared library, installed into every image (`pip install shared`). Package metadata and dependencies in [`shared/pyproject.toml`](shared/pyproject.toml). |
| [`agents/supervisor/`](agents/supervisor) | Supervisor agent: validates the user, routes with the LLM, fans out over Service Bus, aggregates the answers. |
| [`agents/specialist_hr/`](agents/specialist_hr) | HR specialist: consumes the `hr` subscription, answers from the access-controlled HR index via MCP `ai_search`. |
| [`agents/specialist_research/`](agents/specialist_research) | Research specialist: consumes the `research` subscription, answers from MCP `web_search`. |
| [`mcp_server/`](mcp_server) | MCP-style tool server: `ai_search`, `web_search`, `key_vault`, `storage_docs`. See [mcp_server/README.md](mcp_server/README.md). |
| [`kill_switch/`](kill_switch) | Agent / Route / Model / Global kill switch: enforcement package `igm_kill_switch` (state and matching rules, in-process enforcer, choke-point guards), operator CLI (`python -m igm_kill_switch`), agent manifest. Installed into every image next to `igm_shared` ([`kill_switch/pyproject.toml`](kill_switch/pyproject.toml)). Tests in [`tests/kill_switch/`](tests/kill_switch) (Phase 7), Terraform in `infra/modules/kill_switch`. See [kill_switch/README.md](kill_switch/README.md) and [Kill switch in the services](#kill-switch-in-the-services). |
| [`audit_envelope/`](audit_envelope) | Unified Audit Envelope: the curator job (one record per conversation turn in `IgmTurnEnvelope_CL`), its JSON Schema and a KQL runner. Its hooks in the services are `igm_shared.turn_context` and `telemetry`. Tests in [`tests/audit_envelope/`](tests/audit_envelope) (Phase 8), Terraform in `infra/modules/audit_envelope`. See [audit_envelope/README.md](audit_envelope/README.md) and [Conversation turns](#conversation-turns-audit-envelope-hooks). |
| [`ingestion/`](ingestion) | Creates the `hr-docs` AI Search index and uploads the sample HR corpus (and blobs). See [ingestion/README.md](ingestion/README.md). |
| [`tests/`](tests) | pytest suite (432 tests: 269 top-level, 128 in `tests/kill_switch/`, 35 in `tests/audit_envelope/`), run by [`../scripts/test.sh`](../scripts/test.sh) phases 2–4, 7 and 8. |

Each agent and the MCP server has its own `Dockerfile` and `requirements.txt`. Each Dockerfile
installs `/app/shared`, then `/app/kill_switch`, then the service's `requirements.txt` (build
context `backend/`). The requirements files only repeat the web stack (`fastapi`, `uvicorn`,
`httpx`, `pydantic`, `python-jose`, `azure-identity`; MCP also `azure-ai-agents` and `aiohttp` for
`web_search`, plus `azure-search-documents`, `azure-storage-blob`); the kill switch package needs
only `fastapi`, `httpx`, `pydantic` and `azure-identity`; the rest of the dependency set comes from
`shared/pyproject.toml`:

`fastapi`, `uvicorn[standard]`, `httpx`, `pydantic`, `python-jose[cryptography]`, `cryptography`,
`azure-identity`, `azure-servicebus`, `opentelemetry-api`, `opentelemetry-sdk`,
`opentelemetry-instrumentation-fastapi`, `opentelemetry-instrumentation-httpx`,
`azure-monitor-opentelemetry-exporter`.

## Request flow

`[KS]` marks a kill switch check (see [Kill switch in the services](#kill-switch-in-the-services));
`[turn]` marks where the conversation turn's IDs are set or carried.

```
1. Browser -> APIM -> supervisor

Browser (SPA, MSAL)
  POST /supervisor/a2a/tasks
  Authorization: Bearer <user token, aud api://igm-pilot-agents>
  [turn] X-Conversation-Id: <conversation>   X-Turn-Id: <per-message task ID>
     |
     v
Front Door + WAF --> APIM /supervisor/*  (infra/modules/apim/policies/agent.xml)
                       [KS] global, agent supervisor                     -> 503
                       validate-jwt (agents API audience)                -> 401
                       X-Gateway-Authorization = APIM managed identity token (Gateway role)
                       X-User-Id = token oid
                       [turn] X-Turn-Id kept if well formed, else a new GUID;
                              malformed X-Conversation-Id blanked; client `baggage` dropped
     |
     v
Supervisor (ACA)  agent_app POST /a2a/tasks
  require_gateway, validate_token                                        -> 401
  check_rate_limit (X-User-Id)                                           -> 429
  [turn] start_turn(X-Conversation-Id, X-Turn-Id): baggage igm.turn_id /
         igm.conversation_id, log turn_started; X-Turn-Id on every response
  [KS] a2a_tasks: global, agent supervisor                               -> 503, killed
  moderate_text(prompt)                                                  -> 400, blocked_input
  handle():
    _route(): AoaiClient(managed_identity=True).chat --> APIM /openai (aoai.xml, Agent role)
              [KS] aoai_client: agent supervisor, model gpt-5-mini
              -> "hr", "research" or both (failure: ["hr"])
    WorkflowOrchestrator.fan_out(), per target:
      authorize_delegation(target, token groups)                         -> "Not authorized: ..."
      [KS] fan_out: agent <target>, route supervisor:<target>            -> target error
      OBO: user token -> MCP token (api://igm-pilot-mcp/tool_access)
      seal(MCP token, target)  (AES-256-GCM, key wrapped with the target's Key Vault RSA key)
      publish TaskMessage to topic agent-tasks
        session_id = one per user request, message_id = task_id
        application properties: target, source, message_type,
                                traceparent [+ tracestate], [turn] baggage
     |
     v
2. Service Bus

Topic agent-tasks
  sub hr                  filter target = 'hr'              -> HR AgentWorker
  sub research            filter target = 'research'        -> research AgentWorker
  sub supervisor-replies  filter message_type = 'reply'     -> supervisor (accepts its own session)
     |
     v
3. Specialist -> MCP -> back

Specialist (ACA)  AgentWorker._process, per message of the next available session
  [turn] attached(_trace_context(msg)): same trace, same turn baggage for logs and spans
  older than TASK_MAX_AGE_SECONDS                                        -> "Task expired ..." reply
  [KS] agent_worker: agent <this>, route <source>:<this>                 -> error reply, completed
  open_sealed (Key Vault unwrapkey, own key), verify_token (MCP aud, delegated),
  authorize_delegation(token groups)                                     -> error reply, DLQ
  handler:
    McpClient(MCP token).call_tool  (hr: ai_search, research: web_search)
      [KS] mcp_client: agent <this>, route <this>:<tool>
      POST {MCP_SERVER_URL}/tools/call  (traceparent + [turn] baggage headers)
         |
         v
       MCP server (ACA, internal ingress)
         validate_user_token (MCP audience, delegated only)              -> 401
         check_rate_limit                                                -> 429
         [KS] mcp.tools_call: agent mcp, route *:<tool>                  -> 503
         moderate_text(arguments)                                        -> {"error": ...}
         ai_search / key_vault / storage_docs: direct to the service,
           MCP managed identity, scoped roles, ACL from token groups
         web_search: [KS] mcp.web_search: model gpt-4.1-mini,
           then a Foundry agent with Grounding with Bing Search
    AoaiClient(managed_identity=True).chat --> APIM /openai
      [KS] aoai_client: agent <this>, model gpt-5-mini
  publish reply (same session_id, message_type reply, baggage) --> supervisor-replies

Supervisor (continued)
  accept_session(session_id) on supervisor-replies (poll <= 120 s), receive replies (<= 120 s)
  aggregate: AoaiClient(managed_identity=True).chat   [KS] aoai_client
  moderate_text(answer)                                                  -> fixed text, censored
  [turn] log turn_completed (outcome, duration_ms)
  200 {"task_id", "status": "completed", "content"} + X-Turn-Id --> browser
```

### Step by step

1. **Browser.** The SPA signs the user in with MSAL, gets a token for `api://igm-pilot-agents`
   (only users assigned to the agents app get one) and posts the prompt to
   `/supervisor/a2a/tasks` with `X-Conversation-Id` (the chat) and `X-Turn-Id` (the message's
   task ID).
2. **APIM** (`agent.xml`). The kill switch fragment runs first (a global kill or a kill of agent
   `supervisor` → 503 without touching the backend). Then `validate-jwt`, the gateway token
   (`X-Gateway-Authorization`, APIM's managed identity with the `Gateway` role), `X-User-Id`, and
   the turn headers: a malformed `X-Turn-Id` is replaced with a new GUID, a malformed
   `X-Conversation-Id` is blanked, and a client `baggage` header is deleted so a caller cannot
   inject turn IDs.
3. **Supervisor entry** (`agent_app`). Dependencies check the gateway token, the user token and the
   rate limit. The turn starts (`start_turn`) and its ID is set on the response. The kill switch is
   checked for agent `supervisor` (503, outcome `killed`). The prompt is logged redacted and
   moderated (400, outcome `blocked_input`).
4. **Routing.** The supervisor asks the chat model (through APIM `/openai`, with its own managed
   identity) which specialists to use. `AoaiClient` checks the kill switch for the supervisor and
   the model before the HTTP call.
5. **Fan-out** (`WorkflowOrchestrator`). Per target: the delegation policy (the user's groups),
   then the kill switch (agent `<target>`, route `supervisor:<target>`). A refused target becomes
   an error entry and nothing is published for it. Then one OBO exchange (user token → MCP
   token), one seal per target, and one message per target on the topic, all with the same new
   `session_id`. `inject()` copies the current context (trace and turn baggage) into the message's
   application properties.
6. **Specialist** (`AgentWorker`). The worker locks the next available session on its
   subscription and processes each message inside the publisher's context (`attached(...)`), so
   its spans join the trace and its logs carry the turn ID. It drops stale tasks, checks the kill
   switch (agent `<this>`, route `<source>:<this>`), then unseals and verifies the MCP token and
   checks delegation again with the token's groups. Only then does the handler run.
7. **MCP.** The handler calls one MCP tool with the MCP token. `McpClient` checks agent and route
   first; the MCP server checks the token, the rate limit, the kill switch (agent `mcp`, the tool
   for every caller), moderates the arguments and runs the tool against the service directly.
   HTTPX and FastAPI instrumentation carry `traceparent` and `baggage`, so MCP spans and logs carry
   the same turn ID (the MCP server does not start a turn of its own).
8. **Specialist answer.** The handler grounds a chat completion on the tool result (APIM
   `/openai`, the specialist's own identity, kill switch checked) and the worker publishes the
   reply into the same session.
9. **Aggregation.** The supervisor accepts its session on `supervisor-replies` (polling for up to
   120 s until the first reply creates it), receives replies for up to another 120 s until every
   target has answered (missing ones become `Timed out waiting for specialist response`),
   synthesizes one answer with the chat model (no result at all → the fixed "I encountered an
   issue..." answer, without an LLM call), moderates it (censored → a fixed refusal, outcome
   `censored_output`), logs it redacted and returns it. `turn_completed` is logged with the
   outcome and duration.

Every hop is one OpenTelemetry trace: `traceparent` and `baggage` travel as HTTP headers and as
Service Bus application properties, so the specialist and MCP continue the supervisor's trace and
turn.

## Identity and tokens

Identity always comes from a validated Entra token, never from request bodies or message fields.

| Token | Audience | Who uses it | Checked by |
| --- | --- | --- | --- |
| User token | `api://igm-pilot-agents` (v2 tokens: the agents app client ID) | Browser → APIM → supervisor. The agents app requires assignment, so only assigned users (the agent user groups' members) get one | APIM `validate-jwt`; `auth.validate_token` (signature, issuer `https://login.microsoftonline.com/<tenant>/v2.0`, audience in `{API_AUDIENCE, API_CLIENT_ID}`) |
| Gateway token | agents API, app-only, `Gateway` app role | APIM's managed identity, header `X-Gateway-Authorization` | `auth.require_gateway` (supervisor only, `REQUIRE_GATEWAY_TOKEN=true`) |
| MCP token | `api://igm-pilot-mcp` (scope `MCP_API_SCOPE`) | Supervisor obtains it by OBO; sealed into each task; specialists call MCP with it | `AgentWorker._authorize` (`verify_token(..., require_delegated=True)` against `{MCP_API_AUDIENCE, MCP_API_CLIENT_ID}`); MCP's `validate_user_token` (delegated only) |
| Agent managed identity | agents API, app-only, `Agent` app role | Supervisor (routing, aggregation) and specialists → APIM `/openai` (`AoaiClient(managed_identity=True)`) | APIM `/openai` policy (`Agent` role required; any other token, including a plain user token, gets 403) |
| Ingestion token | agents API, `Agent` app role | `ingest.py` → APIM `/openai` (embeddings): your `az login` token if you are in Terraform `ingestion_user_ids` (sign in again after the assignment), or the GitHub deploy identity in CI | APIM `/openai` policy, as above |
| Kill switch state token | agents API (`KILL_SWITCH_TOKEN_SCOPE` = `api://igm-pilot-agents/.default`), app-only | Every service → `GET {APIM}/governance/kill-switch` (`KILL_SWITCH_STATE_URL`), with its own managed identity (`azure_auth.azure_token`). The agents app requires assignment, so a principal needs an app role to get a token: the agents use their `Agent` role; the MCP identity holds `KillSwitch.Read` (Terraform `modules/identity`), which admits nothing else (no `/openai`, no agents) | APIM governance API `validate-jwt` (audience only: the state names scopes and incidents, nothing secret) |
| MCP managed identity | AI Search, Key Vault, Blob Storage, Azure AI Foundry (no keys) | MCP `ai_search`, `key_vault`, `storage_docs` → the services directly (`igm_shared.azure_auth.azure_token(scope)`); `web_search` → Foundry Agents API | Azure RBAC, narrowly scoped: Search Index Data Reader on the `hr-docs` index, Storage Blob Data Reader on the `hr-docs` container, Key Vault Secrets User per secret named in `KEY_VAULT_SECRET_POLICY` (none by default); custom "Foundry agent runner" role on the project (Terraform `modules/web_search`) |

Rules enforced in code:

- **The user's agents token is never published to Service Bus.** `WorkflowOrchestrator` exchanges
  it (OBO, `obo.exchange_token`) for an MCP-only token and seals that per specialist
  (`task_token.seal`). A failed exchange or sealing fails the request for that target; nothing is
  published.
- **The delegation policy is checked twice**: by the supervisor before publishing (groups from the
  user token) and by the specialist before processing (groups from the unsealed, verified MCP
  token).
- **Specialists refuse app-only task tokens** (`require_delegated=True` needs an `scp` claim).
- **Caller fields in bodies are overwritten**: `agent_app` replaces `caller_oid`/`caller_groups`
  in the A2A request; `AgentWorker` replaces them on the task; MCP ignores `caller_groups`.
- **Groups overage** (more than 200 groups, `groups` replaced by `_claim_names`): logged, and
  `groups` stays empty, so group checks fail closed.
- **Turn IDs are correlation IDs, not identity**: `X-Turn-Id` / `X-Conversation-Id` and their
  baggage only label telemetry. The caller recorded on a turn is always the validated token's
  `oid`.
- **Local dev without `AZURE_TENANT_ID`**: tokens are decoded without signature checks, OBO is
  skipped (the user token is forwarded), task tokens travel as `{"plain": token}`, and
  `AoaiClient(managed_identity=True)` sends no token. With a tenant set, all of these are
  rejected.

## Shared library: `igm_shared`

Import from submodules (`from igm_shared.message_bus import AgentWorker`). The package root
re-exports the common names (see [`__init__.py`](shared/igm_shared/__init__.py)).

### `config`

`Settings` (pydantic) reads environment variables at construction; `get_settings()` caches one
instance (`lru_cache`, so tests call `get_settings.cache_clear()` after changing the environment).
Every variable is listed under [Configuration](#configuration-environment-variables).

### `auth`

| Name | Purpose |
| --- | --- |
| `CallerContext` | `subject`, `name`, `oid`, `groups`, `roles`, `agent_type`, `raw_token`, `is_obo` (app-only token), `groups_overage`. |
| `verify_token(token, audiences=None, require_delegated=False)` | Validates a raw token. JWKS from `https://login.microsoftonline.com/<tenant>/discovery/v2.0/keys` (cached per process). `audiences` defaults to this service's `{API_AUDIENCE, API_CLIENT_ID}`. Raises `TokenValidationError`. |
| `validate_token(request)` | FastAPI dependency: `Authorization: Bearer` → `CallerContext`, else 401. Missing/invalid tokens emit the `token_rejected` security event. `CallerDep = Depends(validate_token)`. |
| `validate_user_token(request)` | Like `validate_token`, but the token must be delegated (`scp`); an app-only token → 401 + `app_token_as_user` event. Used by the MCP server's `/tools/call`. |
| `verify_gateway_token(token)` | Requires an app-only token (no `scp`) carrying `GATEWAY_APP_ROLE`. |
| `require_gateway(request)` | FastAPI dependency, active when `REQUIRE_GATEWAY_TOKEN=true`: requires `X-Gateway-Authorization` (else 401 + `gateway_bypass` event) and a delegated token in `Authorization` (an app-only token there → 401 + `app_token_as_user` event). |

### `a2a`

Pydantic models for a minimal A2A protocol: `AgentSkill`, `AgentCard` (served at
`/.well-known/agent-card.json`), `A2AMessage` (`role`, `content`), `A2ATaskRequest` (`task_id`,
`message`, `caller_oid`, `caller_groups`), `A2ATaskResponse` (`task_id`, `status`, `content`).
`A2AClient(base_url, bearer_token, target_agent)` can fetch a card and `POST /a2a/tasks`
(performing OBO when `target_agent` has its own API); it is not used by the deployed agents,
which talk over Service Bus.

### `agent_app`

`create_agent_app(card, handler, lifespan=None)` builds each agent's FastAPI app:

- resolves the kill switch agent ID once: `this_agent(card.name)`, i.e. `AGENT_ROLE` (set by
  Terraform: `supervisor`, `hr`, `research`), else the card name;
- calls `setup_telemetry(service_name=card.name, APP_INSIGHTS_CONNECTION_STRING)`;
- `GET /healthz` → `{"status": "ok", "agent": <name>}` (no auth, no kill switch check);
- `GET /.well-known/agent-card.json`;
- `POST /a2a/tasks` with dependencies `require_gateway`, `validate_token`, `check_rate_limit`
  (they run before the turn starts, so their 401/429 carry no `X-Turn-Id`):
  1. overwrite caller fields from the token;
  2. `start_turn(X-Conversation-Id, X-Turn-Id, agent, task_id, caller_oid, client_ip)`: binds the
     turn's baggage and logs `turn_started`; the entry agent owns the turn (a call inside an
     already bound turn joins it and logs nothing). The turn ID goes into the `X-Turn-Id`
     response header, and `_turn_id_on_errors` also adds it to any `HTTPException` leaving the
     turn (400, 503, ...), since FastAPI drops the injected response's headers on an exception;
  3. kill switch `enforce_http("a2a_tasks", agent=<this>)`: killed → HTTP 503 and outcome
     `killed`, before the prompt is logged or moderated (only `kill_switch_blocked` is logged);
  4. log the task with the **redacted** prompt (`event_category = conversation`, `prompt_redacted`);
  5. `moderate_text(prompt)`; blocked → `content_blocked` security event (`direction=input`,
     categories, severity, redacted text), outcome `blocked_input` and HTTP 400
     `{"error": "content_safety", ...}`;
  6. run `handler(request, caller)` in a `handle_task` span; a `KillSwitchEngaged` the handler
     lets escape becomes the same 503 (`http_error`) and outcome `killed`;
  7. `moderate_text(answer)`; blocked → `content_blocked` (`direction=output`), outcome
     `censored_output` and a fixed "I'm unable to provide a response..." answer;
  8. log the redacted answer (`answer_redacted`) and return `A2ATaskResponse`; leaving the turn
     logs `turn_completed` with the outcome (any other exception → `error`) and `duration_ms`.

### `aoai_client`

`AoaiClient(bearer_token=None, managed_identity=False)` calls Azure OpenAI **through APIM**
(`{APIM_BASE_URL}/openai/deployments/{deployment}/...?api-version={AOAI_API_VERSION}`). There is
no subscription key: the Entra token is the only credential.

- `chat(messages, **kwargs)` → content of the first choice (deployment `AOAI_CHAT_DEPLOYMENT`).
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
federated identity credential). Results are cached per (sha256 of user token, scope) until 60 s
before expiry, up to 1000 entries. Returns `None` only without a tenant; otherwise raises
`OboError`. `get_obo_scope_for_agent(name)` returns `MCP_API_SCOPE` for `"mcp"`, else `None`.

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
- Keys come from `TASK_TOKEN_KEYS` (JSON `{"hr": "<key id>", "research": "<key id>"}`). Without a
  tenant and keys, tokens travel as `{"plain": token}`; with a tenant, missing keys and plain
  tokens are errors.

### `delegation`

`authorize_delegation(target, caller_groups)` raises `DelegationDenied` unless `target` is in
`DELEGATION_POLICY` and, when its list is non-empty, the caller is in one of the listed groups.
Unknown targets and invalid JSON are denied. In Azure the policy maps each specialist to its
Terraform-managed user group (`igm-pilot-<agent>-agent-users`), so only members are served.

### `message_bus`

See [Message bus](#message-bus-service-bus) below for the full behaviour.

| Name | Purpose |
| --- | --- |
| `TaskMessage` | Dataclass: `task_id`, `session_id`, `source`, `target`, `message_type` (`request`/`reply`), `payload`, `caller_oid`, `caller_groups`, `parent_task_id`, `timestamp`; `mcp_token` (set by the worker, never serialized). `to_dict()` / `from_dict()`. |
| `MessageBusPublisher` | `async with` publisher for the topic; `publish(task)` (span `message_bus.publish`, kind PRODUCER) sends JSON with `session_id`, `message_id = task_id`, `correlation_id = parent_task_id` (else `task_id`), application properties `target`/`source`/`message_type` plus whatever `opentelemetry.propagate.inject` adds (`traceparent`, `tracestate` if any, and `baggage` with the turn IDs), TTL 5 minutes. |
| `SessionConsumer(subscription)` | `accept_session(session_id, max_wait_time=30)`, `accept_next_session(max_wait_time)`, `receive_messages` (dead-letters messages that are not valid task JSON), `complete_message`, `abandon_message`, `dead_letter_message`, `release_session`, `set_session_state`/`get_session_state`. Legacy alias `MessageBusConsumer`. |
| `message_text(sb_msg)` | Body of a received message as text. The SDK's `body` is a generator of byte chunks (`str()` of it is the generator's repr); `str` and `bytes` bodies are accepted too. |
| `WorkflowOrchestrator.fan_out(prompt, targets, caller_oid, caller_groups, bearer_token)` | Supervisor side: delegation, kill switch (`fan_out`), OBO, sealing, publish, collect replies. Returns `{"results": {target: content}, "errors": {target: error}, "session_id"}`; logs each error and records `agent.fanout.results`. |
| `AgentWorker(subscription, handler, poll_interval=30.0)` | Specialist background loop (started in the app's lifespan). Each message is processed inside the context extracted from it (`attached(_trace_context(msg))`), so the turn's baggage is current for the handler's spans, logs and outgoing HTTP calls. |
| `_trace_context(sb_msg)` | `extract()` over the message's application properties (bytes keys/values decoded). |
| `session_id_of(receiver)` | Session ID of an open receiver (`receiver.session.session_id`). |
| `SESSION_LOCK_RENEWAL_SECONDS = 300`, `WORKER_SESSION_WAIT_SECONDS = 30.0` | Lock renewal span and the worker's wait for the next session. |

Service Bus client: `SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE` (managed identity via an async
adapter over the sync `DefaultAzureCredential`, since the aio credential would need `aiohttp`), or
`SERVICE_BUS_CONNECTION_STRING` for local dev.

### `content_safety`

`moderate_text(text)` calls Azure AI Content Safety **directly** at
`{CONTENT_SAFETY_ENDPOINT}/contentsafety/text:analyze?api-version=2024-02-15-preview`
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

- `setup_telemetry(service_name, app_insights_connection_string, agent_type)`: resource
  `service.name`, `service.namespace = igm-pilot`, `agent.type` (Application Insights role name
  `igm-pilot.<service_name>`); console logging at INFO (`azure` and `httpx` loggers at WARNING)
  in the format `LEVEL logger [turn=<id> trace=<id>]: message` (`-` outside a turn or span), via
  `TurnLogFilter` on the console handler; `TurnSpanProcessor` on the tracer provider; with a
  connection string, the Azure Monitor **trace, log and metric** exporters (logs through a
  `LoggingHandler` on the root logger with `TurnLogFilter`, excluding the exporters' own and the
  Azure SDK loggers; metrics every 60 s); FastAPI and HTTPX auto-instrumentation (which also
  propagate `baggage`). Skipped when `OTEL_SDK_DISABLED=true` (tests).
- `get_tracer`, `add_span_attributes`.
- Metrics: `record_llm_usage(operation, deployment, usage, duration_ms, success)`,
  `record_task(outcome, duration_ms, subscription)`, `record_fanout(target, outcome)`.
- `security_event(event_type, reason, *, caller_oid, client_ip, level=WARNING, **details)`: a
  structured log on logger `igm.security` plus the `security.events` counter.
- `client_ip_of(request)`: first `X-Forwarded-For` hop, else the peer address.

See [Telemetry contract](#telemetry-contract) for names.

### `redaction`

`redact(text, max_chars=1000)` masks JWTs (`[JWT]`), bearer tokens (`Bearer [REDACTED]`), emails
(`[EMAIL]`), US SSNs (`[SSN]`), card numbers (`[CARD]`) and phone numbers (`[PHONE]`), then
truncates. Used for every prompt, answer and moderation text that is logged. Names and free-text
personal details are **not** detected.

### `key_vault`

`KeyVaultClient` reads secrets directly from `KEY_VAULT_URL` (`get_secret`, `list_secrets`). Its
token is the `bearer_token` passed in, else `DefaultAzureCredential` for
`https://vault.azure.net/.default` (run in a worker thread; the app's user-assigned managed identity
via `AZURE_CLIENT_ID` in Container Apps, `az login` locally). No vault URL or no token → `None` /
`[]`. The identity needs "Key Vault Secrets User". It is exported but not used by any service (the
MCP `key_vault` tool has its own client, which applies `KEY_VAULT_SECRET_POLICY`).

### `azure_auth`

`azure_token(scope)` returns an access token for the app's own identity: `DefaultAzureCredential`
(the user-assigned managed identity via `AZURE_CLIENT_ID` in Container Apps, `az login` locally),
created once (the sync credential, reused for its token cache; the aio variant would need
`aiohttp`) and called in a worker thread (`asyncio.to_thread`). Used by
`AoaiClient(managed_identity=True)` (scope `{API_AUDIENCE}/.default`), the MCP `ai_search`
(`https://search.azure.com/.default`), `key_vault` (`https://vault.azure.net/.default`) and
`storage_docs` (`https://storage.azure.com/.default`) tools, and the kill switch enforcer
(`KILL_SWITCH_TOKEN_SCOPE`). Azure checks the identity's role assignments on each call; nothing
here holds a key. (`task_token`, `content_safety`, `key_vault` and the Service Bus client build
their own `DefaultAzureCredential`; `web_search` uses `azure.identity.aio`.)

### `turn_context`

Conversation-turn identity for the [Unified Audit Envelope](audit_envelope/README.md). A turn is
one user prompt and its answer. See [Conversation turns](#conversation-turns-audit-envelope-hooks).

| Name | Purpose |
| --- | --- |
| `TURN_ID_HEADER`, `CONVERSATION_ID_HEADER` | `X-Turn-Id`, `X-Conversation-Id`. |
| `valid_id(value)` | The value if it matches `[A-Za-z0-9._:-]{1,64}` (same rule as APIM `agent.xml`), else `""`. |
| `current_turn(ctx=None)` | `(conversation_id, turn_id)` from baggage keys `igm.conversation_id` / `igm.turn_id`, `""` when absent. |
| `bind_turn(conversation_id, turn_id)` | Context manager: sets the baggage (and `turn.id` / `conversation.id` on the current span, which started before the IDs were known) for the block. |
| `attached(ctx)` | Makes an extracted context current for the block, so its baggage reaches child spans and logs (`start_as_current_span(context=...)` alone would only parent the span). Used by `AgentWorker`. |
| `start_turn(conversation_id, turn_id, **fields)` | Starts a turn (invalid or missing turn ID → new UUID; invalid conversation ID → `""`) and yields a `Turn`, or joins the turn already bound (`entry=False`, no records). Logs `turn_started` and, on exit, `turn_completed` with `outcome` and `duration_ms` on logger `igm.turn` (`event_category = turn`). An exception sets outcome `error` unless the code already set one. |
| `Turn` | `conversation_id`, `turn_id`, `outcome` (`completed`, `blocked_input`, `censored_output`, `killed`, `error`), `entry`. |
| `TurnSpanProcessor` | Copies the baggage onto every span at start (`turn.id`, `conversation.id`). |
| `TurnLogFilter` | Adds `turn_id`, `conversation_id` and `trace_id` (32 hex) to log records in a turn. |

Metrics are never stamped with turn IDs (an unbounded dimension); per-turn numbers come from the
spans.

## Kill switch in the services

The package [`igm_kill_switch`](kill_switch/README.md) (in `backend/kill_switch/`) is the
in-process half of the kill switch; APIM enforces the same state inline on `/supervisor/*` and
`/openai/*`. Operating it (engage, release, verify, drills) is in its README.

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
| `a2a_tasks` | `agent_app` `POST /a2a/tasks`, after the turn starts | agent (this) | HTTP 503, turn outcome `killed` |
| `fan_out` | `WorkflowOrchestrator._fan_out`, per target, after the delegation check | agent (target), route `supervisor:<target>` | that target's error `Disabled by kill switch (<scope>:<target>[, incident <id>])`; nothing published for it |
| `agent_worker` | `AgentWorker._process`, after the stale check, before unsealing | agent (this), route `<source>:<this>` | error reply with the same text; message **completed** (not dead-lettered); `agent.tasks` outcome `killed` |
| `aoai_client` | `AoaiClient.chat` / `embed`, before the HTTP call | agent (this), model (deployment) | `KillSwitchEngaged` raised |
| `mcp_client` | `McpClient.call_tool`, before the HTTP call | agent (this), route `<this>:<tool>` | `KillSwitchEngaged` raised |
| `mcp.tools_call` | MCP `POST /tools/call`, after auth and rate limit | agent `mcp`, route `*:<tool>` | HTTP 503 |
| `mcp.web_search` | MCP `web_search.run`, before the Foundry agent runs | model (`WEB_SEARCH_AGENT_MODEL`) | `KillSwitchEngaged` raised inside `/tools/call` (see [Known gaps](#known-gaps)) |

A global kill matches at every point. Each refusal logs the security event
`kill_switch_blocked` (`enforcement_point`, `enforcing_agent`, `scope`, `target`, `incident_id`,
`kill_reason`), stamped with the turn ID when it happens inside a turn.

The 503 body shows only the incident: `{"error": "kill_switch", "message": "This assistant is
temporarily disabled. Please try again later.", "incident_id": "..."}` with headers
`Retry-After: 300` and `X-IGM-Kill-Switch: engaged` (plus `X-Turn-Id` from `agent_app`).

**Inside the handlers.** The specialists' bus handlers catch every exception, so a
`KillSwitchEngaged` from `McpClient` or `AoaiClient`, or an MCP 503 (`httpx.HTTPStatusError`),
becomes the reply `{"error": "..."}` (`agent.tasks` outcome `error`). The supervisor's `_route`
and aggregation also catch every exception (see [Known gaps](#known-gaps)).

**Agent ID.** `this_agent()` returns `AGENT_ROLE`. Terraform sets it on every container app
(`supervisor`, `hr`, `research`, `mcp`), as does `docker-compose.yml`. Without it, `agent_app`
falls back to the card name (`supervisor`, `specialist-hr`, ...), the MCP server to `mcp`, the
orchestrator's route source to `supervisor`, and `McpClient` / `AoaiClient` skip the agent check.

## Conversation turns (audit envelope hooks)

The services label all their telemetry with the turn so the curator in
[`audit_envelope/`](audit_envelope/README.md) can build one record per turn. How the IDs move:

```
SPA        X-Conversation-Id (chat), X-Turn-Id (message task ID)
APIM       validates both (regex), new GUID for a bad/missing X-Turn-Id, deletes `baggage`
Supervisor start_turn(): baggage igm.turn_id / igm.conversation_id; turn_started;
           X-Turn-Id response header (answers and HTTPException errors)
  | HTTP (APIM /openai, Key Vault, ...)     baggage header (HTTPX instrumentation)
  | Service Bus task message                application property `baggage` (inject)
Specialist attached(extract(message properties)): same baggage, no new turn
  | HTTP to MCP                             baggage header
MCP        FastAPI instrumentation extracts it: same baggage, no new turn
Supervisor turn_completed (outcome, duration_ms)
```

In every service, inside a turn:

- **spans** get `turn.id` and `conversation.id` (`TurnSpanProcessor`): `AppRequests` /
  `AppDependencies` `Properties`;
- **log records** get `turn_id`, `conversation_id` and `trace_id` (`TurnLogFilter`): `AppTraces`
  `Properties`, and console lines in `ContainerAppConsoleLogs_CL` read
  `INFO igm.turn [turn=<id> trace=<id>]: Turn <id> started`;
- only the **entry agent** (the supervisor) writes `turn_started` / `turn_completed`. The
  specialists and MCP never call `start_turn` on the bus or tool path, so they add spans and logs
  to the turn but no turn records. (A specialist's legacy `POST /a2a/tasks`, called directly,
  would start its own turn.)

Turn outcomes set by `agent_app`: `completed`, `blocked_input` (input moderation), `censored_output`
(output moderation), `killed` (kill switch at entry or a `KillSwitchEngaged` from the handler),
`error` (any other exception). The curator adds `incomplete` for a turn without
`turn_completed`.

## Agents

All three are built with `create_agent_app` and expose `/healthz`,
`/.well-known/agent-card.json` and `POST /a2a/tasks`. In the image the agent package is copied to
`/app/agent` and started with `uvicorn agent.app:app --port 8080`.

### Supervisor ([`agents/supervisor/app.py`](agents/supervisor/app.py))

`handle(request, caller)`:

1. `_route(prompt)`: asks the chat model (system prompt `ROUTER_SYSTEM`) for a
   comma-separated subset of `hr`, `research`; unknown or empty answers default to `["hr"]`. If the
   call fails it logs `Routing failed, defaulting to hr` and uses `["hr"]`.
   **No `temperature` or `max_tokens`**: GPT-5-family (reasoning) models such as `gpt-5-mini`
   reject `max_tokens` and non-default temperatures with HTTP 400, and `max_completion_tokens`
   also caps hidden reasoning tokens.
2. `WorkflowOrchestrator().fan_out(...)` with the user's token (`caller.raw_token`), the token's
   `oid` and `groups`.
3. No results → "I encountered an issue while processing your request. Please try again later."
   (also when every target was denied, killed or timed out; the reasons are in the
   `Specialist <name> failed` warnings).
4. Otherwise the chat model synthesizes one answer from the `[name] content` answers, with an
   `Errors encountered:` list for failed targets so it can note them; if that call fails, the raw
   answers are returned ("Here are the results from the specialists: ...").

Routing and aggregation call `/openai` with the supervisor's own managed identity
(`AoaiClient(managed_identity=True)`, `Agent` app role), never with the user's token. Both catch
every exception, including `KillSwitchEngaged` from `AoaiClient`: a model or supervisor kill seen
there leads to the `hr` default and the raw answers respectively, not to a 503 (the entry check
and APIM `/supervisor/*` are what stop a killed supervisor).

Runs with `REQUIRE_GATEWAY_TOKEN=true` in Azure (its ingress is public for APIM Consumption).

### HR specialist ([`agents/specialist_hr/app.py`](agents/specialist_hr/app.py))

- **Bus handler** `handle_message_bus_task(task)` (run by `AgentWorker("hr", ...)` from the app
  lifespan): `McpClient(MCP_SERVER_URL, bearer_token=task.mcp_token).call_tool("ai_search",
  {"query": prompt, "top": 5})`, then `AoaiClient(managed_identity=True).chat` with the passages
  (system prompt: answer only from context; the passages are the `content` of each result,
  joined). Returns `{"content": ...}`, or `{"error": str(exc)}` for any exception: an MCP HTTP
  error (401, 429, 503 kill switch, 500), a `KillSwitchEngaged` from `McpClient` / `AoaiClient`,
  or an LLM failure. `caller_groups` passed to MCP come from the verified token (MCP ignores them
  anyway).
- **Legacy HTTP handler** `handle(request, caller)` for `POST /a2a/tasks`: exchanges the caller's
  token for MCP itself (`target_agent="mcp"`) and calls the LLM with its own managed identity. Not
  used in the deployed flow.

### Research specialist ([`agents/specialist_research/app.py`](agents/specialist_research/app.py))

Same shape as HR with MCP `web_search` (`{"query": prompt, "count": 5}`). `web_search` returns a
Bing-grounded `{"answer", "sources": [{"name", "url"}]}`; `_web_context` turns it into the prompt
context (the answer plus a `Sources:` list; the older `results` list is still accepted), and the LLM
is told to cite the source URLs. Worker subscription `research`.

## Message bus (Service Bus)

| Entity | Filter | Consumer |
| --- | --- | --- |
| Topic `agent-tasks` (`SERVICE_BUS_TOPIC_NAME`) | — | all publishers |
| Subscription `hr` | `target = 'hr'` | HR worker |
| Subscription `research` | `target = 'research'` | Research worker |
| Subscription `supervisor-replies` | `message_type = 'reply'` | supervisor |

All subscriptions require sessions; messages have a 5-minute TTL and subscriptions a 1-minute
lock duration (Terraform `infra/modules/messaging`).

**Supervisor** (`WorkflowOrchestrator._fan_out`, span `workflow.fan_out`): neither Service Bus
setting → every target gets `Service Bus not configured` → new `session_id` and
`parent_task_id` per request → per target, the delegation check (denied targets get
`Not authorized: ...` and a `delegation_denied` event) and the kill switch (`fan_out`: killed
targets get `Disabled by kill switch (...)` and a `kill_switch_blocked` event) → no target left:
return without OBO or publishing → OBO to MCP (failure: `Token exchange failed: ...` for all
remaining targets) → seal per target (failure: `Token sealing failed: ...`) → publish one task per
target with payload `{"prompt", "mcp_token": <sealed>}` (the message's `caller_oid` /
`caller_groups` are informational; specialists overwrite them from the token) →
`accept_session(session_id, max_wait_time=5)` on `supervisor-replies`, retried every 2 s for up to
120 s (the session exists only once the first reply arrives) → receive replies (`max_wait_time` 10 s
per batch) for up to 120 s, completing each → release the session → missing targets get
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
| Handler succeeds | `success` | completed | `{"content": ...}` |
| Handler raises | `crashed` | dead-lettered (exception text) | none (supervisor times out) |

The deployed handlers never raise (they return `{"error": ...}`), so `crashed` means a bug or a
failure while publishing the reply.

Progress is logged at INFO: `Published tasks to [...]`, `<sub>: received task ...` (with the
redacted prompt), `<sub>: replied to task ...` (redacted answer), `Session ... done: results from
[...], errors from [...]`.

## Telemetry contract

Application Insights is workspace-based, so all of this is queryable in Log Analytics
(`log-igmpilot`). Azure Monitor alerts, the workbook and Sentinel rules in
`infra/modules/monitoring` depend on these names; change both sides together.

**Role names** (`AppRoleName`): `igm-pilot.supervisor`, `igm-pilot.specialist-hr`,
`igm-pilot.specialist-research`, `igm-pilot.mcp-server`.

**Metrics** (`AppMetrics.Name`, dimensions in `Properties`):

| Metric | Kind | Dimensions |
| --- | --- | --- |
| `llm.tokens.total`, `llm.tokens.prompt`, `llm.tokens.completion` | counter | `agent`, `operation` (`chat`/`embed`), `deployment` |
| `llm.request.duration` (ms) | histogram | `agent`, `operation`, `deployment`, `success` (`true`/`false`) |
| `agent.tasks` | counter | `agent`, `subscription`, `outcome` (`success`, `error`, `unauthorized`, `expired`, `killed`, `crashed`) |
| `agent.task.duration` (ms) | histogram | same as `agent.tasks` |
| `agent.fanout.results` | counter | `agent`, `target`, `outcome` (`success`, `error`, `timeout`) |
| `security.events` | counter | `agent`, `event_type` |

Metrics carry no turn IDs.

**Spans** (`AppRequests`, `AppDependencies`): inside a turn every span has `turn.id` and, when
known, `conversation.id` in `Properties`. Custom spans include `handle_task`, `supervisor.route`,
`workflow.fan_out`, `message_bus.publish`, `agent_worker.session_<id>`, `agent_worker.process`
(attribute `kill_switch.blocked` when refused), `session.accept_by_id` / `session.accept_next` /
`session.receive` / `session.release`, `specialist_hr.process` / `specialist_research.process`,
`llm.chat` / `llm.embed` (`llm.tokens.*`) and MCP `tool_<name>`.

**Logs** (`AppTraces`, extra fields in `Properties`). Inside a turn every record also has
`turn_id`, `conversation_id` and `trace_id`:

- `event_category = conversation`: `task_id`, `caller_oid`, `prompt_redacted` or
  `answer_redacted`.
- `event_category = turn` (logger `igm.turn`, supervisor only): `event_type` `turn_started` or
  `turn_completed`, `turn_id`, `conversation_id`, `agent`, `task_id`, `caller_oid`, `client_ip`;
  `turn_completed` adds `outcome` and `duration_ms`. The audit envelope curator builds one
  envelope per `turn_completed`.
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
| `content_blocked` | `agent_app`, MCP `call_tool` | `direction` (`input`/`output`/`tool_input`), `categories`, `severity`, `text_redacted`, `tool` |
| `rate_limited` | `rate_limiter` (INFO level) | — |
| `secret_access_denied` | MCP `key_vault` tool | `secret_name` |
| `kill_switch_blocked` | `igm_kill_switch.guards` at every choke point | `enforcement_point`, `enforcing_agent`, `scope`, `target`, `incident_id`, `kill_reason` |
| `kill_switch_state_changed` | `igm_kill_switch.enforcer`, once per new state version a replica reads (WARNING with kills, INFO without) | `enforcing_agent`, `version`, `previous_version`, `kills`, `incident_ids`, `state_updated_at` |

`claimed_caller_oid` is what the message body claims; it is untrusted.

**Console** (`ContainerAppConsoleLogs_CL`): `LEVEL logger [turn=<id> trace=<id>]: message`, `-`
for either ID outside a turn or span.

## Configuration (environment variables)

Read by `igm_shared.config.Settings` unless noted. "Azure" lists where Terraform
(`infra/modules/container_apps`) sets it.

| Variable | Default | Used for | Azure |
| --- | --- | --- | --- |
| `AZURE_TENANT_ID` | empty | Token validation, OBO, managed identity. **Empty = local dev mode** (no signature checks, no OBO, plain task tokens). | all |
| `AZURE_CLIENT_ID` | empty | User-assigned managed identity client ID (`DefaultAzureCredential`). | all |
| `API_AUDIENCE` | `api://igm-pilot-agents` | Accepted audience; `{API_AUDIENCE}/.default` is the managed identity scope for APIM `/openai`. MCP sets it to `api://igm-pilot-mcp`. | all |
| `API_CLIENT_ID` | empty | Accepted audience for v2 tokens (the app's client ID). | all |
| `AGENTS_APP_CLIENT_ID` | empty | Client ID used for the OBO exchange. Required with a tenant. | agents |
| `AZURE_CLIENT_SECRET` | empty | OBO client secret (local dev only; Azure uses the federated credential). | — |
| `MCP_API_SCOPE` | `api://igm-pilot-mcp/tool_access` | OBO target scope. | agents |
| `MCP_API_AUDIENCE` | `api://igm-pilot-mcp` | Audience specialists accept for task tokens. | agents |
| `MCP_API_CLIENT_ID` | empty | Same, v2 form. | agents |
| `TASK_TOKEN_KEYS` | `{}` | Specialist → Key Vault key ID (JSON). | agents |
| `TASK_MAX_AGE_SECONDS` | `240` | Specialists drop older tasks. | — |
| `DELEGATION_POLICY` | `{"hr": [], "research": []}` | Specialist → allowed Entra group object IDs (JSON; `[]` = any user, unlisted denied). Terraform builds it from the agent user groups (`agent_user_groups`), unless `delegation_policy` overrides it. | agents |
| `REQUIRE_GATEWAY_TOKEN` | `false` | Require APIM's gateway token on `/a2a/tasks`. | `true` on supervisor |
| `GATEWAY_APP_ROLE` | `Gateway` | App role the gateway token must carry. | agents |
| `APIM_BASE_URL` | `http://localhost:9000` | Gateway for `/openai` (agents, ingestion). No subscription key. | agents |
| `AOAI_CHAT_DEPLOYMENT` | `gpt-5-mini` | Chat deployment. | agents |
| `AOAI_EMBEDDING_DEPLOYMENT` | `text-embedding-3-small` | Embedding deployment. | agents |
| `AOAI_API_VERSION` | `2024-06-01` | Azure OpenAI API version. | agents |
| `SEARCH_ENDPOINT` | empty | AI Search: MCP `ai_search` (direct, MCP managed identity) and ingestion. | MCP |
| `SEARCH_INDEX_NAME` | `hr-docs` | Index name. | MCP |
| `SEARCH_API_KEY` | empty | Ingestion only: admin key instead of Entra auth. | — |
| `DOCUMENT_GROUP_IDS` | empty | Ingestion only (`os.environ`): JSON map of manifest group name → Entra group object ID; `make ingest` fills it from the Terraform output `document_group_ids`. | — |
| `FOUNDRY_PROJECT_ENDPOINT` | empty | MCP `web_search`: Foundry project hosting the web search agent. | MCP |
| `BING_CONNECTION_ID` | empty | MCP `web_search`: resource ID of the project's Grounding with Bing Search connection. | MCP |
| `WEB_SEARCH_AGENT_MODEL` | `gpt-4.1-mini` | MCP `web_search`: model deployment the agent runs on. | MCP |
| `MCP_SERVER_URL` | `http://localhost:8200` | Specialists → MCP. | agents |
| `SPECIALIST_HR_URL`, `SPECIALIST_RESEARCH_URL` | `http://localhost:8102`, `http://localhost:8101` | Legacy A2A peers (not used by the bus flow). | agents |
| `KEY_VAULT_URL` | empty | MCP `key_vault` tool (direct, MCP managed identity; unset → error); `KeyVaultClient`. | all |
| `KEY_VAULT_SECRET_POLICY` | `{}` | MCP `key_vault` tool: JSON map secret name → allowed Entra group object IDs (`[]` = any user); unlisted secrets denied, `{}` denies all. Terraform: `key_vault_secret_policy`. | MCP |
| `CONTENT_SAFETY_ENDPOINT` | empty | Content Safety; empty disables moderation. | all |
| `CONTENT_SAFETY_KEY` | empty | Key auth instead of managed identity (local dev). | — |
| `STORAGE_DOCS_ENDPOINT` | empty | MCP `storage_docs` (direct, MCP managed identity; must be set to enable it); ingestion blob upload. | MCP |
| `SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE` | empty | Service Bus with managed identity (`sb://`/`https://` prefixes stripped). | agents |
| `SERVICE_BUS_CONNECTION_STRING` | empty | Service Bus for local dev. Neither set → `fan_out` returns `Service Bus not configured`. | — |
| `SERVICE_BUS_TOPIC_NAME` | `agent-tasks` | Topic. | agents |
| `RATE_LIMIT_PER_MINUTE` | `60` | Token bucket refill. | — |
| `RATE_LIMIT_BURST` | `10` | Token bucket size. | — |
| `APIM_INSTANCE_NAME` | `apim-igmpilot` | Defined in `Settings`, not used. | — |
| `APP_INSIGHTS_CONNECTION_STRING` | — | Read by `agent_app` and the MCP app (`os.environ`); enables export. | all |
| `OTEL_SDK_DISABLED` | — | `true` skips telemetry setup (set by `tests/conftest.py`). | — |

Kill switch, read by `igm_kill_switch.enforcer.KillSwitchSettings.from_env()` (`os.environ`, once
per process; not part of `Settings`):

| Variable | Default | Used for | Azure |
| --- | --- | --- | --- |
| `KILL_SWITCH_STATE_URL` | empty | Where the state is read: `https://<apim>/governance/kill-switch`, or `file:///path.json` for local drills. **Empty = kill switch disabled** (nothing is ever killed). | all: `{APIM gateway}/governance/kill-switch` |
| `KILL_SWITCH_TOKEN_SCOPE` | empty | Scope of the managed identity token sent with the state request; empty = no `Authorization` header. | all: `api://igm-pilot-agents/.default` |
| `KILL_SWITCH_REFRESH_SECONDS` | `5` | How long a read state is reused; bounds how long a replica keeps serving after a kill. | — (default) |
| `KILL_SWITCH_MAX_STALE_SECONDS` | `60` | How long the last good state is used while reads fail; after that, or if it was never read, fail closed. | — (default) |
| `KILL_SWITCH_FAIL_MODE` | `closed` | `open` keeps serving (last good state, or nothing killed) when the state cannot be read; any other value fails closed with a synthetic global kill. | — (default) |
| `AGENT_ROLE` | empty | This process's kill switch agent ID (`this_agent()`), also `enforcing_agent` in kill switch events. | `supervisor`, `hr`, `research`, `mcp` (also in `docker-compose.yml`) |

[`../.env.example`](../.env.example) lists these variables with values matching the deployment
(`gpt-5-mini`, `text-embedding-3-small`, `STORAGE_DOCS_ENDPOINT`, ...); its kill switch values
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
pip install -r backend/ingestion/requirements.txt
```

Copy `.env.example` to `.env` and fill it in. Leave `AZURE_TENANT_ID` empty for local dev mode,
and set `SERVICE_BUS_CONNECTION_STRING` (or the namespace with `az login`) if you want the bus
flow. `igm_shared` imports `igm_kill_switch`, so both packages must be installed (the kill switch
tests add `backend/kill_switch` to `sys.path` themselves).

The kill switch is off while `KILL_SWITCH_STATE_URL` is empty. To drill it locally, point every
service at one file and engage kills with the CLI (refresh 5 s by default):

```bash
export KILL_SWITCH_STATE_URL=file:///tmp/kill-switch.json
cd backend/kill_switch
python -m igm_kill_switch --file /tmp/kill-switch.json engage agent hr --reason drill
```

With an `https://` URL and no token scope, the request goes out without a token; APIM answers
401, the service never reads a state, and it fails closed at once (every governed call refused)
unless `KILL_SWITCH_FAIL_MODE=open`.

Run one service (from `backend/`, ports as in `docker-compose.yml`):

```bash
cd backend
uvicorn agents.supervisor.app:app --port 8100 --reload
uvicorn agents.specialist_research.app:app --port 8101 --reload
uvicorn agents.specialist_hr.app:app --port 8102 --reload
uvicorn mcp_server.app:app --port 8200 --reload
```

Or everything (plus the frontend) with Docker Compose from the repo root:

```bash
make up    # docker compose up --build
```

Compose builds each image from `./backend`, reads `.env`, and maps supervisor 8100, research 8101,
HR 8102, MCP 8200 (container port 8080). Specialists get `MCP_SERVER_URL=http://mcp:8080`, and
each service its `AGENT_ROLE` (`supervisor`, `hr`, `research`, `mcp`).
The frontend (port 5173) is built with its `VITE_*` values as build arguments and served by nginx,
which proxies `/supervisor/` to the supervisor container (see [../frontend/README.md](../frontend/README.md)).

The specialists only start working when their `AgentWorker` can reach Service Bus. Real LLM calls
need a reachable APIM (`APIM_BASE_URL`) and a token with the `Agent` app role (without a tenant,
`AoaiClient(managed_identity=True)` sends none, so APIM rejects it). The MCP data tools call
`SEARCH_ENDPOINT`, `KEY_VAULT_URL` and `STORAGE_DOCS_ENDPOINT` directly with
`DefaultAzureCredential`, which needs the matching data roles; `web_search` needs `FOUNDRY_PROJECT_ENDPOINT`, `BING_CONNECTION_ID` and an identity (`DefaultAzureCredential`)
allowed to run agents in the Foundry project.

## Building and deploying images

The build context must be `backend/` (the Dockerfiles copy and install `shared/`, then
`kill_switch/`, then the service's requirements and code). Images: `python:3.11-slim`, port 8080.

Build in ACR (no local Docker needed), from the repository root. `make acr-build` builds all
four, plus the audit envelope curator image `audit/turn-curator` (built from
`backend/audit_envelope/curator`, not `backend/`), tagged `latest` and the git short SHA;
`make rollout` then rolls all four container apps (and the curator job
`caj-igmpilot-turn-curator`) to `latest` with a fresh revision suffix, and `make min-replicas`
sets the specialists to 1 replica (see [Message bus](#message-bus-service-bus)). One image by
hand:

```bash
az acr build \
  --registry crigmpilot \
  --image "agents/supervisor:latest" \
  --file backend/agents/supervisor/Dockerfile \
  backend/
```

| Image | Dockerfile | Container App |
| --- | --- | --- |
| `agents/supervisor` | `backend/agents/supervisor/Dockerfile` | `ca-igmpilot-supervisor` |
| `agents/hr` | `backend/agents/specialist_hr/Dockerfile` | `ca-igmpilot-hr` |
| `agents/research` | `backend/agents/specialist_research/Dockerfile` | `ca-igmpilot-research` |
| `mcp-server` | `backend/mcp_server/Dockerfile` | `ca-igmpilot-mcp` |

- `--file` is resolved from the **current directory**, not from the build context.
- In zsh, write the image as `"${name}:latest"`: an unbraced `"$1:latest"` applies the `:l`
  modifier and pushes to a repository ending in `atest`.
- A change to `shared/` or `kill_switch/` needs **all four** images rebuilt.
- `make images` builds the same repository names locally with `--platform linux/amd64` (what
  Container Apps runs, also on Apple Silicon); `make push` pushes them.

Roll out after the build finishes. The tag stays `latest`, so force a new revision with a unique
suffix; it pulls whatever `latest` points to at that moment:

```bash
az containerapp update \
  -n ca-igmpilot-supervisor \
  -g rg-igm-architecture-design \
  --image "crigmpilot.azurecr.io/agents/supervisor:latest" \
  --revision-suffix "rel$(date +%m%d%H%M)"
```

Check the build time first (`az acr repository show --name crigmpilot --image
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
./scripts/test.sh phase2    # unit tests (shared library)
./scripts/test.sh phase3    # integration tests (mocked Azure) and ingestion group mapping
./scripts/test.sh phase4    # FastAPI app tests
./scripts/test.sh phase7    # kill switch (all of tests/kill_switch, check 7.1)
./scripts/test.sh phase8    # audit envelope: 8.3 curator + schema, 8.4 turn context (plus live checks)
```

`tests/conftest.py` sets `OTEL_SDK_DISABLED=true` (instrumenting several apps in one process
deadlocks), resets module caches (rate limiter bucket, JWKS) before each test, and provides
`clean_env` (empty tenant = dev mode, `APIM_BASE_URL=http://test-apim:9000`, no Service Bus) and
`mock_httpx_client`. [`tests/sb_mocks.py`](tests/sb_mocks.py) builds Service Bus mocks shaped like
the real SDK: synchronous `get_subscription_receiver`, session locked by `__aenter__`, ID on
`receiver.session.session_id`, `OperationTimeoutError` when no session is available. Use them
instead of `AsyncMock`-ing the client (an awaitable mock once hid a production `TypeError`).
[`tests/kill_switch/conftest.py`](tests/kill_switch/conftest.py) clears every `KILL_SWITCH_*`
variable and `AGENT_ROLE` and the cached `get_kill_switch()` before each test, and provides
`state_file` (a `file://` state re-read on every check) and `kill(...)` to engage kills in it.
[`tests/audit_envelope/conftest.py`](tests/audit_envelope/conftest.py) puts the curator on
`sys.path`.

Top level (`tests/`, 269):

| File | Tests | `test.sh` | Covers |
| --- | --- | --- | --- |
| `test_config.py` | 15 | 2.1 | Defaults, env overrides, settings cache. |
| `test_message_bus.py` | 10 | 2.2 | `TaskMessage` construction and (de)serialization. |
| `test_auth.py` | 12 | 2.3 | `CallerContext`, dev-mode validation, JWKS failure, audience (URI and client ID), groups overage. |
| `test_rate_limiter.py` | 14 | 2.4 | Token bucket, `X-User-Id` vs IP keys, 429. |
| `test_content_safety.py` | 13 | 2.5 | Dev mode, severity thresholds, key vs managed identity, fail closed on 401/403. |
| `test_a2a.py` | 17 | 2.6 | A2A models and client. |
| `test_obo.py` | 15 | 2.7 | Federated assertion, client secret, fail closed, cache, MCP scope. |
| `test_telemetry.py` | 7 | 2.8 | Tracer provider, resource, trace/log/metric exporters. |
| `test_delegation.py` | 6 | 2.9 | Policy allow/deny, invalid policy. |
| `test_aoai_client.py` | 8 | 3.1 | Chat, embed, errors, managed identity mode, no subscription key header. |
| `test_mcp_client.py` | 9 | 3.2 | Tools, call tool, OBO, no user-token fallback. |
| `test_key_vault.py` | 6 | 3.3 | `KeyVaultClient`: credential token used, no token → no call, 404, no vault URL. |
| `test_message_bus_integration.py` | 17 | 3.4–3.7 | Publisher, `SessionConsumer` (session open/lock, `NEXT_AVAILABLE_SESSION`, lock renewer, errors logged, SDK generator body, invalid messages dead-lettered), worker, orchestrator, async credential. |
| `test_message_bus_security.py` | 20 | 3.8 | Trace propagation, worker token rules, delegation on both sides, no user token published, stale tasks, error logging, task metrics, task-token security events. |
| `test_task_token.py` | 10 | 3.9 | Seal/open, cross-target and tampering rejected, fail closed, dev mode. |
| `test_observability.py` | 20 | 3.10 | Redaction, security event fields, client IP, LLM metrics (incl. through `AoaiClient`), auth events, `validate_user_token` (app-only rejected, user accepted). |
| `test_ingestion.py` | 9 | 3.11 | `DOCUMENT_GROUP_IDS` parsing, group name → object ID (`public` kept, unmapped fails or is kept with `--allow-unmapped-groups`), sample manifest resolves. |
| `test_supervisor.py` | 5 | 4.1–4.2 | Health, aggregation (routing and aggregation use `managed_identity=True`), routing fallback, no results, aggregation failure. |
| `test_specialist_hr.py` | 4 | 4.3–4.4 | Health, answer, MCP error, empty search. |
| `test_specialist_research.py` | 4 | 4.5–4.6 | Health, answer, grounded answer with sources, empty results. |
| `test_mcp_server.py` | 31 | 4.7–4.9 | Health, tool list, each tool (direct service URLs with a bearer token, no APIM key), body groups ignored, moderation, `key_vault` secret policy (allow, deny, unlisted, any-user, list via the policy, list skips unreadable secrets, 403 → not found, default deny, invalid policy), `ai_search` ACL filter (one `search.in` literal, public only without groups, escaping), `storage_docs` (list requests metadata and filters by group, ACL checked before download, path URL-encoded, 403 HEAD is an error), `web_search` agent (create, reuse, replace stale, thread deleted on failure, not configured). |
| `test_agent_app.py` | 5 | 4.10 | Health, Agent Card, task, input/output moderation and their security events. |
| `test_gateway.py` | 12 | 4.11 | Gateway token rules, direct calls rejected, caller identity from the token. |

Kill switch ([`tests/kill_switch/`](tests/kill_switch), 128, `test.sh` 7.1):

| File | Tests | Covers |
| --- | --- | --- |
| `test_state.py` | 39 | `Kill` validation (scopes, targets, routes, wildcards), matching (global wins, exact and wildcard routes), engage/release transitions (version bump, replace, reason truncated, release all), base64 round trip (XML- and C#-safe), the 4096-character named value limit, bad documents. |
| `test_manifest.py` | 19 | Packaged manifest loads, schema file current, manifest matches the code (MCP tool names, delegation targets, default deployments), known targets accepted and unknown ones rejected, inconsistent manifests and unknown fields rejected. |
| `test_enforcer.py` | 16 | Disabled without URL, file state (missing file, kill, release), HTTP state (managed identity token, cache for the refresh interval, last good state while fresh, fail closed when stale, never read or invalid, `KILL_SWITCH_FAIL_MODE=open`, no retry within the interval), `kill_switch_state_changed` once per version, `kill_switch_blocked`, `enforce_http` 503, `this_agent`. |
| `test_controller.py` | 17 | File store (engage/release, unknown target, conflict), APIM named value store (ETag, conflict retried, long-running update), operator identity, verification (per-scope probes, 503 detection, waiting for a version), CLI (global needs confirmation, unknown target, release not engaged, verify). |
| `test_choke_points.py` | 15 | Every choke point: `/a2a/tasks` 503 (also mid-request), `AGENT_ROLE` over the card name, `AoaiClient` model/agent kills, `McpClient` route kill for one agent only, fan-out skips killed targets, worker refuses killed agent and route, MCP `/tools/call` 503 for a tool or agent `mcp`, `web_search` model kill. |
| `test_apim_policies.py` | 8 | APIM policy XML well formed, the fragment uses the named values Terraform creates and the documented variables, its scopes match Python, the named value encoding round-trips, the governance policy never includes the fragment. |
| `test_audit_envelope.py` | 14 | With the audit envelope: refused turns have outcome `killed` under the gateway's turn ID, `X-Turn-Id` on the 503, `kill_switch_*` events are security-category and stamped with the turn (also across Service Bus), other outcomes not mislabelled. |

Audit envelope ([`tests/audit_envelope/`](tests/audit_envelope), 35):

| File | Tests | `test.sh` | Covers |
| --- | --- | --- | --- |
| `test_curator.py` | 8 | 8.3 | Window ends one lag before now, query skips turns already stored, record parsing and curation stamp, oversized lists and text trimmed, dry run, upload, nothing to upload. |
| `test_schema_consistency.py` | 3 | 8.3 | Envelope columns identical in the KQL, the Terraform table, the JSON Schema and the curator. |
| `test_turn_context.py` | 24 | 8.4 | `valid_id`, turn IDs on spans and logs (and none outside a turn), the Service Bus hop, console format defaults, `start_turn` records, generated IDs, error outcome, joining a bound turn, `agent_app` using the gateway headers, `blocked_input`, `X-Turn-Id` on handler HTTP errors. |

Total: **432** (269 + 128 + 35). Lint and format: `ruff check backend` and
`ruff format --check backend` (phase 1).

## Troubleshooting

Start with the logs: `az containerapp logs show -n <app> -g rg-igm-architecture-design --tail 100`
(live, needs a running replica), or Log Analytics (`AppTraces`, `ContainerAppConsoleLogs_CL`).

| Symptom | Likely cause |
| --- | --- |
| Supervisor answers "I encountered an issue..." | Every specialist failed. The supervisor logs `Specialist <name> failed (...): <error>`. |
| `Timed out waiting for specialist response`, no `<sub>: received task` from the specialist | The specialist has 0 replicas (it pulls from Service Bus and has no queue scale rule; `terraform apply` resets `--min-replicas`), or its worker cannot open sessions (look for `could not open a Service Bus session`). |
| `Routing failed, defaulting to hr` / LLM 400 | Unsupported parameters for the model (for GPT-5: `max_tokens`, `temperature`). |
| 403 from APIM `/openai` | The token lacks the `Agent` app role (only agent identities, the GitHub deploy identity and `ingestion_user_ids` hold it; users sign in again after an assignment). |
| 401 `Invalid token: audience ...` | Token for the wrong API, or `API_AUDIENCE`/`API_CLIENT_ID` not set for v2 tokens. |
| 401 `Request must come through the API gateway` | Called the supervisor directly; go through APIM. |
| `Unauthorized: ...` replies, dead-lettered tasks | Task token could not be opened (`TASK_TOKEN_KEYS`, Key Vault role) or failed verification/delegation. See the `task_token_*` / `delegation_denied` events. |
| `Token exchange failed` | OBO: `AGENTS_APP_CLIENT_ID`, federated credential, or consent for `MCP_API_SCOPE`. |
| Research specialist error `Server error '500 ...' for url '.../tools/call'` | MCP `web_search` raised (`WebSearchError`): `FOUNDRY_PROJECT_ENDPOINT`/`BING_CONNECTION_ID` not set, the MCP identity lacks the Foundry agent runner role, or the agent run did not complete. See the MCP app's logs. |
| 500 with `Name or service not known` in `content_safety` | `CONTENT_SAFETY_ENDPOINT` does not resolve (needs the account's custom subdomain). |
| `SessionLockLostError` | A held session outlived its lock without renewal (fixed by `AutoLockRenewer`). |
| No data in Application Insights | `APP_INSIGHTS_CONNECTION_STRING` missing, or an old image; data takes a few minutes to appear. |
| 503 `{"error": "kill_switch", ...}` with `X-IGM-Kill-Switch: engaged` | A kill is engaged (APIM or the service). `make kill-switch-status` (or `python -m igm_kill_switch status`) lists them; the `kill_switch_blocked` event names the point and scope. |
| Everything refused, kill reason `Kill switch state unavailable (fail closed)`, no kill engaged | The service cannot read the state: `KILL_SWITCH_STATE_URL` wrong, APIM governance API returns 401/5xx (no `KILL_SWITCH_TOKEN_SCOPE`, or the identity has no app role on the agents app, e.g. MCP without `KillSwitch.Read`), or the named value is not valid. Look for `Kill switch state could not be read` in the console logs. |
| Specialist error `Disabled by kill switch (...)` | A fan-out (`fan_out`) or worker (`agent_worker`) kill, or a model/route kill raised inside the handler. |
| Research specialist error `Server error '500 ...'` while `gpt-4.1-mini` (or `WEB_SEARCH_AGENT_MODEL`) is killed | The `mcp.web_search` model check raises inside `/tools/call`, which returns 500, not 503 (see [Known gaps](#known-gaps)). The MCP logs have the `kill_switch_blocked` event. |
| A kill takes a few seconds to apply in the services | Expected: each replica re-reads the state every `KILL_SWITCH_REFRESH_SECONDS` (5 s). APIM applies it at once. |
| No `X-Turn-Id` on a response | The request was refused before the turn started (APIM 401/503, `require_gateway` / `validate_token` 401, rate limit 429). |
| Console lines show `[turn=- trace=...]` | The record was logged outside a turn (startup, the worker's session loop, `/healthz`), or the baggage was lost: check that the message's application properties include `baggage`. |

## Known gaps

- The rate limiter is in memory, per replica.
- The specialists' legacy HTTP `/a2a/tasks` handlers still do their own OBO and are not used by
  the bus flow.
- The specialists have no Service Bus scale rule, so they need at least one replica
  (`make min-replicas`; `terraform apply` resets it to 0).
- Kill switch, `mcp.web_search`: the model check raises `KillSwitchEngaged` inside the MCP
  `/tools/call` handler, which does not convert it, so the caller gets HTTP 500 rather than 503.
  The call is still refused before the Foundry agent runs.
- Kill switch, supervisor handler: `_route` and the aggregation call catch every exception,
  including `KillSwitchEngaged`. The entry check (and APIM `/supervisor/*`) covers only global and
  agent `supervisor`, so with a model kill (`gpt-5-mini`) routing falls back to `hr`, the HR
  specialist replies with the kill error, and the user gets the generic "I encountered an
  issue..." answer with HTTP 200, not a 503 (no model call is made). Likewise, a supervisor kill
  engaged while a request runs makes aggregation return the raw specialist answers; the next
  request is refused at entry and by APIM.
- Kill switch, specialists: a kill raised inside a bus handler is returned as `{"error": ...}`,
  so `agent.tasks` records `error`, not `killed` (only the `agent_worker` check records
  `killed`). The `kill_switch_blocked` event is logged either way.
- Kill switch, turn outcome: kills that only remove targets (fan-out) or are caught inside the
  supervisor leave the turn's outcome `completed`; the `kill_switch_blocked` events carry the turn
  ID, so the envelope still shows them.
- The MCP server sees only the user's token, so it enforces routes as `*:<tool>`; agent-specific
  routes (`hr:ai_search`) are enforced only in the calling agent's `McpClient`.
