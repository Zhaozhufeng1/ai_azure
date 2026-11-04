# Frontend — IGM Pilot Chatbot

A single-page **React 18 + TypeScript** chat app built with **Vite**. Users sign in with
**Entra ID through MSAL** (OIDC, redirect flow); the SPA then gets an access token for the agents
API and sends each question to the **supervisor agent**, which routes it to the HR and research
specialists and returns one answer.

In Azure the SPA is a static website (storage account `stigmpilotweb`, container `$web`) served
through **Azure Front Door + WAF**. Front Door also routes `/supervisor/*` to the APIM `supervisor`
API, so the browser calls the API on the **same origin** (no CORS; the APIM API has no CORS policy,
so a cross-origin call would be blocked) and never holds an APIM subscription key (the API is
`subscription_required = false`; the Entra token is the gate).

```
                    login.microsoftonline.com (MSAL redirect sign-in, token for agent_access)
                          ▲
                          │
Browser (SPA) ──▶ Front Door afd-igmpilot (WAF policy, HTTP -> HTTPS)
                          ├─ /*            ──▶ Storage static website stigmpilotweb ($web):
                          │                    index.html, assets (the built SPA)
                          └─ /supervisor/* ──▶ APIM apim-igmpilot, API `supervisor`:
                                               kill switch -> validate-jwt -> gateway token,
                                               X-User-Id, X-Turn-Id / X-Conversation-Id
                                                 │
                                                 ▼
                                               supervisor agent (POST /a2a/tasks)
                                               ══ Service Bus ══▶ HR / research specialists
                                                                  ──▶ MCP tools
```

The more specific `/supervisor/*` route wins over `/*`. The SPA only ever talks to Front Door
(same origin) and to Entra for sign-in.

## Stack

| Package | Version | Use |
| --- | --- | --- |
| `react`, `react-dom` | ^18.3.1 | UI |
| `@azure/msal-browser`, `@azure/msal-react` | ^3.20.0, ^2.0.20 | Entra sign-in and access tokens |
| `react-markdown` | ^9.0.1 | Render assistant answers as Markdown |
| `vite`, `@vitejs/plugin-react` | ^5.3.3, ^4.3.1 | Dev server and build |
| `typescript` | ^5.5.3 | Type-checking (`strict`, `noUnusedLocals`, `noUnusedParameters`) |
| `vitest`, `jsdom`, `@testing-library/react`, `@testing-library/jest-dom`, `@testing-library/user-event` | see `package.json` | Tests |

## Project structure

