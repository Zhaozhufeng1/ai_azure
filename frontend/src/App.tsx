import { useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import {
  AuthenticatedTemplate,
  UnauthenticatedTemplate,
  useMsal,
} from "@azure/msal-react";
import { loginRequest } from "./authConfig";
import {
  ConversationSummary,
  HistoryWindow,
  Message,
  Rating,
  removeLegacyHistory,
  useChatApi,
} from "./api";

export function App() {
  const { instance, accounts } = useMsal();
  // Shown in the top bar: the display name, else the sign-in name (UPN).
  const account = accounts[0];
  const userName = account?.name || account?.username || "";
  const {
    accountKey,
    sendMessage,
    listConversations,
    getConversation,
    deleteConversation,
    clearConversations,
    getMemorySetting,
    setMemorySetting,
    rateAnswer,
  } = useChatApi();

  // History lives on the server, per user (any browser or device): the
  // sidebar shows the last 30 days, "Older conversations" 30-90 days.
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [historyWindow, setHistoryWindow] = useState<HistoryWindow>("recent");
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [activeConvId, setActiveConvId] = useState<string | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [showSidebar, setShowSidebar] = useState(true);
  // Long-term memory of older conversations: opt-in, off by default (null = unknown).
  const [memoryEnabled, setMemoryEnabled] = useState<boolean | null>(null);
  // A rating that could not be saved: shown next to that answer's thumbs.
  const [ratingError, setRatingError] = useState<{ id: string; text: string } | null>(null);
  const chatEndRef = useRef<HTMLDivElement>(null);

  async function refreshHistory(window: HistoryWindow = historyWindow) {
    if (!accountKey) {
      setConversations([]);
      return;
    }
    try {
      setConversations(await listConversations(window));
      setHistoryError(null);
    } catch {
      setHistoryError("History is unavailable right now.");
    }
  }

  // Load the signed-in user's history, again whenever the user changes, and
  // drop whatever the previous user had open.
  useEffect(() => {
    removeLegacyHistory();
    setHistoryWindow("recent");
    setActiveConvId(null);
    setMessages([]);
    refreshHistory("recent");
    setMemoryEnabled(null);
    if (accountKey) {
      getMemorySetting()
        .then(setMemoryEnabled)
        .catch(() => setMemoryEnabled(null));
    }
  }, [accountKey]);

  // Scroll to bottom on new messages
  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  async function onSend(e: React.FormEvent) {
    e.preventDefault();
    const prompt = input.trim();
    if (!prompt || busy) return;

    const userMsg: Message = {
      role: "user",
      content: prompt,
      id: crypto.randomUUID(),
    };
    const updatedMessages = [...messages, userMsg];
    setMessages(updatedMessages);
    setInput("");
    setBusy(true);

    try {
      const { answer, conversationId, turnId, memories = [] } = await sendMessage(
        prompt,
        activeConvId || undefined
      );

      const assistantMsg: Message = {
        role: "assistant",
        content: answer,
        id: crypto.randomUUID(),
        turnId,
        rating: null,
        ...(memories.length ? { memories } : {}),
      };
      setMessages([...updatedMessages, assistantMsg]);
      // The server has saved the turn: show it at the top of the recent list.
      setActiveConvId(activeConvId || conversationId);
      setHistoryWindow("recent");
      await refreshHistory("recent");
    } catch (err) {
      const errorMsg: Message = {
        role: "assistant",
        content: `**Error:** ${(err as Error).message}`,
        id: crypto.randomUUID(),
      };
      setMessages([...updatedMessages, errorMsg]);
    } finally {
      setBusy(false);
    }
  }

  function newConversation() {
    setActiveConvId(null);
    setMessages([]);
    setRatingError(null);
  }

  // Thumbs up / down on an answer. Clicking the selected thumb again clears
  // it. Shown at once; put back if the server could not save it.
  async function rate(m: Message, rating: Rating) {
    if (!m.turnId || !activeConvId) return;
    const previous = m.rating ?? null;
    const next = previous === rating ? null : rating;
    const show = (value: Rating | null) =>
      setMessages((msgs) => msgs.map((x) => (x.id === m.id ? { ...x, rating: value } : x)));
    show(next);
    setRatingError(null);
    try {
      show(await rateAnswer(activeConvId, m.turnId, next));
    } catch (err) {
      show(previous);
      setRatingError({ id: m.id, text: (err as Error).message || "Could not save your rating." });
    }
  }

  async function selectConversation(id: string) {
    try {
      const conv = await getConversation(id);
      if (!conv) {
        setHistoryError("That conversation is no longer available.");
        await refreshHistory();
        return;
      }
      setActiveConvId(id);
      setMessages(conv.messages);
      setRatingError(null);
      setHistoryError(null);
    } catch {
      setHistoryError("Could not open that conversation.");
    }
  }

  async function handleDelete(id: string) {
    try {
      await deleteConversation(id);
      if (activeConvId === id) {
        setActiveConvId(null);
        setMessages([]);
      }
      await refreshHistory();
    } catch {
      setHistoryError("Could not delete that conversation.");
    }
  }

  // "Clear": the conversations shown in the sidebar (last 30 days).
  async function handleClear() {
    try {
      await clearConversations("recent");
      setActiveConvId(null);
      setMessages([]);
      await refreshHistory();
    } catch {
      setHistoryError("Could not clear the history.");
    }
  }

  async function toggleMemory(enabled: boolean) {
    if (
      !enabled &&
      !window.confirm("Turn memory off? Your memories of older conversations will be deleted.")
    ) {
      return;
    }
    try {
      setMemoryEnabled(await setMemorySetting(enabled));
      setHistoryError(null);
    } catch {
      setHistoryError("Could not change the memory setting.");
    }
  }

  // "Forget everything": all 90 days of history, and every memory.
  async function handleForgetEverything() {
    if (
      !window.confirm(
        "Delete all your conversations, including older ones, and all your memories? This cannot be undone."
      )
    ) {
      return;
    }
    try {
      await clearConversations("all");
      setActiveConvId(null);
      setMessages([]);
      setHistoryWindow("recent");
      await refreshHistory("recent");
    } catch {
      setHistoryError("Could not delete your history.");
    }
  }

  async function showWindow(window: HistoryWindow) {
    setHistoryWindow(window);
    await refreshHistory(window);
  }

  function signOut() {
    setConversations([]);
    setActiveConvId(null);
    setMessages([]);
    instance.logoutRedirect();
  }

  return (
    <div className="app">
      <header className="header">
        <button className="sidebar-toggle" onClick={() => setShowSidebar(!showSidebar)} title="Toggle sidebar">
          ☰
        </button>
        <h1>STSS Pilot</h1>
        <div className="header-actions">
          <AuthenticatedTemplate>
            {userName && (
              <span className="user-name" title={account?.username}>
                {userName}
              </span>
            )}
            <button className="btn-secondary" onClick={newConversation}>
              + New Chat
            </button>
            <button onClick={signOut}>Sign out</button>
          </AuthenticatedTemplate>
          <UnauthenticatedTemplate>
            <button onClick={() => instance.loginRedirect(loginRequest)}>
              Sign in
            </button>
          </UnauthenticatedTemplate>
        </div>
      </header>

      <div className="layout">
        {showSidebar && (
          <AuthenticatedTemplate>
            <aside className="sidebar">
              <div className="sidebar-header">
                <h2>{historyWindow === "recent" ? "History" : "Older conversations"}</h2>
                {historyWindow === "recent" && conversations.length > 0 && (
                  <button
                    className="btn-link"
                    onClick={handleClear}
                    title="Delete the conversations shown here (last 30 days)"
                  >
                    Clear
                  </button>
                )}
              </div>
              {historyError && <p className="sidebar-error">{historyError}</p>}
              {conversations.length === 0 ? (
                <p className="sidebar-empty">
                  {historyWindow === "recent" ? "No conversations yet" : "No older conversations"}
                </p>
              ) : (
                <ul className="conversation-list">
                  {conversations.map((conv) => (
                    <li
                      key={conv.id}
                      className={`conversation-item ${conv.id === activeConvId ? "active" : ""}`}
                      onClick={() => selectConversation(conv.id)}
                    >
                      <span className="conv-title">{conv.title}</span>
                      <button
                        className="btn-delete"
                        onClick={(e) => {
                          e.stopPropagation();
                          handleDelete(conv.id);
                        }}
                        title="Delete conversation"
                      >
                        ×
                      </button>
                    </li>
                  ))}
                </ul>
              )}
              <div className="sidebar-footer">
                {historyWindow === "recent" ? (
                  <button className="btn-link" onClick={() => showWindow("older")}>
                    Older conversations (30–90 days)
                  </button>
                ) : (
                  <button className="btn-link" onClick={() => showWindow("recent")}>
                    ← Back to recent
                  </button>
                )}
                <button
                  className="btn-link btn-danger"
                  onClick={handleForgetEverything}
                  title="Delete all your conversations (90 days) and memories. An audit record is kept."
                >
                  Forget everything
                </button>
                {memoryEnabled !== null && (
                  <label className="memory-toggle">
                    <input
                      type="checkbox"
                      checked={memoryEnabled}
                      onChange={(e) => toggleMemory(e.target.checked)}
                    />
                    Use memories of older conversations (10–90 days)
                  </label>
                )}
                <p className="sidebar-note">
                  Kept for 90 days. Deleting removes it from your history and memories; an audit
                  record is kept. Your ratings of answers are kept too.
                </p>
              </div>
            </aside>
          </AuthenticatedTemplate>
        )}

        {/* The chat and its composer share one column, next to the sidebar:
            the composer spans the chat only, not the sidebar. */}
        <div className="chat-column">
        <AuthenticatedTemplate>
          <main className="chat">
            {messages.length === 0 ? (
              <div className="welcome">
                <h2>Welcome to STSS Pilot</h2>
                <p>
                  Ask questions about HR policies, employee documents, or research topics.
                  Your conversations are private and access-controlled.
                </p>
                <div className="suggestions">
                  <button
                    className="suggestion-chip"
                    onClick={() => setInput("What is the PTO policy?")}
                  >
                    📋 What is the PTO policy?
                  </button>
                  <button
                    className="suggestion-chip"
                    onClick={() => setInput("What are the compensation bands for Level 3?")}
                  >
                    💰 Compensation bands
                  </button>
                  <button
                    className="suggestion-chip"
                    onClick={() => setInput("What is the code of conduct?")}
                  >
                    📖 Code of conduct
                  </button>
                  <button
                    className="suggestion-chip"
                    onClick={() => setInput("What is the latest news about AI?")}
                  >
                    🔍 Research a topic
                  </button>
                </div>
              </div>
            ) : (
              messages.map((m) => (
                <div key={m.id} className={`bubble ${m.role}`}>
                  {m.role === "assistant" ? (
                    <div className="markdown-content">
                      <ReactMarkdown
                        components={{
                          code({ className, children, ...props }) {
                            const isInline = !className;
                            return isInline ? (
                              <code className="inline-code" {...props}>
                                {children}
                              </code>
                            ) : (
                              <pre className="code-block">
                                <code className={className} {...props}>
                                  {children}
                                </code>
                              </pre>
                            );
                          },
                        }}
                      >
                        {m.content}
                      </ReactMarkdown>
                      {m.memories && m.memories.length > 0 && (
                        <details className="memories-used">
                          <summary>Memories used ({m.memories.length})</summary>
                          <ul>
                            {m.memories.map((text, i) => (
                              <li key={i}>{text}</li>
                            ))}
                          </ul>
                        </details>
                      )}
                      {m.turnId && (
                        <div className="feedback" role="group" aria-label="Rate this answer">
                          <button
                            type="button"
                            className={`feedback-btn ${m.rating === "up" ? "selected" : ""}`}
                            aria-pressed={m.rating === "up"}
                            aria-label="Good answer"
                            title="Good answer"
                            onClick={() => rate(m, "up")}
                          >
                            👍
                          </button>
                          <button
                            type="button"
                            className={`feedback-btn ${m.rating === "down" ? "selected" : ""}`}
                            aria-pressed={m.rating === "down"}
                            aria-label="Bad answer"
                            title="Bad answer"
                            onClick={() => rate(m, "down")}
                          >
                            👎
                          </button>
                          {ratingError?.id === m.id && (
                            <span className="feedback-error">{ratingError.text}</span>
                          )}
                        </div>
                      )}
                    </div>
                  ) : (
                    m.content
                  )}
                </div>
              ))
            )}
            {busy && (
              <div className="bubble assistant">
                <div className="typing-indicator">
                  <span></span>
                  <span></span>
                  <span></span>
                </div>
              </div>
            )}
            <div ref={chatEndRef} />
          </main>
        </AuthenticatedTemplate>

        <UnauthenticatedTemplate>
          <main className="chat">
            <div className="welcome">
              <h2>STSS Pilot</h2>
              <p>Please sign in with your organizational account to get started.</p>
            </div>
        </main>
        </UnauthenticatedTemplate>

        <AuthenticatedTemplate>
          <form className="composer" onSubmit={onSend}>
            <input
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="Ask an HR or research question…"
              disabled={busy}
            />
            <button type="submit" disabled={busy || !input.trim()}>
              Send
            </button>
          </form>
        </AuthenticatedTemplate>
        </div>
      </div>
    </div>
  );
}
