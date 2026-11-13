"""Tests for the MCP server FastAPI app (Phase 4.7–4.9).

Tests the /healthz, /tools, and /tools/call endpoints with mocked auth,
content safety, rate limiter, and tool implementations.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from igm_shared.content_safety import ModerationResult, ModerationSeverity


@pytest.fixture(autouse=True)
def _setup_env(clean_env: None) -> None:  # noqa: ARG002
    """Set up environment for MCP server."""
    import os

    os.environ["AZURE_TENANT_ID"] = ""
    os.environ["APIM_BASE_URL"] = "http://test-apim:9000"
    os.environ["AOAI_CHAT_DEPLOYMENT"] = "gpt-4o"
    os.environ["AOAI_API_VERSION"] = "2024-06-01"
    os.environ["MCP_SERVER_URL"] = "http://test-mcp:8200"
    os.environ["SEARCH_ENDPOINT"] = "https://srch-test.search.windows.net"
    os.environ["KEY_VAULT_URL"] = "https://kv-test.vault.azure.net/"
    os.environ["STORAGE_DOCS_ENDPOINT"] = "https://sttest.blob.core.windows.net/"
    from igm_shared.config import get_settings

    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _mi_token():
    """The tools authenticate with the MCP managed identity: fake its token."""
    with patch("igm_shared.azure_auth.azure_token", AsyncMock(return_value="mi-token")) as tok:
        yield tok


class TestMcpServerHealthz:
    """MCP server /healthz should return status."""

    def test_healthz(self) -> None:
        """GET /healthz should return ok."""
        from mcp_server.app import app

        with TestClient(app) as client:
            resp = client.get("/healthz")

        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"


class TestMcpServerListTools:
    """MCP server /tools should list available tools."""

    def test_list_tools(self) -> None:
        """GET /tools should return the tool schemas."""
        from mcp_server.app import app

        with TestClient(app) as client:
            resp = client.get("/tools")

        assert resp.status_code == 200
        data = resp.json()
        assert "tools" in data
        tool_names = [t["name"] for t in data["tools"]]
        assert "ai_search" in tool_names
        assert "web_search" in tool_names
        assert "key_vault" in tool_names
        assert "storage_docs" in tool_names


class TestMcpServerCallTool:
    """MCP server /tools/call should invoke tools."""

    @pytest.fixture(autouse=True)
    def _mock_deps(self) -> None:
        """Mock auth, content safety, rate limiter, and tool implementations.

        Uses app.dependency_overrides for validate_user_token and check_rate_limit
        (used via Depends() in route signatures) because unittest.mock.patch
        on the importing module doesn't intercept FastAPI's Depends().
        Uses unittest.mock.patch for moderate_text (called directly in the
        handler body, not through Depends()).
        """
        from igm_shared.auth import CallerContext, validate_user_token
        from igm_shared.rate_limiter import check_rate_limit

        self._caller_context = CallerContext(
            subject="test-user",
            name="Test User",
            oid="test-oid",
            groups=["HR"],
            raw_token="test-token",
        )

        async def _override_validate_token() -> CallerContext:
            return self._caller_context

        async def _override_check_rate_limit() -> None:
            return None

        self._override_validate_token = _override_validate_token
        self._override_check_rate_limit = _override_check_rate_limit
        self._validate_token = validate_user_token
        self._check_rate_limit = check_rate_limit

        # moderate_text is called directly (not via Depends), so patch works.
        self._patchers = [
            patch("mcp_server.app.moderate_text", new_callable=AsyncMock),
            patch("mcp_server.tools.ai_search.run", new_callable=AsyncMock),
            patch("mcp_server.tools.web_search.run", new_callable=AsyncMock),
            patch("mcp_server.tools.key_vault.run", new_callable=AsyncMock),
            patch("mcp_server.tools.storage_docs.run", new_callable=AsyncMock),
        ]
        self._mocks = [p.start() for p in self._patchers]

        # Mock content safety (approve) - use real ModerationResult with enum
        self._mocks[0].return_value = ModerationResult(
            approved=True, severity=ModerationSeverity.SAFE, reason="", categories=[]
        )

        # Mock tool implementations
        self._mock_ai_search = self._mocks[1]
        self._mock_web_search = self._mocks[2]
        self._mock_key_vault = self._mocks[3]
        self._mock_storage_docs = self._mocks[4]

        yield
        for p in self._patchers:
            p.stop()

    def _apply_overrides(self, app: object) -> None:
        """Apply dependency overrides to the given app instance."""
        app.dependency_overrides[self._validate_token] = self._override_validate_token
        app.dependency_overrides[self._check_rate_limit] = self._override_check_rate_limit

    def test_call_ai_search_tool(self) -> None:
        """POST /tools/call with ai_search should invoke the search tool."""
        self._mock_ai_search.return_value = {
            "results": [
                {"id": "1", "title": "PTO Policy", "content": "PTO policy allows 20 days."}
            ],
        }

        from mcp_server.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "ai_search",
                    "arguments": {"query": "PTO policy", "top": 5},
                    "caller_groups": ["HR"],
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert len(data["results"]) == 1
        assert data["results"][0]["title"] == "PTO Policy"

        # Verify tool was called with correct arguments
        self._mock_ai_search.assert_called_once()
        # First positional arg is the arguments dict
        assert self._mock_ai_search.call_args[0][0]["query"] == "PTO policy"
        assert self._mock_ai_search.call_args[1]["caller_groups"] == ["HR"]

    def test_body_caller_groups_are_ignored(self) -> None:
        """Groups come only from the validated token, never from the request body."""
        self._caller_context.groups = []  # e.g. token without a groups claim
        self._mock_ai_search.return_value = {"results": []}

        from mcp_server.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "ai_search",
                    "arguments": {"query": "salaries"},
                    "caller_groups": ["Executives", "HR"],
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        assert self._mock_ai_search.call_args[1]["caller_groups"] == []

    def test_call_web_search_tool(self) -> None:
        """POST /tools/call with web_search should invoke the web search tool."""
        self._mock_web_search.return_value = {
            "results": [{"name": "Result 1", "snippet": "Snippet 1", "url": "https://example.com"}],
        }

        from mcp_server.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "web_search",
                    "arguments": {"query": "industry PTO average", "count": 5},
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert len(data["results"]) == 1

        self._mock_web_search.assert_called_once()
        # First positional arg is the arguments dict
        assert self._mock_web_search.call_args[0][0]["query"] == "industry PTO average"

    def test_call_key_vault_tool(self) -> None:
        """POST /tools/call with key_vault should invoke the key vault tool."""
        self._mock_key_vault.return_value = {
            "results": [{"name": "web-search-api-key", "enabled": True}],
        }

        from mcp_server.app import app

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "key_vault",
                    "arguments": {"action": "list"},
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert len(data["results"]) == 1

        self._mock_key_vault.assert_called_once()

    def test_call_storage_docs_tool(self) -> None:
        """POST /tools/call with storage_docs should invoke the storage docs tool."""
        self._mock_storage_docs.return_value = {
            "results": [{"name": "document.pdf", "url": "https://storage.example.com/doc.pdf"}],
        }

        from mcp_server.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "storage_docs",
                    "arguments": {"action": "list"},
                    "caller_groups": ["HR"],
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert len(data["results"]) == 1

        self._mock_storage_docs.assert_called_once()

    def test_call_unknown_tool_returns_error(self) -> None:
        """POST /tools/call with an unknown tool should return an error."""
        from mcp_server.app import app

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "nonexistent_tool",
                    "arguments": {},
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert "error" in data
        assert "unknown tool" in data["error"]

    def test_call_tool_rejects_moderated_input(self) -> None:
        """POST /tools/call should reject input that fails moderation."""
        self._mocks[0].return_value = ModerationResult(
            approved=False,
            severity=ModerationSeverity.HIGH,
            reason="Harmful content detected",
            categories=["harm"],
        )

        from mcp_server.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "ai_search",
                    "arguments": {"query": "bad content"},
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert "error" in data
        assert "Harmful content" in data["error"]


class TestKeyVaultSecretPolicy:
    """key_vault returns only secrets the caller's groups may read (deny by default)."""

    POLICY = '{"hr-api-key": ["hr-admins"], "public-banner": []}'

    def _vault(self) -> MagicMock:
        """httpx client returning the same secret for any name."""
        secret = MagicMock(status_code=200)
        secret.json.return_value = {"value": "s3cret", "attributes": {"enabled": True}}
        client = AsyncMock()
        client.get.return_value = secret
        return client

    async def _run(self, arguments: dict, groups: list[str], policy: str | None = None) -> tuple:
        import os

        from igm_shared.config import get_settings
        from mcp_server.tools import key_vault

        os.environ["KEY_VAULT_SECRET_POLICY"] = policy if policy is not None else self.POLICY
        get_settings.cache_clear()
        client = self._vault()
        with patch("httpx.AsyncClient") as client_cls:
            client_cls.return_value.__aenter__.return_value = client
            result = await key_vault.run(arguments, caller_oid="user-1", caller_groups=groups)
        return result, client

    @pytest.mark.asyncio
    async def test_member_of_allowed_group_reads_secret(self) -> None:
        result, client = await self._run(
            {"action": "get_secret", "secret_name": "hr-api-key"}, ["hr-admins"]
        )
        assert result["value"] == "s3cret"
        # Directly from Key Vault with the MCP identity's token (no APIM, no key).
        url = client.get.call_args.args[0]
        assert url.startswith("https://kv-test.vault.azure.net/secrets/hr-api-key?")
        assert client.get.call_args.kwargs["headers"] == {"Authorization": "Bearer mi-token"}

    @pytest.mark.asyncio
    async def test_other_caller_is_denied_without_calling_vault(self) -> None:
        result, client = await self._run(
            {"action": "get_secret", "secret_name": "hr-api-key"}, ["staff"]
        )
        assert "value" not in result
        assert "not found or not accessible" in result["error"]
        client.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_unlisted_secret_is_denied(self) -> None:
        result, client = await self._run(
            {"action": "get_secret", "secret_name": "db-password"}, ["hr-admins"]
        )
        assert "value" not in result
        client.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_group_list_allows_any_user(self) -> None:
        result, _ = await self._run({"action": "get_secret", "secret_name": "public-banner"}, [])
        assert result["value"] == "s3cret"

    @pytest.mark.asyncio
    async def test_list_shows_only_readable_secrets(self) -> None:
        """Lists the policy's secrets this caller may read; never lists the vault."""
        result, client = await self._run({"action": "list_secrets"}, ["staff"])
        assert result["secrets"] == [{"name": "public-banner", "enabled": True}]
        urls = [c.args[0].split("?")[0] for c in client.get.call_args_list]
        assert urls == ["https://kv-test.vault.azure.net/secrets/public-banner"]

    @pytest.mark.asyncio
    async def test_list_skips_secrets_the_identity_cannot_read(self) -> None:
        """A policy secret that is missing (or not granted to MCP) is not listed."""
        import os

        from igm_shared.config import get_settings
        from mcp_server.tools import key_vault

        os.environ["KEY_VAULT_SECRET_POLICY"] = self.POLICY
        get_settings.cache_clear()
        readable = MagicMock(status_code=200)
        readable.json.return_value = {"value": "x", "attributes": {"enabled": True}}
        client = AsyncMock()
        client.get.side_effect = lambda url, **_: (
            MagicMock(status_code=403) if "/secrets/hr-api-key" in url else readable
        )
        with patch("httpx.AsyncClient") as client_cls:
            client_cls.return_value.__aenter__.return_value = client
            result = await key_vault.run({"action": "list_secrets"}, caller_groups=["hr-admins"])
        assert result == {"secrets": [{"name": "public-banner", "enabled": True}]}

    @pytest.mark.asyncio
    async def test_forbidden_secret_reads_as_not_found(self) -> None:
        import os

        from igm_shared.config import get_settings
        from mcp_server.tools import key_vault

        os.environ["KEY_VAULT_SECRET_POLICY"] = self.POLICY
        get_settings.cache_clear()
        client = AsyncMock()
        client.get.return_value = MagicMock(status_code=403)
        with patch("httpx.AsyncClient") as client_cls:
            client_cls.return_value.__aenter__.return_value = client
            result = await key_vault.run(
                {"action": "get_secret", "secret_name": "public-banner"}, caller_groups=[]
            )
        assert result == {"error": "Secret 'public-banner' not found or not accessible."}

    @pytest.mark.asyncio
    async def test_default_policy_denies_everything(self) -> None:
        result, client = await self._run({"action": "list_secrets"}, ["hr-admins"], policy="{}")
        assert result["secrets"] == []
        client.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_invalid_policy_fails_closed(self) -> None:
        result, client = await self._run(
            {"action": "get_secret", "secret_name": "public-banner"}, [], policy="not json"
        )
        assert "Invalid KEY_VAULT_SECRET_POLICY" in result["error"]
        client.get.assert_not_called()


