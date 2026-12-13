"""The Phase L diagnostic log lines and the cold-start fixes behind them (docs/prompt-and-cold-start.md).

Each line must (a) be emitted, (b) say the cause it exists to prove, (c) never carry a secret or guest text.
"""

import asyncio
import logging

import httpx
import pytest
import respx
from httpx import Response
from loguru import logger as loguru_logger

from app import main
from app.config import settings
from app.integrations import exotel_client, llm_clients, redis_client
from app.observability import health, probes
from app.services import embedding_service
from app.services.property import kb_retrieval
from app.services.property.kb_retrieval import Fact, search_facts
from app.utils import background

SECRET_KEY = "sk-or-v1-SECRETSECRETSECRET1234"


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value


@pytest.fixture
def fake_redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(redis_client, "_client", fake)
    monkeypatch.setattr(redis_client, "_client_initialized", True)
    return fake


@pytest.fixture
def loguru_lines():
    """kb_retrieval logs through loguru, which caplog does not see."""
    lines: list[str] = []
    sink = loguru_logger.add(lambda message: lines.append(message.record["message"]), level="INFO")
    yield lines
    loguru_logger.remove(sink)


class _FakeEmbeddings:
    def __init__(self, vector=None, error=None, delay=0.0, served_model="openai/text-embedding-3-small"):
        self.vector, self.error, self.delay, self.served_model = vector or [0.1, 0.2, 0.3], error, delay, served_model
        self.calls: list[str] = []

    async def create(self, model, input):
        self.calls.append(input)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error

        class _Data:
            embedding = self.vector

        class _Response:
            data = [_Data()]
            model = self.served_model

        return _Response()


def _install_client(monkeypatch, embeddings):
    class _Client:
        pass

    client = _Client()
    client.embeddings = embeddings
    monkeypatch.setattr(llm_clients, "openrouter_client", lambda profile=None: client)
    monkeypatch.setattr(settings, "openrouter_api_key", SECRET_KEY)


def _auth_error(status=401, body="Invalid API key"):
    response = httpx.Response(status, text=body, request=httpx.Request("POST", "https://openrouter.ai/api/v1/embeddings"))
    error = Exception(body)
    error.status_code = status
    error.response = response
    return error


# --- L1 embeddings ----------------------------------------------------------


def test_emb_config_line_names_model_and_key_tail_but_never_the_key(monkeypatch, caplog):
    monkeypatch.setattr(settings, "openrouter_api_key", SECRET_KEY)
    caplog.set_level(logging.INFO)
    embedding_service.log_config()
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("emb.config"))
    assert "model=openai/text-embedding-3-small" in line
    assert "key_present=True" in line and "key_tail=1234" in line
    assert SECRET_KEY not in line and "SECRETSECRET" not in line


async def test_selftest_reports_dimensions_and_served_model(monkeypatch, caplog):
    _install_client(monkeypatch, _FakeEmbeddings(vector=[0.0] * 1536))
    caplog.set_level(logging.INFO)
    result = await embedding_service.selftest()
    assert result["ok"] and result["dims"] == 1536
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("emb.selftest"))
    assert "ok=True" in line and "dims=1536" in line and "served_model=openai/text-embedding-3-small" in line


async def test_selftest_with_a_rejected_key_says_401_and_does_not_raise(monkeypatch, caplog):
    _install_client(monkeypatch, _FakeEmbeddings(error=_auth_error(401, "User not found.")))
    caplog.set_level(logging.INFO)
    result = await embedding_service.selftest()
    assert not result["ok"] and result["status"] == "401"
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("emb.selftest"))
    assert "ok=False" in line and "status=401" in line and "User not found" in line
    assert SECRET_KEY not in line


async def test_selftest_without_a_key_does_not_call_the_provider(monkeypatch):
    monkeypatch.setattr(settings, "openrouter_api_key", None)
    result = await embedding_service.probe()
    assert result["status"] == "no_key" and not result["ok"]


async def test_get_embedding_logs_skip_miss_hit_and_failure_without_guest_text(monkeypatch, caplog, fake_redis):
    caplog.set_level(logging.INFO)
    text = "is there parking for Rahul Sharma 9876543210"

    monkeypatch.setattr(settings, "openrouter_api_key", None)
    assert await embedding_service.get_embedding(text) is None
    assert any(r.getMessage() == "emb.skipped reason=no_key" for r in caplog.records)

    embeddings = _FakeEmbeddings()
    _install_client(monkeypatch, embeddings)
    await embedding_service.get_embedding(text)
    await embedding_service.get_embedding(text)
    messages = _logged(caplog, "emb.request")
    assert "cache=miss" in messages[0] and "served_model=openai/text-embedding-3-small" in messages[0] and "dims=3" in messages[0]
    assert "cache=hit" in messages[1]
    assert len(embeddings.calls) == 1

    fake_redis.store.clear()
    _install_client(monkeypatch, _FakeEmbeddings(error=_auth_error(401, "Invalid API key")))
    assert await embedding_service.get_embedding(text) is None
    failure = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("emb.fail"))
    assert "http_status=401" in failure and "Invalid API key" in failure and "model=openai/text-embedding-3-small" in failure

    everything = "\n".join(r.getMessage() for r in caplog.records)
    assert "Rahul" not in everything and "9876543210" not in everything and SECRET_KEY not in everything


