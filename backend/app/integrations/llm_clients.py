"""Shared, long-lived LLM SDK clients with explicit time limits.

Before this, ~8 services built a brand-new AsyncGroq / AsyncOpenAI client on
EVERY request: no connection reuse (a TLS handshake each
time), the SDKs' default 600-second timeout (a stalled provider held a request
for ten minutes) and 2 automatic retries (a hidden multiplier on latency and
rate-limit pressure), and the clients were never closed.

Now: one client per provider (per profile) per process, built lazily, with the
limits spelled out in a Profile, and closed on shutdown (aclose_all, wired in
app.main's lifespan).

Clients are keyed by the running event loop: an httpx connection pool is bound
to the loop it first ran on, so a client created under one loop must not be
reused under another (this is what keeps tests -- one loop each -- safe, and in
production there is exactly one loop, hence exactly one client per profile).
The SDK class is resolved at call time, not import time, so a test that
monkeypatches `groq.AsyncGroq` still gets its fake.

Providers: Groq is the only chat/completion LLM. OpenRouter is used for
EMBEDDINGS ONLY (openrouter_client is for embedding_service and the health
probe; nothing may send a chat request through it).

This module is for BACKGROUND / non-live-call LLM use (post-call
classification and summary, document parsing, health pings, embeddings). The
live voice LLM keeps its own client (app/voice/pipeline.py), tuned for
first-chunk latency and failover.
"""

import asyncio
import logging
import weakref
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


@dataclass(frozen=True)
class Profile:
    """Time and retry limits for one kind of caller."""

    timeout_seconds: float
    connect_seconds: float
    max_retries: int

    def httpx_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(self.timeout_seconds, connect=self.connect_seconds)


# Post-call classification / summary and import-time normalisation: one short
# prompt, callers also wrap the call in their own asyncio.wait_for (15-20s).
BACKGROUND = Profile(timeout_seconds=25.0, connect_seconds=5.0, max_retries=1)
# Policy-document and negotiation-policy parsing: big prompts, big replies;
# callers wrap in asyncio.wait_for(policy_documents.LLM_TIMEOUT_SECONDS=90).
DOCUMENT = Profile(timeout_seconds=100.0, connect_seconds=5.0, max_retries=1)
# Health pings: a real measurement of the route, so no hidden retries.
PROBE = Profile(timeout_seconds=15.0, connect_seconds=5.0, max_retries=0)
# One attempt inside the post-call Groq model chain (post_call_groq_json): no hidden SDK retry
# (the chain itself is the retry, on the next model) and a short per-attempt limit, so a slow
# model leaves time in the caller's overall budget for the next one.
POST_CALL_ATTEMPT = Profile(timeout_seconds=10.0, connect_seconds=5.0, max_retries=0)
# Embeddings: the live-call retrieval path bounds itself with its own deadline.
EMBEDDING = Profile(timeout_seconds=10.0, connect_seconds=3.0, max_retries=0)

_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple, object]]" = weakref.WeakKeyDictionary()


def _cached(key: tuple, build):
    per_loop = _clients.setdefault(asyncio.get_running_loop(), {})
    client = per_loop.get(key)
    if client is None:
        client = per_loop[key] = build()
    return client


def groq_client(profile: Profile = BACKGROUND, *, api_key: str | None = None):
    import groq

    key = api_key or settings.groq_api_key
    return _cached(
        ("groq", groq.AsyncGroq, key, profile),
        lambda: groq.AsyncGroq(api_key=key, timeout=profile.httpx_timeout(), max_retries=profile.max_retries),
    )


def openrouter_client(profile: Profile = EMBEDDING):
    """OpenRouter, for EMBEDDINGS ONLY (client.embeddings.create). Never call
    client.chat.completions on it -- tests/test_openrouter_embeddings_only.py fails if any
    code does."""
    import openai

    return _cached(
        ("openrouter", openai.AsyncOpenAI, settings.openrouter_api_key, profile),
        lambda: openai.AsyncOpenAI(
            api_key=settings.openrouter_api_key,
            base_url=OPENROUTER_BASE_URL,
            timeout=profile.httpx_timeout(),
            max_retries=profile.max_retries,
        ),
    )


async def aclose_all() -> None:
    """Closes this loop's clients. Called once at application shutdown."""
    per_loop = _clients.pop(asyncio.get_running_loop(), {})
    for client in per_loop.values():
        close = getattr(client, "close", None)
        if close is None:
            continue
        try:
            await close()
        except Exception:
            logger.debug("Ignoring error while closing an LLM client", exc_info=True)


