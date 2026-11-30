"""Configuration-only diagnostics: no secret values, requests or library writes."""

from urllib.parse import urlsplit

from .security.urls import validate_public_url


def configuration_report(settings):
    required = {"LLM_MODEL": settings.llm_model, "LLM_API_KEY": settings.llm_api_key,
                "SEARCH_API_KEY": settings.search_api_key}
    missing = [name for name, value in required.items() if not value.strip()]
    invalid = []
    try:
        base = settings.llm_base_url
        if "?" in base or "#" in base or urlsplit(validate_public_url(base)).scheme != "https":
            raise ValueError("Invalid model endpoint")
    except ValueError:
        invalid.append("LLM_BASE_URL")
    return {
        "mode": settings.mode, "configuration_complete": not missing and not invalid,
        "missing": missing, "invalid": invalid,
        "network_checked": False, "model_compatibility_checked": False,
        "message": "Configuration presence only; real network and model execution must be verified separately.",
    }
