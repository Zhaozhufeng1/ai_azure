import { useMsal } from "@azure/msal-react";
import { apiBaseUrl, loginRequest } from "./authConfig";

/** The user's rating of one answer (thumbs up / down). */
export type Rating = "up" | "down";

export type Message = {
  role: "user" | "assistant";
  content: string;
  id: string;
  /** Assistant messages: the memories of older conversations the answer drew on. */
  memories?: string[];
  /** Assistant messages saved in history: the turn they answer (rating is per turn). */
  turnId?: string;
  /** The user's rating of this answer; null or absent when unrated. */
  rating?: Rating | null;
};
/** A conversation in the sidebar (GET /conversations). Times are epoch seconds. */
export type ConversationSummary = { id: string; title: string; updatedAt: number };
/** A conversation with its messages (GET /conversations/{id}). */
export type Conversation = ConversationSummary & { messages: Message[] };

/** recent = the sidebar (last 30 days); older = 30-90 days. */
export type HistoryWindow = "recent" | "older";
/** recent = "Clear" (the sidebar's); all = "Forget everything". */
export type ClearScope = "recent" | "all";

type TurnResponse = {
  turnId: string;
  acceptedAt: number;
  prompt: string;
  answer: string;
  memories?: string[];
  rating?: Rating | null;
};

// The old browser-only history (per tab); no longer used, removed on load.
const LEGACY_PREFIX = "stss-conversations";

/** Remove the per-tab history left by earlier versions. */
export function removeLegacyHistory() {
  try {
    for (const key of Object.keys(sessionStorage)) {
      if (key === LEGACY_PREFIX || key.startsWith(LEGACY_PREFIX + ":")) {
        sessionStorage.removeItem(key);
      }
    }
  } catch {
    // storage unavailable: nothing to remove
  }
}

/** A stored conversation's turns as chat messages. */
export function turnsToMessages(turns: TurnResponse[]): Message[] {
  return turns.flatMap((t) => [
    { role: "user" as const, content: t.prompt, id: `${t.turnId}-q` },
    {
      role: "assistant" as const,
      content: t.answer,
      id: `${t.turnId}-a`,
      turnId: t.turnId,
      rating: t.rating ?? null,
      ...(t.memories && t.memories.length ? { memories: t.memories } : {}),
    },
  ]);
}

/** A2A task as returned by POST (202) and GET /a2a/tasks/{id}. */
type TaskResponse = {
  task_id: string;
  status: "submitted" | "working" | "completed" | "failed";
  content: string;
  memories?: string[];
};

/** The answer to one message, with the turn it was saved under (for ratings). */
export type Answer = {
  answer: string;
  conversationId: string;
  turnId: string;
  memories: string[];
};

const DEFAULT_POLL_DELAY_MS = 2000;
const MAX_POLL_DELAY_MS = 5000;
// The client gives up after 6 minutes. A queued task older than
// TASK_MAX_AGE_SECONDS (240 s) is failed by the inbox worker, so a real answer
// comes well before this; the server itself reports a task still pending after
// TASK_RESULT_TIMEOUT_SECONDS (600 s) as failed.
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
function finish(task: TaskResponse, conversationId: string, turnId: string): Answer {
  if (task.status === "failed") {
    throw new Error(task.content || "The request failed. Please try again.");
  }
  return { answer: task.content, conversationId, turnId, memories: task.memories || [] };
}