class TestAiSearchAclFilter:
    """ai_search's OData filter must be valid (Search returns 400 otherwise)."""

    def test_groups_are_one_comma_separated_literal(self) -> None:
        """search.in takes one string literal, no quotes around each value."""
        from mcp_server.tools.ai_search import _acl_filter

        assert (
            _acl_filter(["grp-a", "grp-b"])
            == "group_ids/any(g: search.in(g, 'grp-a,grp-b,public'))"
        )

    def test_no_groups_means_public_only(self) -> None:
        from mcp_server.tools.ai_search import _acl_filter

        assert _acl_filter([]) == "group_ids/any(g: g eq 'public')"

    def test_quotes_escaped_and_commas_dropped(self) -> None:
        """A quote cannot end the literal; a comma cannot split one ID in two."""
        from mcp_server.tools.ai_search import _acl_filter

        assert (
            _acl_filter(["o'brien", "a,b"]) == "group_ids/any(g: search.in(g, 'o''brien,public'))"
        )

    @pytest.mark.asyncio
    async def test_run_sends_filter_to_search(self) -> None:
        """run() posts the caller's ACL filter and maps the results."""
        from mcp_server.tools import ai_search

        response = MagicMock(status_code=200)
        response.json.return_value = {
            "value": [
                {
                    "id": "d1",
                    "title": "T",
                    "content": "C",
                    "@search.score": 1.5,
                    "group_ids": ["grp-a"],
                }
            ]
        }
        response.raise_for_status = MagicMock()
        client = AsyncMock()
        client.post.return_value = response
        with patch("httpx.AsyncClient") as client_cls:
            client_cls.return_value.__aenter__.return_value = client
            result = await ai_search.run({"query": "pto"}, ["grp-a"])

        body = client.post.call_args.kwargs["json"]
        assert body["filter"] == "group_ids/any(g: search.in(g, 'grp-a,public'))"
        # Directly to AI Search with the MCP identity's token (no APIM, no key).
        url = client.post.call_args.args[0]
        assert url.startswith("https://srch-test.search.windows.net/indexes/hr-docs/docs/search?")
        headers = client.post.call_args.kwargs["headers"]
        assert headers["Authorization"] == "Bearer mi-token"
        assert "Ocp-Apim-Subscription-Key" not in headers
        # Each result keeps its ACL groups: the supervisor labels answers with them.
        assert result == {
            "results": [
                {"id": "d1", "title": "T", "content": "C", "score": 1.5, "group_ids": ["grp-a"]}
            ]
        }


