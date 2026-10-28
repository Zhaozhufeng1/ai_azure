"""Central configuration loaded from environment variables."""

from __future__ import annotations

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
        default_factory=lambda: _env("API_AUDIENCE", "api://igm-pilot-agents")
    )

    # APIM gateway — all LLM/tool calls route through here
    apim_base_url: str = Field(
        default_factory=lambda: _env("APIM_BASE_URL", "http://localhost:9000")
    )
    apim_subscription_key: str = Field(
        default_factory=lambda: _env("APIM_SUBSCRIPTION_KEY")
    )

    # Azure AI Foundry (behind APIM)
    chat_deployment: str = Field(
        default_factory=lambda: _env("AOAI_CHAT_DEPLOYMENT", "gpt-5-mini")
    )
    embedding_deployment: str = Field(
        default_factory=lambda: _env("AOAI_EMBEDDING_DEPLOYMENT", "text-embedding-3-small")
    )
    aoai_api_version: str = Field(
        default_factory=lambda: _env("AOAI_API_VERSION", "2024-06-01")
    )

    # Azure AI Search
    search_endpoint: str = Field(default_factory=lambda: _env("SEARCH_ENDPOINT"))
    search_index: str = Field(
        default_factory=lambda: _env("SEARCH_INDEX_NAME", "hr-docs")
    )
    search_api_key: str = Field(default_factory=lambda: _env("SEARCH_API_KEY"))

    # Web search
    web_search_endpoint: str = Field(
        default_factory=lambda: _env(
            "WEB_SEARCH_ENDPOINT", "https://api.bing.microsoft.com/v7.0/search"
        )
    )
    web_search_api_key: str = Field(default_factory=lambda: _env("WEB_SEARCH_API_KEY"))

    # A2A peers / MCP
    specialist_research_url: str = Field(
        default_factory=lambda: _env("SPECIALIST_RESEARCH_URL", "http://localhost:8101")
    )
    specialist_hr_url: str = Field(
        default_factory=lambda: _env("SPECIALIST_HR_URL", "http://localhost:8102")
    )
    mcp_server_url: str = Field(
        default_factory=lambda: _env("MCP_SERVER_URL", "http://localhost:8200")
    )

    # Managed identity client id (user-assigned) on Azure
    azure_client_id: str = Field(default_factory=lambda: _env("AZURE_CLIENT_ID"))

    # Key Vault (for secret retrieval by MCP server)
    key_vault_url: str = Field(default_factory=lambda: _env("KEY_VAULT_URL"))

    # Content Safety (via APIM)
    content_safety_endpoint: str = Field(
        default_factory=lambda: _env("CONTENT_SAFETY_ENDPOINT")
    )
    content_safety_key: str = Field(default_factory=lambda: _env("CONTENT_SAFETY_KEY"))

    # Storage (HR documents blob)
    storage_docs_endpoint: str = Field(
        default_factory=lambda: _env("STORAGE_DOCS_ENDPOINT")
    )

    # APIM subscription key management
    apim_instance_name: str = Field(
        default_factory=lambda: _env("APIM_INSTANCE_NAME", "apim-igmpilot")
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

    # Rate limiting (app-level, since APIM Consumption SKU doesn't support rate-limit-by-key)
    rate_limit_per_minute: int = Field(
        default_factory=lambda: int(_env("RATE_LIMIT_PER_MINUTE", "60"))
    )
    rate_limit_burst: int = Field(
        default_factory=lambda: int(_env("RATE_LIMIT_BURST", "10"))
    )

    # OBO token exchange (local dev with service principal)
    client_secret: str = Field(default_factory=lambda: _env("AZURE_CLIENT_SECRET"))


@lru_cache
def get_settings() -> Settings:
    return Settings()