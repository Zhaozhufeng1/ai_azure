import { useMsal } from "@azure/msal-react";
import { apiBaseUrl, loginRequest } from "./authConfig";

export type Message = { role: "user" | "assistant"; content: string; id: string };
export type Conversation = { id: string; title: string; messages: Message[]; updatedAt: string };

// History is kept in this tab's sessionStorage, one entry per signed-in user:
// "igm-conversations:<account id>". A user only ever reads their own key, so
// signing in as someone else in the same tab shows that user's history only.
const CONVERSATIONS_PREFIX = "igm-conversations:";
// The old key, shared by every user of the tab. Removed on first use.
const LEGACY_CONVERSATIONS_KEY = "igm-conversations";

/** Storage key of an account's history; null when nobody is signed in. */
export function conversationsKey(
  account: { homeAccountId?: string; username?: string } | undefined
): string | null {
  const id = account?.homeAccountId || account?.username;
  return id ? CONVERSATIONS_PREFIX + id : null;
}

/** A2A task as returned by POST (202) and GET /a2a/tasks/{id}. */
type TaskResponse = {
  task_id: string;
  status: "submitted" | "working" | "completed" | "failed";
  content: string;
};

const DEFAULT_POLL_DELAY_MS = 2000;
const MAX_POLL_DELAY_MS = 5000;
// The server reports a task still pending after 10 minutes as failed.
const POLL_TIMEOUT_MS = 6 * 60 * 1000;

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/** Retry-After (seconds) as milliseconds, else the default polling delay. */
function retryAfterMs(res: Response): number {
  const seconds = Number(res.headers?.get?.("Retry-After"));
  return Number.isFinite(seconds) && seconds > 0 ? seconds * 1000 : DEFAULT_POLL_DELAY_MS;
}

async function errorDetail(res: Response): Promise<string> {
  const body = await res.text();
  let detail = `Request failed: ${res.status}`;
  try {
    const err = JSON.parse(body);
    detail = err.detail?.message || err.detail || detail;
  } catch {
    // ignore parse error
  }
  return detail;
}

/** The answer of a finished task; a failed task's message becomes an error. */
function finish(task: TaskResponse, conversationId: string): { answer: string; conversationId: string } {
  if (task.status === "failed") {
    throw new Error(task.content || "The request failed. Please try again.");
  }
  return { answer: task.content, conversationId };
}

/** Load one user's conversations from session storage. */
function loadConversations(key: string | null): Conversation[] {
  if (!key) return [];
  try {
    sessionStorage.removeItem(LEGACY_CONVERSATIONS_KEY);
    const raw = sessionStorage.getItem(key);
    return raw ? JSON.parse(raw) : [];
  } catch {
    return [];
  }
}

/** Save one user's conversations to session storage. */
function saveConversations(key: string | null, convs: Conversation[]) {
  if (!key) return;
  sessionStorage.setItem(key, JSON.stringify(convs));
}

/** Acquire an access token and call the supervisor agent through APIM. */
export function useChatApi() {
  const { instance, accounts } = useMsal();
  const storageKey = conversationsKey(accounts[0]);

  async function getToken(): Promise<string> {
    const account = accounts[0];
    const { accessToken } = await instance.acquireTokenSilent({
      ...loginRequest,
      account,
    });
    return accessToken;
  }

  async function sendMessage(
    prompt: string,
    conversationId?: string
  ): Promise<{ answer: string; conversationId: string }> {
    const token = await getToken();
    const taskId = crypto.randomUUID();
    const convId = conversationId || crypto.randomUUID();

    const res = await fetch(`${apiBaseUrl}/a2a/tasks`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
        // One turn of the conversation, for the audit envelope (APIM validates both).
        "X-Conversation-Id": convId,
        "X-Turn-Id": taskId,
      },
      body: JSON.stringify({
        task_id: taskId,
        message: { role: "user", content: prompt },
      }),
    });

    if (!res.ok) {
      throw new Error(await errorDetail(res));
    }
    const accepted: TaskResponse = await res.json();
    // 202: the request is queued; the supervisor answers asynchronously.
    // (A 200 with a final status is accepted too.)
    if (accepted.status === "completed" || accepted.status === "failed") {
      return finish(accepted, convId);
    }
    const done = await pollTask(accepted.task_id, retryAfterMs(res));
    return finish(done, convId);
  }

  /** Poll GET /a2a/tasks/{id} until the task completes, fails or times out. */
  async function pollTask(taskId: string, firstDelayMs: number): Promise<TaskResponse> {
    const deadline = Date.now() + POLL_TIMEOUT_MS;
    let delay = firstDelayMs;
    while (Date.now() < deadline) {
      await sleep(delay);
      // A fresh token each time: MSAL serves it from cache until it nears expiry.
      const token = await getToken();
      const res = await fetch(`${apiBaseUrl}/a2a/tasks/${encodeURIComponent(taskId)}`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok) {
        throw new Error(await errorDetail(res));
      }
      const task: TaskResponse = await res.json();
      if (task.status === "completed" || task.status === "failed") {
        return task;
      }
      // Back off gently: the server suggests ~2 s; cap at 5 s.
      delay = Math.min(Math.max(retryAfterMs(res), delay * 1.5), MAX_POLL_DELAY_MS);
    }
    throw new Error("The request took too long to complete. Please try again.");
  }

  /** Get the signed-in user's conversations. */
  function getConversations(): Conversation[] {
    return loadConversations(storageKey);
  }

  /** Save a conversation to the signed-in user's history. */
  function saveConversation(conv: Conversation) {
    const convs = loadConversations(storageKey);
    const idx = convs.findIndex((c) => c.id === conv.id);
    if (idx >= 0) {
      convs[idx] = conv;
    } else {
      convs.unshift(conv);
    }
    saveConversations(storageKey, convs);
  }

  /** Delete a conversation of the signed-in user. */
  function deleteConversation(id: string) {
    const convs = loadConversations(storageKey).filter((c) => c.id !== id);
    saveConversations(storageKey, convs);
  }

  /** Clear the signed-in user's conversations (other users' are untouched). */
  function clearConversations() {
    if (storageKey) sessionStorage.removeItem(storageKey);
  }

  return {
    // Changes when a different user signs in: reload the history then.
    accountKey: storageKey,
    sendMessage,
    getConversations,
    saveConversation,
    deleteConversation,
    clearConversations,
    getToken,
  };
}
