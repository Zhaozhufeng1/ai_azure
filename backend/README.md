# Backend

Python services for the IGM Pilot multi-agent system.

## Packages

| Path | Purpose |
| --- | --- |
| `shared/igm_shared` | Installable library shared by all services: `config`, `auth` (Entra JWT validation), `a2a` (Agent Cards + client), `aoai_client` (LLM via APIM), `mcp_client`, `agent_app` (FastAPI factory). |
| `agents/supervisor` | Orchestrator — routes to specialists over A2A and aggregates. |
| `agents/specialist_hr` | Answers from the AI Search HR corpus (ACL-trimmed). |
| `agents/specialist_research` | Answers from web search. |
| `mcp_server` | MCP server exposing `ai_search` and `web_search` tools. |
| `ingestion` | Builds the AI Search index and uploads the HR sample corpus. |

## Local development

```bash
# Install the shared library (editable) + a service's deps
pip install -e backend/shared
pip install -r backend/agents/supervisor/requirements.txt

# Run a single service
cd backend
uvicorn agents.supervisor.app:app --port 8100 --reload
uvicorn mcp_server.app:app --port 8200 --reload
```

Or run everything together from the repo root:

```bash
docker compose up --build
```

## A2A endpoints

Each agent serves:

- `GET /.well-known/agent-card.json` — capability discovery
- `POST /a2a/tasks` — receive a delegated task (bearer token required)
- `GET /healthz` — liveness

## Identity & ACL

Agents validate the incoming Entra bearer token (`igm_shared.auth`) and propagate the caller's
`oid` and `groups` through A2A task requests to the MCP server, where the `ai_search` tool turns
them into an OData security filter over the document `group_ids` field.
