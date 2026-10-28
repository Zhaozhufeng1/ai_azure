# Backend

Python services for the IGM Pilot multi-agent system.

## Packages

| Path | Purpose |
| --- | --- |
| `shared/igm_shared` | Installable library shared by all services: `config`, `auth` (Entra JWT validation), `a2a` (Agent Cards + client), `aoai_client` (LLM via APIM), `mcp_client`, `agent_app` (FastAPI factory), `message_bus` (Service Bus async workflow), `content_safety`, `rate_limiter`, `telemetry`, `obo` (token exchange), `key_vault`. |
| `agents/supervisor` | Orchestrator — routes to specialists over async Service Bus and aggregates. |
| `agents/specialist_hr` | Consumes tasks from Service Bus; answers from the AI Search HR corpus (ACL-trimmed). |
| `agents/specialist_research` | Consumes tasks from Service Bus; answers from web search. |
| `mcp_server` | MCP server exposing `ai_search`, `web_search`, `key_vault`, and `storage_docs` tools. |
| `ingestion` | Builds the AI Search index and uploads the HR sample corpus; also uploads to Blob Storage. |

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

## Async Message Bus (Service Bus)

Agents communicate asynchronously via Azure Service Bus:

- **Topic:** `agent-tasks` — central message bus for all agent communication
- **Subscription `hr`:** SQL filter `target = 'hr'` — consumed by HR specialist
- **Subscription `research`:** SQL filter `target = 'research'` — consumed by Research specialist
- **Subscription `supervisor-replies`:** SQL filter `message_type = 'reply'` — consumed by supervisor

The supervisor publishes tasks to the topic, specialists consume and process them, then publish
replies back. Session IDs correlate request/reply pairs.

## Identity & ACL

Agents validate the incoming Entra bearer token (`igm_shared.auth`) and propagate the caller's
`oid` and `groups` through task payloads to the MCP server, where the `ai_search` tool turns
them into an OData security filter over the document `group_ids` field.