# --- CS3 the embedding request survives its deadline ------------------------


async def test_a_timed_out_embedding_request_finishes_and_fills_the_cache(monkeypatch, fake_redis):
    embeddings = _FakeEmbeddings(delay=0.3)
    _install_client(monkeypatch, embeddings)
    monkeypatch.setattr(settings, "kb_embedding_timeout_seconds", 0.05)

    vector, outcome = await kb_retrieval._embed_query("can I bring my furry companion")
    assert (vector, outcome) == (None, "timeout")  # lexical-only for this question, within the deadline

    await asyncio.gather(*list(background.tasks))  # the detached request completes instead of being cancelled
    vector, outcome = await kb_retrieval._embed_query("can I bring my furry companion")
    assert outcome == "used" and vector == [0.1, 0.2, 0.3]
    assert len(embeddings.calls) == 1  # the second question was a cache hit, not a second request


async def test_embed_query_reports_unavailable_when_no_vector_can_be_made(monkeypatch):
    monkeypatch.setattr(settings, "openrouter_api_key", None)
    assert await kb_retrieval._embed_query("anything") == (None, "unavailable")


# --- L2 kb.search -----------------------------------------------------------


def _logged(caplog, prefix: str) -> list[str]:
    """Messages starting with `prefix`, in order (the root and app handlers each capture a record)."""
    out: list[str] = []
    for record in caplog.records:
        message = record.getMessage()
        if message.startswith(prefix) and (not out or out[-1] != message):
            out.append(message)
    return out


def _kb_line(lines):
    return next(line for line in lines if line.startswith("kb.search"))


async def test_kb_search_line_names_the_signal_that_answered(loguru_lines):
    facts = [Fact(None, "House rule: No smoking indoors.", "house_rules")]
    await search_facts("is smoking allowed?", facts, [], "")
    line = _kb_line(loguru_lines)
    assert "decision=answered" in line and "embed=skipped" in line and "lexical_n=1" in line


async def test_kb_search_line_hides_guest_text_by_default(loguru_lines):
    facts = [Fact(None, "House rule: No smoking indoors.", "house_rules")]
    await search_facts("my name is Rahul Sharma 9876543210, is smoking allowed", facts, [], "")
    line = _kb_line(loguru_lines)
    assert "Rahul" not in line and "9876543210" not in line and "<len=" in line


async def test_kb_search_line_shows_the_text_only_when_diagnostics_are_on(loguru_lines, monkeypatch):
    monkeypatch.setattr(settings, "diagnostic_log_text", True)
    facts = [Fact(None, "House rule: No smoking indoors.", "house_rules")]
    await search_facts("is smoking allowed, call 9876543210", facts, [], "")
    line = _kb_line(loguru_lines)
    assert '"is smoking allowed, call #"' in line  # digits masked


async def test_kb_search_line_names_the_embedding_timeout_as_the_reason(loguru_lines, monkeypatch, fake_redis):
    _install_client(monkeypatch, _FakeEmbeddings(delay=0.3, vector=[1.0, 0.0]))
    monkeypatch.setattr(settings, "kb_embedding_timeout_seconds", 0.05)
    facts = [Fact(None, "House rule: Dogs are welcome with prior notice.", "house_rules", embedding=[1.0, 0.0])]
    result = await search_facts("can I bring my furry companion", facts, [], "")
    assert result.status == "none"
    line = _kb_line(loguru_lines)
    assert "embed=timeout" in line and "decision=no_match" in line and "reason=embedding_timeout" in line
    await asyncio.gather(*list(background.tasks))


# --- L5 Exotel hang-up ------------------------------------------------------


def _exotel(monkeypatch, diagnostics=False):
    monkeypatch.setattr(settings, "exotel_sid", "test-sid")
    monkeypatch.setattr(settings, "exotel_api_key", "test-key")
    monkeypatch.setattr(settings, "exotel_api_token", "test-token-SECRET")
    monkeypatch.setattr(settings, "exotel_subdomain", "api.exotel.com")
    monkeypatch.setattr(settings, "exotel_diagnostics", diagnostics)


