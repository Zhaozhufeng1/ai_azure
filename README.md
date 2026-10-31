# IGM Pilot 1

A reference implementation of a **multi-agent system** (A2A) with an **MCP tool server**, an
**Azure AI Search** knowledge base with **document-level access control**, a **React/TypeScript**
chatbot, and **Terraform** infrastructure — deployed on **Azure Container Apps (ACA)** behind
**API Management (APIM)** fronting **Azure AI Foundry**.

> 📄 Design & scope: [`docs/build-scope.md`](docs/build-scope.md)

---

## Architecture

```text
                       ┌───────────────────────────────────┐
                       │         React/TS Chatbot          │
                       │         (OIDC via Entra)          │
                       └───────────────┬───────────────────┘
                                       │ HTTPS (OIDC token)
                                       ▼
                       ┌───────────────────────────────────┐
                       │   Azure Front Door + WAF (edge)    │
                       │  SSL · OWASP rules · Prevention    │
                       └───────────────┬───────────────────┘
                                       │ HTTPS
                                       ▼
                       ┌───────────────────────────────────────┐
                       │   APIM (AI Foundry gateway)           │
                       │  authN/Z · rate limit · logs          │
                       │  Routes: /supervisor/* → Supervisor   │
                       │          /openai/*     → Azure OpenAI │
                       │          /search/*     → AI Search    │
                       │          /secrets/*    → Key Vault    │
                       │          /storage/*    → Blob Storage │
                       └───────┬───────────────────────┬───────┘
                               │                       │
                               ▼                       ▼
              ┌────────────────────────┐    ┌─────────────────────┐
              │  Supervisor Agent      │    │  Azure OpenAI       │
              │  (ACA, /supervisor/*)  │    │  (chat + embeddings)│
              │  Routes + aggregates   │    └─────────────────────┘
              └───────────┬────────────┘
                          │
          ┌───────────────┼───────────────────┐
          │  Publish      │  Consume replies   │
          │  tasks        │  (sub: replies)    │
          ▼               ▼                    │
    ┌──────────────────────────────────────┐   │
    │  Service Bus Topic: agent-tasks      │   │
    │  ┌──────────┐  ┌──────────┐         │   │
    │  │ Sub: hr  │  │Sub: rsch │         │   │
    │  │(→ HR Sp)│  │(→ RschSp)│         │   │
    │  └────┬─────┘  └────┬─────┘         │   │
    └───────┼──────────────┼──────────────┘   │
            │              │                  │
            ▼              ▼                  │
    ┌──────────────┐ ┌──────────────┐         │
    │  HR          │ │  Research    │         │
    │  Specialist  │ │  Specialist  │         │
    │  (ACA)       │ │  (ACA)       │         │
    │  Calls MCP   │ │  Calls MCP   │         │
    │  (OBO token) │ │  (OBO token) │         │
    └──────┬───────┘ └──────┬───────┘         │
           │                │                 │
           │    (direct)    │                 │
           └────┬───────────┘                 │
                ▼                             │
    ┌──────────────────────────┐              │
    │     MCP Server (ACA)      │             │
    │  tools: ai_search         │             │
    │         web_search        │             │
    │         key_vault         │             │
    │         storage_docs      │             │
    └────┬──────┬───────┬───────┘             │
         │      │       │                     │
    ┌────┘   ┌──┘   ┌───┘                    │
    ▼        ▼      ▼                         │
  ┌──────┐ ┌──────┐ ┌────────┐               │
  │ AI   │ │ Web  │ │ Key    │               │
  │Search│ │Search│ │ Vault  │               │
  │(via  │ │(ext) │ │(via    │               │
  │APIM) │ │      │ │ APIM)  │               │
  └──────┘ └──────┘ └────────┘               │
    │                                         │
    ▼                                         │
  ┌──────────┐                                │
  │  Blob    │                                │
  │  Storage │                                │
  │ (via     │                                │
  │  APIM)   │                                │
  └──────────┘                                │
                                              │
    ┌─────────────────────────────────────────┘
    │  Specialists publish replies to topic
    ▼  Supervisor consumes from sub: replies
```

## Repository layout

