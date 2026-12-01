/**
 * Phase 5 — Frontend Tests
 *
 * 5.1 App renders
 * 5.2 Chat input
 * 5.3 Send message
 * 5.6 Markdown rendering
 * 5.7 Sidebar history
 * 5.8 Long-term memory
 * 5.9 Answer ratings (thumbs up / down)
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { App } from "../App";

// ── Mocks ───────────────────────────────────────────────────────────

// Mock MSAL React hooks
vi.mock("@azure/msal-react", () => ({
  useMsal: () => ({
    instance: {
      acquireTokenSilent: vi.fn().mockResolvedValue({ accessToken: "mock-token" }),
      loginRedirect: vi.fn(),
      logoutRedirect: vi.fn(),
    },
    accounts: [{ username: "test@contoso.com" }],
  }),
  AuthenticatedTemplate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  UnauthenticatedTemplate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));

// Mock authConfig
vi.mock("../authConfig", () => ({
  loginRequest: { scopes: ["api://test/access"] },
  apiBaseUrl: "/supervisor",
}));

// Mock the API module
const mockSendMessage = vi.fn();
const history = vi.hoisted(() => ({
  listConversations: vi.fn(),
  getConversation: vi.fn(),
  deleteConversation: vi.fn(),
  clearConversations: vi.fn(),
  getMemorySetting: vi.fn(),
  setMemorySetting: vi.fn(),
  rateAnswer: vi.fn(),
}));
vi.mock("../api", () => ({
  removeLegacyHistory: vi.fn(),
  useChatApi: () => ({
    accountKey: "oid-test",
    sendMessage: mockSendMessage,
    ...history,
  }),
}));

function resetHistory() {
  history.listConversations.mockReset().mockResolvedValue([]);
  history.getConversation.mockReset().mockResolvedValue(null);
  history.deleteConversation.mockReset().mockResolvedValue(undefined);
  history.clearConversations.mockReset().mockResolvedValue(0);
  history.getMemorySetting.mockReset().mockResolvedValue(false);
  history.setMemorySetting.mockReset().mockImplementation(async (on: boolean) => on);
  history.rateAnswer.mockReset().mockImplementation(async (_c: string, _t: string, r: unknown) => r);
}

// ── Tests ───────────────────────────────────────────────────────────

describe("App — 5.1 App renders", () => {
  beforeEach(() => {
    sessionStorage.clear();
    resetHistory();
    vi.clearAllMocks();
  });

  it("renders the header with the app title", () => {
    render(<App />);
    const headings = screen.getAllByText("STSS Pilot");
    expect(headings.length).toBeGreaterThanOrEqual(1);
    // The <h1> in the header should always be present
    expect(headings[0]).toBeInTheDocument();
  });

  it("renders the welcome screen when no messages exist", () => {
    render(<App />);
    expect(screen.getByText("Welcome to STSS Pilot")).toBeInTheDocument();
    expect(screen.getByText(/Ask questions about HR policies/)).toBeInTheDocument();
  });

  it("renders suggestion chips on the welcome screen", () => {
    render(<App />);
    expect(screen.getByText(/What is the PTO policy/)).toBeInTheDocument();
    expect(screen.getByText(/Compensation bands/)).toBeInTheDocument();
    expect(screen.getByText(/Code of conduct/)).toBeInTheDocument();
    expect(screen.getByText(/Research a topic/)).toBeInTheDocument();
  });

  it("shows sign-in and new-chat buttons", () => {
    render(<App />);
    // AuthenticatedTemplate renders its children, so we should see "New Chat"
    expect(screen.getByText("+ New Chat")).toBeInTheDocument();
    expect(screen.getByText("Sign out")).toBeInTheDocument();
  });

  it("shows the signed-in user's name in the top bar", () => {
    render(<App />);
    // The mock account has no display name, so the sign-in name is shown.
    const name = screen.getByText("test@contoso.com");
    expect(name.closest("header")).not.toBeNull();
    expect(name).toHaveAttribute("title", "test@contoso.com");
  });

  it("puts the send box in the chat column, not under the sidebar", () => {
    const { container } = render(<App />);
    const composer = container.querySelector("form.composer");
    const column = container.querySelector(".chat-column");
    expect(column).not.toBeNull();
    expect(column?.contains(composer)).toBe(true);
    // The sidebar is the column's sibling, so the composer never spans it.
    expect(container.querySelector(".sidebar")?.contains(composer)).toBe(false);
  });
});

describe("App — 5.2 Chat input", () => {
  beforeEach(() => {
    sessionStorage.clear();
    resetHistory();
    vi.clearAllMocks();
  });

  it("renders the chat input field", () => {
    render(<App />);
    const input = screen.getByPlaceholderText("Ask an HR or research question…");
    expect(input).toBeInTheDocument();
  });

  it("renders the send button", () => {
    render(<App />);
    expect(screen.getByRole("button", { name: "Send" })).toBeInTheDocument();
  });

  it("send button is disabled when input is empty", () => {
    render(<App />);
    const sendBtn = screen.getByRole("button", { name: "Send" });
    expect(sendBtn).toBeDisabled();
  });

  it("send button becomes enabled when user types", async () => {
    render(<App />);
    const input = screen.getByPlaceholderText("Ask an HR or research question…");
    const sendBtn = screen.getByRole("button", { name: "Send" });

    await userEvent.type(input, "Hello");
    expect(sendBtn).not.toBeDisabled();
  });

  it("clicking a suggestion chip populates the input", async () => {
    render(<App />);
    const chip = screen.getByText(/What is the PTO policy/);
    await userEvent.click(chip);

    const input = screen.getByPlaceholderText("Ask an HR or research question…");
    expect(input).toHaveValue("What is the PTO policy?");
  });
});

describe("App — 5.3 Send message", () => {
  beforeEach(() => {
    sessionStorage.clear();
    resetHistory();
    vi.clearAllMocks();
  });

  it("sends a message and displays the user message", async () => {
    mockSendMessage.mockResolvedValue({
      answer: "PTO is 20 days per year.",
      conversationId: "conv-abc",
    });

    render(<App />);
    const input = screen.getByPlaceholderText("Ask an HR or research question…");
    const sendBtn = screen.getByRole("button", { name: "Send" });

    await userEvent.type(input, "What is PTO?");
    await userEvent.click(sendBtn);

    // User message should appear
    await waitFor(() => {
      expect(screen.getByText("What is PTO?")).toBeInTheDocument();
    });

    // Assistant response should appear
    await waitFor(() => {
      expect(screen.getByText("PTO is 20 days per year.")).toBeInTheDocument();
    });
  });

  it("displays an error message when the API call fails", async () => {
    mockSendMessage.mockRejectedValue(new Error("Service unavailable"));

    render(<App />);
    const input = screen.getByPlaceholderText("Ask an HR or research question…");
    const sendBtn = screen.getByRole("button", { name: "Send" });

    await userEvent.type(input, "Hello");
    await userEvent.click(sendBtn);

    await waitFor(() => {
      expect(screen.getByText(/Error:/)).toBeInTheDocument();
      expect(screen.getByText(/Service unavailable/)).toBeInTheDocument();
    });
  });

  it("disables the input and button while busy", async () => {
    // Never resolve — keep busy
    mockSendMessage.mockImplementation(() => new Promise(() => {}));

    render(<App />);
    const input = screen.getByPlaceholderText("Ask an HR or research question…");
    const sendBtn = screen.getByRole("button", { name: "Send" });

    await userEvent.type(input, "Hello");
    await userEvent.click(sendBtn);

    await waitFor(() => {
      expect(input).toBeDisabled();
      expect(sendBtn).toBeDisabled();
    });
  });
});

describe("App — 5.6 Markdown rendering", () => {
  beforeEach(() => {
    sessionStorage.clear();
    resetHistory();
    vi.clearAllMocks();
  });

  it("renders bold text in assistant messages", async () => {
    mockSendMessage.mockResolvedValue({
      answer: "**bold text** here",
      conversationId: "conv-xyz",
    });

    render(<App />);
    const input = screen.getByPlaceholderText("Ask an HR or research question…");
    const sendBtn = screen.getByRole("button", { name: "Send" });

    await userEvent.type(input, "Test bold");
    await userEvent.click(sendBtn);

    await waitFor(() => {
      const boldEl = screen.getByText("bold text");
      expect(boldEl).toBeInTheDocument();
      expect(boldEl.tagName).toBe("STRONG");
    });
  });

  it("renders inline code in assistant messages", async () => {
    mockSendMessage.mockResolvedValue({
      answer: "Use `npm install` to install packages.",
      conversationId: "conv-inline",
    });

    render(<App />);
    const input = screen.getByPlaceholderText("Ask an HR or research question…");
    const sendBtn = screen.getByRole("button", { name: "Send" });

    await userEvent.type(input, "Test inline code");
    await userEvent.click(sendBtn);

    await waitFor(() => {
      const codeEl = screen.getByText("npm install");
      expect(codeEl).toBeInTheDocument();
      expect(codeEl.tagName).toBe("CODE");
    });
  });

  it("renders code blocks in assistant messages", async () => {
    mockSendMessage.mockResolvedValue({
      answer: "```python\nprint('hello')\n```",
      conversationId: "conv-codeblock",
    });

    render(<App />);
    const input = screen.getByPlaceholderText("Ask an HR or research question…");
    const sendBtn = screen.getByRole("button", { name: "Send" });

    await userEvent.type(input, "Test code block");
    await userEvent.click(sendBtn);

    await waitFor(() => {
      const codeBlock = screen.getByText("print('hello')");
      expect(codeBlock).toBeInTheDocument();
    });
  });

  it("renders lists in assistant messages", async () => {
    mockSendMessage.mockResolvedValue({
      answer: "- Item 1\n- Item 2\n- Item 3",
      conversationId: "conv-list",
    });

    render(<App />);
    const input = screen.getByPlaceholderText("Ask an HR or research question…");
    const sendBtn = screen.getByRole("button", { name: "Send" });

    await userEvent.type(input, "Test list");
    await userEvent.click(sendBtn);

    await waitFor(() => {
      expect(screen.getByText("Item 1")).toBeInTheDocument();
      expect(screen.getByText("Item 2")).toBeInTheDocument();
      expect(screen.getByText("Item 3")).toBeInTheDocument();
    });
  });
});
describe("App — 5.7 server-side history in the sidebar", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetHistory();
  });

  it("loads the recent window on sign-in", async () => {
    history.listConversations.mockResolvedValue([
      { id: "c1", title: "What is PTO?", updatedAt: 1 },
    ]);
    render(<App />);

    expect(await screen.findByText("What is PTO?")).toBeInTheDocument();
    expect(history.listConversations).toHaveBeenCalledWith("recent");
  });

  it("refreshes the sidebar after an answer", async () => {
    mockSendMessage.mockResolvedValue({ answer: "20 days.", conversationId: "c-new" });
    render(<App />);
    await waitFor(() => expect(history.listConversations).toHaveBeenCalledTimes(1));
    history.listConversations.mockResolvedValue([{ id: "c-new", title: "PTO?", updatedAt: 2 }]);

    await userEvent.type(screen.getByPlaceholderText(/Ask an HR/), "PTO?");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));

    expect(await screen.findByText("20 days.")).toBeInTheDocument();
    expect(await screen.findByText("PTO?", { selector: ".conv-title" })).toBeInTheDocument();
    expect(history.listConversations).toHaveBeenCalledTimes(2);
  });

  it("opens a conversation from the server", async () => {
    history.listConversations.mockResolvedValue([{ id: "c1", title: "Old chat", updatedAt: 1 }]);
    history.getConversation.mockResolvedValue({
      id: "c1",
      title: "Old chat",
      updatedAt: 1,
      messages: [
        { role: "user", content: "Earlier question", id: "t1-q" },
        { role: "assistant", content: "Earlier answer", id: "t1-a" },
      ],
    });
    render(<App />);

    await userEvent.click(await screen.findByText("Old chat"));

    expect(await screen.findByText("Earlier answer")).toBeInTheDocument();
    expect(history.getConversation).toHaveBeenCalledWith("c1");
  });

  it("shows older conversations (30-90 days) on request", async () => {
    render(<App />);
    history.listConversations.mockResolvedValue([{ id: "c9", title: "From last month", updatedAt: 1 }]);

    await userEvent.click(await screen.findByText(/Older conversations \(30–90 days\)/));

    expect(await screen.findByText("From last month")).toBeInTheDocument();
    expect(history.listConversations).toHaveBeenLastCalledWith("older");
    expect(screen.getByRole("heading", { name: "Older conversations" })).toBeInTheDocument();
  });

  it("Clear deletes only the recent window", async () => {
    history.listConversations.mockResolvedValue([{ id: "c1", title: "Chat", updatedAt: 1 }]);
    render(<App />);

    await userEvent.click(await screen.findByRole("button", { name: "Clear" }));

    expect(history.clearConversations).toHaveBeenCalledWith("recent");
  });

  it("Forget everything asks first, then deletes all", async () => {
    const confirm = vi.spyOn(window, "confirm");
    render(<App />);

    confirm.mockReturnValueOnce(false);
    await userEvent.click(await screen.findByRole("button", { name: "Forget everything" }));
    expect(history.clearConversations).not.toHaveBeenCalled();

    confirm.mockReturnValueOnce(true);
    await userEvent.click(screen.getByRole("button", { name: "Forget everything" }));
    expect(history.clearConversations).toHaveBeenCalledWith("all");
    confirm.mockRestore();
  });

  it("shows a message when history is unavailable, and chat still works", async () => {
    history.listConversations.mockRejectedValue(new Error("down"));
    render(<App />);

    expect(await screen.findByText("History is unavailable right now.")).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/Ask an HR/)).toBeEnabled();
  });
});

describe("App — 5.8 long-term memory", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetHistory();
  });

  it("shows the opt-in setting, off by default, and turns it on", async () => {
    render(<App />);

    const toggle = await screen.findByLabelText(/Use memories of older conversations/);
    expect(toggle).not.toBeChecked();

    await userEvent.click(toggle);

    expect(history.setMemorySetting).toHaveBeenCalledWith(true);
    await waitFor(() => expect(toggle).toBeChecked());
  });

  it("asks before turning memory off (it deletes the memories)", async () => {
    history.getMemorySetting.mockResolvedValue(true);
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false);
    render(<App />);

    const toggle = await screen.findByLabelText(/Use memories of older conversations/);
    await waitFor(() => expect(toggle).toBeChecked());
    await userEvent.click(toggle);

    expect(confirm).toHaveBeenCalled();
    expect(history.setMemorySetting).not.toHaveBeenCalled();
    confirm.mockRestore();
  });

  it("hides the setting when it cannot be read", async () => {
    history.getMemorySetting.mockRejectedValue(new Error("down"));
    render(<App />);

    await waitFor(() => expect(history.getMemorySetting).toHaveBeenCalled());
    expect(screen.queryByLabelText(/Use memories of older conversations/)).not.toBeInTheDocument();
  });

  it("shows the memories an answer used", async () => {
    mockSendMessage.mockResolvedValue({
      answer: "Your team's PTO is 25 days.",
      conversationId: "c1",
      memories: ["The user works in Finance"],
    });
    render(<App />);

    await userEvent.type(screen.getByPlaceholderText(/Ask an HR/), "My PTO?");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));

    expect(await screen.findByText("Memories used (1)")).toBeInTheDocument();
    expect(screen.getByText("The user works in Finance")).toBeInTheDocument();
  });

  it("shows no disclosure when no memory was used", async () => {
    mockSendMessage.mockResolvedValue({ answer: "20 days.", conversationId: "c1", memories: [] });
    render(<App />);

    await userEvent.type(screen.getByPlaceholderText(/Ask an HR/), "PTO?");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));

    expect(await screen.findByText("20 days.")).toBeInTheDocument();
    expect(screen.queryByText(/Memories used/)).not.toBeInTheDocument();
  });
});


describe("App — 5.9 answer ratings", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetHistory();
  });

  async function ask() {
    mockSendMessage.mockResolvedValue({
      answer: "20 days.",
      conversationId: "conv-1",
      turnId: "turn-1",
      memories: [],
    });
    render(<App />);
    await userEvent.type(screen.getByPlaceholderText(/Ask an HR/), "What is PTO?");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));
    await screen.findByText("20 days.");
  }

  it("rates a new answer up, and clears it with a second click", async () => {
    await ask();
    const up = screen.getByRole("button", { name: "Good answer" });
    expect(up).toHaveAttribute("aria-pressed", "false");

    await userEvent.click(up);
    expect(history.rateAnswer).toHaveBeenLastCalledWith("conv-1", "turn-1", "up");
    await waitFor(() => expect(up).toHaveAttribute("aria-pressed", "true"));

    await userEvent.click(up);
    expect(history.rateAnswer).toHaveBeenLastCalledWith("conv-1", "turn-1", null);
    await waitFor(() => expect(up).toHaveAttribute("aria-pressed", "false"));
  });

  it("switches from up to down", async () => {
    await ask();
    await userEvent.click(screen.getByRole("button", { name: "Good answer" }));
    await userEvent.click(screen.getByRole("button", { name: "Bad answer" }));

    expect(history.rateAnswer).toHaveBeenLastCalledWith("conv-1", "turn-1", "down");
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Bad answer" })).toHaveAttribute("aria-pressed", "true");
      expect(screen.getByRole("button", { name: "Good answer" })).toHaveAttribute("aria-pressed", "false");
    });
  });

  it("puts the rating back and says so when it cannot be saved", async () => {
    await ask();
    history.rateAnswer.mockRejectedValueOnce(new Error("This answer can no longer be rated."));

    await userEvent.click(screen.getByRole("button", { name: "Bad answer" }));

    expect(await screen.findByText("This answer can no longer be rated.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Bad answer" })).toHaveAttribute("aria-pressed", "false");
  });

  it("shows the saved rating of a reopened conversation", async () => {
    history.listConversations.mockResolvedValue([{ id: "conv-9", title: "Old", updatedAt: 1 }]);
    history.getConversation.mockResolvedValue({
      id: "conv-9",
      title: "Old",
      updatedAt: 1,
      messages: [
        { role: "user", content: "Q", id: "t9-q" },
        { role: "assistant", content: "A", id: "t9-a", turnId: "t9", rating: "down" },
      ],
    });
    render(<App />);

    await userEvent.click(await screen.findByText("Old"));

    expect(await screen.findByRole("button", { name: "Bad answer" })).toHaveAttribute(
      "aria-pressed",
      "true"
    );
    await userEvent.click(screen.getByRole("button", { name: "Good answer" }));
    expect(history.rateAnswer).toHaveBeenLastCalledWith("conv-9", "t9", "up");
  });

  it("offers no rating on an error", async () => {
    mockSendMessage.mockRejectedValue(new Error("Service unavailable"));
    render(<App />);
    await userEvent.type(screen.getByPlaceholderText(/Ask an HR/), "Hello");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));

    await screen.findByText(/Service unavailable/);
    expect(screen.queryByRole("button", { name: "Good answer" })).not.toBeInTheDocument();
  });
});
