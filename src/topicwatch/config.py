"""Explicit project configuration; construction never reads unrelated credentials."""

import os
from dataclasses import dataclass, field
from pathlib import Path

# Source checkout's root, deliberately independent of cwd and dotenv's upward search.
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ConfigurationError(ValueError):
    """Safe field-name-only configuration diagnostic."""


@dataclass
class Settings:
    mode: str = "live"
    host: str = "127.0.0.1"
    port: int = 8765
    data_dir: Path = field(default_factory=lambda: Path.home() / ".local/share/topicwatch")
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = ""
    llm_api_key: str = field(default="", repr=False)
    search_api_key: str = field(default="", repr=False)
    proxy_url: str = ""
    max_search_calls: int = 5
    max_candidates: int = 20
    max_read_calls: int = 12
    max_model_calls: int = 30
    max_seconds: float = 600
    max_no_progress: int = 3

    def __post_init__(self):
        self.data_dir = Path(self.data_dir).expanduser().resolve()
        if self.proxy_url:
            from .security.proxy import validate_proxy_url

            try:
                validate_proxy_url(self.proxy_url)
            except ValueError:
                raise ConfigurationError("TOPICWATCH_PROXY_URL must be http://127.0.0.1:PORT") from None
        if self.mode not in {"live", "fixture"}:
            raise ValueError("mode must be live or fixture")
        for name in (
            "max_search_calls",
            "max_candidates",
            "max_read_calls",
            "max_model_calls",
            "max_seconds",
            "max_no_progress",
        ):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")

    @classmethod
    def from_env(cls):
        from dotenv import dotenv_values

        values = {**dotenv_values(PROJECT_ROOT / ".env"), **os.environ}
        args = {}
        for field_name, env_name in {
            "mode": "TOPICWATCH_MODE",
            "data_dir": "TOPICWATCH_DATA_DIR",
            "llm_base_url": "LLM_BASE_URL",
            "llm_model": "LLM_MODEL",
            "llm_api_key": "LLM_API_KEY",
            "search_api_key": "SEARCH_API_KEY",
            "proxy_url": "TOPICWATCH_PROXY_URL",
        }.items():
            if values.get(env_name):
                args[field_name] = values[env_name]
        for name in (
            "max_search_calls",
            "max_candidates",
            "max_read_calls",
            "max_model_calls",
            "max_seconds",
            "max_no_progress",
        ):
            value = values.get("TOPICWATCH_" + name.upper())
            if value:
                args[name] = float(value) if name == "max_seconds" else int(value)
        return cls(**args)

    def validate_live(self, *, require_search=False):
        if self.mode == "live":
            fields = ("llm_base_url", "llm_model", "llm_api_key")
            if require_search:
                fields += ("search_api_key",)
            missing = [
                name
                for name in fields
                if not getattr(self, name).strip()
            ]
            if missing:
                raise ConfigurationError(
                    "Missing live configuration: " + ", ".join(name.upper() for name in missing)
                )

    def budget_limits(self):
        return {
            name: getattr(self, name)
            for name in (
                "max_search_calls",
                "max_candidates",
                "max_read_calls",
                "max_model_calls",
                "max_seconds",
                "max_no_progress",
            )
        }
