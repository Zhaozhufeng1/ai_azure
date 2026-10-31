# Frontend — IGM Pilot Chatbot

A minimal **React + TypeScript** chatbot (Vite) authenticated with **Entra ID via MSAL (OIDC)**.
It acquires an access token and calls the **supervisor agent** (through Front Door and APIM in production).

## Stack

- React 18 + TypeScript + Vite
- `@azure/msal-browser` / `@azure/msal-react` for OIDC

## Configure

```bash
cp .env.example .env.local
```

| Variable | Description |
| --- | --- |
| `VITE_AAD_TENANT_ID` | Entra tenant ID |
| `VITE_AAD_CLIENT_ID` | SPA app registration client ID (Terraform output `frontend_app_id`) |
| `VITE_API_SCOPE` | Protected API scope: `api://igm-pilot-agents/agent_access` (output `agent_access_scope`) |
| `VITE_API_BASE_URL` | API base path (default `/supervisor`) |

## Run

```bash
npm install
npm run dev        # http://localhost:5173
npm run build      # production build → dist/
```

The dev server proxies `/supervisor` → `http://localhost:8100` (supervisor). In production the SPA
is served by Front Door from the storage static website, and Front Door routes `/supervisor/*` to
the APIM `supervisor` API, so the same relative path works with no CORS. Deploy with
`make deploy-frontend` from the repo root.

## Auth flow

1. User signs in (redirect) → Entra issues an ID + access token.
2. `useChatApi` calls `acquireTokenSilent` for `VITE_API_SCOPE`.
3. The access token is sent as `Authorization: Bearer …` to `POST /supervisor/a2a/tasks`.
   APIM validates it; no subscription key is needed (or possible) from the browser.
4. The token's `groups` claim drives the delegation policy and AI Search / Storage ACL
   trimming downstream.
