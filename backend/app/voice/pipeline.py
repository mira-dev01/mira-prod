"""Builds and runs one Pipecat voice pipeline per call.

Two entry points share the same pipeline-building logic (`_run_pipeline`):
- run_voice_pipeline: real Exotel calls, over a WebSocket carrying Exotel's
  raw-PCM media protocol (see app/api/v1/voice.py).
- run_browser_lead_pipeline: the in-dashboard "Test your agent" feature,
  over WebRTC, for testing without a real phone call.

Both feed into Sarvam STT -> app/voice/language_sync.py (mirrors the guest's
detected speech language onto TTS) -> Groq/Anthropic LLM (function-calling
into app/voice/tools.py, which wraps the unchanged business logic in
app/services/tool_handlers.py) -> Sarvam TTS.
"""

import asyncio
from collections.abc import Awaitable, Callable
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import aiohttp
from fastapi import WebSocket
from openai import APIConnectionError, APIStatusError, RateLimitError
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import EndFrame, ErrorFrame, LLMConfigureOutputFrame, TTSSpeakFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair, LLMUserAggregatorParams
from pipecat.runner.types import CallData
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.services.anthropic.llm import AnthropicLLMService
from pipecat.services.groq.llm import GroqLLMService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.services.sarvam.stt import SarvamSTTService
from pipecat.services.sarvam.tts import SarvamTTSService
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pipecat.turns.user_stop import SpeechTimeoutUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies, default_user_turn_start_strategies
from pipecat.workers.runner import WorkerRunner

from sqlalchemy import select

from app.config import settings
from app.observability import health
from app.database import AsyncSessionLocal
from app.integrations import exotel_client
from app.models.call_quality_event import CALL_SCORECARD_RULE, CallQualityEvent
from app.models.call_session import CallSession
from app.models.property import Property
from app.models.user import User
from app.prompts.system_prompt import (
    DEFAULT_HOST_HANDOFF_PHRASE,
    build_lead_system_prompt,
    build_system_prompt,
    first_message_for,
    lead_first_message_for,
    resolve_host_handoff_phrase,
)
from app.schemas.call_classification import QUALIFIED_CALL_TYPES, ClassificationResult
from app.utils import background as _background
from app.services import (
    payment_service,
    spacez_stay_requests,
    transcript_markers,
    call_classification_service,
    call_coordinator,
    call_scorecard,
    call_service,
    call_summary_email,
    call_summary_service,
    guest_booking_service,
    guest_calling_notification,
    guest_facts,
    guest_memory_service,
    lead_service,
    policy_stance,
    pricing_engine,
    missed_call_service,
    recovery_service,
    relationship_service,
    ticket_service,
    usage_meter,
)
from app.utils.dates import today_ist
from app.voice.relationship_guardrails import RelationshipGuardrails
from app.voice.audio_input_observer import AudioInputContext, AudioInputObserver, BotSpeechTap
from app.voice.backchannel_start_strategy import BackchannelAwareUserTurnStartStrategy
from app.voice.barge_in_ducking import BargeInDuckingProcessor
from app.voice.echo_canceller import EchoCancellerProcessor, EchoReference, tap_output_transport
from app.voice.call_metrics import CallMetricsCollector
from app.voice.conversation_quality import ConversationQuality
from app.voice.conversation_state import ConversationState
from app.voice.conversation_style import ConversationStyleProcessor
from app.voice.end_call_reliability_guard import EndCallReliabilityGuardProcessor
from app.voice.eval_mode import EvalPassthrough, write_eval_metrics
from app.voice import demo_mode
from app.voice.escalation_phrase_guard import EscalationPhraseGuardProcessor
from app.voice.exotel_serializer import DiagnosticExotelFrameSerializer
from app.voice.handoff_signal import register_call, unregister_call, wait_for_handoff_request
from app.voice.language_sync import DEFAULT_TTS_LANGUAGE, LanguageSyncProcessor
from app.voice.low_confidence_transcript_guard import KnownEntities, LowConfidenceTranscriptGuardProcessor
from app.voice.kb_grounding_guard import (
    KnowledgeGroundingGuardProcessor,
    build_portfolio_text,
    build_static_text,
    guest_text_from_context,
    last_guest_utterance,
)
from app.voice.meta_commentary_guard import MetaCommentaryGuardProcessor
from app.voice.premature_end_call_guard import PrematureEndCallGuardProcessor
from app.voice.property_recommendation_guard import PropertyRecommendationGuardProcessor
from app.voice.redundant_context_guard import RedundantContextGuardProcessor
from app.voice.repetition_guard import RepetitionGuardProcessor
from app.voice.response_shape_guard import ResponseShapeValidatorProcessor
from app.voice.ringing_audio import play_busy_message, play_ringing_tone
from app.voice.silence_watchdog import SilenceWatchdogProcessor
from app.voice.slow_tool_filler import SlowToolFillerProcessor
from app.voice.typing_sound import TypingSoundProcessor
from app.voice.state_prompt_sync import StatePromptSyncProcessor
from app.voice.style_compliance_monitor import StyleComplianceMonitor
from app.voice.tools import build_voice_tools
from app.voice.turn_strategies import HybridCompletenessUserTurnStopStrategy
from app.voice.vad import create_vad_analyzer

logger = logging.getLogger(__name__)

# Detached "fire and forget" tasks (Exotel hangup, guest-memory update, summary
# email, host/guest WhatsApps, busy recovery) go through the shared
# app/utils/background.spawn, which keeps a strong reference until each task
# finishes (a bare asyncio.create_task can be garbage collected mid-flight)
# and logs any failure. Aliased here so call sites in this module and the
# existing tests keep their names.
_background_tasks = _background.tasks
_spawn_background_task = _background.spawn


async def _hangup_exotel_call(exotel_call_id: str, trigger: str | None = None) -> None:
    """The one place that calls exotel_client.hangup_call from this module --
    shared by on_pipeline_finished (normal end-of-call) and _run_pipeline's
    own finally block (construction-failure safety net, see its call site's
    comment) so the try/except/log shape and the "call_terminated" log line
    exist exactly once, not duplicated per caller. Always run via
    _spawn_background_task, never awaited inline -- see either call site for
    why (Exotel's REST latency must never gate pipeline/sink teardown).
    Safe to call from both: exotel_client.hangup_call's own per-call_sid
    idempotency guard makes a second call here a same-process no-op, not a
    second real HTTP request."""
    try:
        await exotel_client.hangup_call(exotel_call_id, trigger=trigger)
        logger.info("call_terminated call_id=%s", exotel_call_id)
    except Exception:
        logger.exception("Failed to hang up Exotel call %s", exotel_call_id)


# Defaults (confidence=0.7, min_volume=0.6) let quiet background noise or a
# second voice near the caller's mic register as "user speaking" -- which
# broadcasts an interruption that cuts off the bot's in-progress TTS and
# forces a Sarvam TTS reconnect (~1.3s dead air, confirmed via call logs)
# over what was often just a stray sound, not the caller actually talking.
# Raising confidence/min_volume makes VAD require louder, more confident
# speech before it fires -- filters out background noise without adding
# latency to genuine interruptions.
#
# start_secs raised from pipecat's own default (0.2s) to 0.35s -- 0.2s only
# needs a sound to persist a fifth of a second before VAD confirms "speech
# started" and fires an interruption, closer to a mic bump or a breath than
# real speech. Guest feedback (2026-07-23): the bot was cutting the guest
# off too readily. 0.35s asks for a bit more sustained sound before
# confirming an interruption, without being so long it makes the bot feel
# unresponsive to a genuine interruption -- needs a real call to confirm
# this is the right number, not just a plausible one.
#
# Phase 5D correction: the analyzer built from these params was, until this
# phase, constructed and then handed to TransportParams/FastAPIWebsocketParams
# as vad_analyzer=... -- a field that does NOT exist on TransportParams in
# installed pipecat-ai==1.6.0 (confirmed directly: Pydantic's default
# extra="ignore" silently drops it, no error, no warning, even under
# `python -W error`; `hasattr(constructed_params, "vad_analyzer")` is False).
# vad_analyzer only exists on LLMUserAggregatorParams in this pipecat
# version -- it must have moved there in a pipecat release after this
# constant/comment block was originally written (requirements.txt pins
# pipecat-ai to an unpinned >=1.5.0,<2.0 range). The practical effect: local
# VAD-driven interruption (and any VADUserStartedSpeakingFrame/
# VADUserStoppedSpeakingFrame signal at all) was silently NOT WIRED into the
# live pipeline for an unknown period before this phase -- the guest-facing
# "cuts the guest off too readily" behavior above must have been produced by
# a different mechanism (most likely Sarvam's own STT-side interruption path,
# see _ReconnectingSarvamSTTService) rather than this analyzer, since this
# analyzer was never actually receiving audio. Fixed in this phase by
# constructing the analyzer where it's actually consumed -- see
# _run_pipeline_inner's own vad_analyzer=create_vad_analyzer(_VAD_PARAMS)
# passed into LLMUserAggregatorParams, not the transport. These threshold
# values themselves are UNCHANGED and UNVALIDATED against this newly-real
# code path -- the guest-feedback-driven tuning history above describes
# calls made under the old (also-broken) local-VAD-analyzer-on-transport
# config, not this fixed wiring. Needs real-call validation.
_VAD_PARAMS = VADParams(confidence=0.85, min_volume=0.7, start_secs=0.35)

# Pulled out as a named module constant -- not because
# SilenceWatchdogProcessor's own DEFAULT_SILENCE_TIMEOUT_SECONDS (5.0)
# should change (that default exists for callers that don't care what the
# production value is, e.g. most of this file's own tests), but so this
# specific wired-in production value is directly importable/assertable from
# tests instead of only verifiable by reading _run_pipeline_inner's source.
#
# Full history: confirmed live on 2026-07-23, a guest recalling specific
# dates and phrasing an availability question in Hindi hadn't finished
# formulating their reply by the then-current 5s (their real answer landed
# 4s after the nudge already fired, mid-thought) -- 9.0s was the fix at the
# time. Phase 5A's own investigation found that same generosity was letting
# unresponsive-with-background-noise calls sit open far longer than
# intended, and reduced it to 4.0s as a stopgap, accepting a known risk of
# re-introducing the 2026-07-23 failure mode -- Phase 5A's report was
# explicit that this did NOT fix the underlying problem (any non-blank
# TranscriptionFrame, including a background/non-guest one, still reset the
# timer), only shortened how long the symptom could persist per cycle.
#
# Phase 5D restored this to 9.0s. Root-caused and fixed the ACTUAL problem
# instead: a real, previously-silent bug where local VAD was never wired
# into the live pipeline at all (see _VAD_PARAMS's own comment for the full
# story). With VAD genuinely live, SilenceWatchdogProcessor no longer resets
# its strike counter on raw TranscriptionFrame -- it resets only on
# UserStoppedSpeakingFrame (a pipecat-confirmed COMPLETED guest turn, not
# mere audio activity), and even then not for a turn the repetition-shadow
# signal flags as a repeated/background pattern (see silence_watchdog.py's
# own module docstring for the full mechanism). This closes the actual gap
# Phase 5A's 4.0s stopgap could only ever shorten, so the 2026-07-23
# mid-thought-cutoff risk that motivated 9.0s in the first place no longer
# needs to be traded against it -- restoring the more generous value is safe
# again. See silence_watchdog.py's own docstring for the complete mechanism
# and this phase's final report for the full investigation.
_SILENCE_WATCHDOG_TIMEOUT_SECONDS = 9.0

# Per-host voice gender (User.agent_voice_gender, "female" | "male") maps to
# one representative Sarvam bulbul:v3 speaker name each -- the v3 speaker
# enum itself carries no gender metadata (unlike the older v2 enum, which
# did), so this mapping is MIRA's own. "female" keeps settings.sarvam_tts_speaker
# ("roopa") as the fallback so an unset/unrecognized gender behaves exactly
# as it did before this field existed.
VOICE_BY_GENDER = {
    "female": settings.sarvam_tts_speaker,
    "male": "shubh",
}


def _pick_groq_model() -> str:
    """First model in settings.groq_models that app.main's periodic
    _check_llm_health hasn't marked down (e.g. via a 429 from hitting a
    model's per-account rate limit -- paid Groq plan as of 2026-07-07, not
    free tier, but not unlimited). Falls back to the first model in the list
    if health data isn't populated yet (cold start, before the first check
    has run) -- same as the pre-fallback-chain default behavior."""
    from app.main import llm_health

    for model in settings.groq_models:
        health = llm_health.get(model)
        if health is None or health.get("ok"):
            return model
    # Every model in the chain is marked down -- still return the top-priority
    # one rather than raising. A live 429 with retry/backoff is a better
    # outcome for a caller mid-call than the pipeline failing to build at all.
    return settings.groq_models[0]


def _marks_model_down(error: BaseException) -> bool:
    """Whether a failure should mark the model down in llm_health, i.e. steer
    EVERY new call away from it until the 60s health check clears it. Only a
    rate limit (the original, proven case) or a retired model id (404) does.
    A one-off 5xx, a dropped connection, or this call's own first-chunk
    deadline fails over for THIS turn only: marking the primary model down on
    a blip would pin other callers to a weaker fallback model (poor at tool
    calling) for up to a minute. A genuinely dead provider is still caught by
    the periodic health check."""
    if isinstance(error, RateLimitError):
        return True
    return isinstance(error, APIStatusError) and error.status_code == 404


def _is_failover_error(error: BaseException) -> bool:
    """Whether a failed Groq completion is worth retrying on the NEXT model
    in the chain. Rate limits were always handled; the rest were not, so a
    provider 5xx, a dropped connection, a request timeout or a stalled
    first token left the guest in dead air until the turn gave up.

    Retryable: 429; any 5xx/408 (provider-side); 404 (a model id Groq has
    retired -- the next model can still answer); connection errors and
    timeouts (APITimeoutError is an APIConnectionError); and our own
    first-chunk deadline (asyncio.TimeoutError). NOT retryable: other 4xx
    (400 bad request, 401/403 auth) -- those are about the request or the
    key, not the model, so retrying elsewhere only adds latency.
    """
    if isinstance(error, (RateLimitError, APIConnectionError, asyncio.TimeoutError)):
        return True
    if isinstance(error, APIStatusError):
        return error.status_code >= 500 or error.status_code in (404, 408)
    return False


_NO_FIRST_CHUNK = object()


class _PeekedStream:
    """A completion stream whose first chunk has already been read (to prove
    the model is actually producing output), handed back to pipecat as an
    ordinary async-iterable with close(): replays that chunk, then the rest.
    """

    def __init__(self, stream, iterator, first_chunk):
        self._stream = stream
        self._iterator = iterator
        self._first_chunk = first_chunk

    def __aiter__(self):
        return self._replay()

    async def _replay(self):
        if self._first_chunk is not _NO_FIRST_CHUNK:
            yield self._first_chunk
        async for chunk in self._iterator:
            yield chunk

    async def close(self) -> None:
        await _close_stream_quietly(self._stream, self._iterator)


async def _close_stream_quietly(stream, iterator=None) -> None:
    """Best-effort close of a completion stream (and its iterator, first, so
    cleanup cascades through httpx's nested generators). Never raises."""
    try:
        if iterator is not None and hasattr(iterator, "aclose"):
            await iterator.aclose()
        if hasattr(stream, "close"):
            await stream.close()
        elif hasattr(stream, "aclose"):
            await stream.aclose()
    except Exception:
        logger.debug("Ignoring error while closing LLM stream", exc_info=True)


# Spoken (deterministically, never LLM-generated) while the voice LLM fails over
# to the next model, so the guest hears Mira is still on it instead of dead air.
# Same conventions as slow_tool_filler.py: fixed lines, rotated per call,
# English only (no safe gender-correct Hindi line exists in this codebase yet --
# see that module's language note), append_to_context=False so the model never
# sees them and simply continues the conversation when its reply arrives.
_LLM_FAILOVER_FILLER_TEXTS = [
    "One moment please.",
    "Just a second, let me check that.",
    "Bear with me for just a moment.",
]
# Spoken only when EVERY model in the chain failed -- the one case where no
# real reply is coming. It hands the turn back to the guest instead of leaving
# them in silence (or being nudged with "Hello? Are you there?" for a gap Mira
# caused), so the conversation carries on from where it was.
_LLM_TOTAL_FAILURE_TEXT = "Sorry, I'm having a little trouble on my end. Could you please say that once more?"


class _ReplyGap:
    """Bridges the dead air while the voice LLM fails over, for ONE turn.

    - The first failover speaks a short filler (once per turn, however many
      models are tried) and holds the silence watchdog, so a slow retry is
      never mistaken for an unresponsive guest ("Hello? Are you there?").
    - If every model fails, it hands the turn back with a spoken apology.
    - close() always releases the hold, including when the guest interrupts
      (cancellation), so the watchdog is never left disabled.
    Both spoken lines use append_to_context=False: the model's context stays
    exactly as it was, so a successful retry answers the guest's actual
    question as if nothing happened.
    """

    def __init__(self, service: "_FallbackGroqLLMService") -> None:
        self._service = service
        self._filler_spoken = False
        self._held = False

    async def on_failover(self) -> None:
        if self._filler_spoken:
            return
        self._filler_spoken = True
        service = self._service
        if service._hold_nudges is not None:
            try:
                await service._hold_nudges()
                self._held = True
            except Exception:
                logger.exception("Could not hold the silence watchdog for an LLM failover")
        index = service._next_failover_filler_index
        service._next_failover_filler_index += 1
        text = _LLM_FAILOVER_FILLER_TEXTS[index % len(_LLM_FAILOVER_FILLER_TEXTS)]
        try:
            await service.push_frame(TTSSpeakFrame(text, append_to_context=False))
            logger.info("llm_failover_filler_spoken")
        except Exception:
            logger.exception("Could not speak the LLM failover filler")

    async def on_total_failure(self) -> None:
        try:
            await self._service.push_frame(TTSSpeakFrame(_LLM_TOTAL_FAILURE_TEXT, append_to_context=False))
            logger.warning("llm_total_failure_apology_spoken")
        except Exception:
            logger.exception("Could not speak the LLM total-failure line")

    def close(self) -> None:
        if self._held and self._service._release_nudges is not None:
            try:
                self._service._release_nudges()
            except Exception:
                logger.exception("Could not release the silence watchdog hold")
            self._held = False


