# MCP Server

An MCP-style tool server (FastAPI) exposing two tools to the agents.

## Tools

| Tool | Input | Behavior |
| --- | --- | --- |
| `ai_search` | `{ query, top }` | Queries Azure AI Search; applies an **ACL filter** built from the caller's Entra `group_ids` so only authorized documents are returned. |
| `web_search` | `{ query, count }` | Calls an external web search provider (e.g. Bing) for public info. |
| `key_vault` | `{ action, secret_name }` | Retrieves secrets from Azure Key Vault (RBAC-controlled). Actions: `get_secret`, `list_secrets`. |
| `storage_docs` | `{ action, document_path }` | Retrieves HR documents from Blob Storage with ACL enforcement via `group_ids` metadata. Actions: `list_documents`, `get_document`. |

## Endpoints

- `GET /tools` — tool discovery (returns the JSON schemas for all 4 tools)
- `POST /tools/call` — `{ name, arguments }` (bearer token required: an OBO token for `api://igm-pilot-mcp`). A `caller_groups` field is accepted for compatibility but ignored.
- `GET /healthz`

## Run locally

```bash
pip install -e ../shared
pip install -r requirements.txt
uvicorn mcp_server.app:app --port 8200 --reload   # run from backend/
```

## Access control

The MCP server accepts only tokens issued for its own API (`API_AUDIENCE=api://igm-pilot-mcp`
plus the MCP app client ID). They come from an OBO exchange of the user's token (by the
supervisor for bus tasks, or by a specialist's HTTP A2A endpoint), so the token still
identifies the user.

Groups come **only** from the validated token's `groups` claim; groups in the request body are
ignored, so a caller cannot claim extra access. The tools always add `public`, so unclassified
docs remain readable to everyone.

All outbound tool calls (AI Search, Key Vault, Storage) route through APIM, which authenticates
to the backends with its managed identity. Content Safety moderation of tool arguments uses the
MCP server's own managed identity and fails closed.
