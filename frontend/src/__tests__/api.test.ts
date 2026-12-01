/**
 * Phase 5.4 — Conversation history (api.ts)
 *
 * History is kept on the server, per user (GET/DELETE {apiBaseUrl}/conversations):
 * these tests check the requests the hook makes (bearer token, window, scope)
 * and how responses become sidebar items and chat messages. Isolation between
 * users is enforced by the server (backend/tests/test_conversation_history.py).
 */
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { removeLegacyHistory, turnsToMessages, useChatApi } from "../api";

// ── Mock @azure/msal-react ──────────────────────────────────────────
const USER_A = { homeAccountId: "oid-a.tid", username: "a@contoso.com" };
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

function json(status: number, body?: unknown): Response {
  return new Response(body === undefined ? null : JSON.stringify(body), { status });
}

describe("useChatApi — server-side history", () => {
  beforeEach(() => {
    msal.accounts.splice(0, msal.accounts.length, USER_A);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("exposes the signed-in account, to reload the sidebar on a user change", () => {
    const { result } = renderHook(() => useChatApi());
    expect(result.current.accountKey).toBe("oid-a.tid");
  });

  it("lists the recent window with the user's token", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      json(200, {
        conversations: [{ id: "c1", title: "What is PTO?", updatedAt: 1700000000, turnCount: 2 }],
      })
    );
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useChatApi());

    const convs = await result.current.listConversations();

    expect(convs).toEqual([{ id: "c1", title: "What is PTO?", updatedAt: 1700000000 }]);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/supervisor/conversations?window=recent");
    expect(init.headers.Authorization).toBe("Bearer mock-token");
  });

  it("lists older conversations", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json(200, { conversations: [] }));
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useChatApi());

    await result.current.listConversations("older");

    expect(fetchMock.mock.calls[0][0]).toBe("/supervisor/conversations?window=older");
  });

  it("opens a conversation as chat messages", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        json(200, {
          id: "c1",
          title: "T",
          updatedAt: 1,
          turns: [
            { turnId: "t1", acceptedAt: 1, prompt: "Q1", answer: "A1" },
            { turnId: "t2", acceptedAt: 2, prompt: "Q2", answer: "A2", rating: "down" },
          ],
        })
      )
    );
    const { result } = renderHook(() => useChatApi());

    const conv = await result.current.getConversation("c1");

    expect(conv?.messages).toEqual([
      { role: "user", content: "Q1", id: "t1-q" },
      { role: "assistant", content: "A1", id: "t1-a", turnId: "t1", rating: null },
      { role: "user", content: "Q2", id: "t2-q" },
      { role: "assistant", content: "A2", id: "t2-a", turnId: "t2", rating: "down" },
    ]);
  });

  it("returns null for a conversation that is not the user's (404)", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(404, { detail: "Conversation not found" })));
    const { result } = renderHook(() => useChatApi());

    expect(await result.current.getConversation("someone-elses")).toBeNull();
  });

  it("deletes one conversation", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json(204));
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useChatApi());

    await result.current.deleteConversation("c 1");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/supervisor/conversations/c%201");
    expect(init.method).toBe("DELETE");
  });

  it("Clear deletes the recent window; Forget everything deletes all", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(json(200, { deleted: 2 }))
      .mockResolvedValueOnce(json(200, { deleted: 5 }));
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useChatApi());

    expect(await result.current.clearConversations("recent")).toBe(2);
    expect(await result.current.clearConversations("all")).toBe(5);
    expect(fetchMock.mock.calls[0][0]).toBe("/supervisor/conversations?scope=recent");
    expect(fetchMock.mock.calls[1][0]).toBe("/supervisor/conversations?scope=all");
  });

  it("raises the server's message when history is unavailable", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(json(503, { detail: "History is unavailable. Please try again." }))
    );
    const { result } = renderHook(() => useChatApi());

    await expect(result.current.listConversations()).rejects.toThrow("History is unavailable");
  });

  it("turnsToMessages keeps the turn order", () => {
    const msgs = turnsToMessages([
      { turnId: "a", acceptedAt: 1, prompt: "1", answer: "2" },
      { turnId: "b", acceptedAt: 2, prompt: "3", answer: "4" },
    ]);
    expect(msgs.map((m) => m.content)).toEqual(["1", "2", "3", "4"]);
  });

  it("removes the old per-tab history from the browser", () => {
    sessionStorage.setItem("stss-conversations", "[]");
    sessionStorage.setItem("stss-conversations:oid-a.tid", "[]");
    sessionStorage.setItem("msal.token", "keep");

    removeLegacyHistory();

    expect(sessionStorage.getItem("stss-conversations")).toBeNull();
    expect(sessionStorage.getItem("stss-conversations:oid-a.tid")).toBeNull();
    expect(sessionStorage.getItem("msal.token")).toBe("keep");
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

    const [postUrl, postInit] = fetchMock.mock.calls[0];
    // Without an X-Turn-Id in the response, the answer keeps the turn ID it was sent with.
    expect(result).toEqual({
      answer: "20 days.",
      conversationId: "conv-1",
      turnId: postInit.headers["X-Turn-Id"],
      memories: [],
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(postUrl).toBe("/supervisor/a2a/tasks");
    expect(postInit.method).toBe("POST");
    const [pollUrl, pollInit] = fetchMock.mock.calls[1];
    expect(pollUrl).toBe("/supervisor/a2a/tasks/t-1");
    expect(pollInit.headers.Authorization).toBe("Bearer mock-token");
  });

  it("rates the answer by the turn ID the server used", async () => {
    const accepted = jsonResponse(202, { task_id: "t-1", status: "submitted", content: "" });
    accepted.headers.set("X-Turn-Id", "server-turn");
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(accepted)
        .mockResolvedValueOnce(jsonResponse(200, { task_id: "t-1", status: "completed", content: "OK" }))
    );

    const result = await send("Hi");

    expect(result.turnId).toBe("server-turn");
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

describe("useChatApi — long-term memory", () => {
  beforeEach(() => {
    msal.accounts.splice(0, msal.accounts.length, USER_A);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("reads the memory setting with the user's token", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json(200, { enabled: false }));
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useChatApi());

    expect(await result.current.getMemorySetting()).toBe(false);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/supervisor/memory/settings");
    expect(init.headers.Authorization).toBe("Bearer mock-token");
  });

  it("turns memory on with a PUT", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json(200, { enabled: true, deleted: 0 }));
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useChatApi());

    expect(await result.current.setMemorySetting(true)).toBe(true);
    const [, init] = fetchMock.mock.calls[0];
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body)).toEqual({ enabled: true });
  });

  it("reports a failed setting change", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(503, { detail: "History is unavailable." })));
    const { result } = renderHook(() => useChatApi());

    await expect(result.current.setMemorySetting(false)).rejects.toThrow("History is unavailable.");
  });

  it("rates an answer with a PUT to its turn", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json(200, { turnId: "t 1", rating: "up" }));
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useChatApi());

    const rating = await result.current.rateAnswer("c1", "t 1", "up");

    expect(rating).toBe("up");
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/supervisor/conversations/c1/turns/t%201/feedback");
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body)).toEqual({ rating: "up" });
    expect(init.headers.Authorization).toBe("Bearer mock-token");
  });

  it("clears a rating with null", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json(200, { turnId: "t1", rating: null }));
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useChatApi());

    expect(await result.current.rateAnswer("c1", "t1", null)).toBeNull();
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ rating: null });
  });

  it("reports an answer that can no longer be rated (404)", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(404, { detail: "Turn not found" })));
    const { result } = renderHook(() => useChatApi());

    await expect(result.current.rateAnswer("c1", "t1", "down")).rejects.toThrow(
      "no longer be rated"
    );
  });

  it("keeps the memories a stored answer used", () => {
    const messages = turnsToMessages([
      { turnId: "t1", acceptedAt: 1, prompt: "Q", answer: "A", memories: ["Works in Finance"] },
      { turnId: "t2", acceptedAt: 2, prompt: "Q2", answer: "A2", memories: [] },
    ]);
    expect(messages[1].memories).toEqual(["Works in Finance"]);
    expect(messages[3].memories).toBeUndefined();
  });
});

