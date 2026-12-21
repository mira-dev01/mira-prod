from functools import lru_cache
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Query params that a provider's connection string may include but that
# asyncpg's own connect() doesn't accept as kwargs -- forwarding any of these
# raises TypeError: connect() got an unexpected keyword argument, same
# failure mode sslmode/ssl already had before those were stripped in
# Settings._normalize_database_url below. Confirmed live: a Neon
# DATABASE_URL's own ?sslmode=require&channel_binding=require crashed every
# alembic upgrade/app startup on channel_binding specifically, since only
# sslmode/ssl were being stripped -- channel_binding is a libpq-level TLS
# channel-binding negotiation hint (asyncpg negotiates this automatically as
# part of its own TLS handshake, so dropping the param doesn't weaken the
# connection's actual security), not something asyncpg's connect() signature
# exposes as a parameter at all. Module-level, not a class attribute, since a
# leading-underscore attribute on a pydantic BaseSettings subclass becomes a
# ModelPrivateAttr descriptor rather than a plain value.
_ASYNCPG_UNSUPPORTED_QUERY_PARAMS = ("sslmode", "ssl", "channel_binding")


PLACEHOLDER_SECRET = "change-me"


def is_placeholder_secret(value: str | None) -> bool:
    """True for an unset/blank secret or the repo's "change-me" default."""
    return not value or not value.strip() or value.strip().lower() == PLACEHOLDER_SECRET


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    environment: str = "development"
    backend_base_url: str = "http://localhost:8000"
    frontend_base_url: str = "http://localhost:3000"
    # Extra origins allowed to hit the API via CORS, comma-separated (e.g.
    # "http://localhost:3000,https://staging.example.com"). Useful for hitting
    # a deployed backend from a local frontend during development. The
    # frontend_base_url above is always allowed and doesn't need to be repeated.
    cors_extra_origins: str = ""

    @property
    def cors_allowed_origins(self) -> list[str]:
        extra = [origin.strip() for origin in self.cors_extra_origins.split(",") if origin.strip()]
        return list(dict.fromkeys([self.frontend_base_url, *extra]))

    database_url: str = "postgresql+asyncpg://mira:mira@localhost:5432/mira_dev"
    # Whether DATABASE_URL asked for TLS via ?sslmode=require or ?ssl=require
    # (e.g. Neon). Derived from the raw URL by _use_asyncpg_driver below (that
    # query param is then stripped from database_url itself, since asyncpg's
    # connect() rejects an unrecognized "sslmode"/"ssl" kwarg forwarded from
    # the URL). Consumed as connect_args={"ssl": True} in database.py /
    # alembic/env.py, where asyncpg wants a bool/SSLContext, not a
    # query-string value. The platform's own internal DB URL has no such param, so
    # this correctly stays False there and TLS isn't forced on it.
    database_requires_ssl: bool = False

    # Postgres connection pool, set on purpose instead of inheriting SQLAlchemy's
    # silent defaults. The defaults below EQUAL those library defaults, so this
    # changes nothing until an env var overrides it; only recycle is a new,
    # deliberate addition (previously connections were never retired by age).
    #
    # Capacity per process = db_pool_size + db_max_overflow. Every live call, every
    # dashboard request and every open dashboard tab's SSE poll (one short query
    # every ~2s) draws from it. Against Supabase's session-mode pooler
    # (DATABASE_URL on port 5432) each pooled connection is a slot of the plan's
    # pooler limit, so keep (pool_size + max_overflow) x replicas below it, and
    # leave room for alembic/migrations. (Transaction-mode pooler, port 6543,
    # would additionally need asyncpg's statement_cache_size=0.)
    # db_pool_timeout is how long a request waits for a free connection before
    # failing -- 30s is far too long to hold a live call, lower it if you prefer
    # a fast error. db_pool_recycle_seconds retires connections older than that,
    # below the pooler/idle-timeout so a stale socket is never reused.
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_timeout: float = 30.0
    db_pool_recycle_seconds: int = 1800

    @model_validator(mode="before")
    @classmethod
    def _normalize_database_url(cls, data: dict) -> dict:
        value = data.get("database_url")
        if not value:
            return data
        # Render (and most hosts) hand out a bare postgres:// or postgresql://
        # connection string -- SQLAlchemy's async engine needs the asyncpg
        # driver named explicitly in the scheme.
        if value.startswith("postgres://"):
            value = "postgresql+asyncpg://" + value[len("postgres://") :]
        elif value.startswith("postgresql://"):
            value = "postgresql+asyncpg://" + value[len("postgresql://") :]

        parsed = urlsplit(value)
        params = parse_qsl(parsed.query)
        mode = next((v for k, v in params if k in ("sslmode", "ssl")), None)
        data["database_requires_ssl"] = mode is not None and mode not in ("disable", "false", "0")
        if parsed.query:
            remaining = [(k, v) for k, v in params if k not in _ASYNCPG_UNSUPPORTED_QUERY_PARAMS]
            parsed = parsed._replace(query=urlencode(remaining))
            value = urlunsplit(parsed)

        data["database_url"] = value
        return data

    # Clerk owns auth entirely (see app/auth/dependencies.py's
    # get_current_user) -- the old bcrypt/HS256-JWT/refresh-token system this
    # replaced is gone, not just unused. clerk_secret_key verifies session
    # JWTs server-side (via JWKS, derived from clerk_publishable_key);
    # clerk_publishable_key is frontend-only but kept here too for
    # completeness/single source of truth. clerk_dev_org_id is the one Clerk
    # Organization whose members see internal-only dashboard features (e.g.
    # "Talk to Mira") -- compared directly against a verified token's active
    # org id, no extra Clerk API call needed per request.
    clerk_secret_key: str | None = None
    clerk_publishable_key: str | None = None
    clerk_dev_org_id: str | None = None

    groq_api_key: str | None = None
    # llama-3.3-70b-versatile was deprecated by Groq on 2026-06-17;
    # openai/gpt-oss-120b is Groq's recommended replacement.
    groq_model: str = "openai/gpt-oss-120b"
    # Post-call classification/summary vs. the live voice LLM: see
    # app/integrations/llm_clients.py. A separate model or key keeps a burst of
    # finished calls from consuming the rate limit a call still in progress
    # needs. Both unset = same model/key as before.
    post_call_groq_model: str | None = None
    post_call_groq_api_key: str | None = None
    # At most this many post-call LLM requests at once per process.
    post_call_llm_max_concurrency: int = 2
    # Fallback chain tried in order (voice calls, and post-call classification/summary). groq_model
    # (above) stays as the configured default/first choice -- this list is
    # what _build_llm() in app/voice/pipeline.py actually walks, skipping any
    # model app/main.py's periodic health check has marked down (e.g. from a
    # 429 rate limit on gpt-oss-120b -- account is on a paid Groq plan as of
    # 2026-07-07, not free tier, but per-model limits still apply under
    # bursty call load). Every ID was confirmed live on 2026-11-13 via
    # client.models.list() against this account AND with a real tool call --
    # Groq renames/deprecates model ids periodically (see the groq_model
    # comment above re: llama-3.3-70b-versatile), so re-check before editing
    # this list. gpt-oss-20b and qwen3.8-27b are on separate rate-limit pools
    # from gpt-oss-120b, so a burst that exhausts one doesn't take down the
    # others. Each must support function calling, required for our tools
    # (app/voice/tools.py) -- don't add a model here without confirming that.
    # Only gpt-oss gets reasoning_effort/reasoning_format (see pipeline.py).
    # Post-call classification/summary walk the same chain in JSON mode (checked live 2026-12-15: all three
    # return valid JSON; a rare 400 json_validate_failed from a model just moves on to the next one).
    groq_models: list[str] = ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
    # OpenRouter (https://openrouter.ai) is used for EMBEDDINGS ONLY. No chat or
    # completion request may ever reach it (guarded by
    # tests/test_openrouter_embeddings_only.py); every LLM call goes to Groq.
    openrouter_api_key: str | None = None
    # Only "openrouter" serves embeddings today (Groq has no embeddings endpoint).
    embedding_provider: Literal["openrouter"] = "openrouter"
    embedding_model: str = "openai/text-embedding-3-small"

    # Bright Data Web Scraper API (Airbnb dataset gd_ld7ll037kqy322v05) --
    # onboarding's "import from Airbnb" flow. Their Airbnb product takes
    # individual listing URLs, not a host-profile URL that returns every
    # listing -- confirmed against their docs and sample dataset (no
    # discovery-by-host mode exists for Airbnb, unlike some of their other
    # scrapers). The host pastes each listing URL instead of one profile
    # link. See app/integrations/bright_data_client.py.
    bright_data_api_key: str | None = None

    # SearchApi.io's Airbnb engines (https://www.searchapi.io/airbnb-api) --
    # two uses, see app/integrations/searchapi_client.py: (1) daily
    # comparable-listing pricing for smart_pricing_service.py, feeding
    # Property.smart_price_estimate, one call per unique city; (2) live
    # per-listing price fetch for exact_airbnb_pricing properties during
    # get_pricing/negotiate_rate/check_calendar. Free tier is a small
    # one-time/monthly request allowance (SearchApi.io doesn't publish
    # which) -- redis_url below caches both to stretch it further. Unset =
    # both no-op/fall back cleanly (same pattern as bright_data_api_key).
    searchapi_api_key: str | None = None

    # TWO independent uses, deliberately not merged (see app/integrations/
    # redis_client.py's own module docstring for why):
    #   1. Optional TTL cache for SearchApi responses (redis_client.py),
    #      keyed off the same small free-tier allowance as searchapi_api_key
    #      above. Unset = every call hits SearchApi live; never blocks or
    #      errors a pricing quote on Redis being unreachable -- same
    #      "don't crash, don't block" pattern as everything else optional
    #      in this file.
    #   2. CallCoordinator's active-call ownership/lease mechanism (see
    #      app/services/call_coordinator.py, app/integrations/
    #      redis_lease_client.py) -- Redis is the SOLE source of truth for
    #      "is this host/property already on a live call?" as of the Redis
    #      migration; Postgres no longer participates. Unlike use 1, an
    #      unreachable Redis here is NOT a silent no-op: acquire_or_reject
    #      logs it loudly (lease_redis_unavailable) as a degraded-protection
    #      signal and fails OPEN (the call still proceeds -- a live guest
    #      call must never be rejected solely because Redis is down), while
    #      renew/release always fail open silently (never allowed to
    #      terminate/endanger an in-progress call). See call_coordinator.py's
    #      own module docstring for the full failure-policy reasoning.
    redis_url: str | None = None

    # Twilio WhatsApp -- a real WhatsApp Business number (Meta-approved),
    # not the Twilio Sandbox. Sender identity is either a raw `From` number
    # (twilio_whatsapp_from) or a Messaging Service (twilio_messaging_service_sid,
    # Twilio's recommended production pattern -- handles sender failover and
    # is required if you ever add more than one WhatsApp sender). If both are
    # set, twilio_client.py prefers the Messaging Service. See
    # app/integrations/twilio_client.py. Unset (both) = send_whatsapp/
    # send_photos fall back to the in-app notification stand-in only (same
    # "don't crash, don't block" pattern as SMTP/Bright Data above).
    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    twilio_whatsapp_from: str | None = None
    twilio_messaging_service_sid: str | None = None

    # Platform-wide kill switch, independent of whether Twilio credentials are
    # even set. Default True (today's unchanged behavior). Flip to False at
    # the infra level (Railway env var or local .env, no code change) when
    # Twilio is degraded/down account-wide -- every send_whatsapp/send_photos/
    # escalate_to_host WhatsApp attempt is skipped and the email + wa.me-link
    # fallback takes over instead (see tool_handlers.py). Deliberately NOT a
    # per-host setting -- a Twilio outage is a platform-wide event, not a
    # host preference (contrast host_call_hours_enabled above, which IS
    # per-host). Checked in exactly one place (twilio_client.py's
    # send_whatsapp_message/send_whatsapp_template) so every existing caller
    # already routes through it -- no other code should independently
    # re-derive "is Twilio usable" from just the credential vars.
    twilio_enabled: bool = True

    # WhatsApp template SIDs (escalation, busy recovery, availability, guest
    # calling, and every guest message) are not env vars: they live in
    # app/services/whatsapp_templates.py, "PASTE THE SIDs HERE".

    # HS256 signing secret for the Take Call action token (Phase 6, see
    # app/services/take_call_token.py) -- a short-lived, single-use grant
    # embedded in the WhatsApp "Take Call" link, verified with no Clerk
    # session involved. Deliberately a separate secret from every other
    # token/secret in this file (never reused across purposes) so rotating
    # it can never affect Exotel/Twilio webhook auth or Clerk sessions.
    # "change-me" default matches this file's existing convention for
    # every other must-be-set-in-production secret (exotel_webhook_token,
    # twilio_voice_webhook_token, etc.) -- fails loudly/obviously in a real
    # deployment that forgot to set it, rather than silently using a weak
    # default. UNLIKE those shared-secret tokens (compared via
    # hmac.compare_digest, never used as cryptographic key material), this
    # one IS an HMAC signing key -- pyjwt itself warns
    # (InsecureKeyLengthWarning) if it's under 32 bytes for HS256. Set a
    # real value at least 32 bytes long in production (e.g.
    # `openssl rand -hex 32`), not a short human-chosen phrase.
    take_call_token_secret: str = "change-me"

    # Shared-secret path token for the inbound WhatsApp webhook (see
    # app/api/v1/webhooks/whatsapp.py, app/services/whatsapp_reply_service.py)
    # -- same "path segment, not Twilio's own HMAC scheme" convention as
    # twilio_voice_webhook_token/exotel_webhook_token above. Configured as
    # this WhatsApp Business number's "WHEN A MESSAGE COMES IN" webhook URL
    # in the Twilio console.
    twilio_whatsapp_webhook_token: str = "change-me"
    # Read-only WhatsApp message monitor (app/api/v1/whatsapp_monitor.py, used by the Streamlit app
    # whatsapp_simulation.py at the repo root): lists the recent messages of this Twilio account with their
    # delivery status. Off (the route answers 404) unless this is set; the monitor sends it as X-Monitor-Token.
    whatsapp_monitor_token: str = ""

    # Twilio Voice -- an entirely separate integration from the WhatsApp
    # Business number above and from Exotel telephony (app/api/v1/voice.py's
    # exotel_voice_ws / app/voice/pipeline.py's run_voice_pipeline), added
    # so real-call testing can continue on Twilio's free trial when Exotel
    # credits run out, without touching any Exotel code path. Reuses
    # twilio_account_sid/twilio_auth_token above -- same Twilio account, just
    # also used for Voice now. Shared-secret path token, same pattern as
    # exotel_webhook_token (Twilio signs webhooks with its own HMAC scheme
    # too, but a shared-secret path segment is simpler and consistent with
    # the rest of this codebase). See app/integrations/twilio_client.py's
    # verify_voice_webhook_token and app/voice/pipeline.py's
    # run_voice_pipeline_twilio.
    twilio_voice_webhook_token: str = "change-me"

    # Fernet key(s) that encrypt each host's Razorpay secret at rest (see
    # app/utils/secrets.py). Comma-separated to rotate: the first encrypts,
    # all decrypt. Unset = hosts cannot save payment credentials at all (the
    # Billing tab says so) -- a secret is never stored in the clear. Generate:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    payment_encryption_key: str | None = None

    # Cloudinary -- re-hosts property photos scraped via Bright Data
    # (see app/integrations/cloudinary_client.py) so listing images survive
    # even if the source Airbnb listing is edited/removed, and so MIRA can
    # serve a resized/optimized version to guests later rather than hotlink
    # Airbnb's own CDN. All three required together; any missing = upload
    # skipped silently (same "don't crash, don't block" pattern as
    # bright_data_api_key/SMTP_*).
    cloudinary_cloud_name: str | None = None
    cloudinary_api_key: str | None = None
    cloudinary_api_secret: str | None = None

    sarvam_api_key: str | None = None
    sarvam_stt_model: str = "saaras:v3"
    sarvam_tts_model: str = "bulbul:v3"
    sarvam_tts_speaker: str = "roopa"

    # Server-side STT VAD/noise-rejection tuning (saaras:v3 only -- see
    # SarvamSTTSettings in pipecat/services/sarvam/stt.py). Distinct from,
    # and currently unrelated to, app/voice/vad.py's _VAD_PARAMS: that tunes
    # the LOCAL Silero VAD pipecat runs client-side for interruption/turn-
    # timing purposes only. Local VAD does not gate what audio reaches
    # Sarvam -- every AudioRawFrame is streamed to Sarvam continuously
    # regardless of local VAD state (confirmed via pipecat's STTService.
    # process_frame/process_audio_frame) -- so Sarvam's OWN server-side VAD
    # is the actual, and until now unconfigured, gate on what counts as
    # speech worth transcribing at all. Root cause: a background voice loud/
    # sustained enough to clear Sarvam's own (currently default) speech-
    # start threshold gets transcribed as if it were the guest, and nothing
    # downstream (SilenceWatchdogProcessor's blank-only filter, the turn-stop
    # strategy) can tell the difference -- there is no confidence field on
    # the transcript that measures speech-authenticity (see
    # language_probability's docstring: it measures LANGUAGE-detection
    # confidence, not whether the segment is genuine caller speech, so it is
    # deliberately not used as a noise-rejection signal here).
    #
    # Every field below defaults to None ("not sent, use Sarvam's own
    # server default") -- a fresh deploy with none of these set is BYTE-
    # IDENTICAL in behavior to before this setting existed. Starting points,
    # not empirically tuned against real call logs yet (same "starting
    # point" caveat semantic_search_timeout_seconds above documents for
    # itself) -- Phase 0/1 investigation found no existing baseline in this
    # repo to derive a specific number from, unlike the local VAD's
    # start_secs=0.35 (which WAS tuned against real call logs). Deliberately
    # conservative in the one direction that matters most: biased toward
    # never cutting off a real guest, since a false negative here (rejecting
    # real speech) is worse than a false positive (occasionally transcribing
    # background noise) -- see CLAUDE.md-adjacent guidance on this tradeoff.
    # Requires real-call validation before being trusted as a production
    # default; see documentation/ for the Phase 1 validation matrix.
    sarvam_vad_positive_speech_threshold: float | None = None
    sarvam_vad_negative_speech_threshold: float | None = None
    # Minimum consecutive speech frames required before Sarvam starts a
    # speech segment at all -- the most direct lever against a short,
    # single-syllable noise blip ("No", a mic bump) being transcribed,
    # without touching turn-taking timing (unlike the local VAD's
    # start_secs, this only affects whether Sarvam STARTS a segment, not
    # pipecat's own interruption/turn-stop logic). 2 is a conservative
    # starting point -- Sarvam's own unconfigured default already accepts
    # 1, so this asks for one additional frame of sustained speech before a
    # segment begins, without approaching an aggressive value that risks
    # clipping a genuine short reply like "Yes."
    sarvam_vad_min_speech_frames: int | None = 2
    sarvam_vad_first_turn_min_speech_frames: int | None = None
    sarvam_vad_negative_frames_count: int | None = None
    sarvam_vad_negative_frames_window: int | None = None
    # Volume floor (dB) below which audio is too quiet to be considered
    # speech -- the most direct lever against a distant/background talker on
    # a speakerphone call (quieter than the near-field guest) without
    # affecting segment-start timing at all. Left unset (None) by default:
    # unlike min_speech_frames' frame-count semantics (where "one extra
    # frame" has an intuitive, bounded worst case), a dB threshold's safe
    # value depends on real call audio levels this investigation has no
    # measured baseline for -- setting a wrong value here risks silently
    # rejecting a genuinely quiet guest, which constraint (18) explicitly
    # prohibits trading off casually. Available to configure once real-call
    # audio levels are observed (Phase 1 validation matrix).
    sarvam_vad_start_speech_volume_threshold: float | None = None
    sarvam_vad_interrupt_min_speech_frames: int | None = None
    sarvam_vad_pre_speech_pad_frames: int | None = None
    sarvam_vad_num_initial_ignored_frames: int | None = None

    # Phase 2: independent hard ceiling on live-call lifetime -- a reliability
    # backstop, NOT the primary background-audio fix (that's the sarvam_vad_*
    # tuning above). SilenceWatchdogProcessor's inactivity detection depends
    # entirely on trusting non-blank transcripts as real caller activity (see
    # app/voice/silence_watchdog.py) -- if background noise/speech keeps
    # generating non-blank transcripts, that mechanism can never fire, no
    # matter how well-tuned. This setting exists to guarantee a call still
    # ends even in that failure mode: a single, unconditional timer, started
    # once per call, that never resets for any reason (not STT activity, not
    # VAD, not LLM responses, not tool calls, not interruptions) -- see
    # app/voice/pipeline.py's _enforce_max_call_duration.
    #
    # 600s (10 minutes) is a DELIBERATELY GENEROUS starting point, not a
    # tuned production value -- this repository has no historical call-
    # duration data (no logs, no fixtures, no analytics) to derive an
    # optimal number from, confirmed by repo-wide search during Phase 2's
    # investigation. Chosen to be safely above any real booking/pricing/
    # negotiation conversation's plausible length (so a normal call should
    # never come close to hitting it) while still being a genuine backstop
    # against a call that's stuck open indefinitely. Needs real-call
    # validation (real call-length distribution data) before being tuned
    # down to a tighter production value -- same "starting point, not
    # empirically tuned" discipline as the sarvam_vad_* settings above.
    max_call_duration_seconds: int = 600

    # TURN relay for the in-dashboard "test in browser" WebRTC feature.
    # STUN alone (just discovering each side's public address) is enough on
    # localhost, but most cloud hosts don't allow the resulting direct UDP
    # media connection through at all -- ICE then times out instead of
    # connecting. TURN relays the actual audio through a third server over
    # a connection that looks like normal outbound traffic, which works
    # around that. Optional: only used if turn_url is set; falls back to
    # STUN-only (works on localhost, not on most cloud hosts) otherwise.
    turn_url: str | None = None
    turn_username: str | None = None
    turn_credential: str | None = None

    # Mobile carrier networks frequently block or throttle plain UDP (what
    # turn_url above uses) far more aggressively than WiFi/broadband --
    # confirmed by browser test calls failing on mobile data while working
    # fine on WiFi. A TURNS-over-TCP relay on port 443 looks identical to
    # normal HTTPS traffic to any carrier NAT/firewall, so it's offered as a
    # second ICE server alongside turn_url rather than replacing it -- the
    # browser tries all candidates and uses whichever the network allows.
    # Same username/credential as turn_url (Metered and most providers issue
    # one credential pair valid across all of their relay endpoints).
    turn_url_tls: str | None = None

    @field_validator("turn_url", "turn_url_tls")
    @classmethod
    def _validate_turn_url(cls, value: str | None) -> str | None:
        if value is not None and not (value.startswith("turn:") or value.startswith("turns:")):
            raise ValueError(
                f"TURN_URL must start with 'turn:' or 'turns:', got: {value!r}"
            )
        return value

    # The account-global host-call-hours window now lives entirely on
    # User.host_call_hours_enabled/_start/_end/_timezone, editable per host
    # from Settings -- see documentation/host-call-hours-and-handoff.md.
    # The former FIXED_HOST_HOURS_START/_END env-var override (a global,
    # non-editable Asia/Kolkata window forced onto every host) has been
    # retired: it was a temporary rollout measure that bypassed this exact
    # per-host setting, so keeping both around risked routing calls off a
    # value the Settings page couldn't see or change. If a global emergency
    # override is ever needed again, it should be reintroduced deliberately
    # (with its own precedence documented in call_ownership.py), not restored
    # from history.

    exotel_sid: str | None = None
    exotel_api_key: str | None = None
    exotel_api_token: str | None = None
    exotel_subdomain: str = "api.exotel.com"
    exotel_webhook_token: str = "change-me"
    # The deployed eval websocket (app/api/v1/voice.py `/voice/eval/ws/{token}`, docs/documentation/golden-eval-suite.md).
    # Empty = the route is off, which is the default and the only correct value in production. Set a long random
    # value (>= 24 characters) only on a non-production deployment, and the route still refuses a database whose
    # name does not say eval/test unless EVAL_ALLOW_ANY_DATABASE=1 (app/voice/eval_mode.py).
    eval_route_token: str = ""

    # The public "Test the agent" call on the marketing site (app/api/v1/demo_call.py). Off unless BOTH of these
    # are set: DEMO_HOST_EMAIL names a sample host account (scripts/seed_landing_demo_host.py creates it with
    # invented properties) and DEMO_CALL_SECRET (32+ bytes, `openssl rand -hex 32`) signs the single-use call
    # tokens. A demo call runs the real agent against that sample host only; WhatsApp, payment links, technician
    # dispatch, escalations and live transfers are simulated (app/voice/demo_mode.py). Every limit below bounds
    # what an anonymous visitor can spend, so tighten them before widening them.
    demo_host_email: str = ""
    demo_call_secret: str = ""
    demo_call_max_seconds: int = 120
    demo_call_max_concurrent: int = 3
    demo_call_per_ip_hour: int = 3
    demo_call_per_phone_day: int = 2
    demo_call_daily_cap: int = 150
    # Cloudflare Turnstile. Set both to require the bot check; leave both empty to skip it (local development).
    demo_turnstile_site_key: str = ""
    demo_turnstile_secret: str = ""
    # Optional: e-mail this address the visitor's name and number when a demo call starts.
    demo_lead_notify_email: str = ""

    @property
    def demo_call_enabled(self) -> bool:
        return bool(self.demo_host_email.strip()) and len(self.demo_call_secret.encode()) >= 32
    exotel_gateway_ip: str | None = None
    exotel_gateway_port: int = 5070

    # Email escalation summaries -- interim stand-in for a WhatsApp Business
    # API host notification (that needs Meta business verification + Exotel
    # KYC approval, no instant sandbox exists unlike Twilio's). Sent via
    # Resend's HTTP API (port 443), not SMTP -- confirmed live 2026-09-24
    # via a from-inside-the-container connectivity test (see
    # app/integrations/email_client.py's own module docstring) that Railway
    # blocks outbound SMTP ports (587/465) at the network level on both
    # `dev` and `production`, identically, while port 443 connects
    # instantly -- no SMTP host/credential combination could ever have
    # worked here, so this isn't a config choice, it's the only transport
    # that actually reaches the network. Resend picked over SendGrid for its
    # free tier (SendGrid's account already in place is a paid one -- no
    # need for a second paid provider just for this). Unset = escalate_to_host/
    # call summary emails still create their in-app notification, just skip
    # the email (see app/integrations/email_client.py).
    resend_api_key: str | None = None
    resend_from_email: str | None = None

    ical_sync_interval_minutes: int = 15

    # Experimental (shagun branch only, not deployed to main/production).
    # "vad_fixed" is today's proven SpeechTimeoutUserTurnStopStrategy
    # (user_speech_timeout=0.9s) in app/voice/pipeline.py, unchanged by
    # default. "hybrid_experimental" swaps in
    # app/voice/turn_strategies.HybridCompletenessUserTurnStopStrategy, which
    # extends the wait (up to a hard cap) when the transcript looks
    # mid-sentence, instead of firing at a fixed timeout. Local-only via
    # TURN_DETECTION_STRATEGY in backend/.env -- deliberately not added to
    # CLAUDE.md's env var table, since that is shared production config.
    turn_detection_strategy: Literal["vad_fixed", "hybrid_experimental"] = "vad_fixed"

    # Backchannel-aware barge-in (app/voice/backchannel_start_strategy.py).
    # Off by default: today's behavior (any VAD-detected sound interrupts
    # Mira's in-progress speech) is unchanged unless this is enabled.
    # When on, while Mira is speaking a guest sound only interrupts once it
    # lasts backchannel_min_interrupt_secs, and a pure acknowledgement
    # ("hmm", "haan", "okay") never opens a turn. Total barge-in latency is
    # VAD start_secs (0.35s) + this value. Needs real-call validation before
    # being turned on for production.
    backchannel_filter_enabled: bool = False
    backchannel_min_interrupt_secs: float = 0.5

    # Volume ducking while the guest talks over Mira (app/voice/barge_in_ducking.py).
    # Off by default; intended to be enabled together with the backchannel
    # filter above. barge_in_duck_gain is the fraction of normal volume.
    barge_in_ducking_enabled: bool = False
    barge_in_duck_gain: float = 0.3

    # Server-side acoustic echo cancellation for phone (Exotel) calls
    # (app/voice/echo_canceller.py): subtracts Mira's own outgoing audio from
    # the guest's incoming audio so a speakerphone guest doesn't make Mira
    # interrupt herself. Off by default; browser test calls never use it
    # (the browser already cancels echo). Needs real-call validation.
    echo_cancellation_enabled: bool = False

    # Phase 1A audio-input telemetry (app/voice/audio_input_observer.py) --
    # observation only, never changes what Mira hears or says. On by default
    # so the shadow-week data actually accumulates; kill-switch exists only
    # in case the per-frame level measurement ever shows up as CPU pressure
    # (its own measured cost is persisted per call as observer_overhead_ms).
    audio_input_telemetry_enabled: bool = True

    # Quiet keyboard-typing bed while a lookup tool runs (app/voice/
    # typing_sound.py). Plays only in silence -- never over the guest or Mira.
    # Kill-switch only; on by default.
    typing_sound_enabled: bool = True

    # Usage metering for the internal /admin panel (app/services/
    # usage_meter.py) -- every paid external call is recorded fail-open into
    # service_usage_events. Kill-switch only; on by default.
    usage_metering_enabled: bool = True

    # Internal /admin panel (app/api/v1/admin_auth.py, app/api/v1/admin.py).
    # Entirely separate from host (Clerk) auth: an emailed one-time code,
    # then a short-lived HS256 JWT signed with admin_jwt_secret. Only the
    # comma-separated admin_emails can request a code; the allowlist is
    # re-checked on every request, so removing an address revokes access
    # immediately. admin_jwt_secret has NO default on purpose -- unset means
    # admin login is disabled (503), never "signed with a guessable key".
    admin_emails: str = "abhayatrivedi2005@gmail.com,shagunverma.2004@gmail.com"
    admin_jwt_secret: str | None = None
    admin_session_hours: int = 12
    admin_otp_ttl_minutes: int = 10

    # Neon (Postgres) usage for the admin panel's Balances view -- an API key
    # from Neon Console -> Account settings -> API keys, and the project id
    # from Project settings. Both unset = the Neon card shows "not
    # configured", nothing else is affected.
    neon_api_key: str | None = None
    neon_project_id: str | None = None

    @property
    def admin_email_set(self) -> frozenset[str]:
        return frozenset(e.strip().lower() for e in self.admin_emails.split(",") if e.strip())

    # Service health monitoring (app/observability/, app/services/
    # health_monitor_service.py) -- live up/degraded/down status per
    # external dependency on the /admin home page, plus email alerts.
    # "auto" log format = one JSON object per line (Railway parses these into
    # searchable attributes) everywhere except local development/tests.
    log_format: Literal["auto", "json", "text"] = "auto"
    # Minimum level every log sink records. "auto" = INFO in production, DEBUG
    # everywhere else. At DEBUG pipecat logs the whole prompt on every turn (~80 KB
    # with the guest's name and booking), which production must not store. Set
    # LOG_LEVEL=DEBUG on a deployed test environment that runs as production.
    log_level: Literal["auto", "DEBUG", "INFO", "WARNING", "ERROR"] = "auto"

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value):
        if not isinstance(value, str):
            return value
        value = value.strip()
        return "auto" if value.lower() == "auto" else value.upper()
    # Who gets the urgent/resolved/daily-digest emails (via Resend, same
    # sender as every other email).
    alert_emails: str = "abhayatrivedi2005@gmail.com,shagunverma.2004@gmail.com"
    # dev and production watch the same third-party accounts, so only one of
    # them should email -- unset means "production only". Both environments
    # still show live status on their own /admin page and record incidents.
    health_alerts_enabled: bool | None = None
    # Degraded (not down) has to persist this long before it emails; down
    # always emails immediately.
    health_degraded_alert_minutes: int = 10
    # While still down AND still failing, re-send at most this often.
    health_alert_reminder_minutes: int = 120
    # 03:30 UTC = 09:00 IST.
    health_digest_hour_utc: int = 3
    health_digest_minute_utc: int = 30

    @property
    def alert_email_list(self) -> list[str]:
        return [e.strip() for e in self.alert_emails.split(",") if e.strip()]

    @property
    def health_alerts_active(self) -> bool:
        if self.health_alerts_enabled is not None:
            return self.health_alerts_enabled
        return self.is_production

    @property
    def effective_log_level(self) -> str:
        if self.log_level != "auto":
            return self.log_level
        return "INFO" if self.is_production else "DEBUG"

    @property
    def log_as_json(self) -> bool:
        if self.log_format != "auto":
            return self.log_format == "json"
        return self.environment.lower() not in {"development", "local", "test"}

    # Kill-switch for recommend_properties' semantic search layer
    # (app/services/property/retrieval/semantic_search.py) -- the one place
    # in this codebase that makes a synchronous embedding API call on the
    # live voice-call path (every other embedding use is write-time
    # fire-and-forget or read-time against already-stored vectors). Default
    # on since the layer is already timeout-guarded and fails open to
    # SQL-only results, but this gives an instant, no-redeploy way to
    # disable it entirely if real-call latency/cost turns out worse than
    # expected.
    enable_semantic_property_search: bool = True
    # Hard cap on the one live-call embedding request semantic_search.py
    # makes. Starting point, not empirically tuned yet -- see that module's
    # docstring. Never allowed to stack with retries; one attempt, one
    # timeout, done.
    semantic_search_timeout_seconds: float = 1.5

    # Knowledge-base grounding (app/services/property/kb_retrieval.py,
    # app/voice/kb_grounding_guard.py). All thresholds are STARTING POINTS
    # that must be tuned with scripts/tune_kb_retrieval.py against a real
    # embedding key (the golden set lives in tests/kb_golden_set.py); they
    # cannot be validated without one.
    #
    # kb_guard_mode: "off" = only the money class runs (it is never optional: a spoken amount, percentage or
    # free/discount/refund claim must match a tool result or a money fact on file); "shadow" = detects and logs
    # (kb_guard_would_block) but never changes what is spoken; "enforce" =
    # replaces an unsupported sentence with the not-on-file line and logs a
    # gap. Default shadow: run it on real calls for a week, review the
    # kb_guard_would_block lines for false positives, then switch to enforce.
    kb_guard_mode: str = "shadow"

    # property_scope_guard_mode (app/voice/property_scope_guard.py): the agent may only pitch the property names of
    # the host on the call. "enforce" = a sentence naming another host's property is not spoken (the guest hears a
    # neutral line) and an operator-only property_scope_leak event is written; "shadow" = records only; "off" =
    # nothing. Raw ids are never spoken in enforce/shadow.
    property_scope_guard_mode: str = "enforce"

    # Engineering kill-switches for the conversational-building work (docs/conversational-building.md, T3.3).
    # Both default ON and are deliberately NOT host-visible settings (R3: warmth is a product default).
    # relationship_warmth_enabled: the stage greeting, the relationship block in the prompt, the remembered
    #   facts (stored after a call AND recalled) and their guardrails. Off = every caller is treated as before.
    # sales_conversation_enabled: price bands + the tier-up teaser, "did you mean <city>?", and the
    #   low-interest "send the pictures and prices" hand-off. Off = the search and the replies run as before.
    relationship_warmth_enabled: bool = True
    sales_conversation_enabled: bool = True
    # Sampling temperature for the voice LLM (Groq). A
    # lower value makes the model less likely to improvise detail the knowledge
    # base doesn't contain -- a secondary mitigation, behind search_faq's
    # fact-only results and the grounding guard. 0.5 is a starting point that
    # still leaves room for the varied phrasing the prompt asks for; set to a
    # negative number to leave the provider default untouched.
    llm_temperature: float = 0.5
    # Hard cap on the query-embedding call search_faq makes on the live call
    # path. On timeout/failure retrieval continues lexical-only -- it never
    # falls back to model knowledge. The dev deploy waits 2.0 unless the env var
    # says otherwise (_longer_kb_embedding_wait_on_dev).
    kb_embedding_timeout_seconds: float = 1.0
    # Diagnostic logging for test calls (docs/prompt-and-cold-start.md, Phase L). Both default OFF.
    # diagnostic_log_text: include the (digit-masked) first characters of a guest's question/place name in the
    #   kb./loc. log lines; off = only a length and a short hash. Turn on for a test call, off afterwards.
    # exotel_diagnostics: before each hang-up, read the call's state from Exotel (one extra GET) and log it, so a
    #   403 can be told apart as "call already over" vs "no permission". Costs one REST call per call.
    diagnostic_log_text: bool = False
    exotel_diagnostics: bool = False
    # Embedding cosine (query vs fact) at/above which a fact is a confident
    # match, and the lower bound for a "possibly relevant" fact.
    kb_found_cosine: float = 0.45
    kb_possible_cosine: float = 0.32
    # Voice LLM failover: how long a Groq model gets to produce its FIRST chunk
    # before the call moves on to the next model in GROQ_MODELS (the last
    # model gets 3x this). Too low and a slow-but-healthy reasoning model gets
    # bounced; too high and a stalled provider means dead air.
    llm_first_chunk_timeout_seconds: float = 3.0

    # Hard ceiling on how long a live pricing question may wait for the paid
    # SearchApi.io rate lookup (coordinates + per-listing price) before the
    # call is answered from the static base_price instead, marked as an
    # estimate. The lookup keeps running in the background and warms the cache
    # for the guest's next question. Was effectively unbounded (2 x 15s).
    live_pricing_budget_seconds: float = 4.0

    # Lexical coverage (fraction of the query's content words found in a
    # fact) at/above which a fact is a confident / a possible match.
    kb_found_coverage: float = 0.6
    kb_possible_coverage: float = 0.34

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"

    @model_validator(mode="after")
    def _longer_kb_embedding_wait_on_dev(self) -> "Settings":
        if self.environment.lower() in {"dev", "development"} and "kb_embedding_timeout_seconds" not in self.model_fields_set:
            self.kb_embedding_timeout_seconds = 2.0
        return self

    @model_validator(mode="after")
    def _refuse_placeholder_secrets_in_production(self) -> "Settings":
        """Production must not boot on a placeholder credential.

        take_call_token_secret is the HMAC key behind the WhatsApp "Take
        Call" links and exotel_webhook_token is the only thing authenticating
        Exotel's callbacks/voice websocket. Left at the "change-me" default
        both are public knowledge: anyone could forge a take-call link or
        open a call websocket. A loud boot failure on a bad deploy is far
        cheaper than silently running with them. (The optional Twilio
        tokens are NOT checked here -- an unused integration may legitimately
        leave them unset; instead webhook_auth fails closed for them.)
        """
        if not self.is_production:
            return self
        problems = [
            name
            for name, value in (
                ("TAKE_CALL_TOKEN_SECRET", self.take_call_token_secret),
                ("EXOTEL_WEBHOOK_TOKEN", self.exotel_webhook_token),
            )
            if is_placeholder_secret(value)
        ]
        if len(self.take_call_token_secret.encode()) < 32 and "TAKE_CALL_TOKEN_SECRET" not in problems:
            problems.append("TAKE_CALL_TOKEN_SECRET (shorter than 32 bytes)")
        if problems:
            raise ValueError(
                "Refusing to start in production with placeholder/weak secrets: "
                + ", ".join(problems)
                + ". Set real random values (e.g. `openssl rand -hex 32`)."
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
