"""Central configuration loaded from environment variables."""

from __future__ import annotations

import os
from functools import lru_cache

from pydantic import BaseModel


class Settings(BaseModel):
    # Entra ID / OIDC
    tenant_id: str = os.getenv("AZURE_TENANT_ID", "")
    client_id: str = os.getenv("AZURE_CLIENT_ID", "")
    # In ABAC model, all agents share one app registration.
    # The audience is the shared app ID URI.
    api_audience: str = os.getenv("API_AUDIENCE", "api://igm-pilot-agents")

    # APIM gateway — all LLM/tool calls route through here
    apim_base_url: str = os.getenv("APIM_BASE_URL", "http://localhost:9000")
    apim_subscription_key: str = os.getenv("APIM_SUBSCRIPTION_KEY", "")

    # Azure AI Foundry (behind APIM)
    chat_deployment: str = os.getenv("AOAI_CHAT_DEPLOYMENT", "gpt-5-mini")
    embedding_deployment: str = os.getenv("AOAI_EMBEDDING_DEPLOYMENT", "text-embedding-3-small")
    aoai_api_version: str = os.getenv("AOAI_API_VERSION", "2024-06-01")

    # Azure AI Search
    search_endpoint: str = os.getenv("SEARCH_ENDPOINT", "")
    search_index: str = os.getenv("SEARCH_INDEX_NAME", "hr-docs")
    search_api_key: str = os.getenv("SEARCH_API_KEY", "")

    # Web search
    web_search_endpoint: str = os.getenv(
        "WEB_SEARCH_ENDPOINT", "https://api.bing.microsoft.com/v7.0/search"
    )
    web_search_api_key: str = os.getenv("WEB_SEARCH_API_KEY", "")

    # A2A peers / MCP
    specialist_research_url: str = os.getenv("SPECIALIST_RESEARCH_URL", "http://localhost:8101")
    specialist_hr_url: str = os.getenv("SPECIALIST_HR_URL", "http://localhost:8102")
    mcp_server_url: str = os.getenv("MCP_SERVER_URL", "http://localhost:8200")

    # Managed identity client id (user-assigned) on Azure
    azure_client_id: str = os.getenv("AZURE_CLIENT_ID", "")

    # Key Vault (for secret retrieval by MCP server)
    key_vault_url: str = os.getenv("KEY_VAULT_URL", "")

    # Content Safety (via APIM)
    content_safety_endpoint: str = os.getenv("CONTENT_SAFETY_ENDPOINT", "")
    content_safety_key: str = os.getenv("CONTENT_SAFETY_KEY", "")

    # Storage (HR documents blob)
    storage_docs_endpoint: str = os.getenv("STORAGE_DOCS_ENDPOINT", "")

    # APIM subscription key management
    apim_instance_name: str = os.getenv("APIM_INSTANCE_NAME", "apim-igmpilot")

    # Service Bus (async agent workflow orchestration)
    servicebus_fully_qualified_namespace: str = os.getenv(
        "SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE", ""
    )
    servicebus_connection_string: str = os.getenv("SERVICE_BUS_CONNECTION_STRING", "")
    servicebus_topic_name: str = os.getenv("SERVICE_BUS_TOPIC_NAME", "agent-tasks")

    # Rate limiting (app-level, since APIM Consumption SKU doesn't support rate-limit-by-key)
    rate_limit_per_minute: int = int(os.getenv("RATE_LIMIT_PER_MINUTE", "60"))
    rate_limit_burst: int = int(os.getenv("RATE_LIMIT_BURST", "10"))

    # OBO token exchange (local dev with service principal)
    client_secret: str = os.getenv("AZURE_CLIENT_SECRET", "")


@lru_cache
def get_settings() -> Settings:
    return Settings()
