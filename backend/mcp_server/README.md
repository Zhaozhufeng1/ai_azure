# MCP Server

An MCP-style tool server (FastAPI) that gives the specialist agents governed access to data. It
exposes four tools, authenticates every call with the user's MCP token, trims search and
document results to the user's Entra groups, moderates tool arguments, and calls AI Search,
Key Vault and Storage as the MCP app's managed identity (no keys, narrowly scoped roles). Web
search runs an Azure AI Foundry agent (Grounding with Bing Search) as that identity. Every tool
call is subject to the [kill switch](../kill_switch/README.md) (agent `mcp`, the tool, and the web
search model), and its spans and logs carry the conversation turn's IDs
([audit envelope](../audit_envelope/README.md)).

APIM is on both sides in Azure:

- **Inbound**: the specialists call MCP through the APIM facade `/mcp` (`MCP_SERVER_URL` on the
  agents is `{APIM gateway}/mcp`). APIM checks the kill switch (global, route `*:mcp`), validates
  the token for the MCP API (audience `api://stss-pilot-mcp` or the MCP app's client ID, v1 or v2
  issuer), admits it only if its `azp`/`appid` is the agents app (the OBO client the user's MCP
  token is issued to; anything else → 403), and forwards it unchanged. MCP then validates the
  token itself (see the pipeline below).
- **Outbound**: every HTTP call MCP makes goes through an APIM facade with the MCP identity's own
  token, forwarded unchanged: `{gw}/search` (AI Search), `{gw}/blob` (HR documents),
  `{gw}/keyvault` (secrets), `{gw}/content-safety` (moderation), `{gw}/foundry` (web search
  agent). Each facade admits only its listed callers' client IDs (the MCP identity among them;
  `infra/apim_outbound.tf` `outbound_apis` also lists the agents on `/keyvault` and
  `/content-safety`, and other platform identities on `/search` and `/blob`), checks the kill
  switch for the calling identity (agent `mcp`), and the backend still authorizes the MCP
  identity's roles.
  Only Entra token requests, telemetry and the Bing search the Foundry agent runs bypass APIM.

