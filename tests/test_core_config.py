from topicwatch.config import Settings


def test_env_file_is_project_root_only_and_environment_wins(tmp_path, monkeypatch):
    from topicwatch import config

    project = tmp_path / "project"
    project.mkdir()
    child = project / "untrusted"
    child.mkdir()
    (project / ".env").write_text("TOPICWATCH_MODE=fixture\nLLM_MODEL=synthetic-root\n")
    (child / ".env").write_text("TOPICWATCH_MODE=live\nLLM_MODEL=untrusted-child\n")
    monkeypatch.setattr(config, "PROJECT_ROOT", project, raising=False)
    monkeypatch.chdir(child)
    monkeypatch.delenv("TOPICWATCH_MODE", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    settings = Settings.from_env()
    assert settings.mode == "fixture"
    assert settings.llm_model == "synthetic-root"
    monkeypatch.setenv("LLM_MODEL", "synthetic-env")
    assert Settings.from_env().llm_model == "synthetic-env"