class _FallbackGroqLLMService(GroqLLMService):
    """GroqLLMService that retries a live 429 against the next model in
    settings.groq_models immediately, in the same call, instead of failing
    the turn and waiting for the next 60s app.main._check_llm_health pass to
    notice and reroute (see _pick_groq_model). The 60s health check still
    runs and still front-loads calls onto a known-good model -- this only
    covers the gap where a model goes bad *between* checks, which is
    exactly what produced the 429 in production logs on 2026-07-04.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Wired by _run_pipeline_inner once the silence watchdog exists (see
        # set_reply_gap_hooks); None in tests / when no watchdog is in play.
        self._hold_nudges = None
        self._release_nudges = None
        self._next_failover_filler_index = 0

    def set_reply_gap_hooks(self, *, hold_nudges, release_nudges) -> None:
        """hold_nudges: async callable; release_nudges: sync callable. Used by
        _ReplyGap to keep the silence watchdog quiet while a failover retry
        is in flight."""
        self._hold_nudges = hold_nudges
        self._release_nudges = release_nudges

    def create_client(self, api_key=None, base_url=None, **kwargs):
        # BaseOpenAILLMService.create_client (the implementation
        # GroqLLMService.create_client delegates to) builds AsyncOpenAI(...)
        # from only its named params -- it accepts **kwargs but never
        # forwards them, so passing max_retries here would silently be
        # dropped. Building the client directly is the only way to actually
        # set it.
        #
        # Why it matters: AsyncOpenAI retries a 429 internally by default
        # (max_retries=2, with backoff that can honor Groq's Retry-After
        # header -- sometimes several seconds) before ever raising
        # RateLimitError up to get_chat_completions below. Left at the
        # default, the SDK would blindly re-hit the SAME already-rate-limited
        # model twice before this class gets a chance to move to the next
        # model in the chain -- exactly the multi-second live-call delay this
        # fallback exists to avoid. max_retries=0 makes a 429 raise
        # immediately so the only retry that happens is the fast, cross-model
        # one below.
        import httpx
        from openai import AsyncOpenAI, DefaultAsyncHttpxClient

        # timeout: the SDK default is 10 MINUTES with no read bound, so a
        # provider that accepted the request and then went quiet stalled the
        # turn forever. connect is short (a dead provider should fail over
        # in a couple of seconds); read bounds the gap BETWEEN chunks, i.e.
        # a stream that stalls mid-reply. The tighter time-to-first-chunk
        # deadline that drives failover lives in get_chat_completions.
        return AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
            timeout=httpx.Timeout(10.0, connect=3.0),
            http_client=DefaultAsyncHttpxClient(
                limits=httpx.Limits(max_keepalive_connections=100, max_connections=1000, keepalive_expiry=None)
            ),
        )

    async def get_chat_completions(self, context):
        gap = _ReplyGap(self)
        try:
            return await self._complete_with_failover(context, gap)
        except Exception:
            # Every model failed (or a non-retryable error): no reply is
            # coming, so hand the turn back to the guest out loud rather than
            # leaving silence. CancelledError (the guest interrupting) is a
            # BaseException and deliberately not caught here.
            await gap.on_total_failure()
            raise
        finally:
            gap.close()

    async def _complete_with_failover(self, context, gap: "_ReplyGap"):
        from app.main import llm_health

        # Start from whichever model _build_llm already picked (the first
        # one _pick_groq_model found healthy) rather than restarting from
        # settings.groq_models[0] -- otherwise a call that correctly started
        # on a fallback model (because the top-priority one was already
        # marked down by the periodic health check) would get silently
        # bounced back to that known-bad model here on every single turn.
        starting_model = self._settings.model
        ordered_models = [starting_model, *[m for m in settings.groq_models if m != starting_model]]

        last_error: BaseException | None = None
        last_index = len(ordered_models) - 1

        for index, model in enumerate(ordered_models):
            self._settings.model = model
            # reasoning_format isn't a typed parameter on the OpenAI/Groq SDK's
            # AsyncCompletions.create() -- passing it as a bare kwarg (like
            # reasoning_effort, which IS typed) raises "unexpected keyword
            # argument" on every single completion call, confirmed live (the
            # guest got no response at all, repeatedly, for the whole call).
            # extra_body is the SDK's own sanctioned escape hatch for
            # provider-specific fields outside its typed surface -- it merges
            # into the raw outgoing JSON body instead of being validated as a
            # named parameter.
            self._settings.extra = (
                {"reasoning_effort": "low", "extra_body": {"reasoning_format": "hidden"}}
                if "gpt-oss" in model
                else {}
            )
            # Every model but the last must prove it is producing output
            # within the first-chunk deadline, or we move on to the next one.
            # The last has nowhere left to go, so it gets a longer leash
            # rather than being cut off into certain silence.
            deadline = settings.llm_first_chunk_timeout_seconds * (3 if index == last_index else 1)
            try:
                return await asyncio.wait_for(self._open_stream_and_peek(context), timeout=deadline)
            except Exception as e:
                if not _is_failover_error(e):
                    raise
                logger.warning(
                    "Groq model %s failed mid-call (%s: %s), trying next in chain",
                    model,
                    type(e).__name__,
                    str(e) or "no response within %.1fs" % deadline,
                )
                if _marks_model_down(e):
                    llm_health[model] = {
                        "ok": False,
                        "latency_s": None,
                        "checked_at": datetime.now(timezone.utc).isoformat(),
                        "error": str(e) or type(e).__name__,
                    }
                last_error = e
                if index < last_index:
                    # Another model is about to be tried: cover the gap.
                    await gap.on_failover()

        # Every model in the chain failed within this single call -- raise the
        # last error rather than looping forever or silently returning
        # nothing, same failure mode as before this fallback existed.
        raise last_error

    async def _open_stream_and_peek(self, context):
        """Opens the completion and waits for its first chunk, so a model that
        accepts the request and then never answers is detected here (and
        failed over) instead of leaving the guest in silence. Closes the
        half-open stream if the caller's deadline cancels this mid-wait."""
        stream = await super().get_chat_completions(context)
        iterator = stream.__aiter__()
        try:
            first_chunk = await iterator.__anext__()
        except StopAsyncIteration:
            first_chunk = _NO_FIRST_CHUNK
        except BaseException:
            await _close_stream_quietly(stream, iterator)
            raise
        return _PeekedStream(stream, iterator, first_chunk)