/** Acquire an access token and call the supervisor agent through APIM. */
export function useChatApi() {
  const { instance, accounts } = useMsal();
  // Changes when a different user signs in: the sidebar reloads then.
  const accountKey = accounts[0]?.homeAccountId || accounts[0]?.username || null;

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
  ): Promise<Answer> {
    const token = await getToken();
    const turnId = crypto.randomUUID();
    const convId = conversationId || crypto.randomUUID();

    const res = await fetch(`${apiBaseUrl}/a2a/tasks`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
        // One turn of the conversation, for the audit envelope (APIM validates both).
        "X-Conversation-Id": convId,
        "X-Turn-Id": turnId,
      },
      body: JSON.stringify({
        turn_id: turnId,
        message: { role: "user", content: prompt },
      }),
    });

    if (!res.ok) {
      throw new Error(await errorDetail(res));
    }
    const accepted: TaskResponse = await res.json();
    // The turn ID the server used (APIM replaces a malformed one): the answer
    // is saved in history under it, and rated by it.
    const savedTurnId = res.headers?.get?.("X-Turn-Id") || turnId;
    // 202: the request is queued; the supervisor answers asynchronously.
    // (A 200 with a final status is accepted too.)
    if (accepted.status === "completed" || accepted.status === "failed") {
      return finish(accepted, convId, savedTurnId);
    }
    const done = await pollTask(accepted.task_id, retryAfterMs(res));
    return finish(done, convId, savedTurnId);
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

  /** An authorized request to the supervisor's /conversations routes. */
  async function historyRequest(path: string, init: RequestInit = {}): Promise<Response> {
    const token = await getToken();
    const res = await fetch(`${apiBaseUrl}/conversations${path}`, {
      ...init,
      headers: { ...(init.headers || {}), Authorization: `Bearer ${token}` },
    });
    if (!res.ok && res.status !== 404) {
      throw new Error(await errorDetail(res));
    }
    return res;
  }

  /** The signed-in user's conversations in a window, newest first. */
  async function listConversations(window: HistoryWindow = "recent"): Promise<ConversationSummary[]> {
    const res = await historyRequest(`?window=${window}`);
    const data = await res.json();
    return (data.conversations || []).map((c: ConversationSummary) => ({
      id: c.id,
      title: c.title,
      updatedAt: c.updatedAt,
    }));
  }

  /** One of the user's conversations with its messages; null if not found. */
  async function getConversation(id: string): Promise<Conversation | null> {
    const res = await historyRequest(`/${encodeURIComponent(id)}`);
    if (res.status === 404) return null;
    const data = await res.json();
    return {
      id: data.id,
      title: data.title,
      updatedAt: data.updatedAt,
      messages: turnsToMessages(data.turns || []),
    };
  }

  /** Delete one of the user's conversations (and everything stored with it). */
  async function deleteConversation(id: string): Promise<void> {
    await historyRequest(`/${encodeURIComponent(id)}`, { method: "DELETE" });
  }

  /** "Clear" (recent) or "Forget everything" (all). Returns how many were deleted. */
  async function clearConversations(scope: ClearScope): Promise<number> {
    const res = await historyRequest(`?scope=${scope}`, { method: "DELETE" });
    const data = await res.json();
    return Number(data.deleted || 0);
  }

  /** Rate one answer (thumbs up / down), or clear the rating with null. */
  async function rateAnswer(
    conversationId: string,
    turnId: string,
    rating: Rating | null
  ): Promise<Rating | null> {
    const res = await historyRequest(
      `/${encodeURIComponent(conversationId)}/turns/${encodeURIComponent(turnId)}/feedback`,
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rating }),
      }
    );
    if (res.status === 404) {
      throw new Error("This answer can no longer be rated.");
    }
    const data = await res.json();
    return data.rating ?? null;
  }

  /** Long-term memory (opt-in, off by default): is it on for this user? */
  async function getMemorySetting(): Promise<boolean> {
    const token = await getToken();
    const res = await fetch(`${apiBaseUrl}/memory/settings`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!res.ok) throw new Error(await errorDetail(res));
    const data = await res.json();
    return Boolean(data.enabled);
  }

  /** Turn memory on or off (off deletes the user's memories). */
  async function setMemorySetting(enabled: boolean): Promise<boolean> {
    const token = await getToken();
    const res = await fetch(`${apiBaseUrl}/memory/settings`, {
      method: "PUT",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: JSON.stringify({ enabled }),
    });
    if (!res.ok) throw new Error(await errorDetail(res));
    const data = await res.json();
    return Boolean(data.enabled);
  }

  return {
    accountKey,
    sendMessage,
    getMemorySetting,
    setMemorySetting,
    listConversations,
    getConversation,
    deleteConversation,
    clearConversations,
    rateAnswer,
    getToken,
  };
}
