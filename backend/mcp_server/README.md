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
- `POST /tools/call` — `{ name, arguments, caller_groups }` (bearer token required)
- `GET /healthz`

## Run locally

```bash
pip install -e ../shared
pip install -r requirements.txt
uvicorn mcp_server.app:app --port 8200 --reload   # run from backend/
```

## Access control

`caller_groups` from the validated token take precedence; the tool always adds `public` so
unclassified docs remain readable. In Azure, replace the AI Search API key with the MCP server's
**managed identity** token.

All outbound tool calls (AI Search, Key Vault, Storage) route through APIM for centralized
governance, logging, and managed identity authentication.
