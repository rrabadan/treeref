import importlib

import pytest

from service import config


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
              "OPENROUTER_API_KEY", "VERTEXAI_PROJECT", "VERTEXAI_LOCATION", "OLLAMA_API_BASE"):
        monkeypatch.delenv(k, raising=False)


def test_subscription_model_needs_claude_cli(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/claude")
    config.require_credentials("claude-code/haiku")           # no API key needed
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(config.ModelConfigError, match="claude.*not found"):
        config.require_credentials("claude-code/haiku")


@pytest.mark.parametrize("model,var", [
    ("gemini/gemini-2.5-flash", "GEMINI_API_KEY"),
    ("anthropic/claude-haiku-5-5", "ANTHROPIC_API_KEY"),
    ("gpt-5-mini", "OPENAI_API_KEY"),
    ("openrouter/google/gemini-2.5-flash", "OPENROUTER_API_KEY"),
])
def test_api_models_fail_before_spending_when_key_missing_and_pass_with_key(monkeypatch, model, var):
    with pytest.raises(config.ModelConfigError, match=var):
        config.require_credentials(model)
    monkeypatch.setenv(var, "dummy")
    config.require_credentials(model)


def test_gemini_accepts_either_google_or_gemini_key(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "dummy")
    config.require_credentials("gemini/gemini-2.5-flash")


def test_dotenv_is_loaded_but_never_overrides(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("HEP_TEST_FROM_DOTENV=file\nHEP_TEST_ALREADY=file\n")
    monkeypatch.setenv("HEP_TEST_ALREADY", "shell")
    monkeypatch.delenv("HEP_TEST_FROM_DOTENV", raising=False)
    from dotenv import load_dotenv
    load_dotenv(env, override=False)
    import os
    assert os.environ["HEP_TEST_FROM_DOTENV"] == "file" and os.environ["HEP_TEST_ALREADY"] == "shell"
    monkeypatch.delenv("HEP_TEST_FROM_DOTENV")


def test_index_model_env_override(monkeypatch):
    monkeypatch.setenv("HEP_INDEX_MODEL", "gemini/gemini-2.5-flash")
    try:
        assert importlib.reload(config).INDEX_MODEL == "gemini/gemini-2.5-flash"
    finally:
        monkeypatch.delenv("HEP_INDEX_MODEL")
        importlib.reload(config)


def test_indexed_with_never_triggers_reindex():
    from service.ingest import _stable
    a = {"sha256": "x", "kind": "paper", "indexed_with": "claude-code/haiku"}
    b = {"sha256": "x", "kind": "paper", "indexed_with": "gemini/gemini-2.5-flash"}
    assert _stable(a) == _stable(b)