```text
.
├── backend/
│   ├── shared/                 # igm_shared: config, auth (JWT), A2A, AOAI/MCP clients
│   │   └── igm_shared/
│   ├── agents/
│   │   ├── supervisor/         # Routes + aggregates via async message bus (Service Bus)
│   │   ├── specialist_hr/      # Answers from AI Search (ACL-trimmed)
│   │   └── specialist_research/# Answers from web search
│   ├── mcp_server/             # MCP server exposing ai_search, web_search, key_vault, storage_docs
│   │   └── tools/
│   └── ingestion/              # AI Search index + HR sample corpus + ingest.py
├── frontend/                   # React/TS chatbot (MSAL OIDC)
├── infra/                      # Terraform (core, ai, apim, search, container_apps, messaging, identity, waf, monitoring, cost)
├── docker-compose.yml          # Local backend orchestration
└── docs/build-scope.md         # Full scope
```

## Components

| Component | Tech | Description |
| --- | --- | --- |
| **Supervisor agent** | FastAPI (Python) | Classifies the request and delegates to specialists over async Service Bus, then aggregates. |
| **HR specialist** | FastAPI | Consumes tasks from Service Bus; calls MCP `ai_search`, propagating Entra group claims for ACL trimming. |
| **Research specialist** | FastAPI | Consumes tasks from Service Bus; calls MCP `web_search` for public info. |
| **MCP server** | FastAPI | Exposes `ai_search`, `web_search`, `key_vault`, and `storage_docs` tools; enforces ACL filter. |
| **Ingestion** | Python | Builds the AI Search index and uploads HR docs with `group_ids`; also uploads to Blob Storage. |
| **Frontend** | React + TS + MSAL | OIDC chatbot calling the supervisor (via APIM). |
| **Infra** | Terraform | ACA, APIM, AI Foundry (OpenAI), AI Search, Key Vault, Service Bus, Log Analytics, Front Door + WAF. |

## Prerequisites