class _ReconnectingSarvamSTTService(SarvamSTTService):
    """SarvamSTTService.run_stt has no reconnect-on-failure logic at all --
    confirmed live on 2026-07-20: Sarvam closed the STT websocket
    server-side mid-call (close code 1000, reason "ASR model call failed",
    a transient failure on Sarvam's own backend), and every subsequent
    audio chunk immediately re-raised the same error against the now-dead
    socket, forever -- 500+ identical ErrorFrames logged within 4 seconds,
    with the guest's audio silently dropped and Mira never responding again
    for the rest of the call. _connect/_disconnect are already pipecat's own
    sanctioned reconnect pair (SarvamSTTService calls them itself when
    settings or the prompt change mid-call -- see _update_settings/
    _set_prompt), so reusing them here for a dead-connection error follows
    the same pattern rather than inventing a new one.
    """

    _RECONNECT_COOLDOWN_SECONDS = 3.0

    def __init__(self, *args, audio_input_context: AudioInputContext | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._stt_reconnecting = False
        self._stt_last_reconnect_attempt = 0.0
        self._audio_input_context = audio_input_context

    async def _handle_message(self, message):
        # Phase 1A telemetry, observation only: counts Sarvam's server-side
        # VAD events (START_SPEECH/END_SPEECH) before the parent handles them
        # unchanged. The parent logs these at DEBUG only, so without this
        # there is no production-visible way to tell whether Sarvam's own VAD
        # is active and broadcasting interruptions (vad_signals is unset, so
        # it's whatever Sarvam's server defaults to).
        if self._audio_input_context is not None:
            try:
                if getattr(message, "type", None) == "events":
                    signal = getattr(getattr(message, "data", None), "signal_type", None)
                    self._audio_input_context.note_sarvam_vad_event(signal)
            except Exception:
                logger.exception("sarvam_vad_event_telemetry_failed")
        await super()._handle_message(message)

    async def run_stt(self, audio: bytes):
        import time

        async for frame in super().run_stt(audio):
            if isinstance(frame, ErrorFrame) and "Error sending audio to Sarvam" in (frame.error or ""):
                now = time.monotonic()
                if (
                    not self._stt_reconnecting
                    and (now - self._stt_last_reconnect_attempt) > self._RECONNECT_COOLDOWN_SECONDS
                ):
                    self._stt_reconnecting = True
                    self._stt_last_reconnect_attempt = now
                    logger.warning("Sarvam STT connection appears dead -- reconnecting: %s", frame.error)
                    # A recovered drop is a warning (3+ in 5 min = degraded);
                    # a failed reconnect is a real failure.
                    health.record("sarvam_stt", "warn", error=frame.error, kind="connection_dropped", op="reconnect")
                    try:
                        await self._disconnect()
                        await self._connect()
                        logger.info("Sarvam STT reconnected successfully")
                    except Exception as exc:
                        logger.exception("Failed to reconnect Sarvam STT")
                        health.record("sarvam_stt", "error", error=exc, kind="reconnect_failed", op="reconnect")
                    finally:
                        self._stt_reconnecting = False
                # Swallow this specific error frame instead of forwarding it --
                # on a genuinely dead connection it would otherwise repeat for
                # every single audio chunk (confirmed live: every ~100ms) and
                # drown out every other log line for the rest of the call.
                continue
            yield frame


def _temperature_setting() -> dict:
    """settings.llm_temperature as Settings kwargs ({} = provider default)."""
    if settings.llm_temperature is None or settings.llm_temperature < 0:
        return {}
    return {"temperature": settings.llm_temperature}


def _build_llm():
    if settings.llm_provider == "anthropic":
        return AnthropicLLMService(
            api_key=settings.anthropic_api_key,
            settings=AnthropicLLMService.Settings(model=settings.anthropic_model),
        )
    if settings.llm_provider == "openrouter":
        return _build_openrouter_llm()
    # openai/gpt-oss-120b (and the other models in groq_models) default to
    # "medium" reasoning effort on Groq, which adds a hidden chain-of-thought
    # pass before every reply -- a real source of multi-second latency on a
    # phone call. "low" trades reasoning depth for speed, which is the right
    # tradeoff for live conversational replies.
    #
    # If every model in settings.groq_models is marked down in llm_health
    # (e.g. Groq is down account-wide, not just one model's rate limit),
    # OpenRouter -- when configured -- is the last resort rather than
    # retrying the same rate-limited Groq model the caller would otherwise
    # be stuck waiting on.
    from app.main import llm_health

    if settings.openrouter_api_key and all(
        not llm_health.get(model, {}).get("ok", True) for model in settings.groq_models
    ):
        logger.warning("All Groq models marked down in llm_health -- falling back to OpenRouter for this call")
        return _build_openrouter_llm()

    model = _pick_groq_model()
    # reasoning_effort/reasoning_format are gpt-oss-specific -- other models
    # in the fallback chain (e.g. qwen/qwen3.8-27b) reject them outright
    # with a 400, which would break the exact call this fallback exists to
    # save. reasoning_format="hidden" is required, not cosmetic: without it,
    # Groq's gpt-oss models default to embedding their raw chain-of-thought
    # directly in the same content field as the actual reply (confirmed
    # live -- guest heard "User wants to confirm booking. We need to
    # finalize..." spoken as part of the response), since pipecat's
    # GroqLLMService has no separate handling for a reasoning channel and
    # just speaks whatever comes back in content. It must be passed via
    # extra_body, not as a bare kwarg -- unlike reasoning_effort, it isn't a
    # parameter the OpenAI/Groq SDK's create() actually recognizes, and a
    # bare kwarg it doesn't recognize raises "unexpected keyword argument" on
    # every single completion call (confirmed live -- this broke ALL
    # responses for an entire call, not just leaked reasoning text).
    # extra_body is the SDK's own sanctioned escape hatch for exactly this.
    extra = (
        {"reasoning_effort": "low", "extra_body": {"reasoning_format": "hidden"}} if "gpt-oss" in model else {}
    )
    return _FallbackGroqLLMService(
        api_key=settings.groq_api_key,
        # max_completion_tokens caps a single reply -- the Groq path had no
        # cap at all until this fix. Confirmed live 2026-07-27: a single turn
        # on a long, noisy (mixed-script, low-signal) call came back as 3072
        # completion tokens -- the same clarifying question paraphrased
        # dozens of times back to back, all spoken to the guest -- versus a
        # normal reply's tens of tokens. reasoning_format="hidden" above was
        # working correctly on that same completion (reasoning tokens were
        # separately reported, not the cause) -- this was the model's actual
        # answer content degenerating into repetition, a distinct failure
        # mode. 400 gives real headroom over the longest legitimate single
        # turn (e.g. describing three recommended properties in one sentence
        # each) while making a multi-thousand-token repetition loop
        # impossible -- it gets hard-truncated instead of running away.
        # GroqLLMSettings is a dataclass field, set once here and never
        # touched by _FallbackGroqLLMService's per-model retry loop (which
        # only reassigns .model/.extra), so it stays capped across every
        # model in the fallback chain, not just the first one tried.
        settings=GroqLLMService.Settings(
            model=model, extra=extra, max_completion_tokens=400, **_temperature_setting()
        ),
    )


def _build_openrouter_llm():
    # OpenRouter is OpenAI-compatible -- same trick GroqLLMService itself
    # uses (OpenAILLMService pointed at a different base_url). Swapping
    # models (GPT-4.1, Claude, Llama, ...) is just changing
    # openrouter_model, no new integration code per model.
    #
    # max_completion_tokens is capped explicitly because OpenRouter's
    # free-tier credit check rejects a request based on the *requested*
    # ceiling (defaults to 65536, unbounded), not actual usage. 500 was
    # the first value tried (when the account had ~$0 balance) and
    # turned out too tight -- real replies were getting cut off
    # mid-sentence. 900 still safely excludes runaway-length output on a
    # phone call, with real margin over what a property-recommendation
    # or pricing-breakdown reply actually needs.
    #
    # reasoning_effort is a property of gpt-oss itself (defaults to
    # "medium", a hidden chain-of-thought pass that adds latency), not
    # something specific to Groq's hosting of it -- carry the same fix
    # over when this model is reached via OpenRouter instead.
    #
    # reasoning: {"exclude": true} is OpenRouter's own unified param for
    # dropping reasoning tokens from the response entirely -- the equivalent
    # of Groq's reasoning_format="hidden" (see _build_llm's comment on that).
    # Without it, gpt-oss-120b via OpenRouter returns raw harmony-format
    # chain-of-thought inline in the same `content` field pipecat's
    # OpenAILLMService just speaks verbatim -- confirmed live 2026-07-27:
    # "We need to recommend properties for 10 guests, 3 nights... Use
    # recommend_properties with num_guests maybe 5?" was spoken directly to
    # a guest. This path is reachable in production: OPENROUTER_MODEL is
    # configured to openai/gpt-oss-120b as the last-resort fallback when
    # every Groq model in the chain is rate-limited. Must go in extra_body,
    # not as a bare kwarg -- same reasoning as reasoning_format above, it
    # isn't a parameter the OpenAI-compatible SDK's create() recognizes.
    extra = (
        {"reasoning_effort": "low", "extra_body": {"reasoning": {"exclude": True}}}
        if "gpt-oss" in settings.openrouter_model
        else {}
    )
    return OpenAILLMService(
        api_key=settings.openrouter_api_key,
        base_url="https://openrouter.ai/api/v1",
        settings=OpenAILLMService.Settings(
            model=settings.openrouter_model, max_completion_tokens=900, extra=extra, **_temperature_setting()
        ),
    )


# Matches call_coordinator.renew()'s own long-standing docstring ("Renewed
# roughly every 20-30s"); DEFAULT_LEASE_TTL is 45s, so this cadence leaves a
# wide safety margin against a single missed tick.
_LEASE_RENEWAL_INTERVAL_SECONDS = 20

# Spoken exactly once, deterministically (queued directly as a
# TTSSpeakFrame, same "bot speaks first" mechanism the initial greeting
# already uses -- see _on_connected_greeting below -- never an LLM request),
# when a live call's host has successfully claimed Take Call.
#
# The DEFAULT is fixed text -- CLAUDE.md's own documented anti-pattern is
# regex-patching individual bad LLM phrasings after the fact; the durable
# fix used here is the same one applied to escalation acknowledgements
# (app/voice/escalation_phrase_guard.py): a known, deterministic line
# rather than asking the LLM to generate/paraphrase anything. A host MAY
# override the exact wording via User.agent_handoff_phrase (a "loop in the
# host" variant is rejected at write time and falls back to the default at
# read time -- see system_prompt.resolve_host_handoff_phrase); the value is
# resolved once at pipeline start in _run_pipeline and threaded through as
# host_handoff_phrase, never re-fetched mid-call. It is still a fixed
# string for the duration of any one call, still never LLM-generated.
_HOST_HANDOFF_PHRASE = DEFAULT_HOST_HANDOFF_PHRASE

# EndFrame.reason sentinel (see pipecat's own EndFrame/CancelFrame -- both
# carry an optional `reason`) -- read back inside on_pipeline_finished to
# distinguish an intentional host handoff from every other way a call ends
# (caller hangup, silence-watchdog timeout, end_call tool, a construction
# failure). Deliberately NOT a new instance/closure-captured flag: reusing
# the frame's own native field means the "why did this call end" signal
# travels through the exact same mechanism pipecat already uses to reach
# on_pipeline_finished, instead of adding a second, parallel channel for
# the same information.
_HOST_HANDOFF_END_REASON = "host_handoff"

# Phase 2: same EndFrame.reason pattern as _HOST_HANDOFF_END_REASON above --
# distinguishes a hard-ceiling-triggered end in logs/on_pipeline_finished
# from every other termination path (silence watchdog, end_call, caller
# hangup, construction failure), purely for observability. Does not change
# on_pipeline_finished's behavior at all (unlike _HOST_HANDOFF_END_REASON,
# which skips the Exotel hangup) -- a hard-ceiling end is a normal call end
# in every other respect and must still hang up Exotel and run the usual
# finalize/classify/summarize/cleanup sequence.
_MAX_CALL_DURATION_END_REASON = "max_call_duration_exceeded"


def _is_host_handoff_frame(frame) -> bool:
    """Pure, standalone (no pipecat runtime required) so this one decision
    -- was THIS terminal frame an intentional host handoff, as opposed to
    every other way a call ends -- is directly unit-testable without
    constructing a real pipeline/worker/frame instance. getattr(...,
    None): CancelFrame/EndFrame both carry `reason`, but nothing guarantees
    every possible terminal frame type does, so this must not assume the
    attribute exists (a plain object() or a frame type that never sets
    `reason` must return False here, not raise)."""
    return getattr(frame, "reason", None) == _HOST_HANDOFF_END_REASON


class _HandoffOutcome:
    """A single mutable field, passed BY REFERENCE from _run_pipeline into
    _run_pipeline_inner, purely so _run_pipeline's own finally block (which
    has no visibility into on_pipeline_finished's local `frame` -- that
    closure lives entirely inside _run_pipeline_inner) can learn whether
    THIS call ended via an intentional host handoff, without a second
    parallel "why did it end" mechanism. _run_pipeline_inner's own
    on_pipeline_finished handler is the only writer (see
    _HOST_HANDOFF_END_REASON's own comment for why it reads this off
    frame.reason rather than tracking it independently); _run_pipeline's
    finally block is the only reader. A plain class instance, not a dict/
    list, so the one field has a name instead of an index -- deliberately
    not reusing CallSession.handoff_status for this in-process signal:
    that column is the durable, cross-request state Phase 6 already claims
    atomically in Postgres; this is a same-call-stack, same-process detail
    of how THIS pipeline invocation is currently unwinding, needed for
    exactly one decision (does the finally block's OWN safety-net
    hangup_call still fire) and nothing else."""

    is_host_handoff: bool = False


async def _renew_call_lease_periodically(
    host_user_id: uuid.UUID, property_id: uuid.UUID | None, token: str
) -> None:
    """Keeps a CallCoordinator lease alive for the duration of a live call.
    Runs as a background task started alongside the pipeline and cancelled
    in _run_pipeline's finally block, same lifecycle as ringing_audio_task.

    Redis migration: no DB session at all anymore -- call_coordinator.renew()
    is a single Redis round trip (one atomic Lua EVAL), not a Postgres
    UPDATE, so there is no per-tick session to open/close the way the old
    Postgres-backed version needed. token is the fencing credential
    call_coordinator.acquire() issued; renewal only succeeds if it still
    matches the currently-stored lease (see call_coordinator.py's module
    docstring on why this must be token-checked, not just holder_ref-keyed).

    Fails open: a renewal failure (Redis outage, or the lease already
    reclaimed by a different caller because it genuinely expired) is logged
    and this loop simply stops -- it must never raise into the live call.
    Losing lease protection mid-call is a real but bounded downside (a
    subsequent busy-rejection could wrongly fall through to START_PIPELINE);
    crashing the guest's live call to protect a lease would be strictly
    worse.
    """
    try:
        while True:
            await asyncio.sleep(_LEASE_RENEWAL_INTERVAL_SECONDS)
            new_expiry = await call_coordinator.renew(host_user_id, property_id, token)
            if new_expiry is None:
                logger.warning(
                    "CallCoordinator lease renewal found no active lease for host_user_id=%s property_id=%s",
                    host_user_id,
                    property_id,
                )
                return
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception(
            "CallCoordinator lease renewal failed for host_user_id=%s property_id=%s", host_user_id, property_id
        )


class _PostCallStepSkipped(Exception):
    """Raised by _PostCallSteps.require() when a step's input is missing."""


class _PostCallSteps:
    """Runs each post-call step on its own, so one failure cannot take the
    rest of on_pipeline_finished down with it.

    The handler used to run classification, summary, ticket reconciliation,
    telemetry, lead backfill and lead cleanup as one straight line: the first
    exception skipped everything after it, and pipecat logged a single line
    with no traceback. Now each step is isolated: a failure is logged WITH its
    traceback, the shared DB session is rolled back (a failed statement leaves
    it unusable for the next step), and the remaining steps still run. A step
    that depends on an earlier result calls require() and is skipped -- not
    run with a guess -- when that result is missing; in particular lead
    cleanup must never run on an unknown classification, or a real lead could
    be deleted as "unqualified".
    """

    def __init__(self, call_session_id: uuid.UUID) -> None:
        self._call_session_id = call_session_id
        self.completed: list[str] = []
        self.failed: list[str] = []
        self.skipped: list[str] = []

    @staticmethod
    def require(value, what: str) -> None:
        if value is None:
            raise _PostCallStepSkipped(f"{what} unavailable")

    @asynccontextmanager
    async def step(self, name: str, db=None):
        try:
            yield
        except _PostCallStepSkipped as skip:
            self.skipped.append(name)
            logger.warning(
                "post_call_step_skipped step=%s call_session_id=%s reason=%s", name, self._call_session_id, skip
            )
        except Exception:
            self.failed.append(name)
            logger.exception("post_call_step_failed step=%s call_session_id=%s", name, self._call_session_id)
            if db is not None:
                try:
                    await db.rollback()
                except Exception:
                    logger.exception("post_call_rollback_failed step=%s", name)
        else:
            self.completed.append(name)

    def log_summary(self) -> None:
        log = logger.warning if (self.failed or self.skipped) else logger.info
        log(
            "post_call_steps call_session_id=%s completed=%s failed=%s skipped=%s",
            self._call_session_id,
            self.completed,
            self.failed,
            self.skipped,
        )


class _CallLeaseGuard:
    """Releases a call's CallCoordinator lease exactly once, from whichever
    teardown path gets there first.

    The lease used to be released only in _run_pipeline's `finally`, which
    runs after runner.run() returns -- i.e. after on_pipeline_finished has
    finished its post-call work (classification + summary LLM calls, ticket
    reconciliation, telemetry writes: many seconds). A guest who hung up and
    redialed straight away was told "busy" for that whole window even though
    nothing about the line was occupied any more. The line is free the moment
    the guest is gone, so release is now also triggered at that moment
    (transport client-disconnect, and the start of on_pipeline_finished);
    the `finally` release remains as the safety net for every other exit
    (a construction failure, a crash). All callers go through release(), so
    the lease-release + availability-recovery trigger below can only ever
    run once per call.

    Never raises: it is called from teardown paths that must not be derailed
    by Redis being unreachable (CallCoordinator.release already fails open).
    """

    def __init__(
        self,
        host_user_id: uuid.UUID,
        property_id: uuid.UUID | None,
        token: str | None,
        renewal_task: asyncio.Task | None = None,
    ) -> None:
        self._host_user_id = host_user_id
        self._property_id = property_id
        self._token = token
        self._renewal_task = renewal_task
        self._released = False

    async def release(self, reason: str) -> None:
        if self._token is None or self._released:
            return
        # Flag first: a second teardown path arriving while the Redis call
        # below is in flight must see "already handled" and return, not
        # issue a duplicate release.
        self._released = True
        if self._renewal_task is not None and not self._renewal_task.done():
            self._renewal_task.cancel()

        try:
            lease_actually_released = await call_coordinator.release(
                self._host_user_id, self._property_id, self._token
            )
        except Exception:
            lease_actually_released = False
            logger.exception(
                "Failed to release CallCoordinator lease for host_user_id=%s property_id=%s",
                self._host_user_id,
                self._property_id,
            )
        logger.info(
            "call_lease_release reason=%s released=%s host_user_id=%s property_id=%s",
            reason,
            lease_actually_released,
            self._host_user_id,
            self._property_id,
        )

        # Busy Call Recovery, availability half: fires ONLY when THIS call's
        # release() actually freed the (host, property) lease (True only for
        # that case -- False for a Redis outage, a stale token, or a token
        # that never held anything). CallCoordinator/lease state is
        # deliberately the trigger, not "pipeline finished" -- a call that
        # never held the lease must never tell a busy-recovery guest "Mira
        # is available now" while Mira is, per CallCoordinator, still busy.
        # Detached (_spawn_background_task): process_availability_recovery
        # does its own WhatsApp sends, which must never delay teardown.
        if lease_actually_released:
            logger.info(
                "availability_processing_triggered host_user_id=%s property_id=%s",
                self._host_user_id,
                self._property_id,
            )
            _spawn_background_task(
                recovery_service.process_availability_recovery(self._host_user_id, self._property_id)
            )


async def _run_pipeline(
    transport: BaseTransport,
    property_id: uuid.UUID | None,
    call_session_id: uuid.UUID,
    host_user_id: uuid.UUID,
    system_prompt: str,
    first_message: str,
    caller_number: str | None = None,
    property_name: str | None = None,
    guest_profile_id: uuid.UUID | None = None,
    guest_known_name: str | None = None,
    exotel_call_id: str | None = None,
    ringing_audio_task: asyncio.Task | None = None,
    voice_gender: str = "female",
    call_lease_token: str | None = None,
    host_handoff_phrase: str = _HOST_HANDOFF_PHRASE,
    eval_mode: bool = False,
    recall_facts: tuple[str, ...] = (),
) -> None:
    # NOTE: we deliberately do NOT create a Lead row up front. Doing so gave
    # every connection attempt its own empty lead, and a browser/ICE
    # reconnect (a second, short-lived call session that never reaches
    # on_pipeline_finished) would leave its empty row uncleaned -- surfacing
    # as a phantom "unknown guest" duplicate next to the real, enriched lead.
    # A lead now comes into existence only from real qualification during the
    # call (update_lead / escalate_to_host, both keyed by call_session_id, so
    # exactly one row per session), and the caller's phone / the property
    # discussed are backfilled onto it at call end (see on_pipeline_finished).
    # A call where the agent captured nothing simply leaves no lead behind.
    #
    # Cleanup-pass fix: call_coordinator.DEFAULT_LEASE_TTL is 45s, and
    # nothing previously renewed the lease during a live call -- any real
    # call longer than 45s silently lost its CallCoordinator lease mid-call,
    # so a second incoming call to the same host/property after that point
    # was wrongly given START_PIPELINE instead of BUSY_RECOVERY. This starts
    # the same periodic renewal call_coordinator.renew()'s own docstring
    # always assumed existed ("Renewed roughly every 20-30s by a caller
    # during a live call"); cancelled in the finally block below alongside
    # the existing release() call.
    renewal_task = (
        asyncio.create_task(_renew_call_lease_periodically(host_user_id, property_id, call_lease_token))
        if call_lease_token is not None
        else None
    )
    lease_guard = _CallLeaseGuard(host_user_id, property_id, call_lease_token, renewal_task)
    handoff_outcome = _HandoffOutcome()
    # Services that already failed during this call (health is counted per
    # call, not per error -- see _run_pipeline_inner's on_error handlers).
    failed_services: set[str] = set()
    try:
        await _run_pipeline_inner(
            transport,
            property_id,
            call_session_id,
            host_user_id,
            system_prompt,
            first_message,
            caller_number=caller_number,
            property_name=property_name,
            guest_profile_id=guest_profile_id,
            guest_known_name=guest_known_name,
            exotel_call_id=exotel_call_id,
            ringing_audio_task=ringing_audio_task,
            voice_gender=voice_gender,
            handoff_outcome=handoff_outcome,
            host_handoff_phrase=host_handoff_phrase,
            failed_services=failed_services,
            release_call_lease=lease_guard.release,
            eval_mode=eval_mode,
            recall_facts=recall_facts,
        )
    except asyncio.CancelledError:
        # Not a system failure -- normal shutdown path (e.g. worker restart,
        # a client-disconnect-triggered cancel racing this same call stack).
        # Re-raised untouched, same as every other CancelledError handler in
        # this module; the CallSession is left exactly as on_pipeline_
        # finished (if it ran) or CancelFrame handling already left it.
        raise
    except Exception as pipeline_exc:
        # A genuine mid-call crash (STT/LLM/TTS/Pipeline construction
        # failure, an unhandled exception inside a frame processor) never
        # reaches on_pipeline_finished at all -- see that handler's own
        # registration inside _run_pipeline_inner, which this exception
        # means was either never reached or didn't run to completion. Before
        # this, such a call left its CallSession stuck at status="in_progress"
        # / call_type="UNKNOWN" (the model defaults) forever -- indistin-
        # guishable from a call that's still genuinely live.
        #
        # Two guards decide whether to mark this row a system failure:
        #  - status == "in_progress": so this never clobbers a classification
        #    on_pipeline_finished already wrote successfully ("completed")
        #    before some LATER, unrelated failure in this try-block's
        #    teardown -- MISSED_SYSTEM_FAILURE must only ever mean "the call
        #    itself never properly finished."
        #  - handoff_status is None: a live Mira->host handoff DELIBERATELY
        #    leaves the row at status="in_progress" with handoff_status=
        #    "requested" (on_pipeline_finished did run, set TRANSFERRED_TO_
        #    HOST, and left status alone so exotel_connect_routing can still
        #    route the Connect leg). An exception during that handoff's
        #    normal-return teardown must NOT overwrite it -- that would both
        #    lose the TRANSFERRED_TO_HOST label and break Connect routing.
        #
        # Deliberately best-effort (its own try/except): must never mask the
        # real exception, which is always re-raised regardless of whether
        # this bookkeeping succeeds -- the finally block below still runs its
        # own hangup/lease-release safety net either way.
        health.record("voice_pipeline", "error", error=pipeline_exc, kind="pipeline_crash", op="call")
        if call_session_id is not None:
            try:
                async with AsyncSessionLocal() as crash_db:
                    session = await crash_db.get(CallSession, call_session_id)
                    if (
                        session is not None
                        and session.status == "in_progress"
                        and session.handoff_status is None
                    ):
                        session.status = "failed"
                        session.ended_at = datetime.now(timezone.utc)
                        await crash_db.commit()
                        await call_service.set_call_classification(
                            crash_db,
                            call_session_id,
                            ClassificationResult(
                                call_type="MISSED_SYSTEM_FAILURE",
                                confidence=1.0,
                                reason="Call ended due to an unhandled error in the voice pipeline.",
                            ),
                        )
                        # The guest was cut off: tell the host and the admins now.
                        missed_call_service.spawn_alert(call_session_id, "pipeline_crash")
            except Exception:
                logger.exception(
                    "Failed to record MISSED_SYSTEM_FAILURE for call_session_id=%s", call_session_id
                )
        raise
    else:
        # A call that ran to its normal end is the success signal for the
        # pipeline, and -- if they didn't fail during it -- for the Sarvam
        # websockets (which have no per-request success event to observe).
        health.record("voice_pipeline", "ok", op="call")
        for service in ("sarvam_stt", "sarvam_tts"):
            if service not in failed_services:
                health.record(service, "ok", op="call")
    finally:
        if renewal_task is not None and not renewal_task.done():
            renewal_task.cancel()
            try:
                await renewal_task
            except asyncio.CancelledError:
                pass

        # Guarantees the ringing-tone task (see app/voice/ringing_audio.py)
        # is always stopped, even if _run_pipeline_inner raises before
        # reaching its own cancel point (e.g. SarvamTTSService/_build_llm
        # construction failing) -- without this, a build-time failure would
        # leave the task looping forever, writing to a websocket whose fate
        # is no longer being managed by anything.
        if ringing_audio_task is not None and not ringing_audio_task.done():
            ringing_audio_task.cancel()
            try:
                await ringing_audio_task
            except asyncio.CancelledError:
                pass

        # Guarantees Exotel is told to hang up even if _run_pipeline_inner
        # raises during construction (STT/LLM/TTS/Pipeline/PipelineWorker
        # all fallible, all built before on_pipeline_finished is registered
        # -- see that handler's own docstring inside _run_pipeline_inner)
        # -- confirmed as a real gap: on a construction failure,
        # on_pipeline_finished never registers, so its hangup_call never
        # fires, and the guest is left connected on a line no code is
        # driving toward hangup (the websocket itself stays open; only
        # runner.run() returning, or the transport, would close it, and
        # neither happens here). Same fire-and-forget shape as
        # on_pipeline_finished's own hangup (_spawn_background_task, not
        # awaited -- Exotel's REST latency must not gate this finally
        # block returning), and the SAME exotel_client.hangup_call, whose
        # own per-call_sid idempotency guard (see app/integrations/
        # exotel_client.py) is what makes it safe to call unconditionally
        # here rather than only on the exception path: on the success path
        # on_pipeline_finished has typically already requested (or is
        # already requesting) the real hangup, so this becomes a same-
        # process no-op (an in-memory set lookup, no second HTTP call) --
        # no new "did construction fail" flag needed, no risk of masking
        # which path actually ran, and no behavior change on success.
        # Phase 7 exception, mirroring on_pipeline_finished's own -- this
        # safety net exists specifically to catch a CONSTRUCTION failure
        # (a case on_pipeline_finished's own guard, inside
        # _run_pipeline_inner, cannot see: it never even runs when
        # construction itself raises). A genuine host handoff never raises
        # out of _run_pipeline_inner -- it returns normally after
        # on_pipeline_finished has already run and already made this exact
        # decision -- so handoff_outcome.is_host_handoff being True here
        # means the real on_pipeline_finished handler already correctly
        # skipped the hangup for this call_id; this block must not
        # second-guess that and hang up anyway.
        if exotel_call_id and not handoff_outcome.is_host_handoff:
            # Deliberately unconditional otherwise (not "only if
            # _run_pipeline_inner raised") -- see the comment above for why
            # that's safe and simpler than tracking a separate failure
            # flag. Logged as its own event name (not call_hangup_requested,
            # which on_pipeline_finished already logs on the normal path)
            # so a real construction failure is distinguishable in logs
            # from this finally block's routine, idempotent no-op on every
            # ordinary successful call.
            logger.info("call_hangup_finally_block_requested call_id=%s", exotel_call_id)
            _spawn_background_task(_hangup_exotel_call(exotel_call_id, trigger="finally_safety_net"))
        elif handoff_outcome.is_host_handoff:
            logger.info("call_hangup_finally_block_skipped_for_host_handoff call_id=%s", exotel_call_id)

        # Guarantees the CallCoordinator lease acquired in run_voice_pipeline
        # (see app/services/call_coordinator.py) is always released here too,
        # not just on the happy path through on_pipeline_finished -- same
        # reasoning as the ringing-tone cleanup above: _run_pipeline_inner
        # can raise before ever reaching on_pipeline_finished's registration
        # (e.g. SarvamTTSService/_build_llm construction failing), and
        # without this, that lease would sit held until its TTL lazily
        # expires (Redis TTL now, not a Postgres lazy-reclaim check), wrongly
        # blocking a real subsequent call to the same host/property. None on
        # the BUSY_RECOVERY / fail-open-without-lease paths (see
        # run_voice_pipeline) -- release() is idempotent and a no-op for a
        # token with no active lease either way, but the None check avoids
        # an unnecessary Redis round trip. Redis migration: no DB session
        # here anymore -- release() is a single atomic Lua call, not a
        # Postgres UPDATE.
        # Normally a no-op by now (the lease was already released when the
        # guest disconnected / the pipeline finished -- see _CallLeaseGuard);
        # this is the safety net for exits that never reached either.
        await lease_guard.release("teardown")


async def _wait_and_trigger_handoff(
    worker: PipelineWorker, call_session_id: uuid.UUID, handoff_phrase: str = _HOST_HANDOFF_PHRASE
) -> None:
    """Runs as a background task alongside a live call's pipeline (started
    in _run_pipeline_inner, cancelled in that same function's finally
    block -- identical lifecycle shape to _renew_call_lease_periodically).
    Blocks on handoff_signal.wait_for_handoff_request until the host
    successfully claims Take Call for this exact call_session_id (Phase 6's
    take_call.py calls handoff_signal.request_handoff right after its own
    atomic DB claim succeeds) -- or forever, for the overwhelming majority
    of calls that are never claimed, which is exactly why this is a
    cancellable background task and not something awaited inline.

    On firing: queues the handoff phrase, then an EndFrame carrying
    _HOST_HANDOFF_END_REASON, via worker.queue_frame -- the SAME mechanism
    and SAME "downstream from the pipeline's true source" semantics the
    existing greeting already uses (see _on_connected_greeting above), and
    the SAME "spoken text, then EndFrame" shape pipecat's own flows/
    actions.py uses for its built-in end_conversation action with an
    optional goodbye message -- not a new pattern invented for this
    feature. EndFrame is a control frame ("received in the order it was
    sent" -- see pipecat's own EndFrame docstring), so the phrase is
    guaranteed to reach TTS before the EndFrame reaches the sink and
    triggers on_pipeline_finished; nothing in this function needs to wait
    for the audio to finish playing itself, only queue the two frames in
    the right order.

    append_to_context=False, matching the greeting's own reasoning: this
    phrase is not part of the guest's actual conversation with Mira and
    must never be replayed/paraphrased by the LLM on a hypothetical future
    turn (there is no future turn -- the EndFrame right behind it ends the
    pipeline), so it has no reason to enter context.messages at all.

    `handoff_phrase` is resolved once at pipeline start (from
    User.agent_handoff_phrase, else the default) and passed straight
    through -- this task never touches the DB. It defaults to
    _HOST_HANDOFF_PHRASE so a direct caller / test that omits it still gets
    the standard line.
    """
    try:
        await wait_for_handoff_request(call_session_id)
    except asyncio.CancelledError:
        raise
    logger.info("host_handoff_triggered call_session_id=%s", call_session_id)
    await worker.queue_frame(TTSSpeakFrame(handoff_phrase, append_to_context=False))
    await worker.queue_frame(EndFrame(reason=_HOST_HANDOFF_END_REASON))


# Phase 2: fixed text spoken immediately before a hard-ceiling termination --
# same "the SYSTEM is ending this call, not the LLM" discipline
# SilenceWatchdogProcessor's own DEFAULT_GOODBYE_TEXT already establishes
# (app/voice/silence_watchdog.py) for its own forced-hangup path. A real
# guest call ending in total silence (no line at all) would be a worse
# experience than a real call never reaching this ceiling in the first
# place -- fixed, deterministic text, never LLM-generated, same reasoning
# CLAUDE.md documents for _HOST_HANDOFF_PHRASE and the escalation
# acknowledgement (app/voice/escalation_phrase_guard.py): when the correct
# text is fixed and known regardless of context, speak exactly that text
# rather than asking the LLM to generate/paraphrase anything.
_MAX_CALL_DURATION_PHRASE = (
    "I'm sorry, but I need to end this call now as we've been talking for a while -- "
    "please feel free to call back and we can continue. Have a great day!"
)


async def _enforce_max_call_duration(worker: PipelineWorker, call_session_id: uuid.UUID) -> None:
    """Phase 2: independent hard ceiling on live-call lifetime -- a
    reliability BACKSTOP, not the primary background-audio fix (see
    app/config.py's max_call_duration_seconds for the full reasoning).

    Deliberately the simplest possible mechanism: ONE asyncio.sleep for the
    configured duration, then unconditionally trigger termination. No loop,
    no polling, no per-frame/per-transcript check, and critically, NOTHING
    THIS FUNCTION DOES CAN EVER RESET THE SLEEP -- it isn't wired to
    TranscriptionFrame, VAD events, LLM completions, tool calls, or
    interruptions at all; it has no inputs besides the duration itself. This
    is what makes it structurally independent of SilenceWatchdogProcessor's
    inactivity detection (app/voice/silence_watchdog.py), which depends
    entirely on trusting non-blank transcripts as real caller activity --
    if background noise keeps generating non-blank transcripts, that
    mechanism can never fire, but this one still will, since nothing about
    transcript content can touch this function's single timer.

    Runs as a background task started alongside the pipeline (in
    _run_pipeline_inner, right next to handoff_listener_task) and cancelled
    in that same function's finally block -- identical lifecycle shape to
    _wait_and_trigger_handoff and _renew_call_lease_periodically. Started
    right before runner.run() (same point handoff_listener_task starts), so
    its clock begins at "the real pipeline is about to take over the
    socket" -- i.e. it measures the lifetime of the actual live call
    (including the greeting, which is spoken once runner.run() starts
    driving the transport), not time spent in the earlier DB-resolution/
    CallCoordinator/ringing-tone phase in run_voice_pipeline (which has its
    own separate, already-bounded lifecycle -- see ringing_audio.py).

    On firing: queues a goodbye phrase, then an EndFrame carrying
    _MAX_CALL_DURATION_END_REASON, via worker.queue_frame -- the exact same
    "speak, then end, via the pipeline's true source" mechanism
    _wait_and_trigger_handoff already uses and this codebase's own test
    suite (test_host_handoff.py) already proves reliably reaches
    on_pipeline_finished. Unlike a host handoff, on_pipeline_finished must
    NOT special-case this reason (see _MAX_CALL_DURATION_END_REASON's own
    comment) -- a hard-ceiling end still needs the normal Exotel hangup and
    the normal finalize/classify/summarize/lead-cleanup sequence to run, so
    this deliberately reuses the exact same termination path as every other
    normal call end rather than routing around it.
    """
    await asyncio.sleep(settings.max_call_duration_seconds)
    logger.warning(
        "max_call_duration_exceeded call_session_id=%s max_seconds=%s",
        call_session_id,
        settings.max_call_duration_seconds,
    )
    await worker.queue_frame(TTSSpeakFrame(_MAX_CALL_DURATION_PHRASE, append_to_context=False))
    await worker.queue_frame(EndFrame(reason=_MAX_CALL_DURATION_END_REASON))


# A guest who spoke and got no reply is only worth alerting on if the call ran
# long enough for Mira to have answered (a "hello?" and a hang-up is not that).
_NEVER_ANSWERED_MIN_SECONDS = 6.0


async def _persist_call_telemetry(
    db,
    *,
    call_session_id: uuid.UUID | None,
    host_user_id: uuid.UUID | None,
    conversation_quality: ConversationQuality,
    audio_input_observer: AudioInputObserver | None,
    call_metrics: CallMetricsCollector,
    end_frame,
    duration_seconds: float | None,
) -> None:
    """End-of-call persistence of everything observational, called once from
    on_pipeline_finished: this call's guard/validator firings plus the two
    internal telemetry records (Phase 1A audio, per-call usage/performance)
    into call_quality_events, and metered usage into service_usage_events.
    Never raises -- every step is fail-open (finalize() methods,
    record_quality_events, record_call_usage), so call teardown can't be
    broken by telemetry. Sarvam STT is metered on the guest audio actually
    streamed to it (falls back to call duration only when audio telemetry is
    switched off)."""
    if audio_input_observer is not None:
        audio_input_observer.finalize()
    metrics_record, usage_rows = call_metrics.finalize(
        end_frame=type(end_frame).__name__,
        end_reason=getattr(end_frame, "reason", None),
        stt_audio_seconds=(
            audio_input_observer.input_audio_seconds if audio_input_observer is not None else duration_seconds
        ),
        stt_model=settings.sarvam_stt_model,
    )
    if metrics_record is not None:
        conversation_quality.record(metrics_record)
    await call_service.record_quality_events(db, call_session_id, conversation_quality)
    await usage_meter.record_call_usage(db, call_session_id, host_user_id, usage_rows)



async def _record_scorecard(
    db,
    call_session_id: uuid.UUID | None,
    call_metrics: CallMetricsCollector,
    transcript: str | None,
    guard_decisions: dict[str, int] | None,
) -> None:
    """Score the finished call (app/services/call_scorecard.py) and store it as a `call_scorecard` row.
    Runs as the LAST post-call step, after leads have been back-filled or removed, so "what the call led
    to" is what is really left. Never raises: a scoring problem must not break call teardown."""
    if call_session_id is None:
        return
    try:
        outcome = await call_scorecard.load_outcome(db, call_session_id)
        card = call_scorecard.build_scorecard(
            transcript=transcript, metrics_summary=call_metrics.summary, guard_decisions=guard_decisions, outcome=outcome
        )
        db.add(
            CallQualityEvent(
                call_session_id=call_session_id,
                rule=CALL_SCORECARD_RULE,
                severity="WARNING" if card["flagged"] else "INFO",
                confidence=1.0,
                turn_index=int((call_metrics.summary or {}).get("user_turns") or 0),
                processing_time_ms=0.0,
                metadata_json={"scorecard": card},
            )
        )
        await db.commit()
        if card["flagged"]:
            logger.warning(
                "call_flagged call_session_id=%s reasons=%s", call_session_id, [f["code"] for f in card["flags"]]
            )
    except Exception:
        await db.rollback()
        logger.exception("call_scorecard_failed call_session_id=%s", call_session_id)


async def _load_known_entities(host_user_id: uuid.UUID, property_id: uuid.UUID | None) -> KnownEntities:
    """The place and property names guests say on this call, so the low-confidence guard
    trusts a transcript that contains one (a short name scores low on language ID
    however well it was heard). Fails open: with no names the guard still applies its
    text-only rules."""
    try:
        async with AsyncSessionLocal() as db:
            query = select(Property.city, Property.locality, Property.name, Property.display_name, Property.spoken_name)
            query = query.where(Property.id == property_id) if property_id is not None else query.where(
                Property.user_id == host_user_id
            )
            rows = (await db.execute(query)).all()
        return KnownEntities.from_names(name for row in rows for name in row if name)
    except Exception:
        logger.exception("low_confidence_guard: could not load known place names -- continuing without them")
        return KnownEntities()


async def _build_kb_grounding_guard(
    *,
    host_user_id: uuid.UUID,
    property_id: uuid.UUID | None,
    call_session_id: uuid.UUID,
    guest_known_name: str | None,
    conversation_state: ConversationState,
    context_holder: dict,
) -> KnowledgeGroundingGuardProcessor:
    """Builds the knowledge-base grounding guard (app/voice/
    kb_grounding_guard.py) for one call. Everything here fails open: a
    failure to load the prompt's property details just leaves the guard
    with less static support (so it may flag more in shadow mode), never
    blocks the call from starting."""
    from app.prompts.system_prompt import KB_MISS_LINE
    from app.services import kb_gap_service

    static_text = ""
    portfolio_text = ""
    try:
        async with AsyncSessionLocal() as db:
            host = await db.get(User, host_user_id)
            if property_id is not None:
                single = await db.get(Property, property_id)
                properties = [single] if single is not None else []
            else:
                properties = list((await db.scalars(select(Property).where(Property.user_id == host_user_id))).all())
        static_text = build_static_text(properties, host.name if host is not None else None, guest_known_name)
        portfolio_text = build_portfolio_text(properties)
    except Exception:
        logger.exception("kb_grounding_guard: could not load static property text -- continuing without it")

    async def gap_sink(question: str, source: str) -> None:
        try:
            selected = conversation_state.selected_property_id
            try:
                gap_property_id = uuid.UUID(selected) if selected else property_id
            except ValueError:
                gap_property_id = property_id
            async with AsyncSessionLocal() as db:
                await kb_gap_service.log_kb_gap(
                    db,
                    user_id=host_user_id,
                    property_id=gap_property_id,
                    call_session_id=call_session_id,
                    question=question,
                    source=source,
                )
        except Exception:
            logger.exception("kb_grounding_guard: could not log a knowledge gap")

    guard = KnowledgeGroundingGuardProcessor(
        mode=settings.kb_guard_mode,
        miss_line=KB_MISS_LINE,
        gap_sink=gap_sink,
        guest_text_provider=lambda: guest_text_from_context(context_holder.get("context")),
        last_guest_utterance_provider=lambda: last_guest_utterance(context_holder.get("context")),
    )
    guard.set_static_text(static_text)
    guard.set_portfolio_text(portfolio_text)
    return guard


async def _run_pipeline_inner(
    transport: BaseTransport,
    property_id: uuid.UUID | None,
    call_session_id: uuid.UUID,
    host_user_id: uuid.UUID,
    system_prompt: str,
    first_message: str,
    caller_number: str | None = None,
    property_name: str | None = None,
    guest_profile_id: uuid.UUID | None = None,
    guest_known_name: str | None = None,
    exotel_call_id: str | None = None,
    ringing_audio_task: asyncio.Task | None = None,
    voice_gender: str = "female",
    handoff_outcome: _HandoffOutcome | None = None,
    host_handoff_phrase: str = _HOST_HANDOFF_PHRASE,
    failed_services: set[str] | None = None,
    release_call_lease=None,
    eval_mode: bool = False,
    recall_facts: tuple[str, ...] = (),
) -> None:
    # `recall_facts`: the plain-text facts the prompt allowed Mira to recall on this call (the relationship
    # guardrail monitor counts callbacks against them; observation only).
    # `eval_mode` is only ever True from scripts/run_eval_bot.py (the pipecat eval
    # harness): STT/TTS become pass-throughs and the post-call steps are skipped.
    # See app/voice/eval_mode.py.
    # `release_call_lease` is _CallLeaseGuard.release (async, idempotent,
    # never raises); None for calls that hold no lease (browser tests).
    async def _release_lease(reason: str) -> None:
        if release_call_lease is not None:
            await release_call_lease(reason)

    # Attributes every out-of-pipeline paid request made during/after this
    # call (tool-triggered WhatsApp/SearchApi, post-call summary LLM, ...) to
    # this call and host -- see usage_meter.bind_usage_context.
    usage_meter.bind_usage_context(call_session_id, host_user_id)
    # Phase 1A audio-input telemetry -- observation only; see
    # app/voice/audio_input_observer.py. Built before stt so the STT subclass
    # can count Sarvam's server-side VAD events into the same per-call
    # context the observer/tap share.
    audio_input_context = AudioInputContext() if settings.audio_input_telemetry_enabled else None
    stt = EvalPassthrough(name="EvalSTT") if eval_mode else _ReconnectingSarvamSTTService(
        audio_input_context=audio_input_context,
        api_key=settings.sarvam_api_key,
        mode="codemix",  # transcribe Hindi/English/Hinglish as spoken, no translation
        # settings= (not the deprecated bare model= kwarg) so the server-side
        # VAD/noise-rejection tuning below lands in the same Settings object
        # as the model -- see config.py's sarvam_vad_* fields for why these
        # exist and why every one of them defaults to None (Sarvam's own
        # server default, i.e. no behavior change on a fresh deploy).
        settings=SarvamSTTService.Settings(
            model=settings.sarvam_stt_model,
            positive_speech_threshold=settings.sarvam_vad_positive_speech_threshold,
            negative_speech_threshold=settings.sarvam_vad_negative_speech_threshold,
            min_speech_frames=settings.sarvam_vad_min_speech_frames,
            first_turn_min_speech_frames=settings.sarvam_vad_first_turn_min_speech_frames,
            negative_frames_count=settings.sarvam_vad_negative_frames_count,
            negative_frames_window=settings.sarvam_vad_negative_frames_window,
            start_speech_volume_threshold=settings.sarvam_vad_start_speech_volume_threshold,
            interrupt_min_speech_frames=settings.sarvam_vad_interrupt_min_speech_frames,
            pre_speech_pad_frames=settings.sarvam_vad_pre_speech_pad_frames,
            num_initial_ignored_frames=settings.sarvam_vad_num_initial_ignored_frames,
        ),
    )
    # Moved up from just before `tools`/`context` construction (Phase 1,
    # documentation/agent-conversation-improvement.md) -- state_prompt_sync
    # and language_sync below both need a reference to this same instance at
    # construction time, same as redundant_context_guard needs
    # silence_watchdog. Nothing between here and the original construction
    # point depended on it not existing yet.
    conversation_state = ConversationState(
        selected_property_id=str(property_id) if property_id else None,
        selected_property_name=property_name,
    )
    # Response output architecture redesign: the analytics-only home for
    # validator output (StyleComplianceMonitor, ResponseShapeValidatorProcessor
    # on a shape violation) -- constructed fresh per call, same lifetime as
    # conversation_state, never read by anything except state_prompt_sync's
    # one narrow pending_style_correction bridge. See
    # app/voice/conversation_quality.py for the full architecture boundary.
    conversation_quality = ConversationQuality()
    known_entities = await _load_known_entities(host_user_id, property_id)
    audio_input_observer = (
        AudioInputObserver(audio_input_context, conversation_quality, known_entities)
        if audio_input_context is not None
        else None
    )
    bot_speech_tap = BotSpeechTap(audio_input_context) if audio_input_context is not None else None
    # Per-call usage (LLM tokens, TTS characters) + performance (tool calls,
    # response latency, TTFB) for the internal admin panel -- observation
    # only, see app/voice/call_metrics.py. Sits after tts with the tap.
    call_metrics = CallMetricsCollector(
        groq_models=settings.groq_models,
        openrouter_model=settings.openrouter_model,
        tts_model=settings.sarvam_tts_model,
    )
    # Judges each transcript's language-confidence score without ever rewriting the
    # guest's words: known place/property names and short answers pass, a transcript
    # in a script Mira does not speak becomes the marker "[inaudible]", and a
    # low-scoring longer one is kept and flagged so the model confirms it back. See
    # app/voice/low_confidence_transcript_guard.py.
    low_confidence_transcript_guard = LowConfidenceTranscriptGuardProcessor(
        known_entities=known_entities, conversation_state=conversation_state
    )
    # Phase 3.1: passes conversation_state so the guest's detected spoken
    # language (the same signal that already drives the TTS switch) is also
    # fed back into state for the prompt layer to read -- see
    # app/voice/language_sync.py's own docstring. Unmodified by the
    # Conversation Style Engine below -- this still owns the live TTS switch
    # and ConversationState.current_spoken_language/explicit_language_preference
    # exactly as before.
    language_sync = LanguageSyncProcessor(conversation_state)
    # Conversation Style Engine: computes ConversationState.conversation_style
    # from a rolling, hysteresis-smoothed window of the guest's own turns --
    # a higher-level, slower-moving judgment on top of language_sync's raw
    # per-turn signal, so one ambiguous/noisy turn can't flip the LLM's
    # language instruction mid-call. Reads the same TranscriptionFrame
    # independently of language_sync; writes only conversation_style, never
    # current_spoken_language/explicit_language_preference. See
    # app/voice/conversation_style.py.
    # voice_gender ("female"/"male", from host.agent_voice_gender -- see
    # VOICE_BY_GENDER above) already selects the TTS voice; also seeding it
    # here lets ConversationStyle carry a speaker_gender so render_style_block
    # can give the model correct Hindi verb-conjugation guidance (see that
    # function's own docstring) matching the voice actually being spoken in.
    conversation_style_engine = ConversationStyleProcessor(conversation_state, speaker_gender=voice_gender)
    # Auto-cuts a call where the guest has gone silent/unresponsive: nudges
    # ("Hello? Are you still there?") after each ~9s of silence, hangs up
    # after the second nudge goes unanswered. See app/voice/silence_watchdog.py
    # for why this has to live as its own processor rather than piggybacking
    # on the turn-stop strategy, and this file's own _SILENCE_WATCHDOG_
    # TIMEOUT_SECONDS for the full 4s<->9s history and why 9.0s is safe again.
    # Phase 5 (documentation/agent-conversation-improvement.md): passes
    # conversation_state so the closing lifecycle (armed/reopened/closed) is
    # tracked as real state the prompt layer can read, not just this
    # processor's own internal hangup bookkeeping.
    silence_watchdog = SilenceWatchdogProcessor(
        timeout_seconds=_SILENCE_WATCHDOG_TIMEOUT_SECONDS, conversation_state=conversation_state
    )
    # Code-level backstop for the "let me loop in the host" ban in
    # GOLDEN_RULES -- prompting alone has failed on this exact wording
    # repeatedly across real calls. See app/voice/escalation_phrase_guard.py.
    escalation_guard = EscalationPhraseGuardProcessor()
    # Drops a spurious LLM re-invocation when pipecat's own deferred
    # context-push (bundling function-call results that arrive while the
    # bot is speaking) fires with nothing new since the last completion --
    # confirmed live: caused a call to end itself with no guest reply in
    # between. Also drops any re-invocation once silence_watchdog has a
    # hangup armed/fired, closing a race that otherwise let an extra LLM
    # turn fire after end_call/decline_irrelevant_call and kept calls from
    # actually disconnecting. See app/voice/redundant_context_guard.py.
    redundant_context_guard = RedundantContextGuardProcessor(silence_watchdog)
    # Keeps ConversationState's slots/conversation_goal (Phase 1,
    # documentation/agent-conversation-improvement.md) visible to the model
    # every turn -- the system prompt is fixed at call start and can't
    # reflect anything learned mid-call on its own. Sits right after
    # redundant_context_guard (before llm) so it only ever touches a context
    # that's actually about to be forwarded. Also passes conversation_quality
    # so a confirmed style-compliance FAIL from the previous turn (recorded
    # by StyleComplianceMonitor, below) can render one turn's worth of
    # emphasized style instruction -- the one permitted, one-directional
    # bridge from ConversationQuality back to conversational behavior. See
    # app/voice/state_prompt_sync.py.
    state_prompt_sync = StatePromptSyncProcessor(conversation_state, conversation_quality)
    # Separate failure mode, same symptom: the model itself (in a single
    # turn, not a spurious re-invocation) asks a real question and calls
    # end_call together -- confirmed live. Cancels the pending hangup so the
    # guest gets a real chance to reply. See app/voice/premature_end_call_guard.py.
    premature_end_call_guard = PrematureEndCallGuardProcessor(silence_watchdog)
    # Strips leaked property_id UUIDs from speech and backstops a
    # recommend_properties call whose result never actually got named to the
    # guest -- both confirmed live. See app/voice/property_recommendation_guard.py.
    property_recommendation_guard = PropertyRecommendationGuardProcessor()
    # Speaks a short filler line ("Let me check that for you.") if a slow
    # tool is still running after a short delay -- confirmed live
    # 2026-08-01: recommend_properties left a ~30s silent gap between the
    # guest's question and the spoken recommendation, with nothing telling
    # the guest Mira was still working on it. Phase 3: also covers
    # get_pricing/negotiate_rate now, at a separate, higher threshold
    # (2.0s vs 1.2s) -- their common DB-only path is already close to 1.2s,
    # but exact_airbnb_pricing properties can fall through to a live
    # SearchApi.io fetch worth up to ~30s. check_calendar/search_faq stay
    # unscoped -- DB-only, no equivalent external-API long-tail risk. See
    # app/voice/slow_tool_filler.py for the full per-tool reasoning.
    slow_tool_filler = SlowToolFillerProcessor(conversation_state=conversation_state)
    # Silent keyboard bed during lookups; sits just before transport.output().
    typing_sound = TypingSoundProcessor() if settings.typing_sound_enabled else None
    # Cuts a response short, mid-stream, the moment it starts repeating
    # itself -- the deterministic guarantee max_completion_tokens alone
    # doesn't provide (a cap bounds how much garbage CAN be generated, not
    # whether any of it repeats). Phase 4.2 (documentation/
    # agent-conversation-improvement.md) also passes conversation_state so it
    # can catch a same-fact-different-wording repeat ACROSS turns (e.g. a
    # quoted price restated later), not just within one response. See
    # app/voice/repetition_guard.py.
    repetition_guard = RepetitionGuardProcessor(conversation_state)
    # Drops narrator/stage-direction asides like "(Waiting for guest
    # response)" before they reach TTS -- confirmed live. See
    # app/voice/meta_commentary_guard.py.
    meta_commentary_guard = MetaCommentaryGuardProcessor()
    # Response output architecture redesign: a streaming OBSERVER, not a
    # blocker -- every LLMTextFrame is forwarded immediately and
    # unconditionally, regardless of what this monitor observes. Scores the
    # model's OWN original wording (placed here, before the tool-fidelity
    # guards below, deliberately -- it must never score a guard-substituted
    # safe line). Replaces the old ResponseComplianceProcessor entirely:
    # that processor buffered the whole response and, on a FAIL, made a
    # second direct LLM call to regenerate it (up to 8s of dead air) --
    # both removed. A confirmed FAIL here only ever sets
    # conversation_quality.pending_style_correction, read by
    # state_prompt_sync on the NEXT turn to ask ConversationStyle for a
    # more emphatic rendering of the SAME style -- never a rewrite of THIS
    # turn's audio. See app/voice/style_compliance_monitor.py.
    style_compliance_monitor = StyleComplianceMonitor(
        conversation_state, conversation_quality, guardrails=RelationshipGuardrails(recall_facts)
    )
    # Final structural gate, right before tts -- catches a malformed/
    # concatenated response SHAPE (multiple questions, multiple greetings,
    # a duplicated safe-line, a punctuation flood, an unfinished trailing
    # clause, more than one recommendation block) that every guard above it
    # cannot see, since each of those targets a different, narrower failure
    # mode (a single repeated sentence, a leaked property_id, a narrator
    # aside). Phase 4.3 (documentation/agent-conversation-improvement.md).
    # Sits LAST, after every rewrite above has already run, so it validates
    # the actual final text about to be spoken.
    #
    # Response output architecture redesign: rewritten internally from
    # unconditional whole-response buffering to per-sentence streaming --
    # every LLMTextFrame is forwarded the instant its sentence completes;
    # only on an actual structural violation does it stop forwarding the
    # remainder of that one response (same accepted tradeoff
    # repetition_guard.py already uses). See app/voice/response_shape_guard.py
    # for the full mechanism and why it stays one processor, not split.
    response_shape_guard = ResponseShapeValidatorProcessor(conversation_quality, conversation_state)

    async with aiohttp.ClientSession() as http_session:
        tts = EvalPassthrough(name="EvalTTS") if eval_mode else SarvamTTSService(
            api_key=settings.sarvam_api_key,
            aiohttp_session=http_session,
            settings=SarvamTTSService.Settings(
                model=settings.sarvam_tts_model,
                voice=VOICE_BY_GENDER.get(voice_gender, settings.sarvam_tts_speaker),
                pace=1.15,  # slightly faster than 1.0 default for phone call cadence
                # Starting language; language_sync (below) switches this live
                # once the guest is heard speaking Hindi/Hinglish.
                language=DEFAULT_TTS_LANGUAGE,
            ),
        )
        llm = _build_llm()
        if isinstance(llm, _FallbackGroqLLMService):
            # LLM failover speaks a short filler and must keep the silence
            # watchdog from nudging "Hello? Are you there?" while the retry
            # is in flight -- see _ReplyGap.
            llm.set_reply_gap_hooks(
                hold_nudges=silence_watchdog.hold_nudges, release_nudges=silence_watchdog.release_nudges
            )

        # Service health (app/observability/health.py) -- observation only.
        # Counted per CALL: the first STT/TTS error in a call is recorded
        # immediately (an outage shows up mid-call), later ones in the same
        # call aren't -- one noisy call must not read as an outage. A call
        # with no error records a success at its end (_run_pipeline). LLM
        # errors are already recorded at the HTTP layer.
        call_failures = failed_services if failed_services is not None else set()

        def _record_call_failure(service: str, error_frame) -> None:
            if service in call_failures:
                return
            call_failures.add(service)
            health.record(
                service, "error", error=error_frame.error, kind="fatal" if error_frame.fatal else "stream_error", op="stream"
            )

        @stt.event_handler("on_error")
        async def _on_stt_error(_processor, error_frame):
            _record_call_failure("sarvam_stt", error_frame)

        @tts.event_handler("on_error")
        async def _on_tts_error(_processor, error_frame):
            _record_call_failure("sarvam_tts", error_frame)

        # Browser test calls use a fixed placeholder identity (no real phone
        # number exists) -- never let that string flow through to tools as
        # if it were a real number to message/save.
        real_caller_number = (
            caller_number if caller_number and caller_number != call_service.BROWSER_TEST_CALLER_NUMBER else None
        )
        # Knowledge-base grounding: nothing about a property may be spoken
        # unless it is supported by what the agent was actually given on
        # file. Built here (not with the other guards) because it needs the
        # tools' outputs; the LLM context it reads the guest's words from
        # doesn't exist yet, so it reads it through this holder.
        kb_context_holder: dict = {}
        kb_grounding_guard = (
            await _build_kb_grounding_guard(
                host_user_id=host_user_id,
                property_id=property_id,
                call_session_id=call_session_id,
                guest_known_name=guest_known_name,
                conversation_state=conversation_state,
                context_holder=kb_context_holder,
            )
            if settings.kb_guard_mode in ("shadow", "enforce")
            else None
        )
        payments_enabled = False
        try:
            async with AsyncSessionLocal() as billing_db:
                payments_enabled = await payment_service.payments_enabled_for(await billing_db.get(User, host_user_id))
        except Exception:
            logger.exception("could not check whether payments are enabled; running without the payment tool")
        # Spacez only: a host with Spacez villas also gets the early check-in / late check-out request tool.
        spacez_enabled = False
        try:
            async with AsyncSessionLocal() as spacez_db:
                spacez_enabled = await spacez_stay_requests.host_has_spacez_villas(spacez_db, host_user_id)
        except Exception:
            logger.exception("could not check for Spacez villas; running without the early/late check-out tool")
        tools = build_voice_tools(
            call_session_id,
            property_id,
            host_user_id,
            conversation_state,
            guest_profile_id,
            caller_number=real_caller_number,
            silence_watchdog=silence_watchdog,
            property_recommendation_guard=property_recommendation_guard,
            kb_grounding_guard=kb_grounding_guard,
            payments_enabled=payments_enabled,
            spacez_enabled=spacez_enabled,
        )
        # first_message is pre-seeded as an assistant turn so the LLM knows
        # it was already said (the "don't repeat greeting" rule relies on
        # this being in context) -- it is spoken directly via TTSSpeakFrame
        # below, not generated by the LLM. Letting the LLM generate the
        # opening line itself (by pushing a context frame with no user turn
        # yet) produced garbled/hallucinated output on some calls -- a fixed,
        # host-authored greeting is both faster and reliable.
        context = LLMContext(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "assistant", "content": first_message},
            ],
            tools=tools,
        )
        kb_context_holder["context"] = context
        # Guarantees end_call actually fires whenever the model speaks
        # DEFAULT_CLOSING_PHRASE -- confirmed live: a guest-initiated
        # ("thank you") close sometimes produced the closing line as plain
        # text with no paired end_call tool call, leaving the call open
        # indefinitely. Sits LAST, after response_shape_guard (which can
        # still trim a violating response), so it checks the actual final
        # text about to be spoken. See app/voice/end_call_reliability_guard.py.
        end_call_reliability_guard = EndCallReliabilityGuardProcessor(silence_watchdog)
        # Pipecat defaults end-of-turn detection to a local ONNX transformer
        # model (LocalSmartTurnAnalyzerV3) running CPU inference on every
        # utterance. On a dev box also running the frontend, backend, and a
        # browser tab encoding/decoding WebRTC, that competes for CPU with
        # the real-time audio loop and is a real source of crackle/latency.
        # SpeechTimeoutUserTurnStopStrategy is VAD + timer based instead --
        # no local ML inference -- and its stt_timeout safety net is
        # designed for exactly an STT-based pipeline like ours.
        #
        # user_speech_timeout was 0.6s -- real testing showed the agent
        # jumping in mid-sentence during normal mid-thought pauses (more
        # noticeable on faster-responding models, since there's less cover
        # for a premature trigger). It was later bumped to 1.4s, which fixed
        # that but added ~1.4s of dead air to every single turn (confirmed via
        # enable_metrics call logs -- the gap between STT delivering a
        # transcript and inference triggering matched this value exactly).
        # 0.9s is the middle ground that was actually validated against the
        # mid-sentence-interruption problem before the jump to 1.4s.
        #
        # settings.turn_detection_strategy (default "vad_fixed") gates an
        # experimental alternative -- see app/voice/turn_strategies.py and
        # config.py's comment. Local-only, shagun branch only; the default
        # path below is byte-identical to production's fixed 0.9s strategy.
        if settings.turn_detection_strategy == "hybrid_experimental":
            stop_strategy = HybridCompletenessUserTurnStopStrategy(base_timeout=0.9)
        else:
            stop_strategy = SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=0.9)
        # Phase 5D fix: vad_analyzer belongs on LLMUserAggregatorParams in
        # installed pipecat-ai==1.6.0, not on TransportParams -- see
        # _VAD_PARAMS's own comment for the full story of how this was
        # silently dead before this phase. One fresh SileroVADAnalyzer
        # instance per call (VAD state is per-stream, never shared across
        # concurrent calls -- see app/voice/vad.py's own docstring), owned
        # exclusively by this aggregator's VADController now that nothing
        # else references it.
        user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
            context,
            user_params=LLMUserAggregatorParams(
                user_turn_strategies=UserTurnStrategies(
                    start=(
                        [BackchannelAwareUserTurnStartStrategy(min_interrupt_secs=settings.backchannel_min_interrupt_secs)]
                        if settings.backchannel_filter_enabled
                        else default_user_turn_start_strategies()
                    ),
                    stop=[stop_strategy],
                ),
                vad_analyzer=create_vad_analyzer(_VAD_PARAMS),
            ),
        )

        # Phase 1A telemetry processors (observation only -- forward every
        # frame unchanged). The observer sits directly after stt so it sees
        # Sarvam's raw transcript before low_confidence_transcript_guard can
        # replace it with the [inaudible] marker, and so an interruption's direction identifies who
        # broadcast it (downstream = stt itself, upstream = the user
        # aggregator's turn controller). The tap sits after tts because the
        # text Mira actually speaks only ever flows downstream from there.
        telemetry_in = [audio_input_observer] if audio_input_observer is not None else []
        ducking = [BargeInDuckingProcessor(duck_gain=settings.barge_in_duck_gain)] if settings.barge_in_ducking_enabled else []
        # Ducking goes last so the telemetry taps still sit directly after tts
        # (placement is load-bearing -- see test_call_telemetry_wiring).
        telemetry_out = ([bot_speech_tap] if bot_speech_tap is not None else []) + [call_metrics] + ducking
        echo_cancel = []
        if settings.echo_cancellation_enabled and exotel_call_id:
            try:
                echo_reference = EchoReference()
                tap_output_transport(transport.output(), echo_reference)
                echo_cancel = [EchoCancellerProcessor(echo_reference)]
            except Exception:
                logger.exception("echo_canceller_setup_failed; continuing without it")

        pipeline = Pipeline(
            [
                transport.input(),
                *echo_cancel,
                stt,
                *telemetry_in,
                low_confidence_transcript_guard,
                silence_watchdog,
                language_sync,
                conversation_style_engine,
                user_aggregator,
                redundant_context_guard,
                state_prompt_sync,
                llm,
                slow_tool_filler,
                repetition_guard,
                meta_commentary_guard,
                style_compliance_monitor,
                *([kb_grounding_guard] if kb_grounding_guard is not None else []),
                property_recommendation_guard,
                escalation_guard,
                premature_end_call_guard,
                response_shape_guard,
                end_call_reliability_guard,
                tts,
                *telemetry_out,
                *([typing_sound] if typing_sound is not None else []),
                transport.output(),
                assistant_aggregator,
            ]
        )

        # enable_metrics: per-stage time-to-first-byte (logged as
        # "<stage> TTFB: N.NNNs"). enable_usage_metrics: exact prompt/
        # completion token counts per LLM call (logged as "<stage> prompt
        # tokens: X, completion tokens: Y") -- this is how we compute real
        # $ cost per call per provider, not an estimate.
        worker = PipelineWorker(pipeline, params=PipelineParams(enable_metrics=True, enable_usage_metrics=True))

        @worker.event_handler("on_pipeline_finished")
        async def _on_finished(worker, frame):
            if eval_mode or demo_mode.is_demo():
                # An eval call (or the marketing site's public demo call) is not a lead or a guest: no
                # hang-up, summary, e-mail or memory update. Only the lease bookkeeping stays.
                if eval_mode:
                    write_eval_metrics(call_metrics)
                await _release_lease("pipeline_finished")
                return
            # Closing our end of the Voicebot Applet's WebSocket stream only
            # stops the audio stream -- it does NOT hang up the underlying
            # PSTN call on Exotel's side. Confirmed live: after end_call
            # correctly ended the pipeline, guests were left connected on a
            # silent line because nothing was telling Exotel's platform the
            # call itself should end. Never for browser test calls
            # (exotel_call_id is None there -- no real telephony call to
            # hang up).
            #
            # Fired as a detached task, NOT awaited, deliberately: this
            # handler runs synchronously inside the pipeline worker's own
            # EndFrame drain (worker.py's _sink_push_frame awaits
            # on_pipeline_finished directly), so awaiting hangup_call's real
            # httpx round trip to Exotel's REST API here gated the entire
            # pipeline/sink teardown on Exotel's API latency -- confirmed as
            # the source of a 2-3s caller-perceived delay after the final
            # TTS audio had already finished playing (BotStoppedSpeakingFrame
            # had already fired; the wait was purely for this HTTP call).
            # There is nothing below in this handler that depends on the
            # hangup having completed, so detaching it changes only when the
            # REST call fires relative to teardown bookkeeping, never
            # whether it fires, and never cuts off audio (which is already
            # gated upstream in silence_watchdog.py on BotStoppedSpeakingFrame,
            # not touched here). A failure is logged from inside the task,
            # same as before -- it never propagates back into this handler.
            #
            # Lifecycle safety, traced against pipecat 1.6.0's actual
            # WorkerRunner/TaskManager (see venv/.../pipecat/workers/runner.py
            # and .../pipecat/utils/asyncio/task_manager.py): neither
            # WorkerRunner._cancel_spawned_tasks() (only cancels each worker's
            # own registered runner_task) nor TaskManager.cleanup() (only
            # tracks tasks created through ITS OWN create_task(), which this
            # bare asyncio.create_task() call never goes through) has any way
            # to see or cancel this task -- pipeline/sink teardown proceeding
            # in parallel cannot reach in and cancel it. The one real risk is
            # a plain Python/asyncio footgun, not a pipecat one: a Task with
            # no surviving reference is eligible for GC before it completes
            # (see asyncio.create_task's own docs). _spawn_background_task
            # (module-level, above) closes that by holding a strong reference
            # in _background_tasks for the task's entire lifetime.
            #
            # Phase 7 exception, and the ONLY one: an intentional host
            # handoff must NOT hang up the underlying Exotel call -- the
            # whole point is letting Exotel's own flow continue past the
            # Voicebot applet to the existing Next Applet (Connect), which
            # can only happen if the PSTN leg stays alive. Set by the
            # handoff-listener task below, immediately before it queues
            # this same EndFrame with reason=_HOST_HANDOFF_END_REASON --
            # _is_host_handoff_frame reads frame.reason (rather than a
            # separate flag) so this check uses the exact same signal
            # pipecat itself already threaded through to this handler, not
            # a second parallel channel that could drift out of sync with
            # it. See that function's own docstring for why it's a
            # standalone, directly unit-testable function.
            is_host_handoff = _is_host_handoff_frame(frame)
            if handoff_outcome is not None:
                # Communicates this same decision out to _run_pipeline's own
                # finally block (see _HandoffOutcome's own docstring) -- set
                # unconditionally to whatever this handler determined, not
                # just when True, so a call that reaches this handler
                # normally (the overwhelming majority) explicitly confirms
                # is_host_handoff stays False rather than relying on the
                # dataclass default alone.
                handoff_outcome.is_host_handoff = is_host_handoff
            if exotel_call_id and not is_host_handoff:
                logger.info("call_hangup_requested call_id=%s", exotel_call_id)
                _spawn_background_task(_hangup_exotel_call(exotel_call_id, trigger="pipeline_finished"))
            elif is_host_handoff:
                logger.info(
                    "call_hangup_skipped_for_host_handoff call_id=%s call_session_id=%s",
                    exotel_call_id,
                    call_session_id,
                )

            # The call itself is over (Mira ended it, the guest hung up, or a
            # host handoff began): free the line before the slow post-call
            # work below (classification/summary LLM calls, DB writes) so a
            # guest who redials immediately reaches Mira instead of hearing
            # "busy". Idempotent -- a no-op if the client-disconnect path
            # already released it.
            await _release_lease("pipeline_finished")

            transcript = "\n".join(
                f"{message.get('role')}: {message.get('content')}"
                for message in context.messages
                if message.get("role") in ("user", "assistant")
                and message.get("content") is not None  # skip tool-call turns (content=null)
            )
            # Where Mira escalated to the host, for the transcript view (read here because the saved transcript
            # drops the tool-call turns). Never raises.
            escalation_markers = transcript_markers.build_markers(context.messages)
            async with AsyncSessionLocal() as finalize_db:
                # Results that later steps depend on start unset: a failed step leaves them None,
                # and dependants skip (steps.require) rather than act on a guess.
                finalized_session = None
                duration_seconds = None
                classification = None
                summary = None
                steps = _PostCallSteps(call_session_id)
                # Phase 8 fix: finalize_call_session defaults status to
                # "completed" -- correct for every normal end, but WRONG for
                # an intentional host handoff, where the guest's call is
                # still live and about to be connected to the host via
                # Exotel's own Connect applet. Without this override,
                # exotel_connect_routing's own _ACTIVE_CALL_STATUSES check
                # (webhooks/exotel.py) would see status="completed" for
                # every single handoff and refuse to route it -- confirmed
                # by re-tracing this exact call sequence during the Phase 8
                # review: this bug made the live-handoff feature entirely
                # non-functional end-to-end despite passing its own tests
                # (those tests construct a CallSession with status=
                # "in_progress" directly and never exercise this real
                # on_pipeline_finished -> finalize_call_session path).
                # "in_progress" is the correct value here, not a new status
                # string: it's the same value _ACTIVE_CALL_STATUSES already
                # checks for, and analytics.py's own "completed" call counts
                # (app/api/v1/analytics.py) should not count a call that
                # hasn't actually ended yet from the guest's perspective.
                finalize_status = "in_progress" if is_host_handoff else "completed"
                async with steps.step("finalize_call_session", finalize_db):
                    finalized_session = await call_service.finalize_call_session(
                        finalize_db, call_session_id, transcript, status=finalize_status, escalation_markers=escalation_markers
                    )
                    if finalized_session is not None and finalized_session.started_at and finalized_session.ended_at:
                        duration_seconds = (finalized_session.ended_at - finalized_session.started_at).total_seconds()

                # Observability only -- logs the real duration of EVERY call
                # that reaches this handler (normal end, host handoff, or
                # the max_call_duration_seconds backstop alike), not just
                # the rare case that actually hits the 600s ceiling (see
                # _enforce_max_call_duration's own "max_call_duration_
                # exceeded" warning above, which only fires on that one
                # path). Reuses call_session_id as-is -- the same identifier
                # already threaded through this whole function, not
                # finalized_session.id -- so this log line correlates
                # directly with every other call_session_id-keyed log
                # emitted during this same call's lifetime. Deliberately
                # does not touch max_call_duration_seconds itself: the
                # point of this log is to let a real-call duration matrix
                # be collected first: this ceiling was set at 600s with no
                # historical duration data behind it (see config.py's own
                # comment), and it must not be retuned from intuition
                # before that data exists.
                logger.info(
                    "call_duration_seconds call_session_id=%s duration_seconds=%s max_seconds=%s",
                    call_session_id,
                    duration_seconds,
                    settings.max_call_duration_seconds,
                )

                # Outcome short-circuits: some ways a call ends are
                # deterministic facts the pipeline already knows, NOT
                # something classify_call's transcript-reading LLM should be
                # asked to infer. Each is checked here, before classify_call,
                # mirroring is_host_handoff's own frame.reason check above --
                # same mechanism, same place in the handler. See schemas/
                # call_classification.py's OUTCOME_CALL_TYPES comment for why
                # these bypass the LLM classifier entirely.
                async with steps.step("classify_and_store", finalize_db):
                    if is_host_handoff:
                        # Mira spoke the handoff phrase and ended its leg so
                        # Exotel's Connect applet can dial the host (see
                        # _wait_and_trigger_handoff / _HOST_HANDOFF_END_REASON).
                        # That the call WAS transferred is certain here. Whether
                        # the host then actually picked up (TRANSFERRED_TO_HOST)
                        # vs. missed it (TRANSFERRED_TO_HOST_MISSED) needs the
                        # Connect-leg's own outcome, which nothing reports back
                        # yet (Phase 2 -- an Exotel Connect StatusCallback would
                        # split these two). Until then every handoff is recorded
                        # as TRANSFERRED_TO_HOST: the host needs it on the Calls
                        # tab as a transfer regardless, and this is the more
                        # common case. NOTE the row also stays status=
                        # "in_progress" (set by finalize_status above) because
                        # exotel_connect_routing requires that to route the
                        # handoff -- only the Phase 2 callback can move it to a
                        # terminal status.
                        classification = ClassificationResult(
                            call_type="TRANSFERRED_TO_HOST",
                            confidence=1.0,
                            reason="Host took over the call; Mira handed off the live call to the host's phone.",
                        )
                    elif getattr(frame, "reason", None) == "silent caller":
                        # silence_watchdog.py's _on_timeout, EndWorkerFrame(
                        # reason="silent caller") -- the guest never responded.
                        # (A call that timed out on silence usually has an
                        # emptyish transcript anyway, which classify_call's own
                        # _pre_check would otherwise just degrade to the
                        # unrelated-sounding "INCOMPLETE".)
                        classification = ClassificationResult(
                            call_type="UNRESPONSIVE", confidence=1.0, reason="Guest did not respond to Mira's prompts."
                        )
                    else:
                        # Awaited inline (not fire-and-forget like guest memory
                        # below) because lead suppression a few lines down is
                        # gated on this result -- the guest has already
                        # disconnected by the time on_pipeline_finished fires,
                        # so this latency is invisible to them, it only delays
                        # how quickly the row settles.
                        classification = await call_classification_service.classify_call(transcript, duration_seconds)
                    await call_service.set_call_classification(finalize_db, call_session_id, classification)

                # Same one-shot-LLM-after-call-ends shape as classification
                # above, and just as safe to await inline -- summarize_call
                # never raises (see call_summary_service.py), so this can't
                # itself crash on_pipeline_finished.
                async with steps.step("summarize_and_store", finalize_db):
                    summary = await call_summary_service.summarize_call(transcript, duration_seconds)
                    await call_service.set_call_summary(finalize_db, call_session_id, summary)
                # A guest who spoke and was never answered (the model or speech
                # system failed quietly) is a missed guest too: alert the host
                # and admins so someone rings them back.
                async with steps.step("never_answered_alert"):
                    if (
                        not is_host_handoff
                        and call_metrics.user_turns >= 1
                        and call_metrics.bot_replies == 0
                        and (duration_seconds or 0) >= _NEVER_ANSWERED_MIN_SECONDS
                        and any(m.get("role") == "user" for m in context.messages)
                    ):
                        missed_call_service.spawn_alert(call_session_id, "never_answered")

                # Anything Mira promised in words that no tool recorded gets a
                # ticket now, so a promise cannot silently disappear.
                async with steps.step("reconcile_promises", finalize_db):
                    steps.require(summary, "summary")
                    await ticket_service.reconcile_promises(
                        finalize_db,
                        host_user_id=host_user_id,
                        call_session_id=call_session_id,
                        promises=summary.promises_made,
                    )

                # Persists this call's guard/validator firings plus the two
                # internal telemetry records and metered usage -- purely for
                # cross-call analytics / the admin panel, never read back
                # into a live call. Never raises (see the helper), so it
                # can't crash on_pipeline_finished.
                async with steps.step("persist_telemetry", finalize_db):
                    await _persist_call_telemetry(
                        finalize_db,
                        call_session_id=call_session_id,
                        host_user_id=host_user_id,
                        conversation_quality=conversation_quality,
                        audio_input_observer=audio_input_observer,
                        call_metrics=call_metrics,
                        end_frame=frame,
                        duration_seconds=duration_seconds,
                    )

                async with steps.step("lead_backfill_or_cleanup", finalize_db):
                    if any(m.get("role") == "user" for m in context.messages):
                        # Backfill the real caller's phone (from Exotel) and the
                        # property this call was about onto the lead the agent
                        # created during the call. backfill_lead only fills blank
                        # fields and NEVER creates a lead -- so a call where the
                        # agent captured nothing leaves no row (no "unknown guest"
                        # phantom), while a genuine phone lead still gets the
                        # caller's number even if the guest never said it aloud.
                        backfill: dict = {}
                        if caller_number and caller_number != call_service.BROWSER_TEST_CALLER_NUMBER:
                            backfill["phone"] = caller_number
                        if property_name:
                            backfill["properties_discussed"] = [property_name]
                        # Guest Memory's on-file name (kept fresh across calls by
                        # guest_memory_service.update_guest_memory_from_call) for
                        # a returning guest who didn't restate their name this
                        # call -- backfill_lead only fills a still-blank field,
                        # so this never overwrites a name the guest actually gave
                        # during THIS call. Without this, a call with no spoken
                        # name left Lead.guest_name blank, and the dashboard's
                        # Calls page fell back to CallSession's own computed
                        # guest_name property instead -- same profile name, but
                        # only the Calls page read it that way, not Leads.
                        if guest_known_name:
                            backfill["guest_name"] = guest_known_name
                        if backfill:
                            await lead_service.backfill_lead(finalize_db, call_session_id, **backfill)
                    else:
                        # A connection blip that never became a conversation --
                        # drop any near-empty lead a stray tool call may have made.
                        await lead_service.delete_if_empty(finalize_db, call_session_id)

                # ESCALATED_NO_TRANSFER outcome label: escalate_to_host
                # (tool_handlers.py) fires mid-call, well before this handler
                # runs, and does NOT set call_type itself -- writing it there
                # would just get overwritten by classify_call's result a few
                # lines above once the call actually ends. Detected here
                # instead by was_escalated_during_call, which checks for THIS
                # call's own escalation Notification row (see that function's
                # docstring for why the call-scoped Notification, not the
                # sticky Lead.escalated boolean, is the right signal), so
                # this relies on no new mid-call flag. Only overrides a NON-
                # qualified classification (JUNK/INCOMPLETE/UNKNOWN) -- an
                # escalation on a call that ALSO turned into a genuine
                # BOOKING_LEAD/GUEST_SUPPORT/etc conversation should keep
                # showing as that qualified content type, not be downgraded
                # to a bare "escalated" label. Skipped for a host handoff,
                # which already carries its own TRANSFERRED_TO_HOST label
                # from the branch above and takes precedence.
                async with steps.step("escalation_label", finalize_db):
                    steps.require(classification, "classification")
                    if classification.call_type not in QUALIFIED_CALL_TYPES and not is_host_handoff:
                        if await lead_service.was_escalated_during_call(finalize_db, call_session_id):
                            classification = ClassificationResult(
                                call_type="ESCALATED_NO_TRANSFER",
                                confidence=1.0,
                                reason="escalate_to_host was called during this call; no live transfer followed.",
                            )
                            await call_service.set_call_classification(finalize_db, call_session_id, classification)

                # Classification overrides whatever the live tool calls did --
                # a JUNK/INCOMPLETE/UNKNOWN call must never surface as a Lead,
                # even if update_lead/escalate_to_host captured real-looking
                # data mid-call (the full-transcript review is more informed
                # than in-call judgment). Runs regardless of which branch
                # above fired, since escalate_to_host can create a Lead
                # directly, independent of the backfill/delete_if_empty path.
                #
                # The two outcome labels that reach this point are handled
                # deliberately: UNRESPONSIVE (guest never spoke) SHOULD drop
                # any stray lead a tool call made -- there was no real
                # opportunity. TRANSFERRED_TO_HOST and ESCALATED_NO_TRANSFER
                # must KEEP their lead -- both are calls the host still needs
                # to act on, so deleting the CRM row would lose exactly the
                # follow-up the label exists to flag. (MISSED_AGENT_BUSY /
                # MISSED_SYSTEM_FAILURE never reach here -- their branches
                # return / raise before on_pipeline_finished.)
                async with steps.step("unqualified_lead_cleanup", finalize_db):
                    steps.require(classification, "classification")
                    # classify_call degrades to UNKNOWN when the classifier ITSELF failed (timeout,
                    # Groq 429/outage). That means "could not tell", not "junk": deleting the lead
                    # on it would let an LLM hiccup silently destroy a genuine guest opportunity.
                    if classification.classification_failed:
                        raise _PostCallStepSkipped("classification failed -- keeping any lead rather than deleting it")
                    _keep_lead_outcomes = {"TRANSFERRED_TO_HOST", "ESCALATED_NO_TRANSFER"}
                    if (
                        classification.call_type not in QUALIFIED_CALL_TYPES
                        and classification.call_type not in _keep_lead_outcomes
                    ):
                        await lead_service.delete_for_unqualified_call(finalize_db, call_session_id)
                async with steps.step("call_scorecard", finalize_db):
                    await _record_scorecard(
                        finalize_db,
                        call_session_id,
                        call_metrics,
                        transcript,
                        dict(low_confidence_transcript_guard.decision_counts),
                    )

                steps.log_summary()

            # Guest Memory (memory-architecture-plan.md section 1) -- fire
            # detached in its own session, after the lead backfill/cleanup
            # above has resolved, so it reads the lead's final state and
            # never adds latency to call teardown. A guest with no
            # resolvable profile (no caller_number) or no lead this call
            # (nothing captured) is a no-op, not an error.
            async def _update_guest_memory():
                try:
                    async with AsyncSessionLocal() as guest_memory_db:
                        await guest_memory_service.update_guest_memory_from_call(
                            guest_memory_db, call_session_id, guest_profile_id, property_id, property_name
                        )
                except Exception:
                    logger.exception("Guest memory update failed for call_session_id=%s", call_session_id)

            _spawn_background_task(_update_guest_memory())

            # Host-facing call summary email -- one per call that reaches
            # this handler normally, independent of whether it was
            # escalated (see app/services/call_summary_email.py). Skipped
            # for a host handoff: the guest isn't actually done talking to
            # someone yet (Exotel's Connect applet is about to bridge them
            # to the host), so a "call summary" email would be premature --
            # send it (if ever) once the Connect leg's own outcome is known,
            # which nothing reports back yet (same TRANSFERRED_TO_HOST_MISSED
            # gap noted above). Own session + detached task, same pattern as
            # _update_guest_memory above, so a slow/misconfigured SMTP
            # server can't add latency to call teardown.
            if not is_host_handoff:

                async def _send_call_summary_email():
                    async with AsyncSessionLocal() as summary_email_db:
                        await call_summary_email.send_call_summary_email(summary_email_db, call_session_id)

                _spawn_background_task(_send_call_summary_email())

        greeting_sent = False

        @transport.event_handler("on_client_connected")
        async def _on_connected_greeting(transport, client):
            # worker.queue_frame() injects the frame at the true SOURCE of the
            # pipeline, so it flows downstream through every real stage
            # (stt -> user_aggregator -> llm -> tts -> transport.output()).
            # STT/aggregators/LLM pass a TTSSpeakFrame through untouched since
            # it isn't audio or an LLM-input frame; TTS synthesizes it.
            # This is pipecat's own documented pattern for "bot speaks first"
            # and is the only mechanism that reliably reached TTS in testing --
            # pushing directly into llm.push_frame() or tts.push_frame() either
            # skipped TTS synthesis entirely or hit WebSocket lifecycle issues.
            #
            # SmallWebRTC can fire on_client_connected more than once per call
            # (ICE renegotiation) -- without this guard the greeting gets
            # queued again on the second firing and the guest hears it twice.
            nonlocal greeting_sent
            if greeting_sent:
                return
            greeting_sent = True
            if eval_mode:
                # No TTS under eval: make the LLM's text go straight to the harness. (The local EvalTransport
                # also asks for this from the connection's query string; the deployed route has no such hook.)
                await worker.queue_frame(LLMConfigureOutputFrame(skip_tts=True))
            try:
                # append_to_context=False: first_message is already seeded into
                # context.messages above (as an assistant turn, so the LLM knows
                # it was said). TTSSpeakFrame defaults append_to_context=True,
                # and pipecat's assistant aggregator commits any TTS-driven
                # utterance to context on its own (_handle_tts_started /
                # _handle_push_aggregation in llm_response_universal.py) --
                # left at the default, the greeting was being written into
                # context.messages a second time on every call, appearing
                # twice in a row in the transcript even with no reconnect.
                await worker.queue_frame(TTSSpeakFrame(first_message, append_to_context=False))
            except Exception:
                logger.warning("Initial greeting could not be sent; pipeline continues normally.")

        # The transport firing on_client_disconnected does NOT by itself
        # drive the pipeline to a terminal state -- it's just a callback.
        # Without this, a call that ends by the browser tab closing (the
        # normal way a test call ends, as opposed to clicking the in-page
        # disconnect button) never reaches on_pipeline_finished, so the
        # transcript never saves and the call sits at status="in_progress"
        # forever. This is pipecat's own documented pattern for exactly
        # this case (see its CLI template's event_handlers.jinja2).
        @transport.event_handler("on_client_disconnected")
        async def _on_client_disconnected(transport, client):
            logger.info("transport_client_disconnected -- cancelling pipeline")
            # The guest is gone, so the line is free NOW -- not after the
            # post-call work in on_pipeline_finished. See _CallLeaseGuard.
            await _release_lease("client_disconnected")
            await worker.cancel()

        # The ringing-tone task (see app/voice/ringing_audio.py) writes
        # directly to the same raw websocket this transport wraps -- it must
        # be fully stopped before runner.run() below, which is what starts
        # the transport's own writes (StartFrame -> transport.start() ->
        # first real audio out), or the two would race on the same socket.
        # Cancelling this late (right before handing the socket to the real
        # pipeline, not any earlier) is what lets the ringing tone cover as
        # much of the setup above -- STT/TTS build, LLM build, tool wiring --
        # as it can, while guaranteeing it can never still be playing once
        # Mira's own audio starts: cancel() + await here only returns once
        # the ringing loop has actually unwound (see ringing_audio.py's
        # docstring for why that ordering is airtight, not just usually fine).
        if ringing_audio_task is not None:
            ringing_audio_task.cancel()
            try:
                await ringing_audio_task
            except asyncio.CancelledError:
                pass

        # Phase 7/9: registered for every call, property-scoped or not.
        # guest_calling_notification (Phase 5, the WhatsApp "Take Call"
        # card) stays scoped to property_id is not None -- that's a real
        # product constraint on that specific notification's content, not
        # on the handoff machinery itself. But request_host_transfer (the
        # guest-initiated, in-call trigger) has no property dependency:
        # _wait_and_trigger_handoff only needs call_session_id, and
        # exotel_connect_routing's live-handoff branch already resolves
        # the transfer destination via CallSession.user_id, not
        # property_id, specifically so a portfolio-wide (Lead Agent) call
        # can be handed off too. Registering unconditionally is what makes
        # that reachable -- previously a Lead Agent call's guest asking to
        # be transferred fell through to handle_request_host_transfer's
        # property_id-is-None escalation fallback instead of a real
        # transfer, and even removing that fallback alone would have left
        # request_handoff() signaling into a call with no listener here.
        handoff_registered = True
        handoff_listener_task: asyncio.Task | None = None
        if handoff_registered:
            register_call(call_session_id)
            handoff_listener_task = asyncio.create_task(
                _wait_and_trigger_handoff(worker, call_session_id, host_handoff_phrase)
            )

        # Phase 2: independent hard ceiling on live-call lifetime -- see
        # _enforce_max_call_duration's own docstring for the full reasoning.
        # Unconditional (unlike handoff_listener_task above): every call
        # gets this backstop regardless of property_id/call mode, since the
        # background-audio failure mode it guards against isn't specific to
        # Guest Support vs Lead Agent calls. Created here, right alongside
        # handoff_listener_task and right before runner.run(), so its timer
        # starts at the same "the real pipeline is about to take over"
        # moment -- see that function's docstring for why this is the
        # correct start point (includes the greeting, excludes the earlier
        # DB-resolution/ringing-tone phase).
        max_duration_task = asyncio.create_task(
            _enforce_max_call_duration(worker, call_session_id)
        )

        try:
            runner = WorkerRunner()
            await runner.add_workers(worker)
            await runner.run()
        finally:
            # Mirrors the ringing-tone task's own cancel-and-await
            # discipline immediately above -- this task must never outlive
            # the pipeline it was watching on behalf of, regardless of
            # which of the many ways _run_pipeline_inner's own control flow
            # could reach this point (normal end, caller hangup, an
            # exception from runner.run() itself). Already-finished (the
            # handoff fired and this task's own queue_frame calls already
            # returned) is the common case and .cancel() on a done task is
            # a safe no-op.
            if handoff_listener_task is not None and not handoff_listener_task.done():
                handoff_listener_task.cancel()
                try:
                    await handoff_listener_task
                except asyncio.CancelledError:
                    pass
            if handoff_registered:
                unregister_call(call_session_id)

            # Phase 2: same cancel-and-await discipline as every other
            # background task in this finally block -- a call that ends
            # normally (silence watchdog, end_call, caller hangup, host
            # handoff, or an exception from runner.run() itself) must not
            # leave this task running past the pipeline's own lifetime.
            # Already-done is the overwhelming common case (a real call
            # essentially never reaches max_call_duration_seconds) and
            # .cancel() on a done task is a safe no-op, same as above.
            if not max_duration_task.done():
                max_duration_task.cancel()
                try:
                    await max_duration_task
                except asyncio.CancelledError:
                    pass


