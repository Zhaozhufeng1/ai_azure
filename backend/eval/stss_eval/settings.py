"""Eval runner settings (environment; `make eval-*` fills them from terraform outputs)."""

from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(Exception):
    """A setting the command needs is missing or malformed."""


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


@dataclass(frozen=True)
class EvalSettings:
    # Phoenix: base URL, a system API key (make phoenix-ingest-key prints one)
    # and the agents' project.
    phoenix_url: str
    phoenix_api_key: str
    project: str
    # The deployed supervisor through APIM (as the chatbot calls it), and the
    # token scope: the operator's own user token (az login).
    agent_api_url: str
    agent_scope: str
    # LLM judge: Azure OpenAI through APIM /openai (Agent app role), on the
    # eval platform's own deployment (terraform output aoai_eval_deployment),
    # never the agents'.
    apim_base_url: str
    judge_deployment: str
    aoai_api_version: str
    # Eval summaries for the stakeholder workbook (App Insights).
    app_insights_connection_string: str

    @classmethod
    def from_env(cls) -> EvalSettings:
        apim = _env("APIM_BASE_URL").rstrip("/")
        return cls(
            phoenix_url=_env("PHOENIX_URL").rstrip("/"),
            phoenix_api_key=_env("PHOENIX_API_KEY"),
            project=_env("PHOENIX_PROJECT_NAME", "stss-agents"),
            agent_api_url=_env("AGENT_API_URL", f"{apim}/supervisor" if apim else "").rstrip("/"),
            agent_scope=_env("AGENT_API_SCOPE", "api://stss-pilot-agents/.default"),
            apim_base_url=apim,
            judge_deployment=_env("JUDGE_DEPLOYMENT", "gpt-5-mini-eval"),
            aoai_api_version=_env("AOAI_API_VERSION", "2024-06-01"),
            app_insights_connection_string=_env("APP_INSIGHTS_CONNECTION_STRING"),
        )

    def require(self, *names: str) -> None:
        """Fail early, naming the missing settings."""
        missing = [n for n in names if not getattr(self, n)]
        if missing:
            env = {
                "phoenix_url": "PHOENIX_URL",
                "phoenix_api_key": "PHOENIX_API_KEY",
                "agent_api_url": "AGENT_API_URL (or APIM_BASE_URL)",
                "apim_base_url": "APIM_BASE_URL",
                "app_insights_connection_string": "APP_INSIGHTS_CONNECTION_STRING",
            }
            raise ConfigError("Not set: " + ", ".join(env.get(n, n) for n in missing))
