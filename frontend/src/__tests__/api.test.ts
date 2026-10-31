/**
 * Phase 5.4 — Conversation history (api.ts)
 *
 * Tests for the useChatApi hook's conversation persistence layer.
 * We test the storage logic (getConversations, saveConversation,
 * deleteConversation, clearConversations) by mocking the MSAL hooks
 * and sessionStorage.
 */
import { describe, it, expect, beforeEach, vi } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { useChatApi, Conversation } from "../api";

// ── Mock @azure/msal-react ──────────────────────────────────────────
vi.mock("@azure/msal-react", () => ({
  useMsal: () => ({
    instance: {
      acquireTokenSilent: vi.fn().mockResolvedValue({ accessToken: "mock-token" }),
    },
    accounts: [{ username: "test@contoso.com" }],
  }),
}));

// ── Mock authConfig ─────────────────────────────────────────────────
vi.mock("../authConfig", () => ({
  loginRequest: { scopes: ["api://test/access"] },
  apiBaseUrl: "/supervisor",
}));

// ── Helpers ─────────────────────────────────────────────────────────

function seedStorage(convs: Conversation[]) {
  sessionStorage.setItem("igm-conversations", JSON.stringify(convs));
}

function readStorage(): Conversation[] {
  try {
    return JSON.parse(sessionStorage.getItem("igm-conversations") || "[]");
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
    sessionStorage.setItem("igm-conversations", "not-json");
    const { result } = renderHook(() => useChatApi());
    expect(result.current.getConversations()).toEqual([]);
  });
});