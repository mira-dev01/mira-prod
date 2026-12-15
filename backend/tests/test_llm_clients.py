"""Shared LLM clients (one per provider/profile, explicit limits, closed on shutdown) and the
controls that keep post-call LLM work from starving live calls of Groq quota."""

import asyncio
import json

import httpx
import pytest

from app.config import settings
from app.integrations import llm_clients
from app.services import call_classification_service as classification
from app.services import call_summary_service as summary


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "gsk_test")
    monkeypatch.setattr(settings, "openrouter_api_key", "or_test")


# ---- client reuse + limits -------------------------------------------------


async def test_same_provider_and_profile_reuses_one_client():
    assert llm_clients.groq_client() is llm_clients.groq_client()
    assert llm_clients.openrouter_client() is llm_clients.openrouter_client()
    assert llm_clients.openrouter_client() is llm_clients.openrouter_client(llm_clients.EMBEDDING)  # embeddings-only: that is its default


async def test_different_profiles_are_different_clients_with_their_own_limits():
    background = llm_clients.groq_client(llm_clients.BACKGROUND)
    probe = llm_clients.groq_client(llm_clients.PROBE)
    assert background is not probe
    assert background.max_retries == llm_clients.BACKGROUND.max_retries == 1
    assert probe.max_retries == 0  # a health ping must be a real measurement, no hidden retries


async def test_clients_never_use_the_sdk_default_ten_minute_timeout():
    for client in (
        llm_clients.groq_client(),
        llm_clients.openrouter_client(),
        llm_clients.openrouter_client(llm_clients.EMBEDDING),
    ):
        assert isinstance(client.timeout, httpx.Timeout)
        assert client.timeout.read is not None and client.timeout.read <= 120
        assert client.timeout.connect is not None and client.timeout.connect <= 5


async def test_a_separate_key_gets_a_separate_client():
    shared = llm_clients.groq_client()
    other = llm_clients.groq_client(api_key="gsk_other_account")
    assert shared is not other


async def test_the_sdk_class_is_resolved_at_call_time_so_test_fakes_work(monkeypatch):
    import groq

    created = []

    class _Fake:
        def __init__(self, api_key=None, **options):
            created.append(options)

    monkeypatch.setattr(groq, "AsyncGroq", _Fake)
    client = llm_clients.groq_client(llm_clients.DOCUMENT)
    assert isinstance(client, _Fake)
    assert created[0]["max_retries"] == llm_clients.DOCUMENT.max_retries


async def test_aclose_all_closes_every_client_and_forgets_them():
    client = llm_clients.groq_client()
    closed = []
    original_close = client.close

    async def _close():
        closed.append(True)
        await original_close()

    client.close = _close
    await llm_clients.aclose_all()
    assert closed == [True]
    assert llm_clients.groq_client() is not client  # a fresh one is built after shutdown


# ---- post-call quota controls ---------------------------------------------


def test_post_call_model_and_key_default_to_the_live_ones(monkeypatch):
    monkeypatch.setattr(settings, "post_call_groq_model", None)
    monkeypatch.setattr(settings, "post_call_groq_api_key", None)
    assert llm_clients.post_call_groq_model() == settings.groq_model


async def test_post_call_can_use_its_own_model_and_key(monkeypatch):
    monkeypatch.setattr(settings, "post_call_groq_model", "openai/gpt-oss-20b")
    monkeypatch.setattr(settings, "post_call_groq_api_key", "gsk_post_call_account")
    assert llm_clients.post_call_groq_model() == "openai/gpt-oss-20b"
    assert llm_clients.post_call_groq_client() is not llm_clients.groq_client()  # a different key


async def test_post_call_slot_caps_how_many_run_at_once(monkeypatch):
    monkeypatch.setattr(settings, "post_call_llm_max_concurrency", 2)
    llm_clients._post_call_slots.clear()
    running = peak = 0

    async def job():
        nonlocal running, peak
        async with llm_clients.post_call_slot():
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.02)
            running -= 1

    await asyncio.gather(*(job() for _ in range(8)))
    assert peak == 2


# ---- classification / summary behaviour -----------------------------------

_VALID_CLASSIFICATION = json.dumps({"call_type": "BOOKING_LEAD", "confidence": 0.9, "reason": "asked for dates"})
_TRANSCRIPT = "user: hi I want to book a villa in Goa for 3 nights\nassistant: sure, which dates?\nuser: next friday"


