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
                       ┌───────────────────────────────────┐
                       │   APIM (AI Foundry gateway)        │
                       │  authN/Z · rate limit · logs       │
                       └───────┬───────┬───────────┬───────┘
                               │       │           │
                    ┌──────────┘       │           └──────────┐
                    ▼                  ▼                      ▼
           ┌────────────────┐  ┌──────────────┐   ┌──────────────────┐
           │  Supervisor    │  │  /openai/*   │   │  /mcp/*          │
           │  Agent (ACA)   │  │  → Azure     │   │  → MCP Server    │
           │  /agents/*     │  │    OpenAI    │   │  (via APIM)      │
           └───────┬────────┘  └──────────────┘   └──────────────────┘
                   │
                   │  ┌──────────────────────────────────────────┐
                   │  │  Service Bus Topic: agent-tasks          │
                   │  │  ┌──────────┐  ┌──────────┐  ┌────────┐ │
                   │  │  │ Sub: hr  │  │Sub: rsch │  │Sub:    │ │
                   │  │  │(→ HR Sp)│  │(→ RschSp)│  │replies │ │
                   │  │  └────┬─────┘  └────┬─────┘  └───┬────┘ │
                   │  └───────┼──────────────┼──────────────┼─────┘
                   │          │              │              │
                   │          ▼              ▼              │
                   │  ┌──────────────┐ ┌──────────────┐    │
                   │  │  HR          │ │  Research    │    │
                   │  │  Specialist  │ │  Specialist  │    │
                   │  │  (ACA)       │ │  (ACA)       │    │
                   │  └──────┬───────┘ └──────┬───────┘    │
                   │         │                │            │
                   │         └────┬───────────┘            │
                   │              │  (via APIM /mcp/*)     │
                   │              ▼                        │
                   │   ┌──────────────────────────┐        │
                   │   │     MCP Server (ACA)      │        │
                   │   │  tools: ai_search         │        │
                   │   │         web_search        │        │
                   │   │         key_vault         │        │
                   │   │         storage_docs      │        │
                   │   └────┬──────┬───────┬───────┘        │
                   │         │      │       │                │
                   │    ┌────┘   ┌──┘   ┌───┘               │
                   │    ▼        ▼      ▼                    │
                   │  ┌────┐ ┌──────┐ ┌────────┐            │
                   │  │ AI │ │ Web  │ │ Key    │            │
                   │  │Srch│ │Search│ │ Vault  │            │
                   │  │(via│ │(ext) │ │(via    │            │
                   │  │APIM│ │      │ │ APIM)  │            │
                   │  └────┘ └──────┘ └────────┘            │
                   │    │                                    │
                   │    ▼                                    │
                   │  ┌──────────┐                           │
                   │  │  Blob    │                           │
                   │  │  Storage │                           │
                   │  │ (via     │                           │
                   │  │  APIM)   │                           │
                   │  └──────────┘                           │
                   │                                         │
                   └─────────────────────────────────────────┘
                              (replies via Service Bus)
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
- Access to the target subscription/resource group (see `infra/terraform.tfvars.example`)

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

```bash
cd infra
cp terraform.tfvars.example terraform.tfvars   # review values
terraform init
terraform plan
terraform apply
```

Then build & push the container images to the created registry and set
`agent_image` / `mcp_image` to the pushed tags (or wire up a CI build).

See [`infra/README.md`](infra/README.md) for details.

## Security model

- **No static secrets** — ACA uses user-assigned **managed identities**; Entra **Workload Identity
  Federation** for any external OIDC exchange; secrets in **Key Vault**.
- **All calls authenticated** — APIM validates Entra JWTs; agents validate bearer tokens.
- **End-to-end identity** — the user's Entra **group claims** flow from the SPA → supervisor →
  specialist → MCP → AI Search, where they drive **document-level security trimming**
  (`group_ids` OData filter).
- **Async messaging** — agents communicate via Azure Service Bus (Standard SKU) with session-based
  correlation for request/reply matching.

> See `docs/build-scope.md` for the full security & governance section and open questions.

## Status

🚧 **Pilot scaffold.** Code is structured and runnable locally; cloud wiring (APIM products,
managed-identity role assignments, CI image builds) is stubbed where it needs tenant/admin input.