async def _reject_call_as_busy(
    websocket: WebSocket,
    call_data: CallData,
    ringing_audio_task: asyncio.Task | None,
    exotel_call_id: str | None,
) -> None:
    """The guest-facing side of a BUSY_RECOVERY decision: stop the ring
    tone, play the placeholder clip, hang up, close the socket. Pulled out
    of run_voice_pipeline (principal-review cleanup) so the busy-check in
    that function reads as one clear early gate ("if busy: reject and
    return") instead of a large inline block straddling the middle of what
    is otherwise pure "resolve and build a normal call" logic. Nothing here
    is new behavior -- same steps, same order, same fail-open exception
    handling as before this was extracted.
    """
    logger.info("busy_recovery_started call_id=%s", exotel_call_id)
    if ringing_audio_task is not None:
        ringing_audio_task.cancel()
        try:
            await ringing_audio_task
        except asyncio.CancelledError:
            pass
    if call_data.stream_id:
        await play_busy_message(websocket, call_data.stream_id)
    if exotel_call_id:
        logger.info("busy_recovery_hangup call_id=%s", exotel_call_id)
        try:
            await exotel_client.hangup_call(exotel_call_id)
        except Exception:
            logger.exception("Failed to hang up busy-recovery call %s", exotel_call_id)
    try:
        await websocket.close()
    except RuntimeError:
        pass  # caller already disconnected