- Python 3.11+, Node 20+, Docker
- Terraform ≥ 1.6, Azure CLI (`az login`)
- Access to the target subscription/resource group, plus Entra rights to create app registrations and app role assignments (see [`infra/README.md`](infra/README.md#usage))

## Quick start (local)

```bash
# 1. Configure environment
cp .env.example .env            # fill in APIM, Search, web-search values
cp frontend/.env.example frontend/.env.local

# 2. Run the backend (agents + MCP) with Docker Compose
docker compose up --build

# 3. Seed the AI Search index (requires a reachable Search + APIM/embeddings)
cd backend/ingestion
pip install -r requirements.txt
python ingest.py --create-index

# 4. Run the frontend
cd ../../frontend
npm install
npm run dev        # http://localhost:5173
```

Local service ports: supervisor `8100`, research `8101`, hr `8102`, MCP `8200`.

## Developer tooling

Common tasks are wrapped in a `Makefile` (`make help` to list):

```bash
make install          # shared lib + backend deps
make check            # py_compile + frontend build + terraform validate
make up               # run backend via docker compose
make images TAG=dev   # build all container images
make tf-plan          # terraform plan
```

CI/CD under `.github/workflows/`:

- `ci.yml` — on push/PR: Python syntax + lint, frontend type-check/build, `terraform fmt`/`validate`.
- `deploy.yml` — manual: builds/pushes images and runs `terraform apply`, authenticating to Azure
  via **OIDC (Workload Identity Federation)** — no stored secrets.

## Deploy to Azure

### 1. Provision infrastructure

```bash
cd infra
terraform init
terraform plan \
  -var="subscription_id=<subscription-id>" -var="tenant_id=<tenant-id>" \
  -var="github_organization=<org>" -var="github_repository=<repo>"
terraform apply   # same -var flags
```

### 2. Build and push container images

Each container app uses a **user-assigned managed identity** to pull images from ACR. Build and push the images using `az acr build` (no local Docker required):

```bash
# Build and push supervisor agent image
az acr build --registry crigmpilot --image agents/supervisor:latest \
  --file backend/agents/supervisor/Dockerfile backend/

# Build and push research specialist image
az acr build --registry crigmpilot --image agents/research:latest \
  --file backend/agents/specialist_research/Dockerfile backend/

# Build and push HR specialist image
az acr build --registry crigmpilot --image agents/hr:latest \
  --file backend/agents/specialist_hr/Dockerfile backend/

# Build and push MCP server image
az acr build --registry crigmpilot --image mcp-server:latest \
  --file backend/mcp_server/Dockerfile backend/
```

> **Note:** Each agent has its own Dockerfile and produces a separate image. The `AGENT_ROLE` environment variable differentiates them at runtime.

### 3. Update container apps with new images

No need to re-run Terraform — update the images directly via Azure CLI:

```bash
# Update supervisor
az containerapp update --name ca-igmpilot-supervisor \
  --resource-group rg-igm-architecture-design \
  --image crigmpilot.azurecr.io/agents/supervisor:latest

# Update research specialist
az containerapp update --name ca-igmpilot-research \
  --resource-group rg-igm-architecture-design \
  --image crigmpilot.azurecr.io/agents/research:latest

# Update HR specialist
az containerapp update --name ca-igmpilot-hr \
  --resource-group rg-igm-architecture-design \
  --image crigmpilot.azurecr.io/agents/hr:latest

# Update MCP server
az containerapp update --name ca-igmpilot-mcp \
  --resource-group rg-igm-architecture-design \
  --image crigmpilot.azurecr.io/mcp-server:latest
```

> **Note:** If you change the default image variables in `infra/variables.tf`, you can also run `terraform apply` to update them — but the CLI approach is faster for iterative development.

### 4. Verify deployment

```bash
# Check images and health
for app in supervisor research hr mcp; do
  IMAGE=$(az containerapp show --name "ca-igmpilot-${app}" \
    -g rg-igm-architecture-design \
    --query "properties.template.containers[0].image" -o tsv)
  HEALTH=$(az containerapp revision list --name "ca-igmpilot-${app}" \
    -g rg-igm-architecture-design \
    --query "[0].properties.healthState" -o tsv)
  echo "${app}: ${IMAGE} → ${HEALTH}"
done
```

### 5. Deploy the frontend

Set `VITE_AAD_TENANT_ID`, `VITE_AAD_CLIENT_ID` (Terraform output `frontend_app_id`),
`VITE_API_SCOPE` (output `agent_access_scope`) and `VITE_API_BASE_URL=/supervisor` in
`frontend/.env`, then build and upload the SPA to the static website (needs Storage Blob Data
Contributor on `stigmpilotweb`):

```bash
make deploy-frontend
```

Front Door serves the SPA at `/*` and routes `/supervisor/*` to APIM, so the SPA and its API
share one origin.

### 6. Load the search index and verify

```bash
make ingest                          # create the index + upload HR docs
AGENT_TOKEN=<user token> ./scripts/test.sh phase6
```

Registering the agents in **Agent 365 / AI Foundry** is still a manual, admin-level step
(see `docs/build-scope.md`).

---

See [`infra/README.md`](infra/README.md) for detailed infrastructure documentation.

## Security model

- **No static secrets in the services** — ACA uses user-assigned **managed identities** for
  Service Bus, Content Safety and ACR; OBO uses a **federated identity credential** (no client
  secret); secrets live in **Key Vault**.
- **APIM can't be bypassed** — the supervisor's `/a2a/tasks` requires APIM's managed identity
  token (`Gateway` app role) as well as the user's token.
- **Identity only from tokens** — every hop takes `oid`/`groups` from a validated Entra token,
  never from request bodies or message fields.
- **Delegation policy** — which Entra groups may use which specialist, checked by the supervisor
  before publishing and again by the specialist.
- **Scoped tokens** — MCP accepts only tokens for its own API, obtained by OBO; the user's agents
  token is never forwarded to it or published to Service Bus.
- **Sealed task tokens** — each bus task carries the MCP token encrypted with the target
  specialist's Key Vault key, so topic readers and the dead-letter queue see only ciphertext.
- **Document-level trimming** — the user's group claims drive the `group_ids` OData filter in
  AI Search and the blob metadata check in Storage.
- **Least-privilege messaging** — each agent may only send to the `agent-tasks` topic and
  receive from its own subscription; no SAS keys. Traces span the bus (W3C `traceparent`).
- **Content Safety fails closed** — moderation errors block content instead of passing it through.

> See `docs/build-scope.md` for the full security & governance section and open questions.

## Status

🚧 **Pilot.** Code runs locally and the infrastructure is defined end to end in Terraform. CI
image builds, Agent 365 / AI Foundry registration and APIM Standard v2 (VNet integration, so
backends can be reached over private endpoints) are not done yet.