Deployed as the Container App `ca-stsspilot-mcp` with **external ingress**: the Consumption APIM
is not VNet-integrated, so it needs a public endpoint. The direct URL accepts the same tokens
(MCP validates every call), but the specialists use APIM. Facades: `infra/apim_outbound.tf`,
policy `infra/modules/apim/policies/passthrough.xml`. Shared code comes from
[`stss_shared`](../README.md#shared-library-stss_shared) and
[`stss_kill_switch`](../kill_switch/README.md).

Where it sits (context):

```
Chatbot -> Front Door -> APIM /supervisor -> supervisor (POST, then its Service Bus inbox)
                                                 |  Service Bus
                                                 v
                                          hr / research  (McpClient)
                                                 |
                                                 v
                                          APIM /mcp  (the agents app's OBO token only)
                                                 |
                                                 v
                                          MCP server  ca-stsspilot-mcp  (app.py)
                                                 |  MCP managed identity
      +--------------+-------------+-------------+--------------+
      v              v             v             v              v
  {gw}/search    {gw}/blob    {gw}/keyvault  {gw}/foundry   {gw}/content-safety
  AI Search      Blob         Key Vault      Foundry agent  Content Safety
  hr-docs index  hr-docs      policy secrets -> Bing        (tool arguments)
                              + term list
```

Inside the server (modules):

```
app.py   /healthz  /tools  /tools/call
  |  stss_shared.auth.validate_user_token   stss_shared.rate_limiter.check_rate_limit
  |  stss_kill_switch.enforce_http          stss_shared.content_safety.moderate_text
  +-- tools/ai_search.py     _acl_filter -> OData on group_ids
  +-- tools/storage_docs.py  _is_authorized -> blob metadata group_ids
  +-- tools/key_vault.py     KEY_VAULT_SECRET_POLICY (secret -> groups)
  +-- tools/web_search.py    outbound_check.py (reads its term list via key_vault helpers)
                             -> stss_kill_switch.enforce -> azure-ai-agents AgentsClient
```

Request flow (`POST /tools/call`):

```
Specialist (hr / research)
  McpClient.call_tool(name, args)       [KS] mcp_client: agent <caller>, route <caller>:<tool>
  POST {gw}/mcp/tools/call  Bearer <user's MCP token>, traceparent, baggage (turn IDs)
     |
     v
APIM /mcp  [KS] global, route *:mcp                              -> 503
  validate-jwt (MCP audience), azp/appid = agents app             -> 401 / 403
  token forwarded unchanged
     |
     v
MCP server  POST /tools/call
  validate_user_token (aud api://stss-pilot-mcp, delegated)       -> 401
  check_rate_limit                                               -> 429
  [KS] mcp.tools_call: global, agent mcp, route *:<tool>         -> 503
  moderate_text(arguments)                                       -> 200 {"error": ...}
  span tool_<name>, groups from the token
     |
     |   every call below goes through an APIM facade ({gw}/search, /blob, /keyvault,
     |   /foundry; moderation {gw}/content-safety) with the MCP identity's token, forwarded
     |   unchanged; APIM: [KS] global, route *:<facade>, agent mcp; caller list -> 403
     +-- ai_search ----> AI Search    /indexes/hr-docs/docs/search   (MCP identity, ACL filter)
     +-- storage_docs -> Blob Storage /hr-docs/...                   (MCP identity, ACL metadata)
     +-- key_vault ----> Key Vault    /secrets/<name>                (MCP identity, secret policy)
     +-- web_search ---> outbound_check (terms from Key Vault, PII, amounts) -> 200 {"blocked"}
                         [KS] mcp.web_search: model WEB_SEARCH_AGENT_MODEL
                         Foundry Agents API: agent stss-pilot-web-search + Bing grounding
                         (MCP identity; thread deleted after each search)

Kill switch state, re-read at most every 5 s when a check needs it:
  GET {APIM}/governance/kill-switch  Bearer <MCP identity token for api://stss-pilot-agents,
  KillSwitch.Read role>; unreadable for 60 s, or never read -> fail closed (everything 503)
```

## Files

| File | Purpose |
| --- | --- |
| [`app.py`](app.py) | FastAPI app: endpoints, auth, rate limiting, kill switch (`mcp.tools_call`), moderation, tool dispatch, telemetry. |
| [`tools/ai_search.py`](tools/ai_search.py) | `ai_search` tool (HR index, ACL filter). |
| [`tools/web_search.py`](tools/web_search.py) | `web_search` tool (Azure AI Foundry agent with Grounding with Bing Search; kill switch model check `mcp.web_search`). |
| [`tools/outbound_check.py`](tools/outbound_check.py) | Outbound check on every `web_search` query before it leaves the tenant: restricted terms (Key Vault secret `OUTBOUND_TERMS_SECRET`), personal data, amounts. |
| [`tools/key_vault.py`](tools/key_vault.py) | `key_vault` tool (secrets named in `KEY_VAULT_SECRET_POLICY`, from `KEY_VAULT_URL`). |
| [`tools/storage_docs.py`](tools/storage_docs.py) | `storage_docs` tool (HR documents in Blob Storage, ACL from blob metadata). |
| [`Dockerfile`](Dockerfile) | `python:3.11-slim`; installs `shared/`, then `kill_switch/`, then `requirements.txt`; copies the code to `/app/mcp_server`; runs `uvicorn mcp_server.app:app --host 0.0.0.0 --port 8080`. Build context `backend/`. |
| [`requirements.txt`](requirements.txt) | Web stack plus `azure-ai-agents` and `aiohttp` (`web_search`, async client and `azure.identity.aio`); the other tools use plain `httpx`. |

## Endpoints

| Method and path | Auth | Description |
| --- | --- | --- |
| `GET /healthz` | none | `{"status": "ok"}` (no kill switch check). |
| `GET /tools` | none | Tool discovery: `{"tools": [<schema>, ...]}` with `name`, `description`, `inputSchema` (JSON Schema) for all four tools (no kill switch check). |
| `POST /tools/call` | Bearer MCP **user** token (`scp` required) | Body `{"name": "<tool>", "arguments": {...}, "caller_groups": []}`. Returns the tool's JSON result, or `{"error": "..."}`. Unknown tool → `{"error": "unknown tool: <name>"}`. Killed → 503. |

`caller_groups` in the body is accepted for compatibility and **ignored**: groups come only from
the validated token.

### `POST /tools/call` pipeline

1. `validate_user_token` (`stss_shared.auth`): signature, issuer, and audience in
   `{API_AUDIENCE, API_CLIENT_ID}`, which for MCP are `api://stss-pilot-mcp` and the MCP app's
   client ID. A missing or invalid token → 401 and a `token_rejected` security event. A valid
   app-only token (no `scp`) → 401 and an `app_token_as_user` event. (APIM `/mcp` has already
   checked the audience and the client; MCP checks again, so a call to the public endpoint that
   skips APIM needs the same token.)
2. `check_rate_limit`: per-caller token bucket (`RATE_LIMIT_PER_MINUTE`, `RATE_LIMIT_BURST`),
   keyed on `X-User-Id` if present, else the peer address (`request.client.host`). Neither
   `McpClient` nor APIM `/mcp` sends `X-User-Id`, so the bucket is per peer address, not per user;
   over the limit → 429 and a `rate_limited` event.
3. Kill switch `enforce_http("mcp.tools_call", agent=this_agent("mcp"), route="*:<name>")`: a
   global kill, a kill of agent `mcp` (`AGENT_ROLE=mcp`), or a route kill whose target is the tool
   and whose source is `*` (e.g. `*:web_search`) → HTTP 503 and a `kill_switch_blocked` event,
   before moderation or any backend call. A route kill for one agent (`hr:ai_search`) does not
   match here: the server only sees the user's token, so that route is enforced in the caller's
   `McpClient`. See [Kill switch](#kill-switch).
4. `moderate_text(str(arguments))` (Azure AI Content Safety). Blocked → a `content_blocked`
   security event (`direction=tool_input`, `tool`, `categories`, `severity`, redacted
   `text_redacted`) and the response `{"error": "<reason>"}` (HTTP 200).
5. Span attributes (`agent.type=mcp`, `tool.name`, `caller.oid`, `caller.groups`), a span
   `tool_<name>`, then the tool runs with the token's `groups` (`key_vault` also gets the
   caller's `oid` for its security events). A tool that raises (an HTTP error from the service,
   `WebSearchError`, `KillSwitchEngaged` from `web_search`) is not caught: the response is
   HTTP 500.

## Tools

`ai_search`, `key_vault` and `storage_docs` call their configured endpoint with
`Authorization: Bearer <MCP managed identity token>` (`stss_shared.azure_auth.azure_token(scope)`,
`DefaultAzureCredential`). In Azure that endpoint is the APIM facade, which forwards the token
unchanged; locally it can be the service itself (same REST paths). There is no
`Ocp-Apim-Subscription-Key`, and the MCP server does not use `APIM_BASE_URL`. Terraform (identity
module) scopes the identity's roles to what each tool reads, so even a buggy tool cannot read
more:

| Tool | Endpoint in Azure | Scope (token audience) | Role, and where |
| --- | --- | --- | --- |
| `ai_search` | `SEARCH_ENDPOINT` = `{gw}/search` | `https://search.azure.com/.default` | Search Index Data Reader on the `hr-docs` index only |
| `storage_docs` | `STORAGE_DOCS_ENDPOINT` = `{gw}/blob` | `https://storage.azure.com/.default` | Storage Blob Data Reader on the `hr-docs` container only |
| `key_vault` | `KEY_VAULT_URL` = `{gw}/keyvault` | `https://vault.azure.net/.default` | Key Vault Secrets User on each secret named in `KEY_VAULT_SECRET_POLICY` (none by default), plus the `OUTBOUND_TERMS_SECRET` secret if set (read by `web_search`'s outbound check); no vault-wide access |

The facade admits the token only for that audience and only from the MCP identity (403
otherwise); the docs account accepts Entra tokens only (shared key access, and so account-key SAS, is
disabled).

The tools still apply the caller's ACLs (`group_ids`, `KEY_VAULT_SECRET_POLICY`) on top.

### `ai_search`

- **Arguments:** `query` (string, required), `top` (integer, default 5).
- **Call:** `POST {SEARCH_ENDPOINT}/indexes/{SEARCH_INDEX_NAME}/docs/search?api-version=2024-07-01`
  with `{"search", "top", "queryType": "simple", "select": "id,title,content,group_ids", "filter"}`.
- **ACL filter** on the index's `group_ids` field:
  - caller has groups → `group_ids/any(g: search.in(g, '<group1>,<group2>,...,public'))`;
  - caller has no groups → `group_ids/any(g: g eq 'public')`;
  - `search.in` takes one comma-separated literal, so a group ID containing a comma is dropped and
    quotes are doubled (OData escaping).
- **Result:** `{"results": [{"id", "title", "content", "score", "group_ids"}]}`. `group_ids` is
  the document's ACL: the supervisor labels answers built from it (`stss_shared.labels`), so
  restricted content is not reused where it must not go.
- The index is built by [`../ingestion_local`](../ingestion_local/README.md); a missing index makes AI Search
  return 404, the tool raises, and the call fails with HTTP 500.

### `web_search`

- **Arguments:** `query` (required), `count` (default 5).
- **Why an agent:** the Bing Search v7 API was retired in August 2025. Its replacement, Grounding
  with Bing Search, is a tool of an Azure AI Foundry agent: the agent searches Bing and answers with
  URL citations. There is no direct REST search API.
- **Call:** Foundry Agents API at `FOUNDRY_PROJECT_ENDPOINT` (`azure-ai-agents`, async), which in
  Azure is the project endpoint rewritten onto the APIM facade
  (`{gw}/foundry/api/projects/<project>`; audience `https://ai.azure.com`), as the MCP managed
  identity (the process-wide `stss_shared.azure_auth.async_credential()`, so the token cache is
  shared across searches; no key). The identity
  has a custom role limited to agents/threads/runs/messages plus reading connections and
  deployments (no keys or connection secrets).
- **Agent:** `stss-pilot-web-search`, created on first use with a `BingGroundingTool`
  (`BING_CONNECTION_ID`, 5 results) on `WEB_SEARCH_AGENT_MODEL`, then reused by name. An agent whose
  model or connection no longer matches the settings is deleted and recreated.
- **Per search:** one thread + run (`create_thread_and_process_run`); the assistant's reply text and
  its URL citations are returned; the thread is **deleted** afterwards (also on failure), so user
  queries are not kept in the project. A run that does not complete raises `WebSearchError`
  (HTTP 500).
- **Result:** `{"answer": "<grounded answer>", "sources": [{"name", "url"}]}`. `count` is accepted
  but the result count is fixed in the agent's tool definition.
- **Not configured** (`FOUNDRY_PROJECT_ENDPOINT` or `BING_CONNECTION_ID` empty): raises
  `WebSearchError` (HTTP 500).
- **Kill switch:** after the configuration check, `enforce("mcp.web_search",
  model=WEB_SEARCH_AGENT_MODEL)` raises `KillSwitchEngaged` for a kill of that model
  (`gpt-4.1-mini` in the manifest; a global kill was already refused with 503 in step 3) before
  any Foundry client is created, and logs
  `kill_switch_blocked`. `/tools/call` does not convert it, so the caller gets HTTP 500, not 503.
  To stop web search for everyone with a 503, kill the route `*:web_search` instead.
- No ACL: public information. Queries leave Azure for Bing under the Grounding with Bing Search
  terms.
- **Outbound check** (`outbound_check.check`, before the kill switch and any Foundry client;
  plan layer L4): the query is blocked if it holds a term from the restricted-term list (whole
  words, any case; a JSON list of strings in the Key Vault secret `OUTBOUND_TERMS_SECRET`, owned by
  HR, cached 5 minutes; no secret configured = no list, 404 = empty), an email address, a phone
  number, a US SSN, an IBAN, or an amount of 1,000 or more (`$85,000`, `120000 EUR`, `95k USD`).
  Blocked → `{"error": "The research assistant couldn't search for this. Try rephrasing without
  internal details.", "blocked": true}`, nothing sent, and a `outbound_blocked` security event
  with the rule and the query length (never the query). The list unreadable with nothing cached →
  every query blocked (rule `unavailable`); with a cached list → that list. No user override.

### `key_vault`

- **Arguments:** `action` (`get_secret` | `list_secrets`, required), `secret_name` (required for
  `get_secret`).
- **Call:** `GET {KEY_VAULT_URL}/secrets/{secret_name}?api-version=7.4` (name URL-encoded;
  `{gw}/keyvault` in Azure). The
  vault itself is never listed. `KEY_VAULT_URL` unset → `{"error": "KEY_VAULT_URL not configured"}`.
- **Per-caller policy (`KEY_VAULT_SECRET_POLICY`):** a JSON map of secret name → Entra group
  object IDs allowed to read it, e.g. `{"hr-api-key": ["<group-oid>"], "public-banner": []}`.
  Secrets not in the map are denied; an empty list allows any authenticated user. The default
  (`{}`) denies everything. Groups come from the verified token, never the request body. An
  invalid policy fails closed (`{"error": "Invalid KEY_VAULT_SECRET_POLICY: ..."}`).
- **Results:**
  - `list_secrets` → `{"secrets": [{"name", "enabled"}]}`: the policy's secrets this caller may
    read, each fetched with a `GET`; one the vault answers with 403 or 404 (not granted, or
    missing) is skipped.
  - `get_secret` → `{"secret_name", "value", "note"}`. A denied, missing (404) or not granted
    (403, from Key Vault or the APIM facade) secret returns the same `{"error": "Secret '...' not found or not accessible."}`, so
    names are not revealed;
    a denial also emits a `secret_access_denied` security event (Sentinel rule "STSS: Repeated
    Key Vault secret access denials").
  - Missing `secret_name` or unknown action → `{"error": ...}`.
- **Service-level control:** the MCP managed identity holds Key Vault Secrets User only on the
  secrets named in the policy, so it cannot read an unlisted secret even if the policy check had a
  bug.
- Set the policy with the Terraform variable `key_vault_secret_policy` (root), which becomes the
  MCP app's `KEY_VAULT_SECRET_POLICY` and the list of per-secret role assignments. A secret must
  exist before it is added to the policy.

### `storage_docs`

- **Arguments:** `action` (`list_documents` | `get_document`, required), `document_path`
  (required for `get_document`). Requires `STORAGE_DOCS_ENDPOINT` to be set, else
  `{"error": "STORAGE_DOCS_ENDPOINT not configured"}`.
- **Container:** `hr-docs` (fixed), uploaded by ingestion with blob metadata `document_id`,
  `title` (percent-encoded, since metadata is ASCII-only HTTP headers; the tool decodes it) and
  `group_ids` (comma-separated Entra group object IDs or `public`).
- **ACL** (`_is_authorized`): a blob without `group_ids` is denied; `public` is readable by all;
  otherwise the caller needs a group in common with the blob.
- Every request sends `x-ms-version: 2023-11-03` (Entra auth to Blob Storage needs 2017-11-09 or
  later).
- `list_documents`: `GET {STORAGE_DOCS_ENDPOINT}/hr-docs?restype=container&comp=list&include=metadata`,
  parses the XML and returns only authorized blobs: `{"documents": [{"name", "title",
  "document_id", "group_ids"}]}`. (`include=metadata` is required: without it the listing has no
  `group_ids`, and every blob was denied.)
- `get_document`: `HEAD {STORAGE_DOCS_ENDPOINT}/hr-docs/<document_path>` (path URL-encoded) for the
  metadata (`x-ms-meta-*`); 404 → not found; any other error such as 403 (role missing) raises
  (HTTP 500) rather than reading as "no ACL"; unauthorized → `{"error": "Access denied: ..."}`,
  else `GET` the content: `{"document_path", "title", "document_id", "content", "group_ids"}`.

## Kill switch

The MCP server is agent `mcp` in the kill switch manifest (sensitivity tier Restricted). It
enforces two points ([enforcement points](../kill_switch/README.md#enforcement-points)):

| Point | Where | Matches | Result |
| --- | --- | --- | --- |
| `mcp.tools_call` | `POST /tools/call`, after token and rate limit checks | global; agent `mcp`; route `*:<tool>` (route kills whose source is `*`, e.g. `*:web_search`) | HTTP 503 `{"error": "kill_switch", "message": "This assistant is temporarily disabled. Please try again later.", "incident_id": "..."}`, headers `Retry-After: 300`, `X-STSS-Kill-Switch: engaged` |
| `mcp.web_search` | `web_search.run` | model `WEB_SEARCH_AGENT_MODEL` | `KillSwitchEngaged`, HTTP 500 |

Every refusal logs the security event `kill_switch_blocked` (`enforcement_point`,
`enforcing_agent=mcp`, `scope`, `target`, `incident_id`, `kill_reason`, `caller_oid`).

APIM applies the same state on MCP's way in and out (kill switch fragment in `passthrough.xml`):
on `/mcp`, a global kill or the route `*:mcp` → 503 before the request reaches MCP (the calling
client there is the agents app, not an agent identity, so no agent kill matches); on the outbound
facades, a global kill, the route `*:<facade>` (e.g. `*:search`), or a kill of agent `mcp`
(APIM maps the MCP identity's client ID to `mcp`) → 503 on that backend call; the tools raise on
it, so `/tools/call` answers 500 (`list_secrets` skips the secret instead).

Route kills for one agent (`hr:ai_search`, `research:web_search`) are checked by that agent's
`McpClient` before the request is sent; the specialist then replies to the supervisor with
`Disabled by kill switch (...)`. When MCP answers 503, the specialist's `httpx` call raises and
the specialist replies with that HTTP error.

**State.** The server reads the state like every service (`KILL_SWITCH_STATE_URL`, set by
Terraform to `{APIM gateway}/governance/kill-switch`), with a managed identity token for
`KILL_SWITCH_TOKEN_SCOPE` (`api://stss-pilot-agents/.default`). APIM's platform access gate on
the governance API admits an app token only with an app role, so the MCP identity holds the
`KillSwitch.Read` app role (Terraform `modules/identity`), which only lets it read the state:
APIM `/openai` still answers 403 (no `Agent` role). The state is cached for `KILL_SWITCH_REFRESH_SECONDS` (5 s). If it cannot be read,
the last good copy is used for up to `KILL_SWITCH_MAX_STALE_SECONDS` (60 s); after that, or if it
was never read, the server **fails closed** (a synthetic global kill: every `/tools/call` → 503
with reason `Kill switch state unavailable (fail closed)`), unless `KILL_SWITCH_FAIL_MODE=open`.
Each new state version it reads logs `kill_switch_state_changed`. With `KILL_SWITCH_STATE_URL`
empty (local dev) nothing is ever killed.

## Access control

- **Token:** the MCP accepts only tokens for its own API (`api://stss-pilot-mcp`). They are created
  by one OBO exchange of the user's token by the supervisor when it accepts the request (sealed
  into the inbox task, then re-sealed per specialist task and unsealed by the specialist). The
  specialists have no HTTP endpoint of their own, so there is no other source. The token still
  identifies the user (`oid`, `groups`); its `azp` is the agents app, which is what APIM `/mcp`
  admits.
- **Groups:** only from the token's `groups` claim. If the user has more than 200 groups (groups
  overage), `groups` is empty and only `public` documents are returned.
- **User tokens only:** `/tools/call` uses `validate_user_token`, which rejects a token without
  `scp` (app-only) with 401 and an `app_token_as_user` security event. Every legitimate caller (a
  specialist acting for a user) presents a delegated token.
- **Caller client:** APIM `/mcp` admits only tokens whose `azp`/`appid` is the agents app. MCP
  does not check `azp` itself, so a call to its public endpoint that bypasses APIM is limited
  only by MCP's own checks (token, rate limit, in-process kill switch, ACLs).

Demo of the document trimming with three users:
[`docs/demo-runbooks/KB-access-trimming-demo-runbook.md`](../../docs/demo-runbooks/KB-access-trimming-demo-runbook.md).

## Configuration

Set by Terraform (`infra/modules/container_apps`, MCP app):

| Variable | Purpose |
| --- | --- |
| `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` | Token validation; managed identity (Content Safety, AI Search, Key Vault, Storage, `web_search`). |
| `API_AUDIENCE`, `API_CLIENT_ID` | The MCP app's ID URI and client ID (accepted audiences). |
| `SEARCH_ENDPOINT`, `SEARCH_INDEX_NAME` | `{gw}/search` and the index (default `hr-docs`) for `ai_search`. |
| `FOUNDRY_PROJECT_ENDPOINT`, `BING_CONNECTION_ID`, `WEB_SEARCH_AGENT_MODEL` | Web search agent: the project endpoint rewritten to `{gw}/foundry/api/projects/<project>`, and the Terraform outputs of `modules/web_search`. |
| `KEY_VAULT_URL` | `{gw}/keyvault`, for the `key_vault` tool. |
| `KEY_VAULT_SECRET_POLICY` | Per-caller allow-list for the `key_vault` tool (default `{}` = deny all). |
| `OUTBOUND_TERMS_SECRET` | Key Vault secret with the restricted-term list for `web_search`'s outbound check (root variable `outbound_terms_secret`, default empty = no term list). |
| `STORAGE_DOCS_ENDPOINT` | `{gw}/blob`; enables `storage_docs`. |
| `CONTENT_SAFETY_ENDPOINT` | `{gw}/content-safety`: moderation (managed identity; empty disables moderation). |
| `APP_INSIGHTS_CONNECTION_STRING` | Telemetry export. |
| `AGENT_ROLE` | `mcp`: the kill switch agent ID (also the fallback when unset). |
| `KILL_SWITCH_STATE_URL` | `{APIM gateway}/governance/kill-switch` (empty = kill switch disabled). |
| `KILL_SWITCH_TOKEN_SCOPE` | `api://stss-pilot-agents/.default` (the MCP identity's `KillSwitch.Read` role). |

`{gw}` is the APIM gateway URL; the facade URLs are the Terraform output `outbound_api_urls`.
The MCP app gets no `APIM_BASE_URL`, `SERVICE_BUS_*` or `MCP_API_*` settings: it calls no LLM
through APIM `/openai` and does not use the bus.

Optional: `RATE_LIMIT_PER_MINUTE` (60), `RATE_LIMIT_BURST` (10), `CONTENT_SAFETY_KEY` (local dev),
`KILL_SWITCH_REFRESH_SECONDS` (5), `KILL_SWITCH_MAX_STALE_SECONDS` (60), `KILL_SWITCH_FAIL_MODE`
(`closed`).
Full list with defaults: [backend README](../README.md#configuration-environment-variables).

## Telemetry

Role name `stss-pilot.mcp-server` in Application Insights (`setup_telemetry("mcp-server",
agent_type="mcp")`). Traces for every request and outgoing call, a `tool_<name>` span with
`result.count` (length of a `results` list, so 0 for tools that return other keys), logs in
`AppTraces`, and the security events `token_rejected`, `app_token_as_user`, `rate_limited`,
`content_blocked`, `secret_access_denied`, `kill_switch_blocked` and `kill_switch_state_changed`
(see the [telemetry contract](../README.md#telemetry-contract)).

**Conversation turns.** The MCP server does not call `start_turn` and writes no
`turn_started` / `turn_completed` records; it joins the turn the supervisor started. The
specialist's HTTPX instrumentation sends `traceparent` and `baggage` (`stss.turn_id`,
`stss.conversation_id`) on `/tools/call` (APIM `/mcp` passes the headers through), and the FastAPI instrumentation makes that context
current for the request. So every MCP span gets `turn.id` / `conversation.id`
(`TurnSpanProcessor`), every log record and security event gets `turn_id`, `conversation_id` and
`trace_id` (`TurnLogFilter`), and console lines read `[turn=<id> trace=<id>]`. Calls without
baggage (for example a local `curl`) log `[turn=- ...]`.

## Run locally

From `backend/`, with the shared library and the kill switch package installed
(`pip install -e shared -e kill_switch`, or `make install` from the root):

```bash
pip install -r mcp_server/requirements.txt
uvicorn mcp_server.app:app --port 8200 --reload
```

The kill switch is disabled while `KILL_SWITCH_STATE_URL` is empty. For a drill, set it to a file
(`KILL_SWITCH_STATE_URL=file:///tmp/kill-switch.json`) and engage
`python -m stss_kill_switch --file /tmp/kill-switch.json engage route '*:ai_search' --reason drill`;
the next `/tools/call` for `ai_search` returns 503 within 5 s.

Without `AZURE_TENANT_ID`, tokens are decoded without verification (dev mode), so any JWT with a
`groups` claim works. The data tools call `SEARCH_ENDPOINT`, `KEY_VAULT_URL` and
`STORAGE_DOCS_ENDPOINT` with your `az login` identity, which needs the matching data roles (see
[Tools](#tools)). Point them at the services themselves: the APIM facades admit only the deployed
MCP identity. `web_search` needs
`FOUNDRY_PROJECT_ENDPOINT`, `BING_CONNECTION_ID` and an identity (`az login` locally) allowed to run
agents in the Foundry project.

```bash
curl -s localhost:8200/tools

curl -s -X POST localhost:8200/tools/call \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{"name": "ai_search", "arguments": {"query": "PTO policy", "top": 3}}'
```

## Build and deploy

The image needs `shared/` and `kill_switch/` from the build context, so a change to either also
needs this image rebuilt. `make acr-build` and `make rollout` build and roll all four images; by
hand, from the repository root:

```bash
az acr build \
  --registry crstsspilot \
  --image "mcp-server:latest" \
  --file backend/mcp_server/Dockerfile \
  backend/

az containerapp update \
  -n ca-stsspilot-mcp \
  -g rg-stss-architecture-design \
  --image "crstsspilot.azurecr.io/mcp-server:latest" \
  --revision-suffix "rel$(date +%m%d%H%M)"
```

## Tests

[`../tests/test_mcp_server.py`](../tests/test_mcp_server.py) (31 tests, `test.sh` 4.7–4.9):
health, tool list, each tool (`ai_search` and `key_vault` call the configured URL with a
bearer token, no subscription key), body `caller_groups` ignored, unknown tool, moderated input
rejected, the `key_vault` secret policy (`TestKeyVaultSecretPolicy`: allowed group reads,
other caller and unlisted secret denied without calling the vault, empty list = any user, list
built from the policy, list skips secrets the identity cannot read, 403 reads as not found,
default `{}` denies all, invalid policy fails closed), the `ai_search` ACL filter
(`TestAiSearchAclFilter`: one comma-separated `search.in` literal, public only without groups,
quotes escaped and IDs with commas dropped, filter sent to Search), `storage_docs`
(`TestStorageDocsTool`: list requests metadata and filters by group, ACL checked before download,
path URL-encoded, 403 on `HEAD` is an error, not an ACL denial) and the `web_search` agent
(`TestWebSearchTool`: created and returns a cited answer, matching agent reused, stale agent
replaced, thread deleted when the run fails, not configured). `validate_user_token` is tested in
`test_observability.py`.
`test_mcp_client.py` (9) covers the client the specialists use. The outbound check is tested in
[`../tests/test_short_term_context.py`](../tests/test_short_term_context.py) (`TestOutboundCheck`,
`TestOutboundFetch`, `TestWebSearchBlocked`: each rule, cached and unreadable term lists, a
blocked query never sent).
[`../tests/test_apim_outbound_policy.py`](../tests/test_apim_outbound_policy.py) (6) covers the
facade policy `passthrough.xml` used by `/mcp` and MCP's outbound facades: well-formed XML, the
backend audience with v1 and v2 issuers, only listed callers pass, the token is forwarded
unchanged, the kill switch runs before and after authentication, Terraform passes every template
variable.

Kill switch at MCP: `TestMcpServer` in
[`../tests/kill_switch/test_choke_points.py`](../tests/kill_switch/test_choke_points.py)
(4 tests, `test.sh` 7.1): `*:web_search` → 503 without running the tool, other tools still
served, agent `mcp` killed → 503, `web_search` model kill raises before the Foundry client is
created. `TestClients` there covers the `McpClient` route kill for one agent only.

```bash
cd backend
python -m pytest tests/test_mcp_server.py -v
python -m pytest tests/kill_switch/test_choke_points.py -k "McpServer or Clients" -v
```