async def run_voice_pipeline(websocket: WebSocket, call_data: CallData) -> None:
    exotel_call_id = call_data.call_id
    dialed_number = call_data.to_number
    caller_number = call_data.from_number
    # Set only on the BUSY_RECOVERY exit -- fires recovery_service AFTER the
    # `async with AsyncSessionLocal() as db:` block below has fully closed,
    # not from inside it. Keeps the two DB lifetimes (this call's own `db`,
    # and recovery_service's separate AsyncSessionLocal()) strictly
    # sequential rather than overlapping -- good hygiene on its own, and
    # avoids any doubt about the two interacting, on top of the specific,
    # already-fixed hazard documented at busy_recovery_property_id below
    # (reading an ORM attribute on an object from THIS session after this
    # session's own commit).
    busy_recovery_args: dict | None = None

    # Plays a looping ring tone directly on the raw websocket (see
    # app/voice/ringing_audio.py) while everything below -- DB lookups, then
    # the real pipeline build and Sarvam STT/TTS connect inside
    # _run_pipeline -- is still in progress. Confirmed via call logs this
    # setup takes ~4-6s total, which the guest otherwise hears as dead air
    # before Mira's first word. Cancelled just before _run_pipeline hands the
    # socket to the real transport (see the comment at that call site) --
    # every exit path below (early return or the normal path into
    # _run_pipeline) must account for stopping it.
    ringing_audio_task = (
        asyncio.create_task(play_ringing_tone(websocket, call_data.stream_id)) if call_data.stream_id else None
    )

    async with AsyncSessionLocal() as db:
        property_ = await call_service.get_property_by_number(db, dialed_number)
        lead_user = None if property_ is not None else await call_service.get_user_by_lead_number(db, dialed_number)

        if property_ is None and lead_user is None:
            logger.warning(
                "No property or lead line configured for dialed number %s, ending call %s",
                dialed_number,
                exotel_call_id,
            )
            if ringing_audio_task is not None:
                ringing_audio_task.cancel()
                try:
                    await ringing_audio_task
                except asyncio.CancelledError:
                    pass
            try:
                await websocket.close()
            except RuntimeError:
                pass  # caller already disconnected
            return

        if property_ is not None:
            host_user_id = property_.user_id
        else:
            host_user_id = lead_user.id
        # Captured as a plain value here (not read again later off property_
        # directly) mainly for readability/reuse across this block --
        # historically also worked around a MissingGreenlet hazard from
        # reading property_.id after a same-session Postgres commit, which
        # no longer applies now that acquire_or_reject touches Redis, not
        # this `db` session, at all.
        busy_recovery_property_id = property_.id if property_ is not None else None
        # Resolved once here from the host row loaded below, threaded into
        # _run_pipeline, never re-fetched mid-call. Overwritten below by
        # whichever branch (property or Lead Agent) actually runs -- both
        # now call resolve_host_handoff_phrase on their own host, since a
        # Lead Agent call can reach a real handoff too (see
        # handoff_registered above). This default is only ever seen if
        # neither branch runs (e.g. BUSY_RECOVERY exits first).
        host_handoff_phrase = _HOST_HANDOFF_PHRASE

        # CallCoordinator is the single authority on "is this host/property
        # already on a live call" -- see app/services/call_coordinator.py.
        # This pipeline only ever branches on the two-value Decision it
        # returns; it never sees lease internals beyond the Lease dataclass
        # (token/holder_ref/expires_at) -- renewal/release/transfer logic
        # stays entirely inside CallCoordinator. holder_ref is
        # exotel_call_id, the same identifier this call is already keyed by
        # everywhere else (CallSession.exotel_call_id) -- no new identifier
        # invented for this. Redis migration: acquire_or_reject no longer
        # takes `db` -- lease state lives in Redis now, not this Postgres
        # session (see call_coordinator.py's module docstring).
        #
        # Fails open (treated as START_PIPELINE) on any error beyond the
        # "someone else already holds this" case acquire() itself handles --
        # a Redis outage here must never turn away a real guest with no
        # actual conflicting call. Matches this codebase's existing
        # discipline for every other optional/best-effort dependency
        # (SearchApi, SMTP, Twilio all fail open rather than blocking the
        # guest -- see CLAUDE.md/docs/agents.md); unlike those, this failure
        # is logged loudly by call_coordinator.acquire_or_reject itself
        # (lease_redis_unavailable) as an explicit operational signal that
        # busy-call protection is degraded, not silently swallowed.
        try:
            decision, lease = await call_coordinator.acquire_or_reject(
                host_user_id, busy_recovery_property_id, holder_ref=exotel_call_id
            )
        except Exception:
            logger.exception(
                "CallCoordinator.acquire_or_reject failed for host %s, call %s; failing open (call proceeds)",
                host_user_id,
                exotel_call_id,
            )
            decision, lease = call_coordinator.Decision.START_PIPELINE, None
        if decision is call_coordinator.Decision.BUSY_RECOVERY:
            logger.warning(
                "Host/property %s already on a live call; rejecting call %s as BUSY_RECOVERY",
                host_user_id,
                exotel_call_id,
            )
            # Placeholder clip + hang up first -- the rejected caller's own
            # experience (short message, quick disconnect) must never wait
            # on anything below. Reuses the exact same raw-websocket audio
            # machinery as the ringing tone above (app/voice/ringing_audio.py)
            # -- both write Exotel's wire protocol directly because no
            # pipecat transport exists at this point in the call.
            await _reject_call_as_busy(websocket, call_data, ringing_audio_task, exotel_call_id)

            # RecoveryService (app/services/recovery_service.py) is the
            # consumer of BUSY_RECOVERY -- CallCoordinator itself knows
            # nothing about Leads/Notifications/WhatsApp (see its module
            # docstring). NOT fired from here: recorded and handed off to
            # the caller instead, which fires it as a detached task only
            # after `db` (this `async with` block) has fully closed -- see
            # busy_recovery_args' own comment for why firing it from inside
            # this block races the connection pool.
            busy_recovery_args = {
                "host_user_id": host_user_id,
                "property_id": busy_recovery_property_id,
                "caller_number": caller_number,
                "dialed_number": dialed_number,
            }

            # Calls-tab visibility for a busy-rejected call: this guest never
            # reaches the pipeline, so without this nothing would record the
            # call (the only other writer, Exotel's own status-callback
            # attach_exotel_call, only fires if Exotel is configured to POST
            # one for this CallSid, and even then never sets call_type).
            # Reuses this same still-open `db` session/block, consistent with
            # how the else-branch below does its own get_or_create_call_session
            # before this block closes. Best-effort inside the helper -- never
            # raises, so RecoveryService (fired below) is unaffected.
            await call_service.record_busy_rejected_call(
                db,
                exotel_call_id=exotel_call_id,
                property_id=busy_recovery_property_id,
                caller_number=caller_number,
                host_user_id=host_user_id,
            )
        else:
            guest = await call_service.get_or_create_guest_profile(db, caller_number, host_user_id)
            active_booking = await guest_booking_service.find_active_booking(
                db, host_user_id, guest.id if guest else None, caller_number
            )
            repeat_guest_discount = await pricing_engine.has_repeat_guest_discount(db, host_user_id)
            stays = await guest_booking_service.completed_stays(db, host_user_id, caller_number)
            relationship = (
                relationship_service.build_relationship(guest, stays, active_booking, today_ist())
                if settings.relationship_warmth_enabled
                else None
            )

            if property_ is not None:
                host = await db.get(User, property_.user_id)
                session = await call_service.get_or_create_call_session(
                    db,
                    exotel_call_id=exotel_call_id,
                    property_id=property_.id,
                    guest_profile_id=guest.id if guest else None,
                    caller_number=caller_number,
                    user_id=property_.user_id,
                )
                # Phase 5: "guest is calling Mira" host notification --
                # fired detached, its own DB session (this one is tied to
                # the live call's websocket lifetime), never awaited so a
                # slow/misconfigured WhatsApp send can't add latency to the
                # guest's call. See guest_calling_notification.py's own
                # docstring for the full reasoning (re-checks MIRA
                # ownership itself, idempotent per call_session_id).
                _spawn_background_task(
                    guest_calling_notification.maybe_notify_guest_calling(
                        property_.id, session.id, caller_number
                    )
                )
                system_prompt = build_system_prompt(
                    property_, guest, host, active_booking, caller_phone=caller_number,
                    repeat_guest_discount=repeat_guest_discount,
                    completed_stays=stays.count, relationship=relationship,
                    payments_enabled=await payment_service.payments_enabled_for(host),
                )
                first_message = first_message_for(property_, guest, host, relationship)
                property_id = property_.id
                property_name = property_.spoken_name or property_.display_name or property_.name
                voice_gender = host.agent_voice_gender
                host_handoff_phrase = resolve_host_handoff_phrase(host)
            else:
                properties = list(
                    (await db.scalars(select(Property).where(Property.user_id == lead_user.id))).all()
                )
                session = await call_service.get_or_create_call_session(
                    db,
                    exotel_call_id=exotel_call_id,
                    property_id=None,
                    guest_profile_id=guest.id if guest else None,
                    caller_number=caller_number,
                    user_id=lead_user.id,
                )
                system_prompt = build_lead_system_prompt(
                    lead_user, properties, guest, active_booking, caller_phone=caller_number,
                    repeat_guest_discount=repeat_guest_discount, completed_stays=stays.count,
                    relationship=relationship,
                    payments_enabled=await payment_service.payments_enabled_for(lead_user),
                    has_party_rules=await policy_stance.host_has_party_rules(db, lead_user.id, properties),
                )
                first_message = lead_first_message_for(lead_user, guest, relationship)
                property_id = None
                property_name = None
                voice_gender = lead_user.agent_voice_gender
                # A Lead Agent call can now reach a real handoff too (see
                # handoff_registered above) -- resolve the host's own
                # phrase the same way the property branch does, instead of
                # silently leaving the module default in place.
                host_handoff_phrase = resolve_host_handoff_phrase(lead_user)

            call_session_id = session.id

    # RecoveryService is fired here -- strictly after `db` (the async with
    # block above) has fully closed, not from inside it (see
    # busy_recovery_args' own comment near the top of this function).
    # Detached, same fire-and-forget pattern as every WhatsApp/email send in
    # tool_handlers.py -- the caller has already been disconnected inside
    # the BUSY_RECOVERY branch above, so nothing here can add latency to
    # their experience.
    if busy_recovery_args is not None:
        _spawn_background_task(recovery_service.handle_busy_recovery(**busy_recovery_args))
        return

    serializer = DiagnosticExotelFrameSerializer(stream_sid=call_data.stream_id, call_sid=exotel_call_id)
    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            serializer=serializer,
        ),
    )

    await _run_pipeline(
        transport,
        property_id,
        call_session_id,
        host_user_id,
        system_prompt,
        first_message,
        caller_number=caller_number,
        property_name=property_name,
        guest_profile_id=guest.id if guest else None,
        guest_known_name=guest.name if guest else None,
        exotel_call_id=exotel_call_id,
        ringing_audio_task=ringing_audio_task,
        voice_gender=voice_gender,
        call_lease_token=lease.token if lease is not None else None,
        host_handoff_phrase=host_handoff_phrase,
        recall_facts=(
            tuple(text for _, text in guest_facts.recallable_facts(guest.facts if guest else None, today_ist()))
            if settings.relationship_warmth_enabled
            else ()
        ),
    )


