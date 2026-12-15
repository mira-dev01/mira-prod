"""OpenRouter is used for EMBEDDINGS ONLY. No chat or completion request may ever reach it.

Three layers, so a future change fails here whichever way it sneaks a chat call in:
  1. source scan   -- the code that may talk to OpenRouter at all is a short allow-list;
  2. wire guard    -- every real SDK call below is intercepted at the HTTP layer, and any request to
                      openrouter.ai that is not an embeddings request fails the test;
  3. config        -- the settings that made a chat route possible no longer exist.
"""

import json
import re
from pathlib import Path

import httpx
import pytest

from app import main as main_mod
from app.config import settings
from app.integrations import llm_clients
from app.services import (
    call_classification_service as classification,
    call_summary_service as summary,
    embedding_service,
    property_normalizer,
    usage_meter,
)
from app.voice import pipeline

APP = Path(__file__).resolve().parents[1] / "app"

# The only files allowed to know openrouter.ai exists. Each is embeddings, a free key/credit lookup,
# or the client factory itself (see the wire guard for what actually goes over the wire).
OPENROUTER_URL_ALLOWED = {"config.py", "integrations/llm_clients.py", "integrations/billing_clients.py", "observability/probes.py", "observability/http_hook.py"}
OPENROUTER_CLIENT_ALLOWED = {"integrations/llm_clients.py", "services/embedding_service.py"}
EMBEDDINGS_CREATE_ALLOWED = {"services/embedding_service.py"}


def _app_sources() -> dict[str, str]:
    return {str(path.relative_to(APP)): path.read_text() for path in APP.rglob("*.py")}


# ---- 1. source scan -----------------------------------------------------------


def test_only_the_embedding_service_uses_the_openrouter_client():
    users = {name for name, text in _app_sources().items() if "openrouter_client" in text}
    assert users <= OPENROUTER_CLIENT_ALLOWED, f"unexpected OpenRouter client use in {sorted(users - OPENROUTER_CLIENT_ALLOWED)}"


def test_only_known_files_mention_the_openrouter_url():
    users = {name for name, text in _app_sources().items() if "openrouter.ai" in text}
    assert users <= OPENROUTER_URL_ALLOWED, f"unexpected openrouter.ai reference in {sorted(users - OPENROUTER_URL_ALLOWED)}"


def test_embeddings_are_requested_in_one_place_and_never_through_chat():
    sources = _app_sources()
    creators = {name for name, text in sources.items() if re.search(r"\.embeddings\.create\(", text)}
    assert creators == EMBEDDINGS_CREATE_ALLOWED
    embedding_code = sources["services/embedding_service.py"]
    for forbidden in ("chat.completions", "messages.create", "OpenAILLMService"):
        assert forbidden not in embedding_code


def test_nothing_builds_an_openai_compatible_chat_service_for_openrouter():
    for name, text in _app_sources().items():
        assert not re.search(r"base_url\s*=\s*[\"'][^\"']*openrouter", text), name
        assert not re.search(r"(?<![A-Za-z])OpenAILLMService", text), name
        assert "_build_openrouter_llm" not in text and "_call_openrouter" not in text, name


# ---- 3. config ---------------------------------------------------------------


def test_the_settings_that_allowed_a_chat_route_are_gone():
    for name in ("llm_provider", "openrouter_model", "anthropic_api_key", "anthropic_model"):
        assert name not in type(settings).model_fields, name
    assert type(settings).model_fields["embedding_provider"].default == "openrouter"
    assert settings.embedding_model == "openai/text-embedding-3-small"


# ---- 2. wire guard -----------------------------------------------------------


