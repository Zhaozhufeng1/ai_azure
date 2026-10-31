# MCP Server

An MCP-style tool server (FastAPI) that gives the specialist agents governed access to data. It
exposes four tools, authenticates every call with the user's MCP token, trims search and
document results to the user's Entra groups, moderates tool arguments, and sends AI Search,
Key Vault and Storage calls through APIM. Web search runs an Azure AI Foundry agent (Grounding with
Bing Search) directly, as the MCP app's managed identity.

Deployed as the Container App `ca-igmpilot-mcp` with **internal ingress only** (reachable from
the agents in the Container Apps environment, not from the internet). Shared code comes from
[`igm_shared`](../README.md#shared-library-igm_shared).

## Files

| File | Purpose |
| --- | --- |
| [`app.py`](app.py) | FastAPI app: endpoints, auth, rate limiting, moderation, tool dispatch, telemetry. |
| [`tools/ai_search.py`](tools/ai_search.py) | `ai_search` tool (HR index, ACL filter). |
| [`tools/web_search.py`](tools/web_search.py) | `web_search` tool (Azure AI Foundry agent with Grounding with Bing Search). |
| [`tools/key_vault.py`](tools/key_vault.py) | `key_vault` tool (secrets through APIM). |
| [`tools/storage_docs.py`](tools/storage_docs.py) | `storage_docs` tool (HR documents in Blob Storage, ACL from blob metadata). |
| [`Dockerfile`](Dockerfile) | `python:3.11-slim`; installs `shared/`, then `requirements.txt`; runs `uvicorn mcp_server.app:app --port 8080`. Build context `backend/`. |
| [`requirements.txt`](requirements.txt) | Web stack plus `azure-ai-agents` and `aiohttp` (`web_search`, async client and `azure.identity.aio`), `azure-search-documents`, `azure-storage-blob` (the other tools use plain `httpx`). |

## Endpoints

| Method and path | Auth | Description |
| --- | --- | --- |
| `GET /healthz` | none | `{"status": "ok"}` |
| `GET /tools` | none | Tool discovery: `{"tools": [<schema>, ...]}` with `name`, `description`, `inputSchema` (JSON Schema) for all four tools. |
| `POST /tools/call` | Bearer MCP **user** token (`scp` required) | Body `{"name": "<tool>", "arguments": {...}, "caller_groups": []}`. Returns the tool's JSON result, or `{"error": "..."}`. Unknown tool → `{"error": "unknown tool: <name>"}`. |

`caller_groups` in the body is accepted for compatibility and **ignored**: groups come only from
the validated token.

### `POST /tools/call` pipeline

1. `validate_user_token` (`igm_shared.auth`): signature, issuer, and audience in
   `{API_AUDIENCE, API_CLIENT_ID}`, which for MCP are `api://igm-pilot-mcp` and the MCP app's
   client ID. A missing or invalid token → 401 and a `token_rejected` security event. A valid
   app-only token (no `scp`) → 401 and an `app_token_as_user` event.
2. `check_rate_limit`: per-caller token bucket (`RATE_LIMIT_PER_MINUTE`, `RATE_LIMIT_BURST`);
   over the limit → 429 and a `rate_limited` event.
3. `moderate_text(str(arguments))` (Azure AI Content Safety). Blocked → a `content_blocked`
   security event (`direction=tool_input`, `tool`, `categories`, `severity`, redacted
   `text_redacted`) and the response `{"error": "<reason>"}` (HTTP 200).
4. Span attributes (`agent.type=mcp`, `tool.name`, `caller.oid`, `caller.groups`), a span
   `tool_<name>`, then the tool runs with the token's `groups` (`key_vault` also gets the
   caller's `oid` for its security events).

## Tools

All APIM calls send `Ocp-Apim-Subscription-Key: APIM_SUBSCRIPTION_KEY`; APIM authenticates to the
backend with its own managed identity.

### `ai_search`

- **Arguments:** `query` (string, required), `top` (integer, default 5).
- **Call:** `POST {APIM_BASE_URL}/search/indexes/{SEARCH_INDEX_NAME}/docs/search?api-version=2024-07-01`
  with `{"search", "top", "queryType": "simple", "select": "id,title,content,group_ids", "filter"}`.
- **ACL filter** on the index's `group_ids` field:
  - caller has groups → `group_ids/any(g: search.in(g, '<group1>,<group2>,...,public'))`;
  - caller has no groups → `group_ids/any(g: g eq 'public')`;
  - `search.in` takes one comma-separated literal, so a group ID containing a comma is dropped and
    quotes are doubled (OData escaping).
- **Result:** `{"results": [{"id", "title", "content", "score"}]}`.
- The index is built by [`../ingestion`](../ingestion/README.md); a missing index makes APIM return
  404, the tool raises, and the call fails with HTTP 500.

### `web_search`

- **Arguments:** `query` (required), `count` (default 5).
- **Why an agent:** the Bing Search v7 API was retired in August 2025. Its replacement, Grounding
  with Bing Search, is a tool of an Azure AI Foundry agent: the agent searches Bing and answers with
  URL citations. There is no direct REST search API.
- **Call:** Foundry Agents API at `FOUNDRY_PROJECT_ENDPOINT` (`azure-ai-agents`, async), **directly**
  (not through APIM), as the MCP managed identity (`DefaultAzureCredential`; no key). The identity
  has a custom role limited to agents/threads/runs/messages plus reading connections and
  deployments (no keys or connection secrets).
- **Agent:** `igm-pilot-web-search`, created on first use with a `BingGroundingTool`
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
- No ACL: public information. Queries leave Azure for Bing under the Grounding with Bing Search
  terms.

### `key_vault`

- **Arguments:** `action` (`get_secret` | `list_secrets`, required), `secret_name` (required for
  `get_secret`).
- **Calls:** `GET {APIM_BASE_URL}/secrets?api-version=7.4` and
  `GET {APIM_BASE_URL}/secrets/{secret_name}?api-version=7.4`.
- **Per-caller policy (`KEY_VAULT_SECRET_POLICY`):** a JSON map of secret name → Entra group
  object IDs allowed to read it, e.g. `{"hr-api-key": ["<group-oid>"], "public-banner": []}`.
  Secrets not in the map are denied; an empty list allows any authenticated user. The default
  (`{}`) denies everything. Groups come from the verified token, never the request body. An
  invalid policy fails closed (`{"error": "Invalid KEY_VAULT_SECRET_POLICY: ..."}`).
- **Results:**
  - `list_secrets` → `{"secrets": [{"name", "enabled"}]}`, only secrets the caller may read.
  - `get_secret` → `{"secret_name", "value", "note"}`. A denied or missing secret returns the
    same `{"error": "Secret '...' not found or not accessible."}`, so names are not revealed;
    a denial also emits a `secret_access_denied` security event (Sentinel rule "IGM: Repeated
    Key Vault secret access denials").
  - Missing `secret_name` or unknown action → `{"error": ...}`.
- **Service-level control:** APIM's managed identity still needs Key Vault RBAC to read the secret.
- Set the policy with the Terraform variable `key_vault_secret_policy` (root), which becomes the
  MCP app's `KEY_VAULT_SECRET_POLICY`.

### `storage_docs`

- **Arguments:** `action` (`list_documents` | `get_document`, required), `document_path`
  (required for `get_document`). Requires `STORAGE_DOCS_ENDPOINT` to be set, else
  `{"error": "STORAGE_DOCS_ENDPOINT not configured"}`.
- **Container:** `hr-docs` (fixed), uploaded by ingestion with blob metadata `document_id`,
  `title` (percent-encoded, since metadata is ASCII-only HTTP headers; the tool decodes it) and
  `group_ids` (comma-separated Entra group object IDs or `public`).
- **ACL** (`_is_authorized`): a blob without `group_ids` is denied; `public` is readable by all;
  otherwise the caller needs a group in common with the blob.
- `list_documents`: `GET {APIM_BASE_URL}/storage/hr-docs?comp=list&restype=container`, parses the
  XML and returns only authorized blobs: `{"documents": [{"name", "title", "document_id",
  "group_ids"}]}`.
- `get_document`: `HEAD` for the metadata (`x-ms-meta-*`), 404 → not found, unauthorized →
  `{"error": "Access denied: ..."}`, else `GET` the content:
  `{"document_path", "title", "document_id", "content", "group_ids"}`.

## Access control

- **Token:** the MCP accepts only tokens for its own API (`api://igm-pilot-mcp`). They are created
  by an OBO exchange of the user's token: by the supervisor for Service Bus tasks (sealed into the
  task, unsealed by the specialist), or by a specialist's legacy HTTP endpoint. The token still
  identifies the user (`oid`, `groups`).
- **Groups:** only from the token's `groups` claim. If the user has more than 200 groups (groups
  overage), `groups` is empty and only `public` documents are returned.