async def run_voice_pipeline_twilio(websocket: WebSocket, call_data: CallData) -> None:
    """Twilio equivalent of run_voice_pipeline above -- deliberately a
    parallel, independent function rather than a shared/refactored one, so
    nothing about the Exotel entry point above is touched. Added purely so
    real-call testing can continue on Twilio's free trial once Exotel
    credits run out (see app/config.py's twilio_voice_webhook_token
    comment for the full reasoning).

    Real differences from run_voice_pipeline, all forced by how Twilio's
    Media Streams protocol actually works (confirmed by reading pipecat's
    parse_telephony_websocket/_create_telephony_transport):
    - call_data.from_number/to_number come from TwiML <Parameter> custom
      stream parameters (see app/integrations/twilio_voice.py's
      build_connect_stream_twiml), not natively from Twilio's own "start"
      event the way Exotel's call_data.from_number/to_number are.
    - TwilioFrameSerializer needs account_sid/auth_token (reused from
      settings.twilio_account_sid/twilio_auth_token -- the same Twilio
      account already configured for WhatsApp), not just the stream/call
      SIDs ExotelFrameSerializer needs.
    - Property/host lookup goes through Property.twilio_number /
      User.twilio_lead_number (call_service.get_property_by_twilio_number /
      get_user_by_twilio_lead_number) -- separate columns from
      Property.exophone / User.lead_exophone, so a host can have both an
      Exotel and a Twilio number configured independently.
    - exotel_call_id is deliberately left unset (None) below -- passing a
      Twilio Call SID into that parameter would both mis-tag
      CallSession.exotel_call_id (a column that means something specific:
      an Exotel call identifier) and cause _run_pipeline_inner's call-ending
      path to wrongly attempt an Exotel hangup API call with a Twilio SID.
      Same as the browser-test pipelines below, which also always pass
      exotel_call_id=None -- a Twilio call simply always creates a fresh
      CallSession (no dedup-by-call-id), which is fine for testing and
      avoids needing any change to call_service.get_or_create_call_session's
      existing (Exotel-specific-by-name) parameter.
    - No explicit hangup-via-API on call end (unlike Exotel's
      exotel_client.hangup_call) -- not added here to avoid touching
      _run_pipeline_inner's Exotel-specific hangup branch. Twilio's own
      <Connect><Stream> TwiML verb already ends the call naturally once this
      websocket closes (there's nothing after <Connect> in the TwiML), so
      this isn't expected to leave calls hanging -- just not yet confirmed
      against a real Twilio call the way the Exotel path has been.

    The ring-tone helper (app/voice/ringing_audio.py) IS reused unchanged
    below -- not a modification, just a call into existing code -- because
    Twilio's own Media Streams outbound frame shape
    ({"event": "media", "streamSid": ..., "media": {"payload": ...}}) is
    byte-identical to Exotel's, confirmed against Twilio's own Media Streams
    documentation.

    CallCoordinator IS wired here too (cleanup-pass fix -- this was missing
    entirely, an undocumented gap, not a deliberate omission like the ones
    above): same acquire_or_reject/BUSY_RECOVERY/RecoveryService shape as
    run_voice_pipeline, with call_sid (Twilio's own call identifier) as
    holder_ref instead of exotel_call_id. Without this, two simultaneous
    Twilio calls to the same host/property would both start a full
    pipeline -- exactly the double-booking scenario Busy Call Recovery
    exists to prevent, silently unprotected on this path only.
    """
    call_sid = call_data.call_id
    dialed_number = call_data.to_number
    caller_number = call_data.from_number

    ringing_audio_task = (
        asyncio.create_task(play_ringing_tone(websocket, call_data.stream_id)) if call_data.stream_id else None
    )

    busy_recovery_args: dict | None = None

    async with AsyncSessionLocal() as db:
        property_ = await call_service.get_property_by_twilio_number(db, dialed_number)
        lead_user = (
            None if property_ is not None else await call_service.get_user_by_twilio_lead_number(db, dialed_number)
        )

        if property_ is None and lead_user is None:
            logger.warning(
                "No property or lead line configured for dialed Twilio number %s, ending call %s",
                dialed_number,
                call_sid,
            )
            if ringing_audio_task is not None:
                ringing_audio_task.cancel()
                try:
                    await ringing_audio_task
                except asyncio.CancelledError:
                    pass
            try:
                await websocket.close()
            except RuntimeError:
                pass  # caller already disconnected
            return

        if property_ is not None:
            host_user_id = property_.user_id
        else:
            host_user_id = lead_user.id
        busy_recovery_property_id = property_.id if property_ is not None else None
        host_handoff_phrase = _HOST_HANDOFF_PHRASE  # overwritten below by whichever branch runs

        try:
            decision, lease = await call_coordinator.acquire_or_reject(
                host_user_id, busy_recovery_property_id, holder_ref=call_sid
            )
        except Exception:
            logger.exception(
                "CallCoordinator.acquire_or_reject failed for host %s, call %s; failing open (call proceeds)",
                host_user_id,
                call_sid,
            )
            decision, lease = call_coordinator.Decision.START_PIPELINE, None
        if decision is call_coordinator.Decision.BUSY_RECOVERY:
            logger.warning(
                "Host/property %s already on a live call; rejecting Twilio call %s as BUSY_RECOVERY",
                host_user_id,
                call_sid,
            )
            # exotel_call_id=None here (never set on this path) -- same
            # helper run_voice_pipeline (Exotel) uses, correctly skips the
            # Exotel-specific hangup step: Twilio's <Connect><Stream> TwiML
            # ends the call once this websocket closes, there is nothing
            # Exotel-hangup-shaped to call.
            await _reject_call_as_busy(websocket, call_data, ringing_audio_task, exotel_call_id=None)

            busy_recovery_args = {
                "host_user_id": host_user_id,
                "property_id": busy_recovery_property_id,
                "caller_number": caller_number,
                "dialed_number": dialed_number,
            }

            # Same Calls-tab visibility guarantee as the Exotel path -- a
            # busy-rejected Twilio call is still a real call the host must
            # see. exotel_call_id=None here (Twilio calls never carry one),
            # which record_busy_rejected_call / get_or_create_call_session
            # tolerate -- the row just has a null exotel_call_id, same as
            # every normal Twilio CallSession.
            await call_service.record_busy_rejected_call(
                db,
                exotel_call_id=None,
                property_id=busy_recovery_property_id,
                caller_number=caller_number,
                host_user_id=host_user_id,
            )
        else:
            guest = await call_service.get_or_create_guest_profile(db, caller_number, host_user_id)
            active_booking = await guest_booking_service.find_active_booking(
                db, host_user_id, guest.id if guest else None, caller_number
            )
            repeat_guest_discount = await pricing_engine.has_repeat_guest_discount(db, host_user_id)
            stays = await guest_booking_service.completed_stays(db, host_user_id, caller_number)
            relationship = (
                relationship_service.build_relationship(guest, stays, active_booking, today_ist())
                if settings.relationship_warmth_enabled
                else None
            )

            if property_ is not None:
                host = await db.get(User, property_.user_id)
                session = await call_service.get_or_create_call_session(
                    db,
                    exotel_call_id=None,
                    property_id=property_.id,
                    guest_profile_id=guest.id if guest else None,
                    caller_number=caller_number,
                    user_id=property_.user_id,
                )
                # Phase 5: same "guest is calling Mira" notification as the
                # Exotel path above -- see that call site's comment.
                _spawn_background_task(
                    guest_calling_notification.maybe_notify_guest_calling(
                        property_.id, session.id, caller_number
                    )
                )
                system_prompt = build_system_prompt(
                    property_, guest, host, active_booking, caller_phone=caller_number,
                    repeat_guest_discount=repeat_guest_discount,
                    completed_stays=stays.count, relationship=relationship,
                    payments_enabled=await payment_service.payments_enabled_for(host),
                )
                first_message = first_message_for(property_, guest, host, relationship)
                property_id = property_.id
                property_name = property_.name
                voice_gender = host.agent_voice_gender
                host_handoff_phrase = resolve_host_handoff_phrase(host)
            else:
                properties = list(
                    (await db.scalars(select(Property).where(Property.user_id == lead_user.id))).all()
                )
                session = await call_service.get_or_create_call_session(
                    db,
                    exotel_call_id=None,
                    property_id=None,
                    guest_profile_id=guest.id if guest else None,
                    caller_number=caller_number,
                    user_id=lead_user.id,
                )
                system_prompt = build_lead_system_prompt(
                    lead_user, properties, guest, active_booking, caller_phone=caller_number,
                    repeat_guest_discount=repeat_guest_discount, completed_stays=stays.count,
                    relationship=relationship,
                    payments_enabled=await payment_service.payments_enabled_for(lead_user),
                    has_party_rules=await policy_stance.host_has_party_rules(db, lead_user.id, properties),
                )
                first_message = lead_first_message_for(lead_user, guest, relationship)
                property_id = None
                property_name = None
                voice_gender = lead_user.agent_voice_gender
                # A Lead Agent call can now reach a real handoff too (see
                # handoff_registered above) -- resolve the host's own
                # phrase the same way the property branch does, instead of
                # silently leaving the module default in place.
                host_handoff_phrase = resolve_host_handoff_phrase(lead_user)

            call_session_id = session.id

    if busy_recovery_args is not None:
        _spawn_background_task(recovery_service.handle_busy_recovery(**busy_recovery_args))
        return

    serializer = TwilioFrameSerializer(
        stream_sid=call_data.stream_id,
        call_sid=call_sid,
        account_sid=settings.twilio_account_sid or "",
        auth_token=settings.twilio_auth_token or "",
    )
    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            serializer=serializer,
        ),
    )

    await _run_pipeline(
        transport,
        property_id,
        call_session_id,
        host_user_id,
        system_prompt,
        first_message,
        caller_number=caller_number,
        property_name=property_name,
        guest_profile_id=guest.id if guest else None,
        guest_known_name=guest.name if guest else None,
        ringing_audio_task=ringing_audio_task,
        voice_gender=voice_gender,
        call_lease_token=lease.token if lease is not None else None,
        host_handoff_phrase=host_handoff_phrase,
        recall_facts=(
            tuple(text for _, text in guest_facts.recallable_facts(guest.facts if guest else None, today_ist()))
            if settings.relationship_warmth_enabled
            else ()
        ),
    )