# ---- post-call work must not starve live calls of Groq quota -----------------
#
# Classification and summary used to share the live voice LLM's model AND key,
# so a burst of calls ending together (each sends two big transcript prompts)
# drew down the same per-model rate limit a call still in progress was using
# -- showing up as a 429 on a LIVE call. Three independent controls:
#   1. a concurrency cap on post-call LLM calls (always on);
#   2. an optional separate model (POST_CALL_GROQ_MODEL): Groq limits are
#      per model, so a different model is a separate bucket;
#   3. an optional separate key (POST_CALL_GROQ_API_KEY): a separate account/org
#      is a separate quota entirely.
# (2) and (3) are off by default: choosing a smaller model for summaries is a
# quality trade-off for you to make, not for a code default to make silently.

_post_call_slots: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


@asynccontextmanager
async def post_call_slot():
    """Bounds how many post-call LLM requests run at once in this process."""
    loop = asyncio.get_running_loop()
    semaphore = _post_call_slots.get(loop)
    if semaphore is None:
        semaphore = _post_call_slots[loop] = asyncio.Semaphore(max(1, settings.post_call_llm_max_concurrency))
    async with semaphore:
        yield


def post_call_groq_client(profile: Profile = BACKGROUND):
    return groq_client(profile, api_key=settings.post_call_groq_api_key or settings.groq_api_key)


def post_call_groq_model() -> str:
    return settings.post_call_groq_model or settings.groq_model


# ---- post-call Groq model chain ------------------------------------------------
#
# Post-call classification and summary used to run on ONE Groq model and fall back to
# OpenRouter. They now walk the same model chain the live voice call uses
# (settings.groq_models): a 429 on gpt-oss-120b moves on to gpt-oss-20b, then qwen. Groq
# limits are per model, so each is a separate bucket. All three were confirmed live
# (2026-12-15) to return valid JSON in json_object mode through the real classification and
# summary prompts and parsers.


def is_failover_error(error: BaseException) -> bool:
    """Whether a failed Groq request is worth retrying on the NEXT model in the chain.

    Retryable: 429; any 5xx/408 (provider side); 404 (a model id Groq has retired -- the next
    model can still answer); connection errors and timeouts; and asyncio.TimeoutError.
    NOT retryable: other 4xx (400 bad request, 401/403 auth), except Groq's 400 for a JSON-mode reply the model could not produce as valid JSON -- those are about the request or
    the key, not the model, so trying another model only adds latency. Works for both the groq
    and the openai SDK exception classes (the voice path's pipecat service uses the latter)."""
    import groq
    import openai

    if isinstance(
        error,
        (groq.RateLimitError, openai.RateLimitError, groq.APIConnectionError, openai.APIConnectionError, asyncio.TimeoutError),
    ):
        return True
    if isinstance(error, (groq.APIStatusError, openai.APIStatusError)):
        if error.status_code == 400 and _is_json_generation_failure(error):
            return True
        return error.status_code >= 500 or error.status_code in (404, 408, 429)
    return False


def _is_json_generation_failure(error: BaseException) -> bool:
    """Groq answers a JSON-mode request with a 400 ("Failed to generate JSON", code json_validate_failed) when the
    MODEL produced something that is not valid JSON. That is about this model's output, not about our request, so
    the next model in the chain can still answer (seen live 2026-12-15 on gpt-oss-20b and qwen, about 1 request in
    30; never on gpt-oss-120b)."""
    code = getattr(error, "code", None)
    body = getattr(error, "body", None)
    if code is None and isinstance(body, dict):
        code = (body.get("error") or body).get("code")
    return code == "json_validate_failed" or "failed to generate json" in str(error).lower()


def post_call_groq_models() -> list[str]:
    """The models to try, in order, for one post-call request: POST_CALL_GROQ_MODEL (or GROQ_MODEL)
    first, then the rest of settings.groq_models. Models the live health check has marked down go
    to the END (not dropped: if everything is down, trying them still beats not trying)."""
    from app.main import llm_health

    first = post_call_groq_model()
    ordered = [first, *[m for m in settings.groq_models if m != first]]
    healthy = [m for m in ordered if llm_health.get(m, {}).get("ok", True)]
    return healthy + [m for m in ordered if m not in healthy]


async def post_call_groq_json(prompt: str, *, purpose: str) -> str:
    """One JSON-mode Groq completion for post-call work, trying each model of post_call_groq_models()
    until one answers. Returns the reply text. Raises the last error when every model failed, or at
    once on an error that another model cannot fix (see is_failover_error). Each success is metered
    under the model that actually served it. The caller keeps its own overall asyncio.wait_for."""
    from app.services import usage_meter

    client = post_call_groq_client(POST_CALL_ATTEMPT)
    last_error: BaseException | None = None
    for model in post_call_groq_models():
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                response_format={"type": "json_object"},
            )
        except Exception as exc:
            if not is_failover_error(exc):
                raise
            logger.warning("post-call Groq model %s failed for %s (%s: %s); trying the next model", model, purpose, type(exc).__name__, exc)
            last_error = exc
            continue
        usage_meter.record_llm_response_usage("groq", response, model=model, purpose=purpose)
        return response.choices[0].message.content or ""
    assert last_error is not None  # post_call_groq_models() is never empty
    raise last_error
