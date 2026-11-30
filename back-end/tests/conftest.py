"""Never deliver email to external recipients during the test suite."""
import pytest
import resend
from ai_cache import response_cache


@pytest.fixture(autouse=True)
def isolate_mail_delivery(monkeypatch):
    monkeypatch.setattr(resend.Emails, "send", lambda *args, **kwargs: {"id": "test-email"})


@pytest.fixture(autouse=True)
def isolate_ai_provider(monkeypatch):
    """Tests use the local Ollama provider whatever the developer's .env selects."""
    monkeypatch.setenv("AI_PROVIDER", "ollama")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def isolate_ai_response_cache():
    response_cache.clear()
    yield
    response_cache.clear()