def _url(sid: str) -> str:
    return f"https://api.exotel.com/v1/Accounts/test-sid/Calls/{sid}.json"


@respx.mock
async def test_hangup_403_logs_the_exotel_code_and_body_then_still_raises(monkeypatch, caplog):
    _exotel(monkeypatch)
    caplog.set_level(logging.INFO)
    respx.post(_url("sid-a0000001")).mock(return_value=Response(403, json={"RestException": {"Code": 34009, "Message": "Action forbidden"}}))
    with pytest.raises(httpx.HTTPStatusError):
        await exotel_client.hangup_call("sid-a0000001", trigger="pipeline_finished")
    result = _logged(caplog, "exotel.hangup.result")[0]
    assert "http=403" in result and "exotel_code=34009" in result and "Action forbidden" in result
    assert "call_state_before=not_checked" in result
    start = _logged(caplog, "exotel.hangup.start")[0]
    assert "trigger=pipeline_finished" in start
    assert "test-token-SECRET" not in "\n".join(r.getMessage() for r in caplog.records)


@respx.mock
async def test_hangup_diagnostics_read_the_call_state_before_hanging_up(monkeypatch, caplog):
    _exotel(monkeypatch, diagnostics=True)
    caplog.set_level(logging.INFO)
    respx.get(_url("sid-b0000002")).mock(return_value=Response(200, json={"Call": {"Status": "completed", "Direction": "inbound", "Duration": "42"}}))
    respx.post(_url("sid-b0000002")).mock(return_value=Response(403, json={"RestException": {"Code": 34009, "Message": "Action forbidden"}}))
    with pytest.raises(httpx.HTTPStatusError):
        await exotel_client.hangup_call("sid-b0000002")
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("exotel.call_state") and "status=completed" in m for m in messages)
    assert any(m.startswith("exotel.hangup.result") and "call_state_before=completed" in m for m in messages)


@respx.mock
async def test_hangup_without_diagnostics_makes_no_extra_request(monkeypatch):
    _exotel(monkeypatch)
    get_route = respx.get(_url("sid-c0000003")).mock(return_value=Response(200, json={}))
    respx.post(_url("sid-c0000003")).mock(return_value=Response(200, json={"Call": {"Status": "completed"}}))
    await exotel_client.hangup_call("sid-c0000003")
    assert not get_route.called


@respx.mock
async def test_a_failed_state_read_never_blocks_the_hangup(monkeypatch):
    _exotel(monkeypatch, diagnostics=True)
    respx.get(_url("sid-d0000004")).mock(side_effect=httpx.ConnectError("boom"))
    post = respx.post(_url("sid-d0000004")).mock(return_value=Response(200, json={"Call": {"Status": "completed"}}))
    await exotel_client.hangup_call("sid-d0000004")
    assert post.called


# --- CS1 the embedding route is warmed and monitored ------------------------


async def test_the_embedding_route_is_pinged_even_when_groq_is_the_llm(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "groq")
    monkeypatch.setattr(settings, "groq_api_key", None)
    monkeypatch.setattr(settings, "openrouter_api_key", SECRET_KEY)
    pings = []

    async def fake_probe(text="ping"):
        pings.append(text)
        return {"ok": True, "status": "200", "dims": 1536, "served_model": "x", "ms": 210, "error": None}

    monkeypatch.setattr(embedding_service, "probe", fake_probe)
    main.llm_health.pop("openrouter/embedding", None)
    await main._ping_llm_routes()
    assert pings == ["ping"]
    assert main.llm_health["openrouter/embedding"]["ok"] is True
    assert main.llm_health["openrouter/embedding"]["latency_s"] == 0.21


async def test_a_rejected_embedding_key_shows_openrouter_down_on_the_health_page(monkeypatch):
    health.reset_for_tests()
    probes.record_llm_health(
        {
            "openrouter/embedding": {"ok": False, "latency_s": None, "error": "401: User not found."},
        }
    )
    assert health._track("openrouter").probe_status == "down"
    assert "User not found" in health._track("openrouter").probe_error
    probes.record_llm_health({"openrouter/embedding": {"ok": True, "latency_s": 0.2, "error": None}})
    assert health._track("openrouter").probe_status == "ok"
    health.reset_for_tests()


async def test_no_embedding_ping_without_a_key(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "groq")
    monkeypatch.setattr(settings, "groq_api_key", None)
    monkeypatch.setattr(settings, "openrouter_api_key", None)
    called = []

    async def fake_probe(text="ping"):
        called.append(1)

    monkeypatch.setattr(embedding_service, "probe", fake_probe)
    await main._ping_llm_routes()
    assert called == []
