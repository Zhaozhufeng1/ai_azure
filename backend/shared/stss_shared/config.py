"""Central configuration loaded from environment variables."""

from __future__ import annotations

import json
import os
from functools import lru_cache

from pydantic import BaseModel, Field


def _env(key: str, default: str = "") -> str:
    """Read an environment variable at call time (not import time)."""
    return os.getenv(key, default)


class Settings(BaseModel):
    # Entra ID / OIDC
    tenant_id: str = Field(default_factory=lambda: _env("AZURE_TENANT_ID"))
    client_id: str = Field(default_factory=lambda: _env("AZURE_CLIENT_ID"))
    # In ABAC model, all agents share one app registration.
    # The audience is the shared app ID URI.
    api_audience: str = Field(
        default_factory=lambda: _env("API_AUDIENCE", "api://stss-pilot-agents")
    )
    # Client (application) ID of this service's API registration. Entra v2 access
    # tokens carry it as `aud` instead of the api:// URI, so both are accepted.
    api_client_id: str = Field(default_factory=lambda: _env("API_CLIENT_ID"))

    # OBO: the agents app registration performs the exchange (it is the audience
    # of the incoming user token). AZURE_CLIENT_ID is the managed identity, which
    # signs in as this app through a federated identity credential.
    agents_app_client_id: str = Field(default_factory=lambda: _env("AGENTS_APP_CLIENT_ID"))
    mcp_api_scope: str = Field(
        default_factory=lambda: _env("MCP_API_SCOPE", "api://stss-pilot-mcp/tool_access")
    )
    # Audience of the MCP token: the supervisor obtains it by OBO and sends it to
    # specialists, which verify it against these values before using it.
    mcp_api_audience: str = Field(
        default_factory=lambda: _env("MCP_API_AUDIENCE", "api://stss-pilot-mcp")
    )
    mcp_api_client_id: str = Field(default_factory=lambda: _env("MCP_API_CLIENT_ID"))

    # Task token sealing: JSON map of specialist -> Key Vault key ID (RSA). The
    # supervisor wraps each task's MCP token with the target specialist's key;
    # only that specialist may unwrap it. See task_token.py.
    task_token_keys: str = Field(default_factory=lambda: _env("TASK_TOKEN_KEYS", "{}"))
    # Specialists reject task messages older than this (seconds).
    task_max_age_seconds: int = Field(
        default_factory=lambda: int(_env("TASK_MAX_AGE_SECONDS", "240"))
    )

    # Gateway enforcement: when true, /a2a/tasks also requires APIM's managed
    # identity token (X-Gateway-Authorization) carrying `gateway_app_role`.
    require_gateway_token: bool = Field(
        default_factory=lambda: _env("REQUIRE_GATEWAY_TOKEN", "false").lower() == "true"
    )
    gateway_app_role: str = Field(default_factory=lambda: _env("GATEWAY_APP_ROLE", "Gateway"))

    # APIM gateway: all LLM calls route through here (Entra token, no key). The
    # MCP tools call Search, Key Vault and Storage directly with their identity.
    apim_base_url: str = Field(
        default_factory=lambda: _env("APIM_BASE_URL", "http://localhost:9000")
    )

    # Azure AI Foundry (behind APIM)
    chat_deployment: str = Field(default_factory=lambda: _env("AOAI_CHAT_DEPLOYMENT", "gpt-6-luna"))
    # Approved paired model (kill switch manifest "fallback"): AoaiClient.chat
    # switches to it when the primary is killed or unavailable. Empty = none.
    chat_fallback_deployment: str = Field(
        default_factory=lambda: _env("AOAI_CHAT_FALLBACK_DEPLOYMENT", "gpt-5-mini")
    )
    embedding_deployment: str = Field(
        default_factory=lambda: _env("AOAI_EMBEDDING_DEPLOYMENT", "text-embedding-3-small")
    )
    aoai_api_version: str = Field(default_factory=lambda: _env("AOAI_API_VERSION", "2024-06-01"))

    # Azure AI Search
    search_endpoint: str = Field(default_factory=lambda: _env("SEARCH_ENDPOINT"))
    search_index: str = Field(default_factory=lambda: _env("SEARCH_INDEX_NAME", "hr-docs"))
    search_api_key: str = Field(default_factory=lambda: _env("SEARCH_API_KEY"))

    # Web search: a Foundry agent with Grounding with Bing Search (MCP web_search)
    foundry_project_endpoint: str = Field(default_factory=lambda: _env("FOUNDRY_PROJECT_ENDPOINT"))
    bing_connection_id: str = Field(default_factory=lambda: _env("BING_CONNECTION_ID"))
    web_search_agent_model: str = Field(
        default_factory=lambda: _env("WEB_SEARCH_AGENT_MODEL", "gpt-4.1-mini")
    )

    # MCP
    mcp_server_url: str = Field(
        default_factory=lambda: _env("MCP_SERVER_URL", "http://localhost:8200")
    )

    # Managed identity client id (user-assigned) on Azure
    azure_client_id: str = Field(default_factory=lambda: _env("AZURE_CLIENT_ID"))

    # Key Vault (MCP key_vault tool, direct with the MCP identity)
    key_vault_url: str = Field(default_factory=lambda: _env("KEY_VAULT_URL"))

    # Content Safety (via APIM)
    content_safety_endpoint: str = Field(default_factory=lambda: _env("CONTENT_SAFETY_ENDPOINT"))
    content_safety_key: str = Field(default_factory=lambda: _env("CONTENT_SAFETY_KEY"))

    # Storage (HR documents blob)
    storage_docs_endpoint: str = Field(default_factory=lambda: _env("STORAGE_DOCS_ENDPOINT"))

    # APIM subscription key management
    apim_instance_name: str = Field(
        default_factory=lambda: _env("APIM_INSTANCE_NAME", "apim-stsspilot")
    )

    # Service Bus (async agent workflow orchestration)
    servicebus_fully_qualified_namespace: str = Field(
        default_factory=lambda: _env("SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE")
    )
    servicebus_connection_string: str = Field(
        default_factory=lambda: _env("SERVICE_BUS_CONNECTION_STRING")
    )
    servicebus_topic_name: str = Field(
        default_factory=lambda: _env("SERVICE_BUS_TOPIC_NAME", "agent-tasks")
    )
    # Subscription the supervisor's inbox worker reads accepted user requests from.
    supervisor_inbox_subscription: str = Field(
        default_factory=lambda: _env("SUPERVISOR_INBOX_SUBSCRIPTION", "supervisor-inbox")
    )

    # Asynchronous user requests: POST /a2a/tasks returns 202 and the result is
    # kept here for GET /a2a/tasks/{id}. Table Storage endpoint (or its APIM
    # facade); empty = in-process store (local dev and tests only).
    task_store_endpoint: str = Field(default_factory=lambda: _env("TASK_STORE_ENDPOINT"))
    task_store_table: str = Field(
        default_factory=lambda: _env("TASK_STORE_TABLE", "supervisortasks")
    )
    # A task still submitted/working after this many seconds is reported as failed.
    task_result_timeout_seconds: int = Field(
        default_factory=lambda: int(_env("TASK_RESULT_TIMEOUT_SECONDS", "600"))
    )

    # Conversation history (conversation_store.py): a table next to the task
    # store's, same endpoint. Empty endpoint = in-process store (tests).
    conversation_store_table: str = Field(
        default_factory=lambda: _env("CONVERSATION_STORE_TABLE", "conversations")
    )
    # Shown in the sidebar (days since the last turn).
    history_sidebar_days: int = Field(
        default_factory=lambda: int(_env("HISTORY_SIDEBAR_DAYS", "30"))
    )
    # Kept (sidebar + "Older conversations"); purged after this.
    history_retention_days: int = Field(
        default_factory=lambda: int(_env("HISTORY_RETENTION_DAYS", "90"))
    )

    # Answer ratings (feedback_store.py), kept after the conversation is
    # deleted: one row per rating in this table (same endpoint as the task
    # store), and the turn's workflow in this blob container (its APIM facade
    # or the account's blob endpoint). Empty endpoints = in-process (tests).
    feedback_store_table: str = Field(
        default_factory=lambda: _env("FEEDBACK_STORE_TABLE", "feedback")
    )
    feedback_blob_endpoint: str = Field(default_factory=lambda: _env("FEEDBACK_BLOB_ENDPOINT"))
    feedback_container: str = Field(default_factory=lambda: _env("FEEDBACK_CONTAINER", "feedback"))

    # Short-term context (context.py): the last CONTEXT_CURRENT_TURNS turns of
    # the current conversation (whole turns, however long; 0 = none), and
    # summaries of the user's other conversations updated in the last
    # SHORT_TERM_DAYS within CONTEXT_SHORT_MEMORY_TOKENS (about 4 characters
    # each; 0 = off, the default: no summaries are read or written).
    short_term_days: int = Field(default_factory=lambda: int(_env("SHORT_TERM_DAYS", "10")))
    context_current_turns: int = Field(
        default_factory=lambda: int(_env("CONTEXT_CURRENT_TURNS", "10"))
    )
    context_short_memory_tokens: int = Field(
        default_factory=lambda: int(_env("CONTEXT_SHORT_MEMORY_TOKENS", "0"))
    )

    # Long-term memory (memory_store.py, memory_builder.py): AI Search index
    # through SEARCH_ENDPOINT; candidates per turn, items and token budget per
    # destination, and the half-life of the time decay. Opt-in per user.
    # MEMORY_INDEX_NAME has no default (Terraform var.memory_index_name sets
    # it): with SEARCH_ENDPOINT but no name, memory is unavailable.
    memory_index_name: str = Field(default_factory=lambda: _env("MEMORY_INDEX_NAME"))
    memory_candidates: int = Field(default_factory=lambda: int(_env("MEMORY_CANDIDATES", "20")))
    memory_items: int = Field(default_factory=lambda: int(_env("MEMORY_ITEMS", "5")))
    # Same default as Terraform's context_long_memory_tokens: in practice the
    # MEMORY_ITEMS cap (5 items of at most 300 characters) binds first.
    context_long_memory_tokens: int = Field(
        default_factory=lambda: int(_env("CONTEXT_LONG_MEMORY_TOKENS", "30000"))
    )
    memory_half_life_days: float = Field(
        default_factory=lambda: float(_env("MEMORY_HALF_LIFE_DAYS", "30"))
    )

    # Outbound check before a query leaves the tenant (MCP web_search): the Key
    # Vault secret holding the restricted-term list (JSON list of strings, owned
    # by HR, never in git), read with the MCP identity. Empty = no term list
    # (the personal-data and amount checks still run).
    outbound_terms_secret: str = Field(default_factory=lambda: _env("OUTBOUND_TERMS_SECRET"))

    # Labels on stored pieces (labels.py): JSON maps set by Terraform.
    document_group_sensitivity: str = Field(
        default_factory=lambda: _env("DOCUMENT_GROUP_SENSITIVITY", "{}")
    )
    agent_label_policy: str = Field(
        default_factory=lambda: _env(
            "AGENT_LABEL_POLICY",
            '{"hr": {"default": "confidential", "max": "restricted", "group": "hr",'
            ' "accepts": ["hr"], "egress": "internal"},'
            ' "research": {"default": "general", "max": "general", "group": "research",'
            ' "accepts": ["research"], "egress": "external"},'
            ' "general": {"default": "general", "max": "general", "group": "general",'
            ' "accepts": ["general"], "egress": "internal"}}',
        )
    )

    # The agent registry's runtime view (registry.py), set by Terraform from
    # infra/agents.yaml. This local-dev default mirrors that file
    # (backend/tests/test_agent_registry.py checks it).
    agent_registry: str = Field(
        default_factory=lambda: _env(
            "AGENT_REGISTRY",
            json.dumps(
                {
                    "supervisor": {
                        "kind": "supervisor",
                        "display_name": "STSS assistant",
                        "owner": "STSS pilot team",
                        "description": (
                            "Routes each question to the specialists, combines their"
                            " answers, and answers simple general questions itself."
                        ),
                    },
                    "hr": {
                        "kind": "specialist",
                        "display_name": "HR assistant",
                        "owner": "STSS pilot team",
                        "description": (
                            "Answers HR policy, benefits and employee document"
                            " questions from the HR documents."
                        ),
                        "route": (
                            "internal company, HR policy, benefits or employee document questions."
                        ),
                    },
                    "research": {
                        "kind": "specialist",
                        "display_name": "research assistant",
                        "owner": "STSS pilot team",
                        "description": (
                            "Researches complex or current questions on the public"
                            " web (Bing) and cites its sources."
                        ),
                        "route": (
                            "complex questions: multi-step reasoning, comparisons or"
                            " analysis, recent or changing information (news, prices,"
                            " current events), or anything that needs sources from"
                            " the web."
                        ),
                        "route_fallback": True,
                    },
                    "mcp": {
                        "kind": "tool",
                        "display_name": "MCP tool server",
                        "owner": "STSS pilot team",
                        "description": (
                            "The tools the specialists call (document search, web"
                            " search, Key Vault, document storage), with the"
                            " caller's identity."
                        ),
                    },
                }
            ),
        )
    )

    # Delegation policy: JSON map of specialist -> Entra group object IDs allowed
    # to have work delegated to it. An empty list allows any authenticated caller;
    # a specialist missing from the map is denied. See delegation.py.
    delegation_policy: str = Field(
        default_factory=lambda: _env("DELEGATION_POLICY", '{"hr": [], "research": []}')
    )

    # Key Vault secrets the MCP key_vault tool may return, per Entra group:
    # JSON map of secret name -> allowed group object IDs. Secrets not listed
    # are denied; an empty list allows any authenticated user. See
    # mcp_server/tools/key_vault.py.
    key_vault_secret_policy: str = Field(
        default_factory=lambda: _env("KEY_VAULT_SECRET_POLICY", "{}")
    )

    # Rate limiting (app-level, since APIM Consumption SKU doesn't support rate-limit-by-key)
    rate_limit_per_minute: int = Field(
        default_factory=lambda: int(_env("RATE_LIMIT_PER_MINUTE", "60"))
    )
    rate_limit_burst: int = Field(default_factory=lambda: int(_env("RATE_LIMIT_BURST", "10")))

    # OBO token exchange (local dev with service principal)
    client_secret: str = Field(default_factory=lambda: _env("AZURE_CLIENT_SECRET"))


@lru_cache
def get_settings() -> Settings:
    return Settings()
