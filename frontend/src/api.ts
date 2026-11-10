import { useMsal } from "@azure/msal-react";
import { apiBaseUrl, loginRequest } from "./authConfig";

export type Message = { role: "user" | "assistant"; content: string; id: string };
export type Conversation = { id: string; title: string; messages: Message[]; updatedAt: string };

const CONVERSATIONS_KEY = "igm-conversations";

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

/** Load conversations from session storage. */
function loadConversations(): Conversation[] {
  try {
    const raw = sessionStorage.getItem(CONVERSATIONS_KEY);
    return raw ? JSON.parse(raw) : [];
  } catch {
    return [];
  }
}

/** Save conversations to session storage. */
function saveConversations(convs: Conversation[]) {
  sessionStorage.setItem(CONVERSATIONS_KEY, JSON.stringify(convs));
}

/** Acquire an access token and call the supervisor agent through APIM. */
export function useChatApi() {
  const { instance, accounts } = useMsal();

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

  /** Get conversations from session storage. */
  function getConversations(): Conversation[] {
    return loadConversations();
  }

  /** Save a conversation to session storage. */
  function saveConversation(conv: Conversation) {
    const convs = loadConversations();
    const idx = convs.findIndex((c) => c.id === conv.id);
    if (idx >= 0) {
      convs[idx] = conv;
    } else {
      convs.unshift(conv);
    }
    saveConversations(convs);
  }

  /** Delete a conversation. */
  function deleteConversation(id: string) {
    const convs = loadConversations().filter((c) => c.id !== id);
    saveConversations(convs);
  }

  /** Clear all conversations. */
  function clearConversations() {
    sessionStorage.removeItem(CONVERSATIONS_KEY);
  }

  return {
    sendMessage,
    getConversations,
    saveConversation,
    deleteConversation,
    clearConversations,
    getToken,
  };
}