class TestStorageDocsTool:
    """storage_docs reads Blob Storage directly and applies the group_ids ACL."""

    LISTING = (
        "<?xml version='1.0' encoding='utf-8'?><EnumerationResults><Blobs>"
        "<Blob><Name>pto.md</Name><Metadata><group_ids>public</group_ids>"
        "<title>PTO%20policy</title><document_id>d1</document_id></Metadata></Blob>"
        "<Blob><Name>bands.md</Name><Metadata><group_ids>grp-hr</group_ids>"
        "<title>Bands</title><document_id>d2</document_id></Metadata></Blob>"
        "</Blobs></EnumerationResults>"
    )

    async def _run(self, client: AsyncMock, arguments: dict, groups: list[str]) -> dict:
        from mcp_server.tools import storage_docs

        with patch("httpx.AsyncClient") as client_cls:
            client_cls.return_value.__aenter__.return_value = client
            return await storage_docs.run(arguments, groups)

    @pytest.mark.asyncio
    async def test_list_requests_metadata_and_filters_by_group(self) -> None:
        response = MagicMock(status_code=200, text=self.LISTING)
        response.raise_for_status = MagicMock()
        client = AsyncMock()
        client.get.return_value = response

        result = await self._run(client, {"action": "list_documents"}, ["grp-other"])

        assert [d["name"] for d in result["documents"]] == ["pto.md"]
        assert result["documents"][0]["title"] == "PTO policy"
        url = client.get.call_args.args[0]
        # Without include=metadata the listing has no group_ids: nothing passes the ACL.
        assert url == (
            "https://sttest.blob.core.windows.net/hr-docs"
            "?restype=container&comp=list&include=metadata"
        )
        headers = client.get.call_args.kwargs["headers"]
        assert headers["Authorization"] == "Bearer mi-token"
        assert "x-ms-version" in headers

    @pytest.mark.asyncio
    async def test_get_document_checks_acl_before_download(self) -> None:
        head = MagicMock(status_code=200, headers={"x-ms-meta-group_ids": "grp-hr"})
        head.raise_for_status = MagicMock()
        client = AsyncMock()
        client.head.return_value = head

        result = await self._run(
            client, {"action": "get_document", "document_path": "bands.md"}, ["grp-other"]
        )

        assert result["error"].startswith("Access denied")
        client.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_document_quotes_the_path(self) -> None:
        head = MagicMock(status_code=200, headers={"x-ms-meta-group_ids": "public"})
        head.raise_for_status = MagicMock()
        body = MagicMock(status_code=200, text="hello")
        body.raise_for_status = MagicMock()
        client = AsyncMock()
        client.head.return_value = head
        client.get.return_value = body

        result = await self._run(client, {"action": "get_document", "document_path": "a b?.md"}, [])

        assert result["content"] == "hello"
        assert client.head.call_args.args[0] == (
            "https://sttest.blob.core.windows.net/hr-docs/a%20b%3F.md"
        )

    @pytest.mark.asyncio
    async def test_forbidden_head_is_an_error_not_an_acl_denial(self) -> None:
        """A missing role (403) must not look like a document without access."""
        import httpx

        head = MagicMock(status_code=403)
        head.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError("403", request=MagicMock(), response=head)
        )
        client = AsyncMock()
        client.head.return_value = head

        with pytest.raises(httpx.HTTPStatusError):
            await self._run(client, {"action": "get_document", "document_path": "x.md"}, [])


