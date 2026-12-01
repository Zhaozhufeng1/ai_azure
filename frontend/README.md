# Frontend — STSS Pilot Chatbot

A single-page **React 18 + TypeScript** chat app built with **Vite**. Users sign in with
**Entra ID through MSAL** (OIDC, redirect flow); the SPA then gets an access token for the agents
API and sends each question to the **supervisor agent**. The supervisor accepts the question
(`202 Accepted`) and answers it asynchronously, routing it to the HR and research specialists; the
SPA polls for the answer (see [API](#api)).

In Azure the SPA is a static website (storage account `ststsspilotweb`, container `$web`) served
through **Azure Front Door + WAF**. Front Door also routes `/supervisor/*` to the APIM `supervisor`
API, so the browser calls the API on the **same origin** (no CORS; the APIM API has no CORS policy,
so a cross-origin call would be blocked) and never holds an APIM subscription key (the API is
`subscription_required = false`; the Entra token is the gate).

## Architecture

Three views, from the outside in: where the SPA is hosted and what it talks to, the React
component tree, and the order of calls for one question.

### 1. Hosting and edge

Terraform: `infra/modules/core` (storage account and static website), `infra/modules/waf`
(Front Door profile, endpoint, routes and WAF policy), `infra/modules/apim` (the `supervisor`
API and `policies/agent.xml`), `infra/modules/identity` (the app registrations).

```
                 login.microsoftonline.com  (MSAL redirect sign-in; token for
                          ▲                  api://stss-pilot-agents/agent_access)
                          │
 Browser (SPA) ───────────┴──▶ Front Door afd-stsspilot, endpoint afd-stsspilot
                               WAF policy wafstsspilot (Standard, Prevention, custom rules only:
                               scanner paths/agents, path traversal, SQLi, XSS, unused methods,
                               per-IP rate limits: 600/min on /supervisor/*, 2000/min overall)
                               HTTP -> HTTPS redirect; HTTPS only to both origins; no caching
          ┌────────────────────────┴──────────────────────────┐
          │ route afd-stsspilot-web-route: /*                  │ route afd-stsspilot-default-route:
          ▼                                                   ▼ /supervisor/*
 Storage static website ststsspilotweb ($web)     APIM apim-stsspilot, API `supervisor`
 index.html (also the 404 document), assets      (subscription_required = false; agent.xml):
 (the built SPA, uploaded by make deploy-frontend  1. kill switch fragment (global / supervisor)
  or deploy.yml)                                    2. validate-jwt (aud agents app)
                                                    3. platform access gate stss-platform-access
                                                    4. X-Gateway-Authorization (APIM's identity),
                                                       X-User-Id (oid), X-Turn-Id /
                                                       X-Conversation-Id checked
                                                              │
                                                              ▼
                                                 Container App ca-stsspilot-supervisor
                                                   POST /a2a/tasks           -> 202 + task ID
                                                   GET  /a2a/tasks/{id}      <- polled
                                                   /conversations[...]       history, ratings
                                                   /memory/settings          memory opt-in
                                                 ══ Service Bus (supervisor-inbox) ══▶
                                                   supervisor inbox worker
                                                 ══ Service Bus (agent-tasks) ══▶
                                                   HR / research specialists
                                                   ──▶ APIM /mcp ──▶ MCP tools
```

The more specific `/supervisor/*` route wins over `/*`. The SPA only ever talks to Front Door
(same origin) and to Entra for sign-in. Front Door's WAF blocks with `403` (custom block
response) before APIM sees the request.

### 2. Components

Everything the SPA renders is in `src/App.tsx`; there is no router and no state library.

```
index.html  <div id="root">  ── loads src/main.tsx
└─ main.tsx: React.StrictMode
   └─ MsalProvider instance={msalInstance}          ◀── authConfig.ts: PublicClientApplication,
      └─ App (App.tsx)                                  loginRequest, apiBaseUrl
         │  useMsal()     instance, accounts[0] (name / UPN in the header)
         │  useChatApi()  api.ts: getToken, sendMessage (+ pollTask), listConversations,
         │                getConversation, deleteConversation, clearConversations,
         │                rateAnswer, getMemorySetting, setMemorySetting, accountKey
         │
         ├─ header.header
         │  ├─ ☰ sidebar toggle, "STSS Pilot"
         │  ├─ AuthenticatedTemplate:   user name, "+ New Chat", "Sign out" (logoutRedirect)
         │  └─ UnauthenticatedTemplate: "Sign in" (loginRedirect(loginRequest))
         └─ div.layout
            ├─ AuthenticatedTemplate (when the sidebar is shown)
            │  └─ aside.sidebar
            │     ├─ "History" / "Older conversations", "Clear" (recent window only)
            │     ├─ conversation list (select = open, × = delete)
            │     └─ footer: "Older conversations (30–90 days)" / "← Back to recent",
            │        "Forget everything", memory checkbox (hidden when unreadable), note
            └─ div.chat-column
               ├─ AuthenticatedTemplate: main.chat
               │  ├─ welcome screen + 4 suggestion chips      (no messages yet)
               │  ├─ bubbles: user = plain text; assistant = ReactMarkdown
               │  │   + "Memories used (n)" details + 👍 / 👎 (answers with a turnId)
               │  └─ typing indicator                          (while busy)
               ├─ UnauthenticatedTemplate: main.chat "Please sign in ..."
               └─ AuthenticatedTemplate: form.composer (input + Send; disabled while busy)
```

State lives in `App` (`useState`): the sidebar list and window, the active conversation ID, the
messages, the input, `busy`, the memory setting (`null` = unknown, then hidden) and the last
rating error. When `accountKey` (the signed-in account) changes, `App` clears the chat, reloads
the recent window and reads the memory setting.

### 3. Sign-in, question, poll

```
 User        App / useChatApi        MSAL (sessionStorage)    Entra        Front Door -> APIM
  │                 │                        │                  │           -> supervisor
  │ Sign in ───────▶│ loginRedirect(scopes) ─┼─────────────────▶│                │
  │◀──────────── redirect back to window.location.origin, account cached        │
  │                 │ useEffect(accountKey): removeLegacyHistory, then           │
  │                 │ GET /supervisor/conversations?window=recent ─────────────▶│ 200 list
  │                 │ GET /supervisor/memory/settings ─────────────────────────▶│ {enabled}
  │ question ──────▶│ acquireTokenSilent ───▶│ cached or refreshed token        │
  │                 │ POST /supervisor/a2a/tasks                                │
  │                 │   Authorization, X-Conversation-Id, X-Turn-Id ───────────▶│ queued on
  │                 │◀──────────── 202 {task_id, status: submitted}, Retry-After │ Service Bus
  │                 │                X-Turn-Id (the turn the answer is saved under)
  │                 │ loop (Retry-After, then x1.5, at most 5 s; give up at 6 min):
  │                 │   acquireTokenSilent; GET /supervisor/a2a/tasks/{id} ────▶│
  │                 │◀──────────── 200 {status: working | completed | failed}    │
  │◀── answer ──────│ completed: Markdown bubble (+ memories, thumbs)           │
  │                 │ GET /supervisor/conversations?window=recent ─────────────▶│ refreshed
  │ 👍 / 👎 ───────▶│ PUT /supervisor/conversations/{id}/turns/{turnId}/feedback ▶│ {rating}
```

Each request gets its token with `acquireTokenSilent` just before it is sent; the access token
itself is not stored by the app.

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
| `index.html` | HTML shell: `<div id="root">`, loads `/src/main.tsx`, title "STSS Pilot Chatbot" |
| `src/main.tsx` | Entry point: renders `<App />` inside `<MsalProvider instance={msalInstance}>` (React `StrictMode`), imports `styles.css` |
| `src/authConfig.ts` | MSAL configuration: `msalInstance` (`PublicClientApplication`), `loginRequest` (scopes), `apiScope`, `apiBaseUrl` |
| `src/api.ts` | `useChatApi()` hook: token acquisition, `POST {apiBaseUrl}/a2a/tasks` with the turn headers (`X-Turn-Id`, `X-Conversation-Id`), polling `GET {apiBaseUrl}/a2a/tasks/{id}` for the answer and the memories it used, error mapping, conversation history from `{apiBaseUrl}/conversations` (list, open, delete, clear), the memory setting (`{apiBaseUrl}/memory/settings`); `Message`, `Answer`, `ConversationSummary` and `Conversation` types |
| `src/App.tsx` | The whole UI (see [Components](#2-components)): header (sidebar toggle, user name, sign in/out, New Chat), history sidebar (windows, Clear, Forget everything, memory setting), chat bubbles (Markdown for assistant, "Memories used", 👍 / 👎), welcome screen with suggestion chips, typing indicator, composer |
| `src/styles.css` | All styling (layout, header, sidebar, bubbles, Markdown, code blocks, suggestion chips, typing indicator) |
| `src/vite-env.d.ts` | Types for the four `VITE_*` variables on `import.meta.env` |
| `src/__tests__/` | Vitest tests (see [Testing](#testing)); `setup.ts` loads jest-dom matchers and stubs `scrollIntoView` (missing in jsdom) |
| `vite.config.ts` | Dev server (port 5173, `/supervisor` proxy) and Vitest config (`jsdom`, globals, setup file, CSS) |
| `tsconfig.json` | TypeScript config (`ES2020`, `moduleResolution: bundler`, `jsx: react-jsx`, `noEmit`, strict) |
| `Dockerfile` | Optional container image: Node 20 build stage (`VITE_*` as build arguments), then `nginx:alpine` with `nginx.conf` serving `dist/` on port 80 (built by `make images`; Azure uses the static website instead) |
| `nginx.conf` | SPA fallback to `index.html`, and `/supervisor/` proxied to `http://supervisor:8080/` (prefix stripped, 180 s read timeout). That host only resolves on a container network with a service named `supervisor` |
| `.dockerignore` | Keeps `node_modules` and `dist` out of the build context |
| `.env.example` | Template for `.env.local` |

## Features

- **Sign in / sign out** with `loginRedirect` / `logoutRedirect`. Signed-out users see only a
  "Please sign in" screen; everything else is wrapped in `AuthenticatedTemplate`. Signed in, the
  header shows the account's display name (else its sign-in name, with the sign-in name as the
  tooltip). Sign out clears the sidebar and the chat before redirecting.
- **Sidebar toggle** (☰) shows or hides the history sidebar; the composer spans the chat column
  only, not the sidebar.
- **New Chat** clears the chat and the active conversation; the next message starts a new
  conversation ID.
- **Chat**: the composer is disabled while a request is in flight (from the POST until the polled
  task is finished); a typing indicator shows; the view scrolls to the newest message.
- **Markdown answers**: assistant messages render through `react-markdown`; inline code gets
  `.inline-code`, fenced code a `<pre class="code-block">`. User messages are plain text.
- **Suggestion chips** on the welcome screen fill the input ("What is the PTO policy?",
  compensation bands, code of conduct, a research question).
- **Conversation history** (sidebar): **kept on the server, per user**, so the same list appears
  in any browser or on any device. The supervisor saves each completed turn (failed requests are
  not saved); the sidebar reloads from `GET {apiBaseUrl}/conversations` after each answer and
  when the signed-in account changes. It shows the **last 30 days**, newest first; the title is
  the first 60 characters of the **latest** prompt. **"Older conversations (30–90 days)"** lists
  the rest; conversations are deleted after 90 days. Select one to reopen it
  (`GET …/conversations/{id}`), × deletes one, **Clear** deletes the ones in the sidebar (last 30
  days, `DELETE …?scope=recent`), **Forget everything** deletes all 90 days after a confirmation
  (`scope=all`). Deleting removes it from the user's history; the audit envelope keeps its own
  record. Only the signed-in user's conversations are ever returned (the server keys them by the
  token's object ID). Nothing is kept in the browser: the per-tab history of earlier versions
  (`stss-conversations*` in `sessionStorage`) is removed on load. The supervisor uses the user's
  own history as context on the server (follow-up questions; plan
  `docs/plans/conversation-history-and-memory.md`, phases 2 and 3): the browser sends only the
  new message and the conversation ID.
- **Memory of older conversations** (opt-in, **off by default**): the checkbox "Use memories of
  older conversations (10–90 days)" in the sidebar reads and sets `GET`/`PUT
  {apiBaseUrl}/memory/settings`. On, the scheduled memory job (`backend/memory_job`) distils
  facts from the user's conversations that are 10–90 days old, and the supervisor may use them
  as background. Turning it off asks first and **deletes** the
  user's memories. An answer that drew on memories shows **"Memories used (n)"**, a disclosure
  listing them (from the task result, and on reopened conversations from the stored turn).
  **Forget everything** and deleting a conversation also delete the memories built from it.
  The setting is hidden when it cannot be read.
- **Answer ratings**: every saved answer (new or reopened) has 👍 / 👎 under it. A click saves
  the rating at once (`PUT {apiBaseUrl}/conversations/{id}/turns/{turnId}/feedback`); clicking
  the selected thumb again clears it. If it cannot be saved, the thumb goes back and a short
  message appears next to it. Reopened conversations show the saved rating. Error bubbles have no
  thumbs. Ratings are kept even when the conversation is deleted (the sidebar note says so): the
  supervisor's feedback store keeps each one with the user, the redacted question and answer and
  the turn's agent workflow and trace. The SPA only sends the rating; see
  [Answer ratings](../README.md#answer-ratings).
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
| `VITE_API_SCOPE` | `authConfig.ts` (`loginRequest.scopes`) | `api://stss-pilot-agents/agent_access` | `terraform -chdir=infra output -raw agent_access_scope` |
| `VITE_API_BASE_URL` | `authConfig.ts` (`apiBaseUrl`) | `/supervisor` | Fixed. Falls back to `/supervisor` only when the variable is **undefined** (`??`); an empty value means the root path |

All four values are public (they end up in the JavaScript bundle); none of them is a secret.

The `terraform output` commands read the stage's remote state, so run them with the stage's data
directory after `make tf-init`: `export TF_DATA_DIR=.terraform-dev` (see
[`infra/README.md`](../infra/README.md)).

Example `.env.local` for the deployed environment:

```bash
VITE_AAD_TENANT_ID=<tenant-id>
VITE_AAD_CLIENT_ID=<frontend_app_id output>
VITE_API_SCOPE=api://stss-pilot-agents/agent_access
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

1. **Sign in**: `instance.loginRedirect({ scopes: [api://stss-pilot-agents/agent_access] })`.
   No consent prompt: `agent_access` is an admin-consent scope, but Terraform pre-authorizes the
   frontend app for it (`azuread_application_pre_authorized.frontend_obo`). The agents app
   does not require assignment (on Entra ID Free an app cannot be assigned to a group), so any
   user in the tenant can sign in and get a token. APIM decides instead: its platform access
   fragment (`stss-platform-access`) admits only users whose `groups` claim contains an agent user
   group or an environment group (members in `infra/env/<stage>/people/`); anyone else gets 403
   with a JSON `detail` ("You do not have access to the STSS assistant yet. ..."), which the
   chatbot shows. Which specialists a user may reach is still decided by the agent user groups.
2. **Token per call**: `useChatApi().getToken()` calls `acquireTokenSilent({ scopes, account:
   accounts[0] })` before the POST and again before every poll. MSAL returns the cached token or
   refreshes it silently, so a long wait does not outlive the token.
3. **Call**: the token goes in `Authorization: Bearer <token>`. It is a delegated (user) token
   for the agents app: `aud` = the agents app client ID, `scp` = `agent_access`, plus the user's
   `oid` and `groups`.
4. **Downstream**: APIM `validate-jwt` checks it; the supervisor verifies it again and requires
   APIM's gateway token. The user's `groups` claim drives the delegation policy (which
   specialists the user may reach) and document-level filtering in AI Search and Storage. When it
   accepts the request, the supervisor exchanges the token (OBO) for an MCP-only token, seals it
   with its own Key Vault key and queues it with the task; the browser's token itself is never
   queued and never leaves the supervisor.

### Redirect URIs (Terraform)

`azuread_application_redirect_uris.frontend_spa` (`infra/modules/identity`) registers, as SPA
redirect URIs, the union of:

- `var.frontend_redirect_uris` for local development, set per stage in
  `infra/env/<stage>/stage.tfvars` (dev: `http://localhost:5173`, `http://localhost:3000`;
  staging and prod: none), and
- the deployed origins: the Front Door endpoint and the static website endpoint.

If you serve the SPA from any other origin, add it to `frontend_redirect_uris` in the stage's
`stage.tfvars` and apply (`make tf-plan`, `make tf-apply`), or sign-in fails with `AADSTS50011`
(redirect URI mismatch).

## API

Requests are asynchronous: `sendMessage` in `src/api.ts` submits the question, then polls for
the answer.

**1. Submit** (one per question):

```http
POST {VITE_API_BASE_URL}/a2a/tasks
Authorization: Bearer <access token>
Content-Type: application/json
X-Conversation-Id: <conversation ID>
X-Turn-Id: <turn ID>

{
  "turn_id": "<the same turn ID>",
  "message": { "role": "user", "content": "<prompt>" }
}
```

The supervisor checks the request, queues it and answers `202 Accepted` with `Location:
tasks/{id}`, `Retry-After: 2` and an `X-Turn-Id` header:

```json
{ "task_id": "<server task ID>", "status": "submitted", "content": "" }
```

The body's `task_id` is generated by the supervisor. The request's `turn_id` is informational
(the server uses the `X-Turn-Id` header); a legacy `task_id` in the request is ignored. A `200`
whose status is already `completed` or `failed` is accepted too and handled like a finished
poll.

**2. Poll** `GET {VITE_API_BASE_URL}/a2a/tasks/{task_id}` (with `Authorization` only) until the
status is `completed` or `failed`:

| Setting | Value |
| --- | --- |
| First delay | The POST's `Retry-After` (seconds), else 2 s |
| Next delays | `min(max(Retry-After, previous delay × 1.5), 5 s)`: the server sends `Retry-After: 2` while the task is `submitted` or `working`, so the delay grows 2 s, 3 s, 4.5 s, then stays at 5 s |
| Token | A fresh `getToken()` before each poll |
| Give up | After 6 minutes: `Error("The request took too long to complete. Please try again.")` |

Each poll returns the same `A2ATaskResponse` shape. `completed`: the SPA displays `content`
(Markdown). `failed`: `content` is the server's user-facing message, and the SPA throws it as an
error (shown as `**Error:** <message>`). The supervisor itself reports a task still pending after
`TASK_RESULT_TIMEOUT_SECONDS` (default 600 s) as `failed` with the same "took too long" text; the
SPA's 6-minute limit is shorter, so the SPA normally gives up first. Polls are owner-only: another
user's task ID answers `404 Task not found`, like an unknown one. Polls are not rate-limited by the
supervisor.

Only the current prompt and the conversation ID are sent; the SPA never sends earlier
messages. The supervisor reads the conversation's earlier turns from its own history store (the
last `CONTEXT_CURRENT_TURNS`, default 10) as context, so follow-up questions work. Summaries of
the user's *other* recent conversations are off by default (`CONTEXT_SHORT_MEMORY_TOKENS=0`), and
long-term memory is used only when the user turned it on.

**Deploy the SPA together with the backend.** A build from before the asynchronous API expects
the answer in the POST response: against the current supervisor it shows an empty answer for
every question (the 202 body has empty `content`). The current SPA against an old supervisor
works (a `200 completed` is accepted), but there is no reason to run that mix. Roll out
Terraform, the images and the SPA in one change.

The two headers identify the request for the
[Unified Audit Envelope](../backend/audit_envelope/README.md) (one audit record per turn):

| Header | Value | Lifetime |
| --- | --- | --- |
| `X-Turn-Id` | A new `crypto.randomUUID()` per message (also sent as the body's `turn_id`) | One per message |
| `X-Conversation-Id` | The conversation's ID: the active conversation's `id`, or a new UUID for the first message of a new chat (then saved as that conversation's `id` once the answer arrives) | All messages of one chat in the sidebar. If the first message of a new chat fails, nothing is saved and the next attempt gets a new ID |

APIM keeps both when they match `^[A-Za-z0-9._:-]{1,64}$` (UUIDs do); otherwise it replaces the
turn ID with a new GUID and blanks the conversation ID. The supervisor returns the turn ID in
`X-Turn-Id` on the `202` and on its own error responses to the POST (400, 503, ...); polls carry
no turn headers. The turn lasts until the answer is stored, not until the POST returns (see the
[audit envelope](../backend/audit_envelope/README.md#how-a-turn-is-identified)). The SPA reads
the `X-Turn-Id` of the `202` (else keeps its own) as the answer's turn: the history saves the
answer under it, and the answer is rated by it. It does not show it; to find a turn for
support, take `X-Turn-Id` from the POST in the browser's developer tools (Network tab) and query
`StssTurnTimeline("<id>")` in Log Analytics.

Behind those calls (all server side, for orientation): APIM checks the kill switch, validates the
token and adds `X-Gateway-Authorization` and `X-User-Id`. On the POST the supervisor checks the
rate limit and the kill switch, screens the prompt with Content Safety (a block is an immediate
400), exchanges the user's token for an MCP token, records the task as `submitted` and publishes
it to its own Service Bus inbox (`supervisor-inbox`). Its inbox worker then marks the task
`working`, asks the LLM which specialists to use, fans the task out over Service Bus, collects
the replies (up to about 2 minutes), aggregates them with the LLM, screens the answer, and stores
the result (`completed` or `failed`) in the task table, where the polls read it. Expect answers
to take several seconds.

### Error handling

On a non-2xx response, to the POST or to any poll, `sendMessage` reads the body and throws
`Error(message)`, where message is, in order: `detail.message` (JSON), else `detail` (JSON
string), else `Request failed: <status>`. A poll that returns a `failed` task throws its
`content` (or "The request failed. Please try again." when empty), and the polling timeout
throws "The request took too long to complete. Please try again.". `App.tsx` shows each as
`**Error:** <message>`. There is no retry and no special handling per status (the SPA uses
`Retry-After` only as the polling delay, not to retry an error); one failed poll ends the
request; the failed prompt stays in the chat, and the conversation is not saved. A `detail`
that is an object without `message` (for example FastAPI's 422 validation list, which the
SPA's own requests do not trigger) would show as `[object Object]`.

| Status | Where it comes from | Body | What the user sees |
| --- | --- | --- | --- |
| 400 | Supervisor POST: prompt blocked by Content Safety (nothing is queued) | `{"detail": {"error": "content_safety", "message": "...", "categories": {...}}}` | The Content Safety reason (`detail.message`) |
| 401 | APIM `validate-jwt` (missing, expired or wrong-audience token), or the supervisor's own checks | APIM: `{"error": "Unauthorized", "requestId": "..."}`; supervisor: `{"detail": "..."}` | `Request failed: 401`, or the supervisor's `detail` |
| 403 | APIM platform access gate (`stss-platform-access`): the user is in no agent user group and no environment group | `{"detail": "You do not have access to the STSS assistant yet. Ask the owner of your team, or the platform team, to add you to an agent user group."}` | That message |
| 403 | Other APIM policy | `{"error": "Forbidden", ...}` | `Request failed: 403` |
| 403 | Front Door WAF (`wafstsspilot`): a custom rule matched, or the client IP passed a rate limit (600 requests/min to `/supervisor/*`, 2000/min to the endpoint) | WAF block page, not JSON | `Request failed: 403` |
| 404 | `/supervisor` not routed (wrong origin, see [Troubleshooting](#troubleshooting)) | static-site `index.html` or APIM error | `Request failed: 404` |
| 404 | Supervisor poll: no such task, or the task belongs to another user | `{"detail": "Task not found"}` | `Task not found` |
| 429 | Supervisor per-user rate limit on the POST (`Retry-After: 60`) | `{"detail": "Rate limit exceeded. Please try again later."}` | That message |
| 503 | **Kill switch at APIM**: global kill or the supervisor agent killed ([`backend/kill_switch`](../backend/kill_switch/README.md)), on the POST or on a poll. Headers `X-STSS-Kill-Switch: engaged`, `Retry-After: 300` | `{"error": "Service disabled", "requestId": "..."}` (no `detail`) | `Request failed: 503` |
| 503 | **Kill switch in the supervisor POST**: it refused the request itself before queuing it, for example when it cannot read the kill switch state (fails closed). Same headers, plus `X-Turn-Id` | `{"detail": {"error": "kill_switch", "message": "This assistant is temporarily disabled. Please try again later.", "incident_id": "..."}}` | `This assistant is temporarily disabled. Please try again later.` |
| 503 | Supervisor could not queue the task (Service Bus, token exchange, Key Vault or task store failure) on the POST, or could not read the task store on a poll | `{"detail": "I encountered an issue while processing your request. Please try again later."}` | That message |
| 5xx | Supervisor or APIM failure (APIM masks details) | `{"error": "Request failed", "requestId": "..."}` or plain text | `Request failed: <status>` |

A task that **fails** after it was accepted comes back as `200` with `status: "failed"`; the SPA
shows its `content` as an error:

| Failed task `content` | Cause |
| --- | --- |
| "This assistant is temporarily unavailable. Please try again later." | The inbox worker refused the queued task because of the kill switch (a route kill such as `*:supervisor`, checked when the worker picks it up), or the handler hit a `KillSwitchEngaged`. A global or agent `supervisor` kill shows the 503 rows instead: APIM blocks the polls, and the worker cannot store this text |
| "I encountered an issue while processing your request. Please try again later." | No answer at all: routing failed (for example both chat models killed) or every specialist failed, timed out or was killed; or the supervisor's handler failed, the task expired in the queue (`TASK_MAX_AGE_SECONDS`, default 240 s), or its sealed token could not be opened or verified |
| "The request took too long to complete. Please try again." | Still `submitted` or `working` after `TASK_RESULT_TIMEOUT_SECONDS` (default 600 s); the SPA's own 6-minute limit throws the same text |

Some **completed** answers still mean something went wrong. The SPA shows them as normal
answers:

- No specialist answered and the delegation policy refused at least one: "I encountered an
  issue while processing your request because you lack permission or access to the HR
  assistant. Contact your administrator if you need access." (or the research assistant, or
  both; followed by the "Please try again later" text when another specialist failed too). When
  another specialist did answer, the aggregated answer notes briefly that the user has no access
  to that assistant (no group names or policy text).
- The answer failed Content Safety: replaced with "I'm unable to provide a response to that
  query at this time...".
- Kills of a specialist, a tool or a model (rather than the supervisor): the supervisor answers
  with what is left; with nothing left the task fails (the error above; see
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
`http://localhost:8100` (the supervisor run with `uvicorn ... --port 8100`) and **strips the
`/supervisor` prefix**, so `/supervisor/a2a/tasks` reaches `http://localhost:8100/a2a/tasks`. That
mirrors production, where APIM serves the supervisor under `/supervisor`.

Keep port 5173 free: if it is taken, Vite moves to 5174, which is not a registered redirect URI.

Locally there is no APIM: the supervisor must run with `REQUIRE_GATEWAY_TOKEN` unset or `false`
(the default), or every call is rejected for lacking the gateway token. The supervisor queues
every question on Service Bus, so it also needs `SERVICE_BUS_CONNECTION_STRING` or
`SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE` (root `.env`); without either, every POST answers 503
("I encountered an issue ..."). Without `TASK_STORE_ENDPOINT` the task state is kept in the
supervisor process, which works with the single local replica. Sign-in still goes to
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
  --account-name ststsspilotweb \
  --auth-mode login \
  -s frontend/dist \
  -d '$web' \
  --overwrite
```

Prerequisites:

1. **`frontend/.env.local`** with the deployed values (see [Configuration](#configuration)).
2. **`az login`** as a user with **Storage Blob Data Contributor** on `ststsspilotweb`. The
   access configuration grants it to every operator in
   `infra/env/<stage>/people/operators.yaml` (`azurerm_role_assignment.operator["frontend_blob:<id>"]`
   in `infra/access/people.tf`, applied with `make access-plan` / `make access-apply`), and to the
   GitHub deploy identity (`deploy:frontend_blob`, see [GitHub Actions](#github-actions)); role
   assignments can take a few minutes to apply. Override the account with
   `make deploy-frontend FRONTEND_STORAGE=<account>`.
3. The storage account has **no account keys** (`allowSharedKeyAccess = false`, like every
   storage account in the platform), so uploads must use Entra (`--auth-mode login`, as the
   Makefile and the workflow do); a key or SAS does not work, and Storage Explorer must sign in
   with Entra.
4. The static website is configured by Terraform (`infra/modules/core`). It is a data-plane
   setting, so `terraform_data.frontend_static_website` runs `az storage blob service-properties
   update --auth-mode login --static-website --index-document index.html --404-document
   index.html` on the machine that applies, when the account is created or replaced. That needs
   the Azure CLI signed in there, with data-plane access to the account.

**Use the Front Door URL** (`terraform -chdir=infra output -raw frontdoor_url`, currently
`https://afd-stsspilot-g0ewhucug2fbfvc0.a02.azurefd.net`). The static website URL
(`https://ststsspilotweb.z13.web.core.windows.net/`) serves the same files, but it has no
`/supervisor` route, so sign-in works and every chat request fails. Front Door also applies the
WAF policy (`wafstsspilot`, Standard SKU, Prevention mode) to all paths and redirects HTTP to
HTTPS; it forwards to both origins over HTTPS only. Managed WAF rule sets need the Premium SKU,
so the policy has custom rules only (`infra/modules/waf`): scanner paths and agents, path
traversal, SQL injection and XSS patterns, methods other than GET, HEAD, POST, PUT, PATCH,
DELETE and OPTIONS, and per-client-IP rate limits (`supervisor_rate_limit_per_minute` 600 on
`/supervisor/*`, `chatbot_rate_limit_per_minute` 2000 on the endpoint); a block is a `403`.
The policy also covers Phoenix's Front Door endpoint when Phoenix is deployed. Front Door access
and WAF logs go to Log Analytics (`ds-stsspilot-frontdoor`).

Caching is not enabled on the Front Door routes, so uploaded files are served immediately;
hard-refresh the browser if it still shows the old version.

### GitHub Actions

The `frontend` job of `.github/workflows/deploy.yml` (manual `workflow_dispatch`, or called by
`cd.yml` after a push to `main`) does the same without `.env.local`: Node 20,
`npm install && npm run build` with `VITE_AAD_TENANT_ID` / `VITE_AAD_CLIENT_ID` from the GitHub
environment variables (`VITE_API_SCOPE` and
`VITE_API_BASE_URL` are fixed in the workflow), then `az storage blob upload-batch` to
`st${NAME_PREFIX}web` / `$web`. It signs in with the OIDC deploy identity from
`infra/access/github.tf`, which the access configuration grants Storage Blob Data Contributor on
the storage account (`deploy:frontend_blob`). The same workflow builds and rolls out the images
(`build-and-deploy`), so the SPA and the supervisor change together (see [API](#api)); the jobs
run in parallel. The `frontend` job of `ci.yml` (pushes to any branch but `main`, pull requests
into `main`, and the CD gate) runs `npm ci`, `npm test` and the build.

## Testing

Vitest with React Testing Library in `jsdom` (config in `vite.config.ts`, setup in
`src/__tests__/setup.ts`). MSAL and `useChatApi` are mocked, so tests need no network or Entra.

```bash
cd frontend
npx vitest run                 # or: npm test
```

| File | Tests | Covers |
| --- | --- | --- |
| `src/__tests__/App.test.tsx` | 35 | 5.1 renders (6: header, welcome screen, suggestion chips, sign-in/new-chat buttons, the signed-in user's name in the header, the composer in the chat column, not under the sidebar); 5.2 chat input (5: field, send button enable/disable, chips fill the input); 5.3 send message (3: user message shown, API error shown, input disabled while busy); 5.6 Markdown (4: bold, inline code, code blocks, lists); 5.7 sidebar history (7): loads the recent window, refreshes after an answer, opens a conversation from the server, older conversations, Clear deletes only the recent window, Forget everything asks first, history errors leave the chat usable; 5.8 memory (5): the opt-in setting off by default and turned on, asks before turning it off, hidden when unreadable, "Memories used" shown, no disclosure without memories; 5.9 answer ratings (5): rate up and clear with a second click, switch up to down, put back with a message when it cannot be saved, a reopened conversation shows its rating and rates by its turn, no thumbs on an error |
| `src/__tests__/api.test.ts` | 22 | 5.4 server-side history (10, `fetch` stubbed): account key, list recent and older with the bearer token, open as chat messages, 404 as not found, delete one, Clear (`scope=recent`) and Forget everything (`scope=all`), server error message, turn order, old per-tab history removed. `sendMessage` submit and poll (4, `fetch` stubbed, fake timers): polls until `completed` and returns the answer (POST URL and method, poll URL, bearer token on the poll), a `failed` task becomes an error with its message, a rejected submission (Content Safety 400) shows `detail.message`, gives up after the polling timeout ("took too long"). Memory (4): read the setting with the bearer token, turn it on with a PUT, a failed change is an error, stored turns keep their memories. Ratings (4): the answer's turn ID is the server's `X-Turn-Id` (else the one sent), rate with a PUT to the turn (URL-encoded, JSON body, bearer token), clear with `null`, a 404 becomes "can no longer be rated"; opening a conversation keeps each turn's `turnId` and `rating` |
| `src/__tests__/authConfig.test.ts` | 3 | 5.5 exports (`apiScope`, `loginRequest`, `msalInstance`), `msalInstance` is a `PublicClientApplication`, `apiBaseUrl` defaults to `/supervisor` |

60 tests in total (counted from the test files); the numbers (5.1–5.9) are the rows of
[`test-plan.md`](../test-plan.md#phase-5-frontend-tests). Not covered: the values of the
`X-Turn-Id` / `X-Conversation-Id` request headers (only read back, not asserted), the backoff
delays themselves, and a non-2xx poll, since `App.test.tsx` mocks `useChatApi` and the polling
tests check only the outcome. Phase 8 check 8.6 sends the same headers with curl against APIM.

In `scripts/test.sh` the frontend is covered by:

| Check | Command |
| --- | --- |
| 1.4 TypeScript compilation | `cd frontend && npx tsc --noEmit` |
| 1.5 Vite build | `npm --prefix frontend run build` |
| 5.1–5.9 Frontend tests | `cd frontend && npx vitest run` (60 tests) |
| 6.1 Frontend loads | `GET` the static website URL, expects 200 |
| 6.2 Frontend via Front Door | `GET` the Front Door URL, expects 200 |

## Docker

`frontend/Dockerfile` builds an nginx image of the SPA (`make images` tags it
`stsspilot-frontend:<tag>`):

- `VITE_*` values are baked in at **build** time; pass them as `--build-arg`. Build args become
  environment variables, which take precedence over `.env` files in Vite, even when empty, so
  `frontend/.env.local` is ignored for any `VITE_*` passed as a build arg.
- The build stage copies only `package.json` before `npm install` (no lockfile), so dependency
  versions can drift from `package-lock.json`.
- nginx (`nginx.conf`) proxies `/supervisor/` to `http://supervisor:8080/` with the prefix
  stripped, like the Vite dev proxy. Run it on a container network where the supervisor is named
  `supervisor`; otherwise nginx cannot resolve the host and does not start.
- Sign-in still needs `VITE_AAD_TENANT_ID` / `VITE_AAD_CLIENT_ID` and `http://localhost:5173`
  registered as a redirect URI (it is in the `frontend_redirect_uris` default).

`make images` also builds a local `stsspilot-frontend:<tag>` image; nothing in Azure runs it, since
production uses the static website.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `AADSTS50011` redirect URI mismatch on sign-in | Page origin not registered | Add it to `frontend_redirect_uris` in `infra/env/<stage>/stage.tfvars`, then `make tf-plan` and `make tf-apply` |
| The chatbot shows "You do not have access to the STSS assistant yet ..." (APIM 403) | APIM's platform access gate: the user is in no agent user group and no environment group (or in more than 200 groups, so the token has no `groups` claim), or signed in before being added | Add the user (`- id: <object ID>`, `name: <display name>`) to `infra/env/<stage>/people/agent-users/<agent>.yaml` in a pull request, merge, then `make access-plan` and `make access-apply` (the access configuration, `infra/access`; operators only), then sign in again |
| `Request failed: 403` and no JSON `detail` | Front Door's WAF blocked the request: a custom rule (scanner path or user agent, path traversal in the URL, an SQL injection or XSS pattern in the query string; the prompt in the POST body is not inspected) or the per-IP rate limit; or another APIM policy | The Front Door WAF log in Log Analytics (diagnostic setting `ds-stsspilot-frontdoor`, category `FrontDoorWebApplicationFirewallLog`) names the rule; after a rate-limit block, wait a minute |
| `AADSTS65001` consent error | Frontend app not pre-authorized for `agent_access` (the scope needs admin consent otherwise) | Check `azuread_application_pre_authorized.frontend_obo` was applied |
| Every chat request fails with `Request failed: 404` | Opened the static website URL, or `npm run preview`, which have no `/supervisor` route | Use the Front Door URL (or `npm run dev` locally) |
| `Request failed: 401` | Token missing, expired, or for the wrong audience; or a stale build with old `VITE_*` values | Sign out and in; check `VITE_API_SCOPE` and rebuild |
| Blank page or MSAL `invalid_request` | `VITE_AAD_TENANT_ID` / `VITE_AAD_CLIENT_ID` empty in the build | Fill `.env.local` (for the Docker image: `--build-arg`), rebuild, redeploy |
| `make deploy-frontend`: "You do not have the required permissions" | No Storage Blob Data Contributor on `ststsspilotweb` | Add yourself to `infra/env/<stage>/people/operators.yaml` in a pull request, merge, `make access-plan` and `make access-apply`, wait a few minutes |
| Upload or Storage Explorer fails with `KeyBasedAuthenticationNotPermitted` | Account keys and SAS are disabled on every storage account | Use Entra: `--auth-mode login`, or sign Storage Explorer in with Entra |
| Every answer is empty | An SPA build from before the asynchronous API: it expects the answer in the POST, which now returns `202` with empty `content` | Redeploy the current SPA (`make deploy-frontend`, or the `deploy.yml` workflow) |
| "The request took too long to complete. Please try again." | The answer was not ready within the SPA's 6 minutes (or the supervisor's 600 s): the inbox worker is down or backed up, or the task message was lost | Check the supervisor logs for the task (`AppTraces`, "Task ... queued", "Task ... answered") and the `supervisor-inbox` subscription (active and dead-lettered messages); `StssTurnTimeline("<X-Turn-Id>")` |
| `Task not found` | The poll is for a task the signed-in user does not own (another user's ID, or the account changed mid-request), or the record does not exist: locally, without `TASK_STORE_ENDPOINT`, records live in the supervisor process and are lost on restart | Ask again; in Azure check that `TASK_STORE_ENDPOINT` is set (records are not deleted, so an old task of the same user is still found) |
| "I encountered an issue while processing your request. Please try again later." as an **error** (not an answer) | The POST could not queue the task (503: Service Bus, OBO, Key Vault or task store), a poll could not read the task store (503), or the queued task failed | Supervisor logs: "Task not accepted: ...", "Task ... status unavailable", or the task's failure |
| "This assistant is temporarily unavailable. Please try again later." | The kill switch stopped the queued task in the supervisor's inbox worker | As for the 503 kill switch rows: `make kill-switch-status` |
| Error "I encountered an issue while processing your request" right after a normal wait | No answer came (server side): routing failed, or every specialist failed: a specialist or MCP error, a timeout, or a kill switch on a specialist, tool or model (on 2026-11-01 the MCP server failing closed caused exactly this) | Check the supervisor and specialist logs (Log Analytics `AppTraces`, "Routing failed", "Specialist ... failed", `kill_switch_blocked`), or the turn's `StssTurnTimeline` (outcome `error`) |
| History disappeared | It is on the server, per user: 30 days in the sidebar, 90 in "Older conversations" | Older than 90 days (purged), or deleted. "History is unavailable" in the sidebar: the supervisor's `/conversations` returned an error (check its logs and the `conversations` table role) |
| `Request failed: 503` on every message | A kill switch is engaged at APIM (global or agent `supervisor`): response header `X-STSS-Kill-Switch: engaged` | Intended containment; operators check `make kill-switch-status` and release it when approved |
| "This assistant is temporarily disabled. Please try again later." | The supervisor refused the request (kill switch), often because it cannot read the kill switch state and fails closed | See [Troubleshooting](../backend/kill_switch/README.md#troubleshooting) in the kill switch README |
| Need to trace one answer server side | — | Copy `X-Turn-Id` from the request in the browser's Network tab; `StssTurnTimeline("<id>")` in Log Analytics (live) or `StssTurnEnvelope \| where TurnId == "<id>"` (stored 15–25 min later) |