- **User tokens only:** `/tools/call` uses `validate_user_token`, which rejects a token without
  `scp` (app-only) with 401 and an `app_token_as_user` security event. Every legitimate caller (a
  specialist acting for a user) presents a delegated token.

## Configuration

Set by Terraform (`infra/modules/container_apps`, MCP app):

| Variable | Purpose |
| --- | --- |
| `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` | Token validation; managed identity (Content Safety, `web_search`). |
| `API_AUDIENCE`, `API_CLIENT_ID` | The MCP app's ID URI and client ID (accepted audiences). |
| `APIM_BASE_URL`, `APIM_SUBSCRIPTION_KEY` | Gateway for `/search`, `/secrets`, `/storage`. |
| `SEARCH_ENDPOINT`, `SEARCH_INDEX_NAME` | Index name used in the search path (default `hr-docs`). |
| `FOUNDRY_PROJECT_ENDPOINT`, `BING_CONNECTION_ID`, `WEB_SEARCH_AGENT_MODEL` | Web search agent (Terraform outputs of `modules/web_search`). |
| `KEY_VAULT_URL` | Set, but the tool goes through APIM. |
| `KEY_VAULT_SECRET_POLICY` | Per-caller allow-list for the `key_vault` tool (default `{}` = deny all). |
| `STORAGE_DOCS_ENDPOINT` | Enables `storage_docs`. |
| `CONTENT_SAFETY_ENDPOINT` | Moderation (managed identity; empty disables moderation). |
| `APP_INSIGHTS_CONNECTION_STRING` | Telemetry export. |