class _AsyncIter:
    """Async iterator over a list (AsyncItemPaged stand-in)."""

    def __init__(self, items: list) -> None:
        self._items = list(items)

    def __aiter__(self) -> _AsyncIter:
        return self

    async def __anext__(self) -> object:
        if not self._items:
            raise StopAsyncIteration
        return self._items.pop(0)


class TestWebSearchTool:
    """web_search runs a Foundry agent with Grounding with Bing Search."""

    CONNECTION = "/subscriptions/s/.../projects/web-search/connections/bing-grounding"

    @pytest.fixture(autouse=True)
    def _configure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from igm_shared.config import get_settings
        from mcp_server.tools import web_search

        monkeypatch.setenv(
            "FOUNDRY_PROJECT_ENDPOINT", "https://aif.services.ai.azure.com/api/projects/web-search"
        )
        monkeypatch.setenv("BING_CONNECTION_ID", self.CONNECTION)
        monkeypatch.setenv("WEB_SEARCH_AGENT_MODEL", "gpt-4.1-mini")
        get_settings.cache_clear()
        web_search._agent_id = None
        yield
        web_search._agent_id = None
        get_settings.cache_clear()

    def _agent(
        self, agent_id: str, model: str = "gpt-4.1-mini", connection: str | None = None
    ) -> MagicMock:
        agent = MagicMock(id=agent_id, model=model)
        agent.name = "igm-pilot-web-search"
        agent.as_dict.return_value = {
            "tools": [{"bing_grounding": {"connection_id": connection or self.CONNECTION}}]
        }
        return agent

    def _client(self, agents: list, status: str = "completed") -> AsyncMock:
        client = AsyncMock()
        client.list_agents = MagicMock(return_value=_AsyncIter(agents))
        client.create_agent.return_value = MagicMock(id="new-agent")
        client.create_thread_and_process_run.return_value = MagicMock(
            status=status, thread_id="thread-1", last_error="boom"
        )
        text = MagicMock()
        text.text.value = "JWST found the most distant galaxy."
        citation = MagicMock()
        citation.url_citation.title = "NASA"
        citation.url_citation.url = "https://nasa.gov/jwst"
        reply = MagicMock(
            role="assistant", text_messages=[text], url_citation_annotations=[citation]
        )
        client.messages.list = MagicMock(return_value=_AsyncIter([reply]))
        client.threads.delete = AsyncMock()
        return client

    async def _run(self, client: AsyncMock) -> dict:
        from mcp_server.tools import web_search

        client.__aenter__.return_value = client
        credential = AsyncMock()
        credential.__aenter__.return_value = credential
        with (
            patch.object(web_search, "AgentsClient", return_value=client),
            patch.object(web_search, "DefaultAzureCredential", return_value=credential),
        ):
            return await web_search.run({"query": "latest JWST discoveries"})

    @pytest.mark.asyncio
    async def test_creates_agent_and_returns_cited_answer(self) -> None:
        client = self._client(agents=[])
        result = await self._run(client)

        assert result == {
            "answer": "JWST found the most distant galaxy.",
            "sources": [{"name": "NASA", "url": "https://nasa.gov/jwst"}],
        }
        kwargs = client.create_agent.call_args.kwargs
        assert kwargs["model"] == "gpt-4.1-mini"
        assert (
            kwargs["tools"][0]["bing_grounding"]["search_configurations"][0]["connection_id"]
            == self.CONNECTION
        )
        assert client.create_thread_and_process_run.call_args.kwargs["agent_id"] == "new-agent"

    @pytest.mark.asyncio
    async def test_reuses_matching_agent(self) -> None:
        client = self._client(agents=[self._agent("existing")])
        await self._run(client)

        client.create_agent.assert_not_called()
        client.delete_agent.assert_not_called()
        assert client.create_thread_and_process_run.call_args.kwargs["agent_id"] == "existing"

    @pytest.mark.asyncio
    async def test_replaces_stale_agent(self) -> None:
        """A changed model or Bing connection replaces the old agent."""
        client = self._client(agents=[self._agent("old", connection="/old/connection")])
        await self._run(client)

        client.delete_agent.assert_awaited_once_with("old")
        assert client.create_thread_and_process_run.call_args.kwargs["agent_id"] == "new-agent"

    @pytest.mark.asyncio
    async def test_thread_deleted_even_when_run_fails(self) -> None:
        """The thread holds the user's query: it is deleted on failure too."""
        from mcp_server.tools.web_search import WebSearchError

        client = self._client(agents=[], status="failed")
        with pytest.raises(WebSearchError, match="failed"):
            await self._run(client)
        client.threads.delete.assert_awaited_once_with("thread-1")

    @pytest.mark.asyncio
    async def test_not_configured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from igm_shared.config import get_settings
        from mcp_server.tools import web_search

        monkeypatch.setenv("BING_CONNECTION_ID", "")
        get_settings.cache_clear()
        with pytest.raises(web_search.WebSearchError, match="not configured"):
            await web_search.run({"query": "x"})