async def test_a_failed_classification_is_flagged_so_nothing_acts_on_it(monkeypatch):
    async def _boom(transcript):
        raise RuntimeError("groq 429")

    monkeypatch.setattr(classification, "_call_llm_with_fallback", _boom)
    result = await classification.classify_call(_TRANSCRIPT, 120)
    assert result.call_type == "UNKNOWN"
    assert result.classification_failed is True


async def test_a_genuine_classification_is_not_flagged(monkeypatch):
    async def _ok(transcript):
        return _VALID_CLASSIFICATION

    monkeypatch.setattr(classification, "_call_llm_with_fallback", _ok)
    result = await classification.classify_call(_TRANSCRIPT, 120)
    assert result.call_type == "BOOKING_LEAD"
    assert result.classification_failed is False


# ---- the post-call Groq model chain ------------------------------------------

_REQ = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")


def _groq_error(cls_name, code):
    import groq

    return getattr(groq, cls_name)("boom", response=httpx.Response(code, request=_REQ), body=None)


class _FakeGroq:
    """Stands in for AsyncGroq: behaviors maps model -> an exception to raise or a reply text."""

    def __init__(self, behaviors):
        self.behaviors = behaviors
        self.calls = []
        self.chat = self
        self.completions = self

    async def create(self, *, model, messages, response_format, **extra):
        from types import SimpleNamespace

        self.calls.append(model)
        outcome = self.behaviors[model]
        if isinstance(outcome, BaseException):
            raise outcome
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=outcome))],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7),
        )


@pytest.fixture
def chain(monkeypatch):
    from app import main as main_mod

    monkeypatch.setattr(settings, "groq_models", ["m1", "m2", "m3"])
    monkeypatch.setattr(settings, "post_call_groq_model", None)
    monkeypatch.setattr(settings, "groq_model", "m1")
    monkeypatch.setattr(main_mod, "llm_health", {})
    metered = []

    def _install(behaviors):
        fake = _FakeGroq(behaviors)
        monkeypatch.setattr(llm_clients, "post_call_groq_client", lambda profile=llm_clients.BACKGROUND: fake)
        monkeypatch.setattr(
            "app.services.usage_meter.record_llm_response_usage",
            lambda service, response, *, model=None, purpose: metered.append((service, model, purpose)),
        )
        return fake

    _install.metered = metered
    return _install


async def test_a_429_on_the_first_model_moves_to_the_next_and_meters_the_model_that_answered(chain):
    fake = chain({"m1": _groq_error("RateLimitError", 429), "m2": _VALID_CLASSIFICATION, "m3": "unused"})
    assert await classification._call_llm_with_fallback(_TRANSCRIPT) == _VALID_CLASSIFICATION
    assert fake.calls == ["m1", "m2"]
    assert chain.metered == [("groq", "m2", "call_classification")]


async def test_summary_walks_the_same_chain(chain):
    fake = chain({"m1": _groq_error("InternalServerError", 503), "m2": _groq_error("RateLimitError", 429), "m3": "{}"})
    assert await summary._call_llm_with_fallback(_TRANSCRIPT) == "{}"
    assert fake.calls == ["m1", "m2", "m3"]
    assert chain.metered == [("groq", "m3", "call_summary")]


async def test_every_model_failing_raises_so_the_existing_failure_paths_run(chain):
    fake = chain({m: _groq_error("RateLimitError", 429) for m in ("m1", "m2", "m3")})
    with pytest.raises(Exception) as caught:
        await classification._call_llm_with_fallback(_TRANSCRIPT)
    assert type(caught.value).__name__ == "RateLimitError" and fake.calls == ["m1", "m2", "m3"]
    result = await classification.classify_call(_TRANSCRIPT, 120)
    assert result.call_type == "UNKNOWN" and result.classification_failed is True
    assert await summary.summarize_call(_TRANSCRIPT, 120) == summary._FAILED_SUMMARY


async def test_a_model_that_cannot_produce_valid_json_moves_to_the_next_model(chain):
    import groq

    error = groq.BadRequestError(
        "Failed to generate JSON. Please adjust your prompt.",
        response=httpx.Response(400, request=_REQ),
        body={"error": {"message": "Failed to generate JSON.", "type": "invalid_request_error", "code": "json_validate_failed"}},
    )
    fake = chain({"m1": error, "m2": _VALID_CLASSIFICATION, "m3": "unused"})
    assert await classification._call_llm_with_fallback(_TRANSCRIPT) == _VALID_CLASSIFICATION
    assert fake.calls == ["m1", "m2"]


async def test_a_bad_request_does_not_walk_the_chain(chain):
    fake = chain({"m1": _groq_error("BadRequestError", 400), "m2": "unused", "m3": "unused"})
    with pytest.raises(Exception) as caught:
        await classification._call_llm_with_fallback(_TRANSCRIPT)
    assert type(caught.value).__name__ == "BadRequestError" and fake.calls == ["m1"]


