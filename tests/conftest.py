import pytest

PROVIDER_KEYS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
                 "OPENROUTER_API_KEY", "OLLAMA_API_BASE", "VERTEXAI_PROJECT", "VERTEXAI_LOCATION")


@pytest.fixture(autouse=True)
def no_provider_keys(monkeypatch, request):
    """A developer's real .env must not leak credentials into the credential tests."""
    for var in PROVIDER_KEYS:
        monkeypatch.delenv(var, raising=False)
    if "dotenv" in request.node.name:   # that test exercises load_dotenv itself
        return
    # LiteLLM re-reads the nearest .env on every secret lookup; hide it for these tests
    import dotenv
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)
    monkeypatch.setattr(dotenv, "find_dotenv", lambda *a, **k: "")
