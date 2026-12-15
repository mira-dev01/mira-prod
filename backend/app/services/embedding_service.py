"""Text embeddings for Knowledge Memory's semantic FAQ-gap dedup
(memory-architecture-plan.md section 3.1). Backed by OpenRouter -- Groq,
the only LLM provider in this codebase, has no embeddings endpoint, while
OpenRouter does. So OpenRouter is used for embeddings ONLY: every embedding
request in the codebase goes through this module, and OpenRouter never
receives a chat request. The model and provider come from
settings.embedding_model / settings.embedding_provider.

Embeddings are computed once, at write time (when an UnansweredQuestion or
verified FaqEntry is created), and stored as a plain JSONB float array --
not pgvector, since production DB extension availability can't be verified
from this environment and the comparison set (one host's FAQ entries) is
small enough that in-Python cosine similarity is cheap. This deliberately
avoids a per-page-load embedding API call: the dashboard's gap list must
never make a live external call just to render.
"""

import asyncio
import hashlib
import logging
import math
import time

from app.config import settings
from app.integrations import redis_client
from app.integrations import llm_clients
from app.services import usage_meter
from app.utils import background
from app.utils.diag_log import key_tail

logger = logging.getLogger(__name__)

# Empirically validated (2026-07-14) against 10 real question pairs using
# this exact model: genuine paraphrases ("is there parking" / "where can I
# park") scored 0.41-0.80 cosine similarity; unrelated question pairs
# scored 0.21-0.36. 0.45 sits with margin above the highest unrelated score
# and below the lowest genuine paraphrase seen, erring toward precision
# (fewer wrong auto-suggestions) since a missed match still leaves the host
# the existing manual-answer path -- same "verified against real pairs, not
# guessed" discipline as faq_service.py's own 0.35 pg_trgm threshold.
SEMANTIC_MATCH_THRESHOLD = 0.45


class EmbeddingError(Exception):
    pass


# An embedding of a given text under a given model never changes, so a cached one
# is as good as a fresh one for as long as the model id is the same -- the TTL only
# bounds how long an unused entry occupies Redis.
_EMBEDDING_CACHE_TTL_SECONDS = 30 * 24 * 3600


def _embedding_cache_key(text: str) -> str:
    """Cache key for one text: case- and whitespace-insensitive (an embedding
    captures meaning, not surface formatting, so "Romantic  Getaway " and
    "romantic getaway" share an entry) and scoped to the model so changing
    settings.embedding_model can never serve vectors from the old one."""
    normalized = " ".join(text.lower().split())
    digest = hashlib.sha256(normalized.encode()).hexdigest()
    return f"embedding:{settings.embedding_model}:{digest}"


def _error_fields(exc: Exception) -> tuple[str, str]:
    """(http status or exception class, provider message capped at 300 characters) for a failed request."""
    status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None) or getattr(getattr(exc, "response", None), "text", None) or str(exc)
    return str(status if status is not None else type(exc).__name__), " ".join(str(body).split())[:300]


def log_config() -> None:
    """One `emb.config` line at startup: which model and key the embedding path will use. Never logs the key itself."""
    profile = llm_clients.EMBEDDING
    logger.info(
        "emb.config model=%s provider=%s key_present=%s key_tail=%s timeout_s=%s retries=%s",
        settings.embedding_model,
        settings.embedding_provider,
        bool(settings.openrouter_api_key),
        key_tail(settings.openrouter_api_key),
        profile.timeout_seconds,
        profile.max_retries,
    )


async def probe(text: str = "ping") -> dict:
    """One live embedding request that skips the cache and the usage meter -- the startup self-test and the 60 s
    route warm-up (app.main). Never raises. Returns ok, status (HTTP code or exception class), dims, served_model,
    ms and error."""
    started = time.monotonic()
    if not settings.openrouter_api_key:
        return {"ok": False, "status": "no_key", "dims": 0, "served_model": None, "ms": 0, "error": "OPENROUTER_API_KEY is not set"}
    try:
        client = llm_clients.openrouter_client(llm_clients.EMBEDDING)
        response = await client.embeddings.create(model=settings.embedding_model, input=text)
        vector = response.data[0].embedding
    except Exception as exc:
        status, body = _error_fields(exc)
        return {"ok": False, "status": status, "dims": 0, "served_model": None, "ms": round((time.monotonic() - started) * 1000), "error": body}
    return {
        "ok": True,
        "status": "200",
        "dims": len(vector),
        "served_model": getattr(response, "model", None),
        "ms": round((time.monotonic() - started) * 1000),
        "error": None,
    }


async def selftest() -> dict:
    """`probe()` plus its one `emb.selftest` log line. Expected: ok=True dims=1536 served_model~text-embedding-3-small;
    a chat model name or another length here means the wrong model is behind the embedding route."""
    result = await probe()
    logger.info(
        "emb.selftest ok=%s status=%s dims=%s served_model=%s ms=%s%s",
        result["ok"],
        result["status"],
        result["dims"],
        result["served_model"],
        result["ms"],
        f" error={result['error']!r}" if result["error"] else "",
    )
    return result