async def run_browser_lead_pipeline(connection: SmallWebRTCConnection, user: User) -> None:
    """Same as run_browser_voice_pipeline, but for testing the Lead Agent
    flow across a host's full portfolio instead of one property."""
    transport = SmallWebRTCTransport(
        webrtc_connection=connection,
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
        ),
    )
    await run_lead_pipeline_on_transport(transport, user)


async def run_browser_demo_pipeline(
    connection: SmallWebRTCConnection,
    host: User,
    *,
    max_seconds: int,
    on_finished: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """The marketing site's public "test the agent" call: the Lead Agent for the sample host, for an anonymous
    visitor. Same pipeline as the dashboard's test call, inside `demo_mode.demo_scope()` (nothing reaches a person
    or a phone, no post-call steps) and hard-capped at `max_seconds`: the cap is enforced here, whatever the
    browser does, because every second of an open call is paid speech and model time."""
    transport = SmallWebRTCTransport(
        webrtc_connection=connection,
        params=TransportParams(audio_in_enabled=True, audio_out_enabled=True),
    )
    try:
        with demo_mode.demo_scope():
            await asyncio.wait_for(run_lead_pipeline_on_transport(transport, host), timeout=max_seconds)
    except asyncio.TimeoutError:
        logger.info("Demo call reached its %ss cap -- ending it", max_seconds)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Demo call pipeline failed")
    finally:
        try:
            await connection.disconnect()
        except Exception:
            logger.debug("Demo call: connection already closed")
        if on_finished is not None:
            try:
                await on_finished()
            except Exception:
                logger.exception("Demo call: on_finished hook failed")


async def run_lead_pipeline_on_transport(transport: BaseTransport, user: User, *, eval_mode: bool = False) -> None:
    """The Lead Agent call for `user`'s whole portfolio on any transport: the browser
    test above, and the eval harness (scripts/run_eval_bot.py, eval_mode=True)."""
    async with AsyncSessionLocal() as db:
        properties = list((await db.scalars(select(Property).where(Property.user_id == user.id))).all())
        guest = await call_service.get_or_create_guest_profile(
            db, call_service.BROWSER_TEST_CALLER_NUMBER, user.id, name="Browser test guest"
        )
        active_booking = await guest_booking_service.find_active_booking(db, user.id, guest.id if guest else None, None)
        repeat_guest_discount = await pricing_engine.has_repeat_guest_discount(db, user.id)
        session = await call_service.get_or_create_call_session(
            db,
            exotel_call_id=None,
            property_id=None,
            guest_profile_id=guest.id if guest else None,
            caller_number=call_service.BROWSER_TEST_CALLER_NUMBER,
            user_id=user.id,
        )
        system_prompt = build_lead_system_prompt(
            user, properties, guest, active_booking, repeat_guest_discount=repeat_guest_discount,
            payments_enabled=await payment_service.payments_enabled_for(user),
            has_party_rules=await policy_stance.host_has_party_rules(db, user.id, properties),
        )
        first_message = lead_first_message_for(user, guest)
        call_session_id = session.id
        guest_profile_id = guest.id if guest else None

    await _run_pipeline(
        transport,
        None,
        call_session_id,
        user.id,
        system_prompt,
        first_message,
        guest_profile_id=guest_profile_id,
        voice_gender=user.agent_voice_gender,
        eval_mode=eval_mode,
    )


async def run_eval_voice_pipeline(websocket: WebSocket) -> None:
    """The Lead Agent for the seeded eval host, driven by the pipecat eval harness over RTVI on an already
    accepted websocket (the deployed counterpart of scripts/run_eval_bot.py). The route in app/api/v1/voice.py
    only calls this after app.voice.eval_mode.eval_route_authorized."""
    from pipecat.evals.serializer import RTVIEvalSerializer

    from eval.seed import ensure_eval_host

    host = await ensure_eval_host()
    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            serializer=RTVIEvalSerializer(),
        ),
    )
    await run_lead_pipeline_on_transport(transport, host, eval_mode=True)
