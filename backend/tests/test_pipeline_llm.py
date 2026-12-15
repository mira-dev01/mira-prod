from pipecat.services.groq.llm import GroqLLMService

from app import main as main_mod
from app.voice import pipeline


def test_build_llm_defaults_to_groq_with_low_reasoning_effort(monkeypatch):
    monkeypatch.setattr(pipeline.settings, "groq_api_key", "test-key")
    monkeypatch.setattr(pipeline.settings, "groq_models", ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
    monkeypatch.setattr(main_mod, "llm_health", {})

    llm = pipeline._build_llm()

    assert isinstance(llm, GroqLLMService)
    assert llm._settings.model == "openai/gpt-oss-120b"
    # reasoning_format="hidden" is required on Groq's gpt-oss models --
    # without it, Groq embeds raw chain-of-thought directly in the reply
    # content itself (confirmed live: a guest heard the model's internal
    # reasoning spoken as part of its answer). Passed via extra_body, not as
    # a bare kwarg -- unlike reasoning_effort, it isn't part of the OpenAI/Groq
    # SDK's typed create() signature (confirmed live: a bare kwarg it doesn't
    # recognize broke every single completion call for an entire test call).
    assert llm._settings.extra == {"reasoning_effort": "low", "extra_body": {"reasoning_format": "hidden"}}


def test_build_llm_groq_caps_max_completion_tokens(monkeypatch):
    """Regression for the exact live failure on 2026-07-27: a single Groq
    reply came back as 3072 completion tokens (the same clarifying question
    paraphrased dozens of times, all spoken to the guest) on a long, noisy
    call -- reasoning_format="hidden" was working correctly on that same
    completion (a small, separately-reported reasoning token count), so this
    was the model's actual answer content degenerating into repetition, not
    a reasoning leak. The Groq path had no token cap at all before this fix."""
    monkeypatch.setattr(pipeline.settings, "groq_api_key", "test-key")
    monkeypatch.setattr(pipeline.settings, "groq_models", ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
    monkeypatch.setattr(main_mod, "llm_health", {})

    llm = pipeline._build_llm()

    assert llm._settings.max_completion_tokens == 400


def test_build_llm_skips_groq_model_marked_down_in_health_check(monkeypatch):
    # _check_llm_health (app/main.py) marks a model down (e.g. after a 429
    # from that model's own rate limit) -- _build_llm must skip it and pick
    # the next model in settings.groq_models instead of retrying the down one.
    monkeypatch.setattr(pipeline.settings, "groq_api_key", "test-key")
    monkeypatch.setattr(
        pipeline.settings, "groq_models", ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"]
    )
    monkeypatch.setattr(
        main_mod,
        "llm_health",
        {"openai/gpt-oss-120b": {"ok": False, "latency_s": None, "checked_at": "x", "error": "429"}},
    )

    llm = pipeline._build_llm()

    assert isinstance(llm, GroqLLMService)
    assert llm._settings.model == "qwen/qwen3.8-27b"
    # Regression: reasoning_effort is gpt-oss-specific -- qwen/qwen3.8-27b
    # rejects it outright with a 400 (confirmed against Groq's live API),
    # which would break the exact fallback call this chain exists to save.
    assert llm._settings.extra == {}


def test_build_llm_stays_on_groq_when_every_groq_model_is_marked_down(monkeypatch):
    # Used to fall back to OpenRouter. OpenRouter now serves embeddings only, so the call starts on the
    # first Groq model and _FallbackGroqLLMService walks the chain per turn (filler/apology on failure).
    monkeypatch.setattr(pipeline.settings, "groq_api_key", "test-key")
    monkeypatch.setattr(pipeline.settings, "groq_models", ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
    monkeypatch.setattr(pipeline.settings, "openrouter_api_key", "test-key")
    monkeypatch.setattr(
        main_mod,
        "llm_health",
        {
            "openai/gpt-oss-120b": {"ok": False, "latency_s": None, "checked_at": "x", "error": "429"},
            "qwen/qwen3.8-27b": {"ok": False, "latency_s": None, "checked_at": "x", "error": "429"},
        },
    )

    llm = pipeline._build_llm()

    assert isinstance(llm, GroqLLMService)
    assert llm._settings.model == "openai/gpt-oss-120b"


def test_the_voice_llm_has_no_provider_switch_and_no_chat_model_for_openrouter():
    # Groq is the only LLM provider: the old llm_provider/openrouter_model/anthropic_* settings are gone.
    for name in ("llm_provider", "openrouter_model", "anthropic_api_key", "anthropic_model"):
        assert name not in type(pipeline.settings).model_fields
    assert not hasattr(pipeline, "_build_openrouter_llm")
