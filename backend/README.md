# Backend

Python services for the IGM Pilot multi-agent system: a **supervisor** agent that routes a user's
question to **specialist** agents over Azure Service Bus, an **MCP server** that gives the
specialists governed access to data (AI Search, web search, Key Vault, Blob Storage), and an
**ingestion** script that builds the HR search index. Everything shares one installable library,
`igm_shared`.

All services are FastAPI apps (Python 3.11+, `uvicorn`), deployed as Azure Container Apps, and call
Azure OpenAI only through the APIM gateway (`/openai`: Entra token with the `Agent` app role, no
subscription key). Everything else is called directly with managed identities and no keys: the MCP
server reads AI Search, Key Vault secrets and Blob Storage with narrowly scoped roles, and Service
Bus, Content Safety, task-token Key Vault keys and the web search Foundry agent are called directly
too.
Infrastructure is in [../infra](../infra/README.md); the test plan is in
[../test-plan.md](../test-plan.md).

## Contents

- [Layout](#layout)
- [Request flow](#request-flow)
- [Identity and tokens](#identity-and-tokens)
- [Shared library: `igm_shared`](#shared-library-igm_shared)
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
| [`kill_switch/`](kill_switch) | Agent / Route / Model / Global kill switch: enforcement package (`igm_kill_switch`), operator CLI, agent manifest. Tests in [`tests/kill_switch/`](tests/kill_switch) (Phase 7), Terraform in `infra/modules/kill_switch`. See [kill_switch/README.md](kill_switch/README.md). |
| [`ingestion/`](ingestion) | Creates the `hr-docs` AI Search index and uploads the sample HR corpus (and blobs). See [ingestion/README.md](ingestion/README.md). |
| [`tests/`](tests) | pytest suite (269 tests), run by [`../scripts/test.sh`](../scripts/test.sh) phases 2–4. |

Each agent and the MCP server has its own `Dockerfile` and `requirements.txt`. The requirements
files only repeat the web stack (`fastapi`, `uvicorn`, `httpx`, `pydantic`, `python-jose`,
`azure-identity`; MCP also `azure-ai-agents` and `aiohttp` for `web_search`, plus
`azure-search-documents`, `azure-storage-blob`); the rest of the dependency set comes from
`shared/pyproject.toml`:

`fastapi`, `uvicorn[standard]`, `httpx`, `pydantic`, `python-jose[cryptography]`, `cryptography`,
`azure-identity`, `azure-servicebus`, `opentelemetry-api`, `opentelemetry-sdk`,
`opentelemetry-instrumentation-fastapi`, `opentelemetry-instrumentation-httpx`,
`azure-monitor-opentelemetry-exporter`.

## Request flow

```
Browser (MSAL)                    Front Door + WAF     APIM                        Supervisor (ACA)
  token for api://igm-pilot-agents --> /supervisor/* --> validate-jwt, adds     --> require_gateway + validate_token
  POST /supervisor/a2a/tasks                              X-Gateway-Authorization   check_rate_limit (X-User-Id)
                                                          (APIM managed identity),  moderate_text(prompt)
                                                          X-User-Id (oid)           _route(): LLM (APIM /openai,
                                                                                      own managed identity, Agent
                                                                                      app role) picks hr / research
                                                                                    WorkflowOrchestrator.fan_out():
                                                                                      authorize_delegation (groups)
                                                                                      OBO -> MCP token
                                                                                      seal(MCP token, target)
                                                                                        (Key Vault wrapkey)
                                                                                      publish to topic agent-tasks
                                                                                        (session_id = request)
                                   Service Bus topic agent-tasks
                                     sub hr       (target = 'hr')
                                     sub research (target = 'research')
                                     sub supervisor-replies (message_type = 'reply')

Specialist (ACA, AgentWorker)                         MCP server (ACA, internal)
  accept next session on its subscription               validate_user_token (MCP audience, delegated)
  drop if older than TASK_MAX_AGE_SECONDS               check_rate_limit, moderate_text(arguments)
  open_sealed (Key Vault unwrapkey, own key)            ai_search / key_vault / storage_docs:
  verify_token(MCP aud, delegated)                        direct to AI Search / Key Vault / Storage
  authorize_delegation(groups from token)                 (MCP managed identity, scoped roles,
  handler: McpClient(MCP token).call_tool(...)  ------>   no APIM), ACL trimming by token groups
           hr: ai_search, research: web_search          web_search: Foundry agent (Grounding with
           AoaiClient(managed_identity=True).chat         Bing Search), MCP managed identity, no APIM
             (APIM /openai, Agent app role)
  publish reply (same session) ---------------------> supervisor collects replies (<= ~2 min)
                                                       LLM aggregates (APIM /openai, own
                                                         managed identity) -> moderate_text(answer)
                                                       -> response to the browser
```

Every hop is one OpenTelemetry trace: the `traceparent` travels in Service Bus message properties
and continues in the specialist.

## Identity and tokens

Identity always comes from a validated Entra token, never from request bodies or message fields.

| Token | Audience | Who uses it | Checked by |
| --- | --- | --- | --- |
| User token | `api://igm-pilot-agents` (v2 tokens: the agents app client ID) | Browser → APIM → supervisor. The agents app requires assignment, so only assigned users (the agent user groups' members) get one | APIM `validate-jwt`; `auth.validate_token` (signature, issuer `https://login.microsoftonline.com/<tenant>/v2.0`, audience in `{API_AUDIENCE, API_CLIENT_ID}`) |
| Gateway token | agents API, app-only, `Gateway` app role | APIM's managed identity, header `X-Gateway-Authorization` | `auth.require_gateway` (supervisor only, `REQUIRE_GATEWAY_TOKEN=true`) |
| MCP token | `api://igm-pilot-mcp` (scope `MCP_API_SCOPE`) | Supervisor obtains it by OBO; sealed into each task; specialists call MCP with it | `AgentWorker._authorize` (`verify_token(..., require_delegated=True)` against `{MCP_API_AUDIENCE, MCP_API_CLIENT_ID}`); MCP's `validate_user_token` (delegated only) |
| Agent managed identity | agents API, app-only, `Agent` app role | Supervisor (routing, aggregation) and specialists → APIM `/openai` (`AoaiClient(managed_identity=True)`) | APIM `/openai` policy (`Agent` role required; any other token, including a plain user token, gets 403) |
| Ingestion token | agents API, `Agent` app role | `ingest.py` → APIM `/openai` (embeddings): your `az login` token if you are in Terraform `ingestion_user_ids` (sign in again after the assignment), or the GitHub deploy identity in CI | APIM `/openai` policy, as above |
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
- **Local dev without `AZURE_TENANT_ID`**: tokens are decoded without signature checks, OBO is
  skipped (the user token is forwarded), and task tokens travel as `{"plain": token}`. With a
  tenant set, all of these are rejected.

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

- calls `setup_telemetry(service_name=card.name, APP_INSIGHTS_CONNECTION_STRING)`;
- `GET /healthz` → `{"status": "ok", "agent": <name>}`;
- `GET /.well-known/agent-card.json`;
- `POST /a2a/tasks` with dependencies `require_gateway`, `validate_token`, `check_rate_limit`:
  1. overwrite caller fields from the token;
  2. log the task with the **redacted** prompt (`event_category = conversation`, `prompt_redacted`);
  3. `moderate_text(prompt)`; blocked → `content_blocked` security event (`direction=input`,
     categories, severity, redacted text) and HTTP 400 `{"error": "content_safety", ...}`;
  4. run `handler(request, caller)`;
  5. `moderate_text(answer)`; blocked → `content_blocked` (`direction=output`) and a fixed
     "I'm unable to provide a response..." answer;
  6. log the redacted answer (`answer_redacted`) and return `A2ATaskResponse`.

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
- Every call records `llm.request.duration` (with `success`), and on success
  `llm.tokens.total|prompt|completion` from the response `usage`
  (`telemetry.record_llm_usage`), plus span attributes.

### `mcp_client`

`McpClient(base_url, bearer_token=None, target_agent=None)`: `list_tools()` (`GET /tools`) and
`call_tool(name, arguments, caller_groups=None)` (`POST /tools/call`). With `target_agent="mcp"`
it first exchanges the token by OBO (`MCP_API_SCOPE`); bus handlers pass the already-exchanged MCP
token and no `target_agent`. A failed exchange raises; it never forwards the user token.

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
| `MessageBusPublisher` | `async with` publisher for the topic; `publish(task)` sends JSON with `session_id`, `message_id = task_id`, `correlation_id = parent_task_id` (else `task_id`), application properties `target`/`source`/`message_type` + `traceparent`, TTL 5 minutes. |
| `SessionConsumer(subscription)` | `accept_session(session_id, max_wait_time=30)`, `accept_next_session(max_wait_time)`, `receive_messages` (dead-letters messages that are not valid task JSON), `complete_message`, `abandon_message`, `dead_letter_message`, `release_session`, `set_session_state`/`get_session_state`. Legacy alias `MessageBusConsumer`. |
| `message_text(sb_msg)` | Body of a received message as text. The SDK's `body` is a generator of byte chunks (`str()` of it is the generator's repr); `str` and `bytes` bodies are accepted too. |
| `WorkflowOrchestrator.fan_out(prompt, targets, caller_oid, caller_groups, bearer_token)` | Supervisor side: delegation, OBO, sealing, publish, collect replies. Returns `{"results": {target: content}, "errors": {target: error}, "session_id"}`; logs each error and records `agent.fanout.results`. |
| `AgentWorker(subscription, handler, poll_interval=30.0)` | Specialist background loop (started in the app's lifespan). |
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
  `service.name`, `service.namespace = igm-pilot` (Application Insights role name
  `igm-pilot.<service_name>`); console logging at INFO (`azure` and `httpx` loggers at WARNING);
  with a connection string, the Azure Monitor **trace, log and metric** exporters (logs through a
  `LoggingHandler` on the root logger, excluding the exporters' own loggers; metrics every 60 s);
  FastAPI and HTTPX auto-instrumentation. Skipped when `OTEL_SDK_DISABLED=true` (tests).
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
created once and run in a worker thread. Used by `AoaiClient(managed_identity=True)` and the MCP
`ai_search`, `key_vault` and `storage_docs` tools; Azure checks the identity's role assignments on
each call.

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
2. `WorkflowOrchestrator().fan_out(...)` with the user's token.
3. No results → "I encountered an issue while processing your request. Please try again later."
4. Otherwise the chat model synthesizes one answer from the specialist answers (and notes errors);
   if that call fails, the raw answers are returned.

Routing and aggregation call `/openai` with the supervisor's own managed identity
(`AoaiClient(managed_identity=True)`, `Agent` app role), never with the user's token.

Runs with `REQUIRE_GATEWAY_TOKEN=true` in Azure (its ingress is public for APIM Consumption).

### HR specialist ([`agents/specialist_hr/app.py`](agents/specialist_hr/app.py))

- **Bus handler** `handle_message_bus_task(task)` (run by `AgentWorker("hr", ...)` from the app
  lifespan): `McpClient(MCP_SERVER_URL, bearer_token=task.mcp_token).call_tool("ai_search",
  {"query": prompt, "top": 5})`, then `AoaiClient(managed_identity=True).chat` with the passages
  (system prompt: answer only from context). Returns `{"content": ...}` or `{"error": ...}`.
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

**Supervisor** (`WorkflowOrchestrator._fan_out`): new `session_id` per request → delegation check
per target (denied targets get `Not authorized: ...` and a `delegation_denied` event) → OBO to
MCP (failure: `Token exchange failed: ...` for all targets) → seal per target (failure:
`Token sealing failed: ...`) → publish one task per target with payload
`{"prompt", "mcp_token": <sealed>}` → `accept_session(session_id)` on `supervisor-replies`
(polls up to 120 s) → receive replies for up to 120 s → missing targets get
`Timed out waiting for specialist response`.

**Sessions** (`SessionConsumer._open_session`): `get_subscription_receiver(...)` is synchronous
and only builds the receiver; `await receiver.__aenter__()` opens it, which is what locks the
session. `accept_next_session` passes `session_id=NEXT_AVAILABLE_SESSION`. `max_wait_time` also
bounds connecting and authenticating, so it must not be tiny. `OperationTimeoutError` /
`SessionCannotBeLockedError` mean "no session" (quiet); any other error is logged as a warning.
Held sessions are kept alive by an `AutoLockRenewer` (300 s), since the supervisor's wait and a
specialist's LLM calls can exceed the 1-minute lock.

**Specialist** (`AgentWorker`): loop `accept_next_session(30 s)` → receive messages for up to
30 s → `_process` each → release the session. `_process`:

| Step | Outcome (`agent.tasks` metric) | Message | Reply |
| --- | --- | --- | --- |
| Older than `TASK_MAX_AGE_SECONDS` (enqueued time) | `expired` | completed (deleted) | `Task expired before processing` |
| `open_sealed` / `verify_token` / delegation fails | `unauthorized` | dead-lettered (`Unauthorized`), still sealed | `Unauthorized: ...` + security event `task_token_invalid` (ERROR) / `task_token_rejected` / `delegation_denied` |
| Handler returns `{"error": ...}` | `error` | completed | the error |
| Handler succeeds | `success` | completed | `{"content": ...}` |
| Handler raises | `crashed` | dead-lettered (exception text) | none (supervisor times out) |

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
| `agent.tasks` | counter | `agent`, `subscription`, `outcome` (`success`, `error`, `unauthorized`, `expired`, `crashed`) |
| `agent.task.duration` (ms) | histogram | same as `agent.tasks` |
| `agent.fanout.results` | counter | `agent`, `target`, `outcome` (`success`, `error`, `timeout`) |
| `security.events` | counter | `agent`, `event_type` |

**Logs** (`AppTraces`, extra fields in `Properties`):

- `event_category = conversation`: `task_id`, `caller_oid`, `prompt_redacted` or
  `answer_redacted`.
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

`claimed_caller_oid` is what the message body claims; it is untrusted.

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

Terraform also sets `AGENT_ROLE` on the agents; no Python code reads it.
[`../.env.example`](../.env.example) lists these variables with values matching the deployment
(`gpt-5-mini`, `text-embedding-3-small`, `STORAGE_DOCS_ENDPOINT`, ...).

## Local development

From the repository root, in a virtual environment (Python 3.11+):

```bash
make install
```

which runs:

```bash
pip install -e backend/shared
pip install -r backend/agents/{supervisor,specialist_hr,specialist_research}/requirements.txt
pip install -r backend/mcp_server/requirements.txt
pip install -r backend/ingestion/requirements.txt
```

Copy `.env.example` to `.env` and fill it in. Leave `AZURE_TENANT_ID` empty for local dev mode,
and set `SERVICE_BUS_CONNECTION_STRING` (or the namespace with `az login`) if you want the bus
flow.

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
HR 8102, MCP 8200 (container port 8080). Specialists get `MCP_SERVER_URL=http://mcp:8080`.
The frontend (port 5173) is built with its `VITE_*` values as build arguments and served by nginx,
which proxies `/supervisor/` to the supervisor container (see [../frontend/README.md](../frontend/README.md)).

The specialists only start working when their `AgentWorker` can reach Service Bus. Real LLM calls
need a reachable APIM (`APIM_BASE_URL`) and a token with the `Agent` app role (without a tenant,
`AoaiClient(managed_identity=True)` sends none, so APIM rejects it). The MCP data tools call
`SEARCH_ENDPOINT`, `KEY_VAULT_URL` and `STORAGE_DOCS_ENDPOINT` directly with
`DefaultAzureCredential`, which needs the matching data roles; `web_search` needs `FOUNDRY_PROJECT_ENDPOINT`, `BING_CONNECTION_ID` and an identity (`DefaultAzureCredential`)
allowed to run agents in the Foundry project.

## Building and deploying images

The build context must be `backend/` (the Dockerfiles copy `shared/` first, then the service).
Images: `python:3.11-slim`, port 8080.

Build in ACR (no local Docker needed), from the repository root. `make acr-build` builds all
four, tagged `latest` and the git short SHA; `make rollout` then rolls all four container apps to
`latest` with a fresh revision suffix, and `make min-replicas` sets the specialists to 1 replica
(see [Message bus](#message-bus-service-bus)). One image by hand:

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
- A change to `shared/` needs **all four** images rebuilt.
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
```

`tests/conftest.py` sets `OTEL_SDK_DISABLED=true` (instrumenting several apps in one process
deadlocks), resets module caches (rate limiter bucket, JWKS) before each test, and provides
`clean_env` (empty tenant = dev mode, `APIM_BASE_URL=http://test-apim:9000`, no Service Bus) and
`mock_httpx_client`. [`tests/sb_mocks.py`](tests/sb_mocks.py) builds Service Bus mocks shaped like
the real SDK: synchronous `get_subscription_receiver`, session locked by `__aenter__`, ID on
`receiver.session.session_id`, `OperationTimeoutError` when no session is available. Use them
instead of `AsyncMock`-ing the client (an awaitable mock once hid a production `TypeError`).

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

Total: **269**. Lint and format: `ruff check backend` and `ruff format --check backend` (phase 1).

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

## Known gaps

- The rate limiter is in memory, per replica.
- The specialists' legacy HTTP `/a2a/tasks` handlers still do their own OBO and are not used by
  the bus flow.
- The specialists have no Service Bus scale rule, so they need at least one replica
  (`make min-replicas`; `terraform apply` resets it to 0).
