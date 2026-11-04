import { useMsal } from "@azure/msal-react";
import { apiBaseUrl, loginRequest } from "./authConfig";

export type Message = { role: "user" | "assistant"; content: string; id: string };
export type Conversation = { id: string; title: string; messages: Message[]; updatedAt: string };

const CONVERSATIONS_KEY = "igm-conversations";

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
      const body = await res.text();
      let detail = `Request failed: ${res.status}`;
      try {
        const err = JSON.parse(body);
        detail = err.detail?.message || err.detail || detail;
      } catch {
        // ignore parse error
      }
      throw new Error(detail);
    }
    const data = await res.json();
    return { answer: data.content as string, conversationId: convId };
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
