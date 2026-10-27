# Frontend — IGM Pilot Chatbot

A minimal **React + TypeScript** chatbot (Vite) authenticated with **Entra ID via MSAL (OIDC)**.
It acquires an access token and calls the **supervisor agent** (through APIM in production).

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
| `VITE_AAD_CLIENT_ID` | SPA app registration client ID |
| `VITE_API_SCOPE` | Protected API scope, e.g. `api://igm-pilot-agents/access_as_user` |
| `VITE_API_BASE_URL` | Backend base path (default `/api`, proxied to the supervisor in dev) |

## Run

```bash
npm install
npm run dev        # http://localhost:5173
npm run build      # production build → dist/
```

The dev server proxies `/api` → `http://localhost:8100` (supervisor). In production, point
`VITE_API_BASE_URL` at the APIM gateway.

## Auth flow

1. User signs in (redirect) → Entra issues an ID + access token.
2. `useChatApi` calls `acquireTokenSilent` for `VITE_API_SCOPE`.
3. The access token is sent as `Authorization: Bearer …` to `POST /a2a/tasks`.
4. Group claims in the token drive downstream AI Search ACL trimming.