Optional: `RATE_LIMIT_PER_MINUTE` (60), `RATE_LIMIT_BURST` (10), `CONTENT_SAFETY_KEY` (local dev).
Full list with defaults: [backend README](../README.md#configuration-environment-variables).

## Telemetry

Role name `igm-pilot.mcp-server` in Application Insights. Traces for every request and outgoing
call, a `tool_<name>` span with `result.count` (length of a `results` list, so 0 for tools that
return other keys), logs in `AppTraces`, and the security events `token_rejected`,
`app_token_as_user`, `rate_limited`, `content_blocked` and `secret_access_denied` (see the
[telemetry contract](../README.md#telemetry-contract)).

## Run locally

From `backend/`, with the shared library installed (`pip install -e shared`):

```bash
pip install -r mcp_server/requirements.txt
uvicorn mcp_server.app:app --port 8200 --reload
```

Without `AZURE_TENANT_ID`, tokens are decoded without verification (dev mode), so any JWT with a
`groups` claim works. Tool calls need a reachable APIM (`APIM_BASE_URL`); `web_search` needs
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

From the repository root:

```bash
az acr build \
  --registry crigmpilot \
  --image "mcp-server:latest" \
  --file backend/mcp_server/Dockerfile \
  backend/

az containerapp update \
  -n ca-igmpilot-mcp \
  -g rg-igm-architecture-design \
  --image "crigmpilot.azurecr.io/mcp-server:latest" \
  --revision-suffix "rel$(date +%m%d%H%M)"
```

## Tests

[`../tests/test_mcp_server.py`](../tests/test_mcp_server.py) (25 tests, `test.sh` 4.7–4.9):
health, tool list, each tool, body `caller_groups` ignored, unknown tool, moderated input
rejected, the `key_vault` secret policy (`TestKeyVaultSecretPolicy`: allowed group reads,
other caller and unlisted secret denied without calling the vault, empty list = any user, list
filtered, default `{}` denies all, invalid policy fails closed), the `ai_search` ACL filter
(`TestAiSearchAclFilter`: one comma-separated `search.in` literal, public only without groups,
quotes escaped and IDs with commas dropped, filter sent to Search) and the `web_search` agent
(`TestWebSearchTool`: created and returns a cited answer, matching agent reused, stale agent
replaced, thread deleted when the run fails, not configured). `validate_user_token` is tested in
`test_observability.py`.
`test_mcp_client.py` (9) covers the client the specialists use.

```bash
cd backend
python -m pytest tests/test_mcp_server.py -v
```