async def test_models_marked_down_by_the_health_check_are_tried_last_not_dropped(chain, monkeypatch):
    from app import main as main_mod

    monkeypatch.setattr(main_mod, "llm_health", {"m1": {"ok": False, "error": "429"}})
    assert llm_clients.post_call_groq_models() == ["m2", "m3", "m1"]
    fake = chain({"m1": _VALID_CLASSIFICATION, "m2": _groq_error("RateLimitError", 429), "m3": _groq_error("RateLimitError", 429)})
    assert await classification._call_llm_with_fallback(_TRANSCRIPT) == _VALID_CLASSIFICATION
    assert fake.calls == ["m2", "m3", "m1"]


async def test_the_post_call_model_goes_first_and_is_not_repeated(chain, monkeypatch):
    monkeypatch.setattr(settings, "post_call_groq_model", "m3")
    assert llm_clients.post_call_groq_models() == ["m3", "m1", "m2"]


async def test_post_call_llm_work_never_reaches_openrouter(chain, monkeypatch):
    def _refuse(*args, **kwargs):
        raise AssertionError("post-call LLM work must not reach OpenRouter")

    monkeypatch.setattr(llm_clients, "openrouter_client", _refuse)
    chain({m: _groq_error("RateLimitError", 429) for m in ("m1", "m2", "m3")})
    result = await classification.classify_call(_TRANSCRIPT, 120)
    assert result.classification_failed is True
    assert await summary.summarize_call(_TRANSCRIPT, 120) == summary._FAILED_SUMMARY


async def test_the_property_normalizer_makes_one_attempt_on_one_model(chain, monkeypatch):
    """Best-effort, import-time: no chain. A failure leaves the heuristic name in place (None)."""
    from app.services import property_normalizer

    fake = chain({"m1": _groq_error("RateLimitError", 429), "m2": "unused", "m3": "unused"})
    monkeypatch.setattr(llm_clients, "groq_client", lambda profile=llm_clients.BACKGROUND, **kw: fake)
    assert await property_normalizer.normalize_property_name_llm_fallback("villa") is None
    assert fake.calls == ["m1"]  # settings.groq_model only


async def test_policy_parsing_makes_one_attempt_on_one_model(chain, monkeypatch):
    """Accuracy-critical and host-retryable: a smaller fallback model must never silently read a discount."""
    from app.services import negotiation_policy_service

    fake = chain({"m1": _groq_error("RateLimitError", 429), "m2": "{}", "m3": "{}"})
    monkeypatch.setattr(llm_clients, "groq_client", lambda profile=llm_clients.BACKGROUND, **kw: fake)
    with pytest.raises(Exception) as caught:
        await negotiation_policy_service.call_configured_llm_for_json("x", RuntimeError("no provider"))
    assert type(caught.value).__name__ == "RateLimitError"
    assert fake.calls == ["m1"]


async def test_no_groq_key_is_a_clear_error_not_a_crash(monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", None)
    monkeypatch.setattr(settings, "post_call_groq_api_key", None)
    with pytest.raises(classification.CallClassificationError):
        await classification._call_llm_with_fallback(_TRANSCRIPT)
    with pytest.raises(summary.CallSummaryError):
        await summary._call_llm_with_fallback(_TRANSCRIPT)


async def test_time_queued_for_a_slot_does_not_count_against_the_request_timeout(monkeypatch):
    """The slot is taken before wait_for starts, so a burst of calls ending together cannot turn
    queueing into spurious UNKNOWN results."""
    monkeypatch.setattr(settings, "post_call_llm_max_concurrency", 1)
    llm_clients._post_call_slots.clear()
    timeouts_started = []
    real_wait_for = asyncio.wait_for

    async def _spy_wait_for(awaitable, timeout):
        timeouts_started.append(timeout)
        return await real_wait_for(awaitable, timeout)

    async def _ok(transcript):
        return _VALID_CLASSIFICATION

    monkeypatch.setattr(classification, "_call_llm_with_fallback", _ok)
    monkeypatch.setattr(classification.asyncio, "wait_for", _spy_wait_for)

    async with llm_clients.post_call_slot():  # another post-call request holds the only slot
        pending = asyncio.create_task(classification.classify_call(_TRANSCRIPT, 120))
        await asyncio.sleep(0.1)
        assert timeouts_started == []  # still queued: its timeout clock has not started
    result = await pending
    assert timeouts_started == [15]
    assert result.call_type == "BOOKING_LEAD"
