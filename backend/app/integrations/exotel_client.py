"""Thin wrapper around Exotel's REST API.

The actual voice conversation runs through app/api/v1/voice.py and
app/voice/pipeline.py (a websocket the Exotel Voicebot Applet streams audio
to), not through this client. This client only covers what we call from app
code: optional SMS fallback and webhook-token verification for Exotel's
call-status callbacks (also reused to verify the voice websocket's token).
"""

import logging
import time

import httpx

from app.config import settings
from app.utils.diag_log import key_tail
from app.utils.webhook_auth import verify_shared_secret_token

logger = logging.getLogger(__name__)

# In-process, best-effort de-dup for hangup_call: not a correctness
# mechanism (a second process/restart starts with an empty set, and Exotel
# itself tolerates a redundant "Status: completed" POST against an
# already-ended call -- this is not two people getting double-charged, it's
# one wasted HTTP round trip), just avoids firing the same REST call twice
# for the same call_sid when two teardown paths in this process legitimately
# race (e.g. the normal on_pipeline_finished path and a watchdog/cancellation
# path both reaching hangup_call for the same call). A plain set keyed by
# call_sid, not Redis/DB-backed -- deliberately not the kind of
# cross-process-authoritative state CallCoordinator's lease is; see
# app/services/call_coordinator.py for that. Grows by one short string per
# call for the life of the process, never evicted -- at realistic call
# volumes (thousands/day, not millions/sec) that's a few KB even after a
# very long uptime, not worth TTL/eviction machinery for.
_hangup_requested: set[str] = set()


def verify_webhook_token(token: str | None) -> bool:
    """Exotel does not HMAC-sign callbacks, so we require a shared secret
    token configured as a query param on the callback URL itself."""
    return verify_shared_secret_token(token, settings.exotel_webhook_token)


async def send_sms(to: str, body: str) -> dict:
    if not (settings.exotel_sid and settings.exotel_api_key and settings.exotel_api_token):
        return {"status": "skipped", "reason": "Exotel credentials not configured"}

    url = f"https://{settings.exotel_subdomain}/v1/Accounts/{settings.exotel_sid}/Sms/send.json"
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.post(
            url,
            auth=(settings.exotel_api_key, settings.exotel_api_token),
            data={"From": settings.exotel_sid, "To": to, "Body": body},
        )
        response.raise_for_status()
        return response.json()


async def hangup_call(call_sid: str, trigger: str | None = None) -> dict:
    """Force-terminates a live call via Exotel's Calls API. Closing our end
    of the Voicebot Applet's WebSocket stream only stops the streaming
    portion -- confirmed live, guests were left connected on a silent line
    after Mira's own closing line finished, because nothing was actually
    telling Exotel's platform to hang up the underlying PSTN call. Same
    Twilio-style REST convention Exotel mirrors elsewhere (see send_sms).

    Idempotent per call_sid within this process (see _hangup_requested) --
    a second call for the same call_sid, once the first has actually
    succeeded, is a same-process no-op rather than a second REST round
    trip. A call_sid is marked only on success (see below), deliberately
    not up front -- marking before the request would let a transient
    failure (network error, non-2xx from Exotel) permanently block any
    future retry attempt for that call_sid within this process, which is
    strictly worse than the duplicate-request problem this guard exists to
    avoid."""
    if call_sid in _hangup_requested:
        return {"status": "skipped", "reason": "hangup already requested for this call"}

    if not (settings.exotel_sid and settings.exotel_api_key and settings.exotel_api_token):
        return {"status": "skipped", "reason": "Exotel credentials not configured"}

    url = f"https://{settings.exotel_subdomain}/v1/Accounts/{settings.exotel_sid}/Calls/{call_sid}.json"
    auth = (settings.exotel_api_key, settings.exotel_api_token)
    sid_tail = call_sid[-8:]
    logger.info(
        "exotel.hangup.start call_sid=%s trigger=%s subdomain=%s account_tail=%s key_tail=%s",
        sid_tail, trigger or "-", settings.exotel_subdomain, key_tail(settings.exotel_sid), key_tail(settings.exotel_api_key),
    )
    async with httpx.AsyncClient(timeout=10.0) as client:
        state_before = await _read_call_state(client, url, auth, sid_tail) if settings.exotel_diagnostics else "not_checked"
        started = time.monotonic()
        response = await client.post(url, auth=auth, data={"Status": "completed"})
        # The body is what tells "the call was already over" from "this key may not change calls"; raise_for_status
        # alone would throw it away.
        logger.info(
            "exotel.hangup.result call_sid=%s http=%s exotel_code=%s body=%r ms=%d call_state_before=%s",
            sid_tail,
            response.status_code,
            _exotel_code(response),
            " ".join(response.text.split())[:300],
            (time.monotonic() - started) * 1000,
            state_before,
        )
        response.raise_for_status()
        _hangup_requested.add(call_sid)
        return response.json()


def _exotel_code(response: httpx.Response) -> str:
    """Exotel's own error code (e.g. 34009 "Action forbidden") from a JSON error body, or '-'."""
    try:
        body = response.json()
        error = body.get("RestException") or body
        return str(error.get("Code") or "-")
    except Exception:
        return "-"


async def _read_call_state(client: httpx.AsyncClient, url: str, auth: tuple, sid_tail: str) -> str:
    """Diagnostic only (EXOTEL_DIAGNOSTICS): the call's status just before we ask Exotel to end it, logged as
    `exotel.call_state`. Never raises -- a failed read must not stop the hang-up."""
    try:
        response = await client.get(url, auth=auth)
        call = (response.json().get("Call") or {}) if response.status_code == 200 else {}
        status = str(call.get("Status") or "-")
        logger.info(
            "exotel.call_state call_sid=%s status=%s direction=%s duration=%s http=%s",
            sid_tail, status, call.get("Direction") or "-", call.get("Duration") or "-", response.status_code,
        )
        return status if response.status_code == 200 else f"http_{response.status_code}"
    except Exception as exc:
        logger.info("exotel.call_state call_sid=%s status=read_failed exc=%s", sid_tail, type(exc).__name__)
        return "read_failed"
