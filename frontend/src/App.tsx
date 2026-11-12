import { useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import {
  AuthenticatedTemplate,
  UnauthenticatedTemplate,
  useMsal,
} from "@azure/msal-react";
import { loginRequest } from "./authConfig";
import { Conversation, Message, useChatApi } from "./api";

export function App() {
  const { instance } = useMsal();
  const {
    accountKey,
    sendMessage,
    getConversations,
    saveConversation,
    deleteConversation,
    clearConversations,
  } = useChatApi();

  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [activeConvId, setActiveConvId] = useState<string | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [showSidebar, setShowSidebar] = useState(true);
  const chatEndRef = useRef<HTMLDivElement>(null);

  // Load the signed-in user's conversations, again whenever the user changes,
  // and drop whatever the previous user had open.
  useEffect(() => {
    setConversations(getConversations());
    setActiveConvId(null);
    setMessages([]);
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
      const { answer, conversationId } = await sendMessage(prompt, activeConvId || undefined);

      const assistantMsg: Message = {
        role: "assistant",
        content: answer,
        id: crypto.randomUUID(),
      };
      const finalMessages = [...updatedMessages, assistantMsg];
      setMessages(finalMessages);

      // Save to conversation history
      const convId = activeConvId || conversationId;
      const title = prompt.length > 60 ? prompt.slice(0, 60) + "…" : prompt;
      const conv: Conversation = {
        id: convId,
        title,
        messages: finalMessages,
        updatedAt: new Date().toISOString(),
      };
      saveConversation(conv);
      setActiveConvId(convId);
      setConversations(getConversations());
    } catch (err) {
      const errorMsg: Message = {
        role: "assistant",
        content: `**Error:** ${(err as Error).message}`,
        id: crypto.randomUUID(),
      };
      const finalMessages = [...updatedMessages, errorMsg];
      setMessages(finalMessages);
    } finally {
      setBusy(false);
    }
  }

  function newConversation() {
    setActiveConvId(null);
    setMessages([]);
  }

  function selectConversation(id: string) {
    const conv = conversations.find((c) => c.id === id);
    if (conv) {
      setActiveConvId(id);
      setMessages(conv.messages);
    }
  }

  function handleDelete(id: string) {
    deleteConversation(id);
    setConversations(getConversations());
    if (activeConvId === id) {
      setActiveConvId(null);
      setMessages([]);
    }
  }

  // Signing out removes this user's history from the tab, so the next person
  // to use the browser cannot read it from storage either.
  function signOut() {
    clearConversations();
    setConversations([]);
    setActiveConvId(null);
    setMessages([]);
    instance.logoutRedirect();
  }

  function handleClear() {
    clearConversations();
    setConversations([]);
    setActiveConvId(null);
    setMessages([]);
  }

  return (
    <div className="app">
      <header className="header">
        <button className="sidebar-toggle" onClick={() => setShowSidebar(!showSidebar)} title="Toggle sidebar">
          ☰
        </button>
        <h1>IGM Pilot</h1>
        <div className="header-actions">
          <AuthenticatedTemplate>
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
                <h2>History</h2>
                {conversations.length > 0 && (
                  <button className="btn-link" onClick={handleClear} title="Clear all conversations">
                    Clear
                  </button>
                )}
              </div>
              {conversations.length === 0 ? (
                <p className="sidebar-empty">No conversations yet</p>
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
            </aside>
          </AuthenticatedTemplate>
        )}

        <AuthenticatedTemplate>
          <main className="chat">
            {messages.length === 0 ? (
              <div className="welcome">
                <h2>Welcome to IGM Pilot</h2>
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
              <h2>IGM Pilot</h2>
              <p>Please sign in with your organizational account to get started.</p>
            </div>
        </main>
        </UnauthenticatedTemplate>
      </div>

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
  );
}