| Path | Purpose |
| --- | --- |
| `index.html` | HTML shell: `<div id="root">`, loads `/src/main.tsx`, title "IGM Pilot Chatbot" |
| `src/main.tsx` | Entry point: renders `<App />` inside `<MsalProvider instance={msalInstance}>` (React `StrictMode`), imports `styles.css` |
| `src/authConfig.ts` | MSAL configuration: `msalInstance` (`PublicClientApplication`), `loginRequest` (scopes), `apiScope`, `apiBaseUrl` |
| `src/api.ts` | `useChatApi()` hook: token acquisition, `POST {apiBaseUrl}/a2a/tasks` with the turn headers (`X-Turn-Id`, `X-Conversation-Id`), error mapping, conversation history in `sessionStorage`; `Message` and `Conversation` types |
| `src/App.tsx` | The whole UI: header (sign in/out, New Chat, sidebar toggle), history sidebar, chat bubbles (Markdown for assistant), welcome screen with suggestion chips, typing indicator, composer |
| `src/styles.css` | All styling (layout, header, sidebar, bubbles, Markdown, code blocks, suggestion chips, typing indicator) |
| `src/vite-env.d.ts` | Types for the four `VITE_*` variables on `import.meta.env` |
| `src/__tests__/` | Vitest tests (see [Testing](#testing)); `setup.ts` loads jest-dom matchers and stubs `scrollIntoView` (missing in jsdom) |
| `vite.config.ts` | Dev server (port 5173, `/supervisor` proxy) and Vitest config (`jsdom`, globals, setup file, CSS) |
| `tsconfig.json` | TypeScript config (`ES2020`, `moduleResolution: bundler`, `jsx: react-jsx`, `noEmit`, strict) |
| `Dockerfile` | Optional container image: Node 20 build stage (`VITE_*` as build arguments), then `nginx:alpine` with `nginx.conf` serving `dist/` on port 80 (used by `docker compose` and `make images`; Azure uses the static website instead) |
| `nginx.conf` | SPA fallback to `index.html`, and `/supervisor/` proxied to `http://supervisor:8080/` (prefix stripped, 180 s read timeout) for docker compose |
| `.dockerignore` | Keeps `node_modules` and `dist` out of the build context |
| `.env.example` | Template for `.env.local` |

## Features

- **Sign in / sign out** with `loginRedirect` / `logoutRedirect`. Signed-out users see only a
  "Please sign in" screen; everything else is wrapped in `AuthenticatedTemplate`.
- **Chat**: the composer is disabled while a request is in flight; a typing indicator shows; the
  view scrolls to the newest message.
- **Markdown answers**: assistant messages render through `react-markdown`; inline code gets
  `.inline-code`, fenced code a `<pre class="code-block">`. User messages are plain text.
- **Suggestion chips** on the welcome screen fill the input ("What is the PTO policy?",
  compensation bands, code of conduct, a research question).
- **Conversation history** (sidebar): saved after each successful answer (failed requests are not
  saved); a new conversation is added at the top, and an existing one is updated in place. The
  title is the first 60 characters (plus "…") of the **latest** prompt, so it changes with each
  answer. Select, delete one, or clear all; "+ New Chat" starts an empty conversation. Stored in the browser's **`sessionStorage`** under the key
  `igm-conversations`, so it is per tab and lost when the tab closes. Nothing is stored server
  side, and history is **not** sent to the supervisor: every request carries only the current
  prompt.
- **Errors** appear as an assistant bubble: `**Error:** <message>` (see
  [Error handling](#error-handling)).

## Configuration

Vite reads `VITE_*` variables **at build time** and inlines them into the bundle. Create
`frontend/.env.local` (git-ignored by the root `.gitignore` pattern `.env.*`):

```bash
cp .env.example .env.local
```

| Variable | Read in | Value | Source |
| --- | --- | --- | --- |
| `VITE_AAD_TENANT_ID` | `authConfig.ts` (authority `https://login.microsoftonline.com/<tenant>`) | Entra tenant ID | `az account show --query tenantId -o tsv`, or `var.tenant_id` in Terraform |
| `VITE_AAD_CLIENT_ID` | `authConfig.ts` (`auth.clientId`) | Client ID of the SPA app registration `<prefix>-frontend` | `terraform -chdir=infra output -raw frontend_app_id` |
| `VITE_API_SCOPE` | `authConfig.ts` (`loginRequest.scopes`) | `api://igm-pilot-agents/agent_access` | `terraform -chdir=infra output -raw agent_access_scope` |
| `VITE_API_BASE_URL` | `authConfig.ts` (`apiBaseUrl`) | `/supervisor` | Fixed. Falls back to `/supervisor` only when the variable is **undefined** (`??`); an empty value means the root path |

All four values are public (they end up in the JavaScript bundle); none of them is a secret.

Example `.env.local` for the deployed environment:

```bash
VITE_AAD_TENANT_ID=<tenant-id>
VITE_AAD_CLIENT_ID=<frontend_app_id output>
VITE_API_SCOPE=api://igm-pilot-agents/agent_access
VITE_API_BASE_URL=/supervisor
```

## Authentication

Configured in `src/authConfig.ts`:

| Setting | Value |
| --- | --- |
| Client | `PublicClientApplication` (SPA, no secret) |
| Authority | `https://login.microsoftonline.com/${VITE_AAD_TENANT_ID}` (single tenant) |
| `redirectUri` | `window.location.origin`, so the page origin must be a registered SPA redirect URI |
| Token cache | `sessionStorage` (per tab; cleared when the tab closes) |
| Logging | `LogLevel.Warning`, callback discards messages |
| Scopes | `[VITE_API_SCOPE]` for both sign-in (`loginRedirect(loginRequest)`) and token requests |

Flow:

1. **Sign in**: `instance.loginRedirect({ scopes: [api://igm-pilot-agents/agent_access] })`.
   No consent prompt: `agent_access` is an admin-consent scope, but Terraform pre-authorizes the
   frontend app for it (`azuread_application_pre_authorized.frontend_obo`). The agents app
   requires assignment, so only users assigned to it get a token: Terraform assigns the members
   of the agent user groups (`agent_user_group_members`). Anyone else in the tenant is refused by
   Entra (`AADSTS50105`).
2. **Token per request**: `useChatApi().getToken()` calls `acquireTokenSilent({ scopes, account:
   accounts[0] })`. MSAL returns the cached token or refreshes it silently.
3. **Call**: the token goes in `Authorization: Bearer <token>`. It is a delegated (user) token
   for the agents app: `aud` = the agents app client ID, `scp` = `agent_access`, plus the user's
   `oid` and `groups`.
4. **Downstream**: APIM `validate-jwt` checks it; the supervisor verifies it again and requires
   APIM's gateway token. The user's `groups` claim drives the delegation policy (which
   specialists the user may reach) and document-level filtering in AI Search and Storage. The
   supervisor exchanges the token (OBO) for an MCP-only token for the specialists; the browser's
   token never leaves the supervisor.

### Redirect URIs (Terraform)

`azuread_application_redirect_uris.frontend_spa` (`infra/modules/identity`) registers, as SPA
redirect URIs, the union of:

- `var.frontend_redirect_uris` (default `http://localhost:5173`, `http://localhost:3000`) for
  local development, and
- the deployed origins: the Front Door endpoint and the static website endpoint.

If you serve the SPA from any other origin, add it to `frontend_redirect_uris` and apply, or
sign-in fails with `AADSTS50011` (redirect URI mismatch).

## API

`src/api.ts` sends one request per question:

```http
POST {VITE_API_BASE_URL}/a2a/tasks
Authorization: Bearer <access token>
Content-Type: application/json
X-Conversation-Id: <conversation ID>
X-Turn-Id: <task_id>

{
  "task_id": "<random UUID per request>",
  "message": { "role": "user", "content": "<prompt>" }
}
```

Success (`200`), from the supervisor's `A2ATaskResponse`, with an `X-Turn-Id` response header:

```json
{ "task_id": "<same id>", "status": "completed", "content": "<Markdown answer>" }
```

The SPA displays `content`. Only the current prompt is sent: the supervisor does not see
earlier messages, so each answer is independent of the conversation so far.

The two headers identify the request for the
[Unified Audit Envelope](../backend/audit_envelope/README.md) (one audit record per turn):

| Header | Value | Lifetime |
| --- | --- | --- |
| `X-Turn-Id` | The request's `task_id` (`crypto.randomUUID()`) | One per message |
| `X-Conversation-Id` | The conversation's ID: the active conversation's `id`, or a new UUID for the first message of a new chat (then saved as that conversation's `id` once the answer arrives) | All messages of one chat in the sidebar. If the first message of a new chat fails, nothing is saved and the next attempt gets a new ID |

APIM keeps both when they match `^[A-Za-z0-9._:-]{1,64}$` (UUIDs do); otherwise it replaces the
turn ID with a new GUID and blanks the conversation ID. The supervisor returns the turn ID in
`X-Turn-Id` on answers and on its own error responses (400, 503, ...). The SPA does not read it
or show it; to find a turn for support, take `X-Turn-Id` from the request in the browser's
developer tools (Network tab) and query `IgmTurnTimeline("<id>")` in Log Analytics.

Behind that one call (all server side, for orientation): APIM checks the kill switch, validates
the token and adds `X-Gateway-Authorization` and `X-User-Id`; the supervisor screens the prompt with Content Safety,
asks the LLM which specialists to use, fans the task out over Service Bus, collects the replies
(up to about 2 minutes), aggregates them with the LLM, screens the answer, and responds. Expect
answers to take several seconds; the browser `fetch` has no timeout of its own.

### Error handling

On a non-2xx response `sendMessage` reads the body and throws `Error(message)`, where message is,
in order: `detail.message` (JSON), else `detail` (JSON string), else `Request failed: <status>`.
`App.tsx` shows it as `**Error:** <message>`. There is no retry and no special handling per status
(the SPA ignores `Retry-After`); the failed prompt stays in the chat, and the conversation is not
saved. A `detail` that is an object without `message` (for example FastAPI's 422 validation list,
which the SPA's own requests do not trigger) would show as `[object Object]`.

| Status | Where it comes from | Body | What the user sees |
| --- | --- | --- | --- |
| 400 | Supervisor: prompt blocked by Content Safety | `{"detail": {"error": "content_safety", "message": "...", "categories": {...}}}` | The Content Safety reason (`detail.message`) |
| 401 | APIM `validate-jwt` (missing, expired or wrong-audience token), or the supervisor's own checks | APIM: `{"error": "Unauthorized", "requestId": "..."}`; supervisor: `{"detail": "..."}` | `Request failed: 401`, or the supervisor's `detail` |
| 403 | APIM policy | `{"error": "Forbidden", ...}` | `Request failed: 403` |
| 404 | `/supervisor` not routed (wrong origin, see [Troubleshooting](#troubleshooting)) | static-site `index.html` or APIM error | `Request failed: 404` |
| 429 | Supervisor per-user rate limit (`Retry-After: 60`) | `{"detail": "Rate limit exceeded. Please try again later."}` | That message |
| 503 | **Kill switch at APIM**: global kill or the supervisor agent killed ([`backend/kill_switch`](../backend/kill_switch/README.md)). Headers `X-IGM-Kill-Switch: engaged`, `Retry-After: 300` | `{"error": "Service disabled", "requestId": "..."}` (no `detail`) | `Request failed: 503` |
| 503 | **Kill switch in the supervisor**: it refused the request itself, for example when it cannot read the kill switch state (fails closed). Same headers, plus `X-Turn-Id` | `{"detail": {"error": "kill_switch", "message": "This assistant is temporarily disabled. Please try again later.", "incident_id": "..."}}` | `This assistant is temporarily disabled. Please try again later.` |
| 5xx | Supervisor or APIM failure (APIM masks details) | `{"error": "Request failed", "requestId": "..."}` or plain text | `Request failed: <status>` |

Two cases return **200** but still mean something went wrong: if no specialist answered, the
supervisor replies "I encountered an issue while processing your request. Please try again
later."; if the answer fails Content Safety, it is replaced with "I'm unable to provide a response
to that query at this time...". The SPA shows these as normal answers. Kills of a specialist,
a tool or a model (rather than the supervisor) also end this way: the supervisor answers with
what is left, or with the "I encountered an issue" text, and the status is 200 (see
[What a kill looks like to the user](../backend/kill_switch/README.md#what-a-kill-looks-like-to-the-user)).

`acquireTokenSilent` errors (for example `InteractionRequiredAuthError` after the session expires)
are also shown as an error bubble; there is no automatic fallback to an interactive login, so the
user signs out and in again.

## Local development

From the repo root, with Node 20.19+, 22.13+ or 24+ (the range `jsdom` 29 requires for the tests;
the Docker build and CI use Node 20):

```bash
make frontend-install          # cd frontend && npm install
make dev-frontend              # cd frontend && npm run dev → http://localhost:5173
```

Or inside `frontend/`:

| Command | `package.json` script | Does |
| --- | --- | --- |
| `npm run dev` | `vite` | Dev server on port 5173 with hot reload |
| `npm run build` | `tsc && vite build` | Type-check, then production build into `dist/` |
| `npm run preview` | `vite preview` | Serve `dist/` locally (no `/supervisor` proxy) |
| `npm test` | `vitest run` | Run the tests once |
| `npm run test:watch` | `vitest` | Tests in watch mode |

The dev server proxies `/supervisor/*` to the supervisor running locally on
`http://localhost:8100` (the port `docker compose` publishes, `make up`) and **strips the
`/supervisor` prefix**, so `/supervisor/a2a/tasks` reaches `http://localhost:8100/a2a/tasks`. That
mirrors production, where APIM serves the supervisor under `/supervisor`.

`make up` also starts the nginx `frontend` container on port 5173 (see [Docker](#docker)). To use
the Vite dev server alongside the compose backend, stop that container first
(`docker compose stop frontend`); otherwise Vite moves to 5174, which is not a registered redirect
URI.

Locally there is no APIM: the supervisor must run with `REQUIRE_GATEWAY_TOKEN` unset or `false`
(the default), or every call is rejected for lacking the gateway token. Sign-in still goes to
Entra, so `.env.local` needs real tenant and client IDs, and `http://localhost:5173` must be a
registered redirect URI (it is, by default).

## Build

```bash
make frontend-build            # cd frontend && npm run build
```

Runs `tsc` (type errors fail the build) and `vite build`, producing static files in
`frontend/dist/`. The `VITE_*` values from `.env.local` at that moment are baked in; rebuild after
changing them.

## Deployment (Azure)

The SPA is deployed by uploading `dist/` to the storage static website; Front Door serves it.

```bash
make deploy-frontend
```

This runs `make frontend-build`, then:

```bash
az storage blob upload-batch \
  --account-name stigmpilotweb \
  --auth-mode login \
  -s frontend/dist \
  -d '$web' \
  --overwrite
```

Prerequisites:

1. **`frontend/.env.local`** with the deployed values (see [Configuration](#configuration)).
2. **`az login`** as a user with **Storage Blob Data Contributor** on `stigmpilotweb`. Terraform
   grants it to the deployer (`azurerm_role_assignment.deployer_frontend_storage` in
   `infra/modules/identity`); role assignments can take a few minutes to apply. Override the
   account with `make deploy-frontend FRONTEND_STORAGE=<account>`.
3. The static website is configured by Terraform (`infra/modules/core`): `index_document` and
   `error_404_document` are both `index.html`.

**Use the Front Door URL** (`terraform -chdir=infra output -raw frontdoor_url`, currently
`https://afd-igmpilot-g0ewhucug2fbfvc0.a02.azurefd.net`). The static website URL
(`https://stigmpilotweb.z13.web.core.windows.net/`) serves the same files, but it has no
`/supervisor` route, so sign-in works and every chat request fails. Front Door also applies the
WAF policy (`wafigmpilot`, Standard SKU, Prevention mode) to all paths and redirects HTTP to
HTTPS; it forwards to both origins over HTTPS only. Managed WAF rule sets need the Premium SKU,
so none are configured (`infra/modules/waf`). Front Door access and WAF logs go to Log Analytics
(`ds-igmpilot-frontdoor`).

Caching is not enabled on the Front Door routes, so uploaded files are served immediately;
hard-refresh the browser if it still shows the old version.

### GitHub Actions

The `frontend` job of `.github/workflows/deploy.yml` (manual `workflow_dispatch`) does the same
without `.env.local`: Node 20, `npm install && npm run build` with `VITE_AAD_TENANT_ID` /
`VITE_AAD_CLIENT_ID` from the GitHub environment variables (`VITE_API_SCOPE` and
`VITE_API_BASE_URL` are fixed in the workflow), then `az storage blob upload-batch` to
`st${NAME_PREFIX}web` / `$web`. It signs in with the OIDC deploy identity from
`infra/modules/identity/github.tf`, which Terraform grants Storage Blob Data Contributor on the
storage account (`frontend_blob`).

## Testing

Vitest with React Testing Library in `jsdom` (config in `vite.config.ts`, setup in
`src/__tests__/setup.ts`). MSAL and `useChatApi` are mocked, so tests need no network or Entra.

```bash
cd frontend
npx vitest run                 # or: npm test
```

| File | Tests | Covers |
| --- | --- | --- |
| `src/__tests__/App.test.tsx` | 16 | 5.1 renders (header, welcome screen, suggestion chips, sign-in/new-chat buttons); 5.2 chat input (field, send button enable/disable, chips fill the input); 5.3 send message (user message shown, API error shown, input disabled while busy); 5.6 Markdown (bold, inline code, code blocks, lists) |
| `src/__tests__/api.test.ts` | 7 | 5.4 conversation storage: empty, save new, update existing, list, delete one, clear all, corrupt `sessionStorage` handled |
| `src/__tests__/authConfig.test.ts` | 3 | 5.5 exports (`apiScope`, `loginRequest`, `msalInstance`), `msalInstance` is a `PublicClientApplication`, `apiBaseUrl` defaults to `/supervisor` |

26 tests in total (counted from the test files). Not covered: the request itself (`fetch`, the
`X-Turn-Id` / `X-Conversation-Id` headers, error-body parsing), since `App.test.tsx` mocks
`useChatApi` and `api.test.ts` tests only the storage functions. Phase 8 check 8.6 sends the
same headers with curl against APIM.

In `scripts/test.sh` the frontend is covered by:

| Check | Command |
| --- | --- |
| 1.4 TypeScript compilation | `cd frontend && npx tsc --noEmit` |
| 1.5 Vite build | `npm --prefix frontend run build` |
| 5.1–5.6 Frontend tests | `cd frontend && npx vitest run` (26 tests) |
| 6.1 Frontend loads | `GET` the static website URL, expects 200 |
| 6.2 Frontend via Front Door | `GET` the Front Door URL, expects 200 |

## Docker

`docker compose up` (`make up`) builds `frontend/Dockerfile` and publishes nginx on
`http://localhost:5173`:

- `VITE_*` values are baked in at **build** time, so `docker-compose.yml` passes them as build
  `args` (from your shell or the root `.env`), with defaults `VITE_API_SCOPE=api://igm-pilot-agents/agent_access`
  and `VITE_API_BASE_URL=/supervisor`. Rebuild (`docker compose build frontend`) after changing them.
  `frontend/.env.local` is **not** used here: it is in the build context, but the build args become
  environment variables, which take precedence over `.env` files in Vite, even when empty.
- The build stage copies only `package.json` before `npm install` (no lockfile), so dependency
  versions can drift from `package-lock.json`.
- nginx (`nginx.conf`) proxies `/supervisor/` to the compose `supervisor` service with the prefix
  stripped, like the Vite dev proxy, so chat works through `http://localhost:5173`.
- Sign-in still needs `VITE_AAD_TENANT_ID` / `VITE_AAD_CLIENT_ID` and `http://localhost:5173`
  registered as a redirect URI (it is in the `frontend_redirect_uris` default).

`make images` also builds a local `igmpilot-frontend:<tag>` image; nothing in Azure runs it, since
production uses the static website.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `AADSTS50011` redirect URI mismatch on sign-in | Page origin not registered | Add it to `frontend_redirect_uris` and `terraform apply` |
| `AADSTS50105` on sign-in (user not assigned to the application) | The agents app requires assignment and the user is in no agent user group | Add the user to `agent_user_group_members` in `infra/terraform.tfvars` and `terraform apply`, then sign in again |
| `AADSTS65001` consent error | Frontend app not pre-authorized for `agent_access` (the scope needs admin consent otherwise) | Check `azuread_application_pre_authorized.frontend_obo` was applied |
| Every chat request fails with `Request failed: 404` | Opened the static website URL, or `npm run preview`, which have no `/supervisor` route | Use the Front Door URL (or `npm run dev` / `docker compose` locally) |
| `Request failed: 401` | Token missing, expired, or for the wrong audience; or a stale build with old `VITE_*` values | Sign out and in; check `VITE_API_SCOPE` and rebuild |
| Blank page or MSAL `invalid_request` | `VITE_AAD_TENANT_ID` / `VITE_AAD_CLIENT_ID` empty in the build | Fill `.env.local` (for docker compose: your shell or the root `.env`), rebuild, redeploy |
| `make deploy-frontend`: "You do not have the required permissions" | No Storage Blob Data Contributor on `stigmpilotweb` | `terraform apply` (`deployer_frontend_storage`), wait a few minutes |
| Answer is "I encountered an issue while processing your request" | No specialist answered (server side): a specialist or MCP error, a timeout, or a kill switch on a specialist, tool or model (on 2026-11-01 the MCP server failing closed caused exactly this) | Check the supervisor and specialist logs (Log Analytics `AppTraces`, "Specialist ... failed", `kill_switch_blocked`), or the turn's `IgmTurnTimeline` |
| History disappeared | It lives in `sessionStorage` | Expected after closing the tab or signing in from another tab |
| `Request failed: 503` on every message | A kill switch is engaged at APIM (global or agent `supervisor`): response header `X-IGM-Kill-Switch: engaged` | Intended containment; operators check `make kill-switch-status` and release it when approved |
| "This assistant is temporarily disabled. Please try again later." | The supervisor refused the request (kill switch), often because it cannot read the kill switch state and fails closed | See [Troubleshooting](../backend/kill_switch/README.md#troubleshooting) in the kill switch README |
| Need to trace one answer server side | — | Copy `X-Turn-Id` from the request in the browser's Network tab; `IgmTurnTimeline("<id>")` in Log Analytics (live) or `IgmTurnEnvelope \| where TurnId == "<id>"` (stored 15–25 min later) |
