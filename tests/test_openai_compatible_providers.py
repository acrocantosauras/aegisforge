"""OpenAI-compatible providers: vector size, configurable endpoint and model."""
from __future__ import annotations

import httpx
import pytest

from aegisforge.config import Settings, get_model_provider_from_settings
from aegisforge.rag.embeddings import OpenAIEmbeddingProvider, get_embedding_provider

GEMINI = "https://generativelanguage.googleapis.com/v1beta/openai/"


def _fake_openai(monkeypatch, size: int) -> list[dict]:
    sent: list[dict] = []

    def post(url, **kwargs):
        sent.append(kwargs["json"])
        data = [{"index": i, "embedding": [0.0] * size} for i in range(len(kwargs["json"]["input"]))]
        return httpx.Response(200, json={"data": data}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    return sent


def test_requests_the_configured_dimension(monkeypatch):
    sent = _fake_openai(monkeypatch, 384)
    provider = OpenAIEmbeddingProvider(api_key="test-key", dimension=384)

    assert len(provider.embed_texts(["a"])[0]) == 384
    assert sent[0]["dimensions"] == 384


def test_older_models_are_not_sent_the_dimensions_parameter(monkeypatch):
    sent = _fake_openai(monkeypatch, 1536)
    provider = OpenAIEmbeddingProvider(api_key="test-key", model="text-embedding-ada-002", dimension=1536)

    provider.embed_texts(["a"])
    assert "dimensions" not in sent[0]


def test_wrong_vector_size_is_rejected(monkeypatch):
    _fake_openai(monkeypatch, 1536)
    provider = OpenAIEmbeddingProvider(api_key="test-key", model="text-embedding-ada-002", dimension=384)

    with pytest.raises(ValueError, match="EMBEDDING_DIMENSION is 384"):
        provider.embed_texts(["a"])


def test_gemini_embeddings_use_the_base_url_and_request_the_dimension(monkeypatch):
    urls: list[str] = []

    def post(url, **kwargs):
        urls.append(url)
        assert kwargs["json"]["dimensions"] == 384
        # Some compatible services omit "index".
        return httpx.Response(200, json={"data": [{"embedding": [0.0] * 384}]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    provider = get_embedding_provider(
        "openai", api_key="test-key", model="gemini-embedding-001", dimension=384, base_url=GEMINI
    )

    provider.embed_texts(["a"])
    assert urls == [GEMINI + "embeddings"]


def test_chat_uses_the_configured_base_url_and_model(monkeypatch):
    sent: list[tuple[str, str]] = []

    def post(url, **kwargs):
        sent.append((url, kwargs["json"]["model"]))
        body = {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}], "usage": {}}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    settings = Settings(llm_provider="openai", llm_api_key="test-key", llm_base_url=GEMINI, llm_model="gemini-3.8-flash")
    provider = get_model_provider_from_settings(settings)

    provider.generate(messages=[{"role": "user", "content": "hi"}], model="")
    provider.generate_structured(messages=[{"role": "user", "content": "hi"}], model="")
    assert sent == [(GEMINI + "chat/completions", "gemini-3.8-flash")] * 2


@pytest.mark.parametrize("field", ["llm_base_url", "embedding_base_url"])
def test_production_refuses_a_plain_http_endpoint(field):
    with pytest.raises(ValueError, match="must use https"):
        Settings(
            environment="production", debug=False, secret_key="k" * 48, rate_limit_enabled=True,
            **{field: "http://models.internal/v1"},
        )
