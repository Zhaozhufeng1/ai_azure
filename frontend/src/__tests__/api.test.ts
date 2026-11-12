/**
 * Phase 5.4 — Conversation history (api.ts)
 *
 * Tests for the useChatApi hook's conversation persistence layer.
 * We test the storage logic (getConversations, saveConversation,
 * deleteConversation, clearConversations) by mocking the MSAL hooks
 * and sessionStorage.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { useChatApi, Conversation, conversationsKey } from "../api";

// ── Mock @azure/msal-react ──────────────────────────────────────────
// The signed-in account; tests switch it to sign in as someone else.
const USER_A = { homeAccountId: "oid-a.tid", username: "a@contoso.com" };
const USER_B = { homeAccountId: "oid-b.tid", username: "b@contoso.com" };
const msal = vi.hoisted(() => ({ accounts: [] as object[] }));

vi.mock("@azure/msal-react", () => ({
  useMsal: () => ({
    instance: {
      acquireTokenSilent: vi.fn().mockResolvedValue({ accessToken: "mock-token" }),
    },
    accounts: msal.accounts,
  }),
}));

// ── Mock authConfig ─────────────────────────────────────────────────
vi.mock("../authConfig", () => ({
  loginRequest: { scopes: ["api://test/access"] },
  apiBaseUrl: "/supervisor",
}));

// ── Helpers ─────────────────────────────────────────────────────────

const KEY_A = "igm-conversations:oid-a.tid";

function seedStorage(convs: Conversation[], key = KEY_A) {
  sessionStorage.setItem(key, JSON.stringify(convs));
}

function readStorage(key = KEY_A): Conversation[] {
  try {
    return JSON.parse(sessionStorage.getItem(key) || "[]");
  } catch {
    return [];
  }
}

const sampleConv: Conversation = {
  id: "conv-1",
  title: "What is PTO?",
  messages: [
    { role: "user", content: "What is PTO?", id: "m1" },
    { role: "assistant", content: "PTO stands for Paid Time Off.", id: "m2" },
  ],
  updatedAt: "2025-01-01T00:00:00.000Z",
};

// ── Tests ───────────────────────────────────────────────────────────

describe("useChatApi — conversation storage", () => {
  beforeEach(() => {
    sessionStorage.clear();
    msal.accounts.splice(0, msal.accounts.length, USER_A);
  });

  it("getConversations returns empty array when no data", () => {
    const { result } = renderHook(() => useChatApi());
    expect(result.current.getConversations()).toEqual([]);
  });

  it("saveConversation persists a new conversation", () => {
    const { result } = renderHook(() => useChatApi());

    act(() => {
      result.current.saveConversation(sampleConv);
    });

    const stored = readStorage();
    expect(stored).toHaveLength(1);
    expect(stored[0].id).toBe("conv-1");
    expect(stored[0].title).toBe("What is PTO?");
  });

  it("saveConversation updates an existing conversation", () => {
    seedStorage([sampleConv]);
    const { result } = renderHook(() => useChatApi());

    const updated: Conversation = {
      ...sampleConv,
      title: "Updated title",
      messages: [
        ...sampleConv.messages,
        { role: "assistant", content: "More info", id: "m3" },
      ],
    };

    act(() => {
      result.current.saveConversation(updated);
    });

    const stored = readStorage();
    expect(stored).toHaveLength(1);
    expect(stored[0].title).toBe("Updated title");
    expect(stored[0].messages).toHaveLength(3);
  });

  it("getConversations returns stored conversations", () => {
    seedStorage([sampleConv]);
    const { result } = renderHook(() => useChatApi());
    const convs = result.current.getConversations();
    expect(convs).toHaveLength(1);
    expect(convs[0].id).toBe("conv-1");
  });

  it("deleteConversation removes a conversation by id", () => {
    seedStorage([sampleConv, { ...sampleConv, id: "conv-2", title: "Second" }]);
    const { result } = renderHook(() => useChatApi());

    act(() => {
      result.current.deleteConversation("conv-1");
    });

    const stored = readStorage();
    expect(stored).toHaveLength(1);
    expect(stored[0].id).toBe("conv-2");
  });

  it("clearConversations removes all data", () => {
    seedStorage([sampleConv]);
    const { result } = renderHook(() => useChatApi());

    act(() => {
      result.current.clearConversations();
    });

    expect(readStorage()).toEqual([]);
    expect(result.current.getConversations()).toEqual([]);
  });

  it("handles corrupt sessionStorage gracefully", () => {
    sessionStorage.setItem(KEY_A, "not-json");
    const { result } = renderHook(() => useChatApi());
    expect(result.current.getConversations()).toEqual([]);
  });
});

describe("useChatApi — history is per user", () => {
  beforeEach(() => {
    sessionStorage.clear();
    msal.accounts.splice(0, msal.accounts.length, USER_A);
  });

  it("keys the history by the account", () => {
    expect(conversationsKey(USER_A)).toBe(KEY_A);
    expect(conversationsKey(undefined)).toBeNull();
    const { result } = renderHook(() => useChatApi());
    expect(result.current.accountKey).toBe(KEY_A);
  });

  it("another user in the same tab does not see the first user's history", () => {
    const { result: a } = renderHook(() => useChatApi());
    act(() => a.current.saveConversation(sampleConv));

    msal.accounts.splice(0, msal.accounts.length, USER_B);
    const { result: b } = renderHook(() => useChatApi());
    expect(b.current.getConversations()).toEqual([]);

    act(() => b.current.saveConversation({ ...sampleConv, id: "conv-b", title: "B's" }));
    expect(b.current.getConversations().map((c) => c.id)).toEqual(["conv-b"]);
    // A's history is unchanged.
    expect(readStorage(KEY_A).map((c) => c.id)).toEqual(["conv-1"]);
  });

  it("clearConversations clears only the signed-in user's history", () => {
    seedStorage([sampleConv], KEY_A);
    seedStorage([{ ...sampleConv, id: "conv-b" }], "igm-conversations:oid-b.tid");
    msal.accounts.splice(0, msal.accounts.length, USER_B);
    const { result } = renderHook(() => useChatApi());

    act(() => result.current.clearConversations());

    expect(sessionStorage.getItem("igm-conversations:oid-b.tid")).toBeNull();
    expect(readStorage(KEY_A)).toHaveLength(1);
  });

  it("removes the old history shared by every user", () => {
    sessionStorage.setItem("igm-conversations", JSON.stringify([sampleConv]));
    const { result } = renderHook(() => useChatApi());
    expect(result.current.getConversations()).toEqual([]);
    expect(sessionStorage.getItem("igm-conversations")).toBeNull();
  });

  it("shows and stores nothing when nobody is signed in", () => {
    msal.accounts.splice(0, msal.accounts.length);
    const { result } = renderHook(() => useChatApi());
    act(() => result.current.saveConversation(sampleConv));
    expect(result.current.getConversations()).toEqual([]);
    expect(sessionStorage.length).toBe(0);
  });
});
// ── Asynchronous requests: POST 202, then poll GET /a2a/tasks/{id} ──

function jsonResponse(status: number, body: unknown, retryAfter?: string): Response {
  const headers = new Headers();
  if (retryAfter) headers.set("Retry-After", retryAfter);
  return new Response(JSON.stringify(body), { status, headers });
}

describe("useChatApi — sendMessage (submit and poll)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  async function send(prompt: string) {
    const { result } = renderHook(() => useChatApi());
    const pending = result.current.sendMessage(prompt, "conv-1");
    // Mark a rejection as handled while timers run; callers still see it.
    pending.catch(() => undefined);
    // Let every queued poll run.
    await vi.runAllTimersAsync();
    return pending;
  }

  it("polls until the task is completed and returns its answer", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(202, { task_id: "t-1", status: "submitted", content: "" }, "1"))
      .mockResolvedValueOnce(jsonResponse(200, { task_id: "t-1", status: "working", content: "" }, "1"))
      .mockResolvedValueOnce(jsonResponse(200, { task_id: "t-1", status: "completed", content: "20 days." }));
    vi.stubGlobal("fetch", fetchMock);

    const result = await send("What is PTO?");

    expect(result).toEqual({ answer: "20 days.", conversationId: "conv-1" });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    const [postUrl, postInit] = fetchMock.mock.calls[0];
    expect(postUrl).toBe("/supervisor/a2a/tasks");
    expect(postInit.method).toBe("POST");
    const [pollUrl, pollInit] = fetchMock.mock.calls[1];
    expect(pollUrl).toBe("/supervisor/a2a/tasks/t-1");
    expect(pollInit.headers.Authorization).toBe("Bearer mock-token");
  });

  it("turns a failed task into an error with its message", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(jsonResponse(202, { task_id: "t-2", status: "submitted", content: "" }))
        .mockResolvedValueOnce(
          jsonResponse(200, { task_id: "t-2", status: "failed", content: "Please try again later." })
        )
    );

    await expect(send("q")).rejects.toThrow("Please try again later.");
  });

  it("reports a rejected submission (e.g. content safety 400)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(
        jsonResponse(400, { detail: { error: "content_safety", message: "Content blocked: Hate" } })
      )
    );

    await expect(send("bad")).rejects.toThrow("Content blocked: Hate");
  });

  it("gives up after the polling timeout", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((_url: string, init?: RequestInit) =>
        Promise.resolve(
          init?.method === "POST"
            ? jsonResponse(202, { task_id: "t-3", status: "submitted", content: "" })
            : jsonResponse(200, { task_id: "t-3", status: "working", content: "" })
        )
      )
    );

    await expect(send("slow")).rejects.toThrow("took too long");
  });
});
