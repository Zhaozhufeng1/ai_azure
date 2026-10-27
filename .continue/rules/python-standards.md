---
globs: backend/**/*.py
---

Use Python 3.11+ type hints (from __future__ import annotations). Use async/await throughout. Use pydantic for data models. Use httpx for HTTP calls. Use OpenTelemetry for tracing. Use azure-identity for managed identity auth. All FastAPI apps should use the shared agent_app factory.