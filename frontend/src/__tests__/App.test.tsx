/**
 * Phase 5 — Frontend Tests
 *
 * 5.1 App renders
 * 5.2 Chat input
 * 5.3 Send message
 * 5.6 Markdown rendering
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
vi.mock("../api", () => ({
  useChatApi: () => ({
    accountKey: "igm-conversations:test",
    sendMessage: mockSendMessage,
    getConversations: () => [],
    saveConversation: vi.fn(),
    deleteConversation: vi.fn(),
    clearConversations: vi.fn(),
  }),
}));

// ── Tests ───────────────────────────────────────────────────────────

describe("App — 5.1 App renders", () => {
  beforeEach(() => {
    sessionStorage.clear();
    vi.clearAllMocks();
  });

  it("renders the header with the app title", () => {
    render(<App />);
    const headings = screen.getAllByText("IGM Pilot");
    expect(headings.length).toBeGreaterThanOrEqual(1);
    // The <h1> in the header should always be present
    expect(headings[0]).toBeInTheDocument();
  });

  it("renders the welcome screen when no messages exist", () => {
    render(<App />);
    expect(screen.getByText("Welcome to IGM Pilot")).toBeInTheDocument();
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
});

describe("App — 5.2 Chat input", () => {
  beforeEach(() => {
    sessionStorage.clear();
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