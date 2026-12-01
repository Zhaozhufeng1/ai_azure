"""Tests for config loading (Phase 2.1).

Validates that Settings loads from environment variables correctly,
applies defaults when vars are missing, and caches via get_settings().
"""

from __future__ import annotations

import os

from stss_shared.config import Settings, get_settings


class TestSettingsDefaults:
    """Default values should be used when env vars are not set."""

    def test_default_tenant_id_is_empty(self) -> None:
        s = Settings()
        assert s.tenant_id == ""

    def test_default_api_audience(self) -> None:
        s = Settings()
        assert s.api_audience == "api://stss-pilot-agents"

    def test_default_apim_base_url(self) -> None:
        s = Settings()
        assert s.apim_base_url == "http://localhost:9000"

    def test_default_chat_deployment(self) -> None:
        s = Settings()
        assert s.chat_deployment == "gpt-6-luna"

    def test_default_chat_fallback_deployment(self) -> None:
        s = Settings()
        assert s.chat_fallback_deployment == "gpt-5-mini"

    def test_default_rate_limits(self) -> None:
        s = Settings()
        assert s.rate_limit_per_minute == 60
        assert s.rate_limit_burst == 10

    def test_default_service_bus_topic(self) -> None:
        s = Settings()
        assert s.servicebus_topic_name == "agent-tasks"

    def test_default_search_index(self) -> None:
        s = Settings()
        assert s.search_index == "hr-docs"


class TestSettingsFromEnv:
    """Settings should read from environment variables when set."""

    def test_tenant_id_from_env(self, clean_env: None) -> None:  # noqa: ARG002
        os.environ["AZURE_TENANT_ID"] = "test-tenant-123"
        get_settings.cache_clear()
        s = get_settings()
        assert s.tenant_id == "test-tenant-123"

    def test_apim_base_url_from_env(self, clean_env: None) -> None:  # noqa: ARG002
        os.environ["APIM_BASE_URL"] = "https://custom-apim.azure-api.net"
        get_settings.cache_clear()
        s = get_settings()
        assert s.apim_base_url == "https://custom-apim.azure-api.net"

    def test_rate_limit_from_env(self, clean_env: None) -> None:  # noqa: ARG002
        os.environ["RATE_LIMIT_PER_MINUTE"] = "120"
        os.environ["RATE_LIMIT_BURST"] = "20"
        get_settings.cache_clear()
        s = get_settings()
        assert s.rate_limit_per_minute == 120
        assert s.rate_limit_burst == 20

    def test_service_bus_connection_string(self, clean_env: None) -> None:  # noqa: ARG002
        os.environ["SERVICE_BUS_CONNECTION_STRING"] = (
            "Endpoint=sb://test.servicebus.windows.net/;SharedAccessKeyName=RootManageSharedAccessKey;SharedAccessKey=abc123"
        )
        get_settings.cache_clear()
        s = get_settings()
        assert "test.servicebus.windows.net" in s.servicebus_connection_string

    def test_all_env_vars(self, clean_env: None) -> None:  # noqa: ARG002
        """Set many vars at once and verify they all resolve."""
        os.environ.update(
            {
                "AZURE_TENANT_ID": "tenant-1",
                "AZURE_CLIENT_ID": "client-1",
                "API_AUDIENCE": "api://custom",
                "APIM_BASE_URL": "https://apim.example.com",
                "AOAI_CHAT_DEPLOYMENT": "gpt-4o",
                "SEARCH_ENDPOINT": "https://search.example.com",
                "SEARCH_INDEX_NAME": "custom-index",
                "RATE_LIMIT_PER_MINUTE": "200",
                "RATE_LIMIT_BURST": "50",
                "SERVICE_BUS_TOPIC_NAME": "custom-topic",
                "KEY_VAULT_URL": "https://kv.example.com",
                "CONTENT_SAFETY_ENDPOINT": "https://cs.example.com",
                "STORAGE_DOCS_ENDPOINT": "https://storage.example.com",
                "MCP_SERVER_URL": "https://mcp.example.com",
            }
        )
        get_settings.cache_clear()
        s = get_settings()
        assert s.tenant_id == "tenant-1"
        assert s.client_id == "client-1"
        assert s.api_audience == "api://custom"
        assert s.apim_base_url == "https://apim.example.com"
        assert s.chat_deployment == "gpt-4o"
        assert s.search_endpoint == "https://search.example.com"
        assert s.search_index == "custom-index"
        assert s.rate_limit_per_minute == 200
        assert s.rate_limit_burst == 50
        assert s.servicebus_topic_name == "custom-topic"
        assert s.key_vault_url == "https://kv.example.com"
        assert s.content_safety_endpoint == "https://cs.example.com"
        assert s.storage_docs_endpoint == "https://storage.example.com"
        assert s.mcp_server_url == "https://mcp.example.com"


class TestGetSettings:
    """get_settings() should cache and return a Settings instance."""

    def test_returns_settings_instance(self) -> None:
        s = get_settings()
        assert isinstance(s, Settings)

    def test_caches_result(self) -> None:
        s1 = get_settings()
        s2 = get_settings()
        assert s1 is s2  # Same cached instance

    def test_cache_does_not_reflect_env_changes(self, clean_env: None) -> None:  # noqa: ARG002
        """The cached Settings was created with original env, not modified env."""
        # get_settings was already called above, cache is populated
        s_before = get_settings()

        # Change env — cache should NOT pick this up
        os.environ["APIM_BASE_URL"] = "https://changed.example.com"
        s_after = get_settings()

        assert s_before is s_after  # Same cached instance
        # The cached value was created with the original env (before clean_env)
        # so it may not match. We just verify it's the same object.
