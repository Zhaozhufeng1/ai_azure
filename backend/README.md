# Backend

Python services for the IGM Pilot multi-agent system.

## Packages

| Path | Purpose |
| --- | --- |
| `shared/igm_shared` | Installable library shared by all services: `config`, `auth` (Entra JWT validation), `a2a` (Agent Cards + client), `aoai_client` (LLM via APIM), `mcp_client`, `agent_app` (FastAPI factory), `message_bus` (Service Bus async workflow), `content_safety`, `rate_limiter`, `telemetry`, `obo` (token exchange), `delegation` (delegation policy), `task_token` (sealing tokens in bus tasks), `key_vault`. |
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
replies back. Session IDs correlate request/reply pairs. Each message carries the W3C
`traceparent`, so a request shows up as one end-to-end trace in App Insights.

Each agent's managed identity may only send to the topic and receive from its own subscription.

## Identity & ACL

Identity always comes from a validated Entra token, never from request bodies or message fields:

- **Supervisor** (`/a2a/tasks`): requires the user's token plus APIM's gateway token
  (`REQUIRE_GATEWAY_TOKEN=true`), so it can't be called around APIM.
- **Delegation policy** (`igm_shared.delegation`, `DELEGATION_POLICY`): which Entra groups may
  use which specialist. Checked by the supervisor before publishing and again by the specialist.
- **Supervisor → bus**: the user's token is never published. The supervisor exchanges it (OBO,
  `igm_shared.obo`, federated credential) for an `api://igm-pilot-mcp` token and seals it per
  specialist (`igm_shared.task_token`: AES-256-GCM, key wrapped with the specialist's Key Vault
  key from `TASK_TOKEN_KEYS`). Fails closed.
- **Specialists** drop tasks older than `TASK_MAX_AGE_SECONDS` (240), unseal the token with their
  own key, verify it (MCP audience, delegated) and take `oid`/`groups` from it. Unauthorized
  tasks get an error reply and are dead-lettered (still sealed). They call MCP with that token
  and APIM `/openai` with their own managed identity (`Agent` app role).
- **MCP** turns the token's `groups` into an OData security filter over the document
  `group_ids` field.