@pytest.fixture
def wire(monkeypatch):
    """Intercepts every httpx request. OpenRouter: an embeddings request gets a valid reply, anything else
    fails the test. Groq: every request is answered 429, which drives each fallback path as hard as possible."""
    seen: list[tuple[str, str, str, dict]] = []

    async def fake_send(self, request, **kwargs):
        host, path = request.url.host, request.url.path
        body = json.loads(request.content) if request.content else {}
        seen.append((host, request.method, path, body))
        if host.endswith("openrouter.ai"):
            assert path.endswith("/embeddings"), f"a non-embeddings request reached OpenRouter: {request.method} {path}"
            payload = {
                "object": "list",
                "model": body.get("model"),
                "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3]}],
                "usage": {"prompt_tokens": 3, "total_tokens": 3},
            }
            return httpx.Response(200, json=payload, request=request)
        return httpx.Response(429, json={"error": {"message": "rate limited"}}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    monkeypatch.setattr(usage_meter, "record_usage_detached", lambda *a, **k: None)
    monkeypatch.setattr(settings, "groq_api_key", "gsk_test")
    monkeypatch.setattr(settings, "post_call_groq_api_key", None)
    monkeypatch.setattr(settings, "openrouter_api_key", "or_test")
    monkeypatch.setattr(settings, "groq_models", ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"])
    monkeypatch.setattr(main_mod, "llm_health", {})
    return seen


def _openrouter(seen):
    return [(method, path, body) for host, method, path, body in seen if host.endswith("openrouter.ai")]


_TRANSCRIPT = "user: hi I want to book a villa in Goa for 3 nights\nassistant: sure, which dates?\nuser: next friday"


async def test_when_every_groq_model_fails_nothing_falls_back_to_openrouter(wire):
    classified = await classification.classify_call(_TRANSCRIPT, 120)
    summarised = await summary.summarize_call(_TRANSCRIPT, 120)
    normalised = await property_normalizer.normalize_property_name_llm_fallback("villa")

    assert classified.classification_failed is True
    assert summarised == summary._FAILED_SUMMARY
    assert normalised is None
    assert any(host == "api.groq.com" for host, *_ in wire), "the Groq requests never happened: the test proves nothing"
    assert _openrouter(wire) == []


async def test_the_voice_llm_never_builds_an_openrouter_service_even_with_groq_down(wire, monkeypatch):
    monkeypatch.setattr(
        main_mod,
        "llm_health",
        {m: {"ok": False, "latency_s": None, "checked_at": "x", "error": "429"} for m in settings.groq_models},
    )
    llm = pipeline._build_llm()
    assert "openrouter" not in str(getattr(llm, "_client", None) and llm._client.base_url)
    assert llm._settings.model in settings.groq_models
    assert _openrouter(wire) == []


async def test_the_health_ping_only_asks_openrouter_for_embeddings(wire):
    await main_mod._ping_llm_routes()

    assert [path.rsplit("/", 1)[-1] for _, path, _ in _openrouter(wire)] == ["embeddings"]
    assert main_mod.llm_health["openrouter/embedding"]["ok"] is True
    assert not any(key.startswith("openrouter/") and key != "openrouter/embedding" for key in main_mod.llm_health)


async def test_the_wire_guard_itself_catches_a_chat_request(wire):
    """Proof the guard is not vacuous: a chat completion sent through the OpenRouter client fails here."""
    import openai

    client = llm_clients.openrouter_client()
    with pytest.raises((AssertionError, openai.APIConnectionError)) as caught:
        await client.chat.completions.create(model="x", messages=[{"role": "user", "content": "hi"}])
    assert "non-embeddings request reached OpenRouter" in str(caught.value) or "non-embeddings request" in str(caught.value.__cause__)
    assert _openrouter(wire) and _openrouter(wire)[0][1].endswith("/chat/completions")


async def test_embeddings_do_go_to_openrouter_with_the_configured_model(wire, monkeypatch):
    monkeypatch.setattr(settings, "embedding_model", "openai/text-embedding-3-large")
    monkeypatch.setattr(embedding_service.redis_client, "cache_get_json", _no_cache)
    monkeypatch.setattr(embedding_service.redis_client, "cache_set_json", _no_cache, raising=False)

    vector = await embedding_service.get_embedding("is there parking")
    probe = await embedding_service.probe()

    assert vector == [0.1, 0.2, 0.3] and probe["ok"] is True
    requests = _openrouter(wire)
    assert len(requests) == 2 and all(path.endswith("/embeddings") for _, path, _ in requests)
    assert {body["model"] for _, _, body in requests} == {"openai/text-embedding-3-large"}


async def _no_cache(*args, **kwargs):
    return None