async def get_embedding(text: str) -> list[float] | None:
    """Returns None (never raises) on any failure -- semantic dedup is a
    nice-to-have UX layer on top of the FAQ Learning Engine, which already
    works correctly without it (see section 3.4). A missing embedding just
    means that one gap/entry falls back to no semantic suggestion, not a
    broken page.

    Served from the Redis cache when the same text was embedded before
    (guests ask the same questions again and again), which saves a paid,
    network-bound request -- and, on the live search_faq path, the cold-route
    latency that request can add. A cache miss, a Redis outage or no REDIS_URL
    all just fall through to the live call (redis_client fails open); a failed
    call is never cached.

    Every outcome leaves one `emb.` log line (skipped / request / fail) with no
    guest text in it."""
    if not settings.openrouter_api_key:
        logger.info("emb.skipped reason=no_key")
        return None
    started = time.monotonic()
    cache_key = _embedding_cache_key(text)
    cached = await redis_client.cache_get_json(cache_key)
    if cached is not None:
        logger.info(
            "emb.request cache=hit model=%s served_model=- dims=%s ms=%d",
            settings.embedding_model, len(cached), (time.monotonic() - started) * 1000,
        )
        return cached
    try:
        client = llm_clients.openrouter_client(llm_clients.EMBEDDING)
        response = await client.embeddings.create(model=settings.embedding_model, input=text)
        usage_meter.record_llm_response_usage("openrouter", response, model=settings.embedding_model, purpose="embedding")
        embedding = response.data[0].embedding
    except Exception as exc:
        status, body = _error_fields(exc)
        logger.warning(
            "emb.fail exc=%s http_status=%s body=%r ms=%d model=%s text_len=%d",
            type(exc).__name__, status, body, (time.monotonic() - started) * 1000, settings.embedding_model, len(text or ""),
        )
        return None
    logger.info(
        "emb.request cache=miss model=%s served_model=%s dims=%s ms=%d",
        settings.embedding_model, getattr(response, "model", None) or "-", len(embedding), (time.monotonic() - started) * 1000,
    )
    await redis_client.cache_set_json(cache_key, embedding, _EMBEDDING_CACHE_TTL_SECONDS)
    return embedding


def start_embedding(text: str) -> "asyncio.Task[list[float] | None]":
    """Starts `get_embedding(text)` as a detached task and returns it. A live-call caller waits on
    `asyncio.shield(task)` with its own deadline: when the deadline passes only the WAIT is cancelled, the request
    finishes in the background, and its vector reaches the Redis cache -- so the guest's next identical question is
    answered from cache instead of timing out again. (A plain `wait_for(get_embedding(...))` cancels the request,
    so a cold route would never get warmed by the attempt that found it cold.)"""
    return background.spawn(get_embedding(text), name="query_embedding")


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


async def backfill_unanswered_question_embedding(unanswered_question_id, question: str) -> None:
    """Fire-and-forget from handle_search_faq (the live-call tool handler)
    via asyncio.create_task, AFTER the guest-facing response has already
    been returned -- an embedding API call must never add latency to a
    live guest turn (see memory-architecture-plan.md section 0.1's
    no-new-synchronous-call-on-the-live-path rule). Uses its own DB
    session since the handler's session may already be closed by the time
    this runs.
    """
    from app.database import AsyncSessionLocal
    from app.models.unanswered_question import UnansweredQuestion

    embedding = await get_embedding(question)
    if embedding is None:
        return
    try:
        async with AsyncSessionLocal() as db:
            row = await db.get(UnansweredQuestion, unanswered_question_id)
            if row is not None:
                row.question_embedding = embedding
                await db.commit()
    except Exception:
        logger.exception("Failed to save embedding for unanswered_question_id=%s", unanswered_question_id)


async def backfill_faq_entry_embedding(faq_entry_id, question: str) -> None:
    """Same fire-and-forget pattern as backfill_unanswered_question_embedding,
    for a newly-verified FaqEntry (host-answered via the FAQ Learning Engine
    or added directly from the dashboard)."""
    from app.database import AsyncSessionLocal
    from app.models.faq_entry import FaqEntry

    embedding = await get_embedding(question)
    if embedding is None:
        return
    try:
        async with AsyncSessionLocal() as db:
            row = await db.get(FaqEntry, faq_entry_id)
            if row is not None:
                row.question_embedding = embedding
                await db.commit()
    except Exception:
        logger.exception("Failed to save embedding for faq_entry_id=%s", faq_entry_id)


async def backfill_property_chunk_embedding(chunk_id, text: str) -> None:
    """Same fire-and-forget pattern as backfill_faq_entry_embedding, for a
    newly-created PropertyChunk (app/models/property_chunk.py) -- fired
    from _upsert_property_from_parsed (app/api/v1/properties.py) via
    asyncio.create_task, AFTER the import HTTP response already returned,
    so an embedding API call never adds latency to an import."""
    from app.database import AsyncSessionLocal
    from app.models.property_chunk import PropertyChunk

    embedding = await get_embedding(text)
    if embedding is None:
        return
    try:
        async with AsyncSessionLocal() as db:
            row = await db.get(PropertyChunk, chunk_id)
            if row is not None:
                row.embedding = embedding
                await db.commit()
    except Exception:
        logger.exception("Failed to save embedding for property_chunk_id=%s", chunk_id)


async def backfill_property_chunk_embeddings(items: list[tuple]) -> None:
    """Embeds many (chunk_id, text) pairs -- a property's knowledge-base fact
    rows after a sync -- with a small concurrency cap so one edit can't fire
    dozens of simultaneous embedding requests. Same fire-and-forget, never-
    raises contract as backfill_property_chunk_embedding: a fact whose
    embedding fails just stays lexical-only in search_faq's retrieval."""
    import asyncio

    from app.services.property import kb_retrieval

    semaphore = asyncio.Semaphore(4)

    async def _one(chunk_id, text):
        async with semaphore:
            await backfill_property_chunk_embedding(chunk_id, text)

    try:
        await asyncio.gather(*[_one(chunk_id, text) for chunk_id, text in items], return_exceptions=True)
    finally:
        # Cached fact lists hold the embeddings loaded at the time; drop them
        # so the next search sees the freshly written vectors.
        kb_retrieval.invalidate_fact_cache()
