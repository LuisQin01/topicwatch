import json

import pytest

from topicwatch import cli
from topicwatch.config import Settings


def test_doctor_reports_missing_fields_without_creating_library(tmp_path, monkeypatch, capsys):
    settings = Settings(data_dir=tmp_path / "unused", llm_model="", llm_api_key="", search_api_key="")
    monkeypatch.setattr(Settings, "from_env", lambda: settings)
    assert cli.main(["doctor"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["missing"] == ["LLM_MODEL", "LLM_API_KEY", "SEARCH_API_KEY"]
    assert report["network_checked"] is False
    assert report["configuration_complete"] is False
    assert not settings.data_dir.exists()


@pytest.mark.parametrize("base_url", ["http://127.0.0.1/private", "https://example.org/v1?key=synthetic-secret",
                                     "https://user:synthetic-secret@example.org/v1", ""])
def test_doctor_rejects_invalid_endpoint_without_echoing_values(tmp_path, monkeypatch, capsys, base_url):
    settings = Settings(data_dir=tmp_path / "unused", llm_base_url=base_url,
                        llm_model="test", llm_api_key="synthetic-secret", search_api_key="synthetic-search-secret")
    monkeypatch.setattr(Settings, "from_env", lambda: settings)
    assert cli.main(["doctor"]) == 2
    output = capsys.readouterr().out
    assert "synthetic-secret" not in output
    assert "synthetic-search-secret" not in output
    assert json.loads(output)["invalid"] == ["LLM_BASE_URL"]


def test_doctor_complete_configuration_is_not_claimed_as_live_success(tmp_path, monkeypatch, capsys):
    settings = Settings(data_dir=tmp_path / "unused", llm_model="test",
                        llm_api_key="synthetic-secret", search_api_key="synthetic-search-secret")
    monkeypatch.setattr(Settings, "from_env", lambda: settings)
    assert cli.main(["doctor"]) == 0
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["configuration_complete"] is True
    assert report["network_checked"] is report["model_compatibility_checked"] is False
    assert "synthetic-secret" not in output
    assert "synthetic-search-secret" not in output
    assert not settings.data_dir.exists()
