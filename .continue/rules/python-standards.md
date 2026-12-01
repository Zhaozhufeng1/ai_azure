---
globs: backend/**/*.py
---

Use Python 3.11+ type hints (from __future__ import annotations). Use async/await in the services (agents, MCP server). Use pydantic for data models. Use httpx for HTTP calls. Use OpenTelemetry for tracing. Read settings from stss_shared.config.get_settings() (environment variables). Get tokens for the app's own identity from stss_shared.azure_auth (one shared DefaultAzureCredential per process: azure_token, credential, async_credential); never create a credential per module or call, and never use keys. The supervisor and the specialists are built with the shared stss_shared.agent_app.create_agent_app factory; the MCP server (backend/mcp_server/app.py) is its own FastAPI app. Agents get their work from Service Bus (the supervisor's POST /a2a/tasks answers 202 and its inbox worker answers from supervisor-inbox), and their outbound calls go through APIM.
