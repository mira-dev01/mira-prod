# Database Schema

PostgreSQL via SQLAlchemy async (asyncpg driver). All models live in `backend/app/models/` and inherit `UUIDPkMixin` (UUID `id` primary key, `default=uuid.uuid4`) and `TimestampMixin` (`created_at`/`updated_at`, both `DateTime(timezone=True)`, server-defaulted to `now()`) from `app/models/mixins.py`. See [architecture.md](architecture.md) for the engine/session setup and [research-flow.md](research-flow.md) / [agents.md](agents.md) for how these tables are used at runtime.

## Hosting and connection pool

Postgres is hosted per Railway environment: **Supabase** on `dev` (the app connects through its **session-mode** pooler, port 5432) and **Neon** on `production`. The SQLAlchemy pool is set explicitly in `app/database.py` from `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` / `DB_POOL_TIMEOUT` / `DB_POOL_RECYCLE_SECONDS` (defaults 5 / 10 / 30s / 1800s, the first three equal to SQLAlchemy's old implicit defaults), with `pool_pre_ping` on. Capacity per process is `pool_size + max_overflow`; in session mode each pooled connection occupies a pooler slot, so keep `(pool_size + max_overflow) × replicas` (plus alembic and ad-hoc scripts) below the plan's limit. `database.pool_stats()` feeds the 60s health job, which warns (`db_pool_pressure`) at 80% checked out. A transaction-mode pooler (port 6543) would additionally require asyncpg's `statement_cache_size=0`. Tests run against a local Postgres (`mira_test`) and Redis, never Supabase.

## Alembic

Migrations live in `backend/alembic/versions/`. Apply with `alembic upgrade head` (run from `backend/`, needs `DATABASE_URL` resolvable).

Current head: **`b7d3a1c9e5f2` — gazetteer tables (`places`/`place_aliases`/`admin_regions`) + `properties.latitude/longitude/state/district/location_source`** (verified against `alembic heads`; the 2026-11-09 security/hygiene changes added no migration).

Full history, oldest to newest:

```
<base> -> 8d937521de4c   initial schema
8d937521de4c -> 08b6a6949f77   drop vapi columns
08b6a6949f77 -> df8097774c5d   add leads and faq entries
df8097774c5d -> 750ff224edb7   add airbnb_listing_id to properties
750ff224edb7 -> 96046254326b   scope airbnb_listing_id uniqueness to per-user
96046254326b -> a1e3085944c1   add user_id to call_sessions for lead-agent call attribution
a1e3085944c1 -> 896a916936e2   add usp to properties, agent customization fields to users
896a916936e2 -> c4147f84e6a1   add neighborhood_info to properties
c4147f84e6a1 -> f3cebf679a80   add lead status/occasion and unanswered_questions
f3cebf679a80 -> d3a9f5c1b2e4   add notification_email to users
d3a9f5c1b2e4 -> e7c2a4f8d9b1   enable pg_trgm for fuzzy faq search
e7c2a4f8d9b1 -> a1b2c3d4e5f6   add host registration fields to users
a1b2c3d4e5f6 -> b7d4e6f2a913   add photos to properties
b7d4e6f2a913 -> c8e1f4a02b7d   add host memory discount policy fields and host_discount_rules table
c8e1f4a02b7d -> d4f7a91c3e5b   add guest memory fields to guest_profiles and lead.guest_profile_id
d4f7a91c3e5b -> e91a3f5c8d2b   add question_embedding to faq_entries and unanswered_questions
e91a3f5c8d2b -> f3a8c1d7e4b6   add seasonal_notes to properties
f3a8c1d7e4b6 -> baf955ef4370   add smart pricing fields to properties
baf955ef4370 -> 8818413a6d0a   add exact_airbnb_pricing to properties
8818413a6d0a -> b3f6a1d8c9e2   add call_type classification to call_sessions
b3f6a1d8c9e2 -> 6aa03c77c36f   add airbnb coordinates to properties
6aa03c77c36f -> d8a1f47c2b6e   add lead_id to call_sessions
d8a1f47c2b6e -> 5161e38a221b   add minimum_nights to properties
5161e38a221b -> 50f60d900d25   add clerk_user_id to users
50f60d900d25 -> c09a22f820ff   make hashed_password nullable for Clerk cutover
c09a22f820ff -> 7a7297081aaa   migrate legacy property.faq to faq_entries
7a7297081aaa -> a1c9e6f4d2b7   convert call_sessions.ai_summary to jsonb
a1c9e6f4d2b7 -> b2d7f5a1e3c9   add call_sessions.dismissed_at
b2d7f5a1e3c9 -> cc04e38bed6f   add agent_voice_gender to users
7a7297081aaa -> fb704d3f696c   add host photo and whatsapp assist toggle
fb704d3f696c -> 0c9b52d0cbd8   add host banner_url
('0c9b52d0cbd8', 'cc04e38bed6f') -> 5e62da6e4f7d   merge host profile and voice-gender/dismissed-at branches
5e62da6e4f7d -> 833b55b32b84   add canonical name fields to properties
833b55b32b84 -> d16066a213c6   add landmarks and amenity_tags to properties
d16066a213c6 -> 810e248aba2c   add bedroom_count to properties
810e248aba2c -> d65ddc51db7f   add property_chunks
d65ddc51db7f -> a1c4e8f7b2d3   add agent_language_policy to users
a1c4e8f7b2d3 -> a1c9f4e2b6d3   add twilio voice number columns
a1c9f4e2b6d3 -> 0a8ae066bf5c   add is_premium to properties
0a8ae066bf5c -> 66f90a703525   add property pricing rules
66f90a703525 -> c22483e0853a   add host intelligence fields
c22483e0853a -> 054ea268d326   add index on notification property_id
054ea268d326 -> 9c3f2a7e5d41   merge host_discount_rules and property_pricing_rules into negotiation_rules
9c3f2a7e5d41 -> 6384600c83f2   add call_leases
6384600c83f2 -> 356d5c923c77   add lead recovery metadata (entry_channel, recovery_reason)
356d5c923c77 -> 3fae82f7b3d0   add notification lead_id and responded_at
3fae82f7b3d0 -> 7a236ad1ffd1   index notification lead_id and channel
7a236ad1ffd1 -> 8f1c4b9e2a67   add lead busy recovery availability tracking
8f1c4b9e2a67 -> 9fd5d655d830   add call handling schedule to properties + handoff_status to call_sessions
9fd5d655d830 -> c4153fd289d2   add stages to negotiation_rules
c4153fd289d2 -> f041738fce4c   add call_quality_events
f041738fce4c -> a3f1c9d24e08   add host call hours (host_call_hours_*) + agent_handoff_phrase to users
a3f1c9d24e08 -> c7e2a91d4f10   add admin monitoring tables
c7e2a91d4f10 -> e5b8d2f1a9c3   add booking pricing/attribution fields + price_events
...                           (further revisions up to bcde09807b54, see `alembic history`)
bcde09807b54 -> c4f1a8d2e6b9   knowledge-base fact columns on property_chunks (source_kind, source_ref, meta) + unanswered_questions.source
c4f1a8d2e6b9 -> d7a2b5c9e1f3   faq_entries.group_id (one FAQ applied to several properties)
d7a2b5c9e1f3 -> e9b3c7d1a4f2   users.agent_config + properties.agent_config_overrides (Agent rules, JSONB; NULL = defaults)
e9b3c7d1a4f2 -> a5d9e2c7b1f4   tickets table (durable follow-ups behind what the agent promises a guest)
a5d9e2c7b1f4 -> b6e1d3f8a2c5   leads.busy_recovery_callback_due_at (busy-call no-callback check)
b6e1d3f8a2c5 -> c7f2a9d4b8e1   policies + policy_documents (booking policies the agent answers from)
c7f2a9d4b8e1 -> d8a3b6e1f4c7   payment_requests + hold_waiters + users.billing_config (payment links and date holds)
d8a3b6e1f4c7 -> f4b8d2a6c1e9   rent by the room: properties.room_* + bookings.stay_scope/rooms_booked
f4b8d2a6c1e9 -> b7d3a1c9e5f2   gazetteer tables (places/place_aliases/admin_regions) + properties.latitude/longitude/state/district/location_source (HEAD)
```

If a session ever fails with demo-login 500s or a missing-column error, check `alembic heads` against the running DB first — a DB left behind on an old revision is a common cause (see `project_state.md` at the repo root for the 2026-07-15 incident).

## Tables

### `users` (`User`, `app/models/user.py`)

| Column | Type | Notes |
|---|---|---|
| `id` | UUID PK | |
| `email` | String(255), unique, not null | |
| `hashed_password` | String(255), not null | |
| `name`, `phone` | String, nullable | |
| `tier` | String(32), default `tier_1` | |
| `status` | String(32), default `active` | non-`active` users are rejected by `get_current_user` |
| `lead_exophone` | String(32), unique | dialed number that routes to the Lead Agent (portfolio-wide) |
| `business_name`, `airbnb_host_status`, `property_count_estimate` | | self-reported host registration profile, no Airbnb verification |
| `timezone` | String(64), default `Asia/Kolkata` | |
| `terms_accepted_at` | DateTime, nullable | |
| `notification_email` | String(255), nullable | overrides `email` as the escalation-email recipient when set |
| `agent_first_message`, `agent_persona`, `agent_escalation_phrase` | Text, nullable | per-host voice agent customization; `None` = Mira's default. `agent_first_message` supports `{host_name}`/`{property_name}`/`{city}`/`{guest_name}` placeholders |
| `agent_handoff_phrase` | Text, nullable | line Mira speaks when transferring a live call to the host after they tap *Take Call*; `None` = `DEFAULT_HOST_HANDOFF_PHRASE`. A "loop in the host" variant is rejected at write time and falls back to the default at read time. See `documentation/host-call-hours-and-handoff.md` |
| `host_call_hours_enabled` | Boolean, default `false` | account-global host call hours master switch. `false` = Mira answers 24/7 |
| `host_call_hours_start`, `host_call_hours_end` | String(8), nullable | `"HH:MM"` 24h window bounds; overnight (start > end) valid. Only read when `host_call_hours_enabled` |
| `host_call_hours_timezone` | String(64), default `Asia/Kolkata` | IANA identifier the window is evaluated in (validated at the schema layer). Read by `call_ownership.resolve_effective_call_owner` |
| `discount_policy_text` | Text, nullable | host's free-text discount policy paragraph, re-parsed via `POST /negotiation-rules/parse` into `HostDiscountRule` rows; not itself read by the pricing engine |
| `negotiation_allowed` | Boolean, default `true` | `False` disables all negotiation for this host |
| `max_discount_percent_override` | Numeric(5,2), nullable | overrides `MAX_NEGOTIATION_DISCOUNT_PERCENT` |
| `allow_pets`, `allow_early_checkin` | Boolean, nullable | |
| `follow_up_channel_preference` | String(32), nullable | |

Relationships: `properties`, `leads`, `faq_entries`, `discount_rules` (all cascade delete-orphan).

### `properties` (`Property`, `app/models/property.py`)

Unique on `(user_id, airbnb_listing_id)`.

| Column | Type | Notes |
|---|---|---|
| `user_id` | UUID FK → users, cascade delete | |
| `name`, `city` | String | |
| `exophone` | String(32), unique | dialed number that routes to Guest Support for this one property |
| `base_price` | Numeric(10,2), default 0 | nightly rate before surge/discounts |
| `ical_url` | String(1024), nullable | for calendar sync (`app/services/calendar_service.py`) |
| `usp` | String(280), nullable | one-line distinguishing description, led with in the system prompt |
| `house_rules`, `neighborhood_info` | Text, nullable | authoritative free text for the voice agent's local-area/policy answers |
| `faq` | JSONB list, default `[]` | legacy inline FAQ (see `faq_service.search_legacy_property_faq`) — separate from the `faq_entries` table |
| `amenities` | JSONB list, default `[]` | |
| `photos` | JSONB list, default `[]` | Cloudinary-hosted URLs, re-hosted so they survive source-listing edits/removal |
| `check_in_time`, `check_out_time` | String(8), defaults `14:00`/`11:00` | |
| `max_guests` | Integer, default 4 | |
| `seasonal_notes` | JSONB list, default `[]` | `{note, start_month, end_month}` entries; surfaced in the prompt only when the current month falls in range (wraparound ranges like Nov–Feb are valid — `start_month > end_month`) |
| `airbnb_listing_id` | String(64), indexed | unique per-user, not globally; captured at Bright Data import time, also the key used to fetch this listing's live price (see below) |
| `smart_price_estimate`, `smart_price_sample_size`, `smart_price_updated_at` | Numeric/Integer/DateTime, all nullable | daily comparable-listing median for this property's city, refreshed by `smart_pricing_service.py` — informational only, shown on the Pricing dashboard page, never fed into `calculate_price` |
| `exact_airbnb_pricing` | Boolean, default `false` | when true, `pricing_engine.calculate_price` fetches this exact listing's live price for the exact requested dates (via `airbnb_listing_id` + SearchApi.io) instead of `base_price` math, and skips weekend-surge/cleaning-fee/tax markup entirely — for hosts on Airbnb Smart Pricing whose listed price is already final. See [research-flow.md](research-flow.md) |
| `airbnb_latitude`, `airbnb_longitude` | Numeric(9,6), nullable | this listing's GPS coordinates, resolved once via SearchApi's `airbnb_property` engine and cached here permanently (a listing's location doesn't change) — used to build the tight `bounding_box` search that reliably finds this exact listing for a live price fetch. `NULL` until the first `exact_airbnb_pricing` live fetch for this property succeeds |
| `latitude`, `longitude` | Numeric(9,6), nullable | where the property is, for "anything near Kasol?" search (`app/services/geo/`). **Deliberately separate from `airbnb_latitude/longitude`** (those only ever hold the Airbnb listing's own point for the live-price bounding box). Set from the host's website/map pin (`scripts/set_property_locations.py`) or, for an unambiguous name only, guessed at import (`geo.property_location.guess_point_from_text`). `NULL` = unlocated: such a property is still matched by the free-text location filter |
| `state`, `district` | String(80), nullable | derived from the point (nearest gazetteer place), never typed — a region query ("Himachal") matches `state` exactly instead of free text |
| `location_source` | String(24), nullable | `host_website` / `host_pin` / `gazetteer` — how far to trust the point |

Relationships: `owner` (User), `bookings`, `call_sessions`, `technicians`, `pricing_rules`, `notifications` — all cascade delete-orphan on the property.

### Gazetteer: `places`, `place_aliases`, `admin_regions` (`app/models/place.py`)

Read-only reference data (GeoNames India, CC BY 4.0 — attribution required), loaded by `python -m scripts.load_gazetteer --download --dir <dir>` (replaces the tables in one transaction; `--admin1 11 39` loads only chosen states, the full set is ~114 MB with indexes). Empty until loaded — lookups then find nothing and `recommend_properties` uses the free-text location match alone, so deploying the migration first regresses nothing. Nothing on the live-call path writes to these tables or calls an external geocoder.

| Table | Notes |
|---|---|
| `places` | one row per populated place (villages → cities): `name` (ASCII, spoken aloud), `name_norm` (exact key), `name_key` (consonant skeleton, so "Kasaul"/"Kasol" share a key), `lat`/`lng`, `admin1_code`/`admin2_code`, `population`. Indexed on `name_norm`, `name_key`, `(lat, lng)` |
| `place_aliases` | alternate spellings (GeoNames' "Naini Tal" ↔ "Nainital"); PK `(place_id, alias_norm)` |
| `admin_regions` | state (`IN.11` Himachal Pradesh) and district (`IN.11.026` Kullu) names, joined on the codes above |

### `bookings` (`Booking`, `app/models/booking.py`)

Unique on `(property_id, source_uid)`. iCal-synced or host-entered calendar data. Since `e5b8d2f1a9c3` it also carries the booking's canonical price and Mira attribution (see `app/services/booking_reconciliation_service.py`).

| Column | Type | Notes |
|---|---|---|
| `property_id` | UUID FK → properties, cascade delete | |
| `guest_phone`, `guest_name` | String, nullable | |
| `check_in`, `check_out` | Date, not null | |
| `platform` | String(32), default `airbnb` | |
| `source_uid` | String(255), nullable | dedup key from the iCal feed |
| `status` | String(32), default `confirmed` | |
| `kind` | String(16), default `reservation` | `reservation` or `blocked` (no-guest iCal block such as "Airbnb (Not available)"). Both block availability; only analytics distinguishes them |
| `guest_phone_last4` | String(4), nullable | From Airbnb's iCal DESCRIPTION, an attribution identity signal |
| `initial_price`, `negotiated_price` | Numeric(12,2), nullable | Stay totals from the matched Mira conversation. Informational only |
| `final_booking_price` | Numeric(12,2), nullable | **The only price financial analytics read.** NULL = incomplete financial data, never "0" |
| `currency` | String(3), default `INR` | |
| `price_source` | String(32), default `unknown` | `mira_conversation` / `host_confirmed` / `host_entered` / `external_pms` / `unknown` |
| `price_status` | String(32), default `unknown` | `confirmed` / `pending_confirmation` / `unknown` (pre-feature rows) |
| `price_confirmed_at`, `price_confirmed_by` | DateTime / String(16) | actor: `host` or `mira` |
| `price_reviewed_at` | DateTime, nullable | Host answered the price question (including "not yet"), so the queue stops asking |
| `mira_attribution_status` | String(16), default `unknown` | `confirmed` (host) / `probable` / `not_attributed` / `unknown`. Only `confirmed` counts as Mira impact |
| `mira_attribution_call_session_id`, `mira_attribution_lead_id` | UUID FK, SET NULL | The matched conversation |
| `mira_attribution_signals` | JSONB list | Why it matched, shown to the host |
| `mira_attribution_reviewed_at` | DateTime, nullable | Host's Yes/No time |


**Rent by the room** (`app/services/stay_scope.py`): one property row is bookable as the entire place (the existing `base_price`/`max_guests`/`ical_url`) and, when `room_rental_enabled`, by the room (`room_base_price` per room per night, `rentable_room_count`, `room_max_guests` per room, `room_details`, `room_ical_url` for a separate Airbnb room-listing calendar). `room_rental_enabled` false (every property by default) means nothing room-related is read anywhere. `bookings.stay_scope` (`entire_place` default | `rooms`) and `rooms_booked` say what a booking takes. `calendar_service.is_available` is unchanged (any overlapping booking blocks the whole place); `scope_availability` is the scope-aware check. A whole-place request over guests' room bookings is a "double occupancy": the guest hears a temporary hold and the host gets one high-urgency escalation + ticket (`tool_handlers._double_occupancy_answer`). Payment links are deliberately not offered for room stays (the payment sweeper reads any overlapping booking as a clash).

### `price_events` (`PriceEvent`, `app/models/price_event.py`)

Append-only price history: `initial_quote` (get_pricing), `counter_offer` / `accepted_offer` (negotiate_rate), `final_price` (a booking's final price was set). Written detached and fail-open from the live call path (`app/services/price_event_service.py`). Columns: `user_id`, `property_id`, `call_session_id`, `booking_id` (linked by reconciliation), `price_type`, `source`, `price` / `list_price` / `guest_offer` (stay totals), `currency`, `nights`, `check_in`/`check_out` (NULL for a nights-only quote). No history before `e5b8d2f1a9c3`.

### `call_sessions` (`CallSession`, `app/models/call_session.py`)

| Column | Type | Notes |
|---|---|---|
| `exotel_call_id` | String(64), unique | |
| `user_id` | UUID FK → users, `SET NULL` | always set when the host is known — Lead Agent calls have `property_id=NULL` but still belong to a host; **dashboard queries must scope by `user_id`, not property ownership**, or Lead Agent calls become invisible |
| `property_id` | UUID FK → properties, `SET NULL`, nullable | `NULL` for Lead Agent calls |
| `guest_profile_id` | UUID FK → guest_profiles, `SET NULL` | |
| `lead_id` | UUID FK → leads, `SET NULL`, nullable, `use_alter` | the `Lead` this call reads/writes to — may be a lead this call created, or one **reused** from an earlier call by the same returning guest (see `lead_service._get_or_create_lead_for_call`). Deliberately a separate FK from `Lead.call_session_id` (see below) — many `call_sessions` can share one `lead_id`. `use_alter=True` because this and `Lead.call_session_id` form a circular FK between the two tables |
| `caller_number` | String(32), nullable | raw signaling-level number, or `browser-test` placeholder |
| `recording_url` | String(1024), nullable | |
| `transcript` | Text, nullable | |
| `ai_summary` | JSONB, nullable | structured, host-facing summary (`schemas/call_summary.py`'s `CallSummary` shape: booking snapshot, conversation summary, outcome, host actions, key details, missing info) generated by `call_summary_service.summarize_call` via `on_pipeline_finished` once the call ends — `NULL` until then |
| `status` | String(32), default `in_progress` | |
| `urgency` | String(16), nullable | **never written anywhere in the app** — always reads as unset; escalation urgency lives on `Notification` instead |
| `revenue_attributed` | Numeric(10,2), default 0 | **no writer anywhere in the app** — always 0; see `analytics.py`'s `pipeline_value` metric, which uses `Lead.budget` instead |
| `started_at`, `ended_at` | DateTime, nullable | |

Computed properties (not columns): `duration_minutes`, `guest_name` (prefers `Lead.guest_name`, falls back to `GuestProfile.name`), `guest_phone` (prefers `Lead.phone`, falls back to `caller_number`). Note the `property` relationship shadows Python's `@property` builtin within the class body — the module aliases `from builtins import property as python_property` to work around it.

### `call_leases` (`CallLease`, `app/models/call_lease.py`) — STAGED FOR REMOVAL, NOT WRITTEN TO

**As of the Redis migration, no production code writes to this table anymore.** `CallCoordinator` (`app/services/call_coordinator.py`) — the single authority on "does this host/property already have a live call?" — now runs entirely on Redis (see [agents.md](agents.md)'s CallCoordinator section for the current design: one Redis key per `(host_user_id, property_id)` pair, native TTL expiry, atomic Lua scripts for renew/release/transfer). This table and its migration (`6384600c83f2`) are kept only as a deliberate staging step, to be dropped in a later cleanup phase once the Redis-backed implementation has run in production long enough to trust. The column reference below describes the pre-migration Postgres design, retained for historical/removal-planning context:

| Column | Type | Notes |
|---|---|---|
| `host_user_id` | UUID FK → users, cascade delete | |
| `property_id` | UUID, not null, no FK | `NIL_PROPERTY_ID` sentinel (`00000000-0000-0000-0000-000000000000`), not a nullable FK — Postgres treats every `NULL` distinct from every other `NULL` in a unique index, which would defeat the partial-uniqueness guarantee for Lead Agent calls (`property_id=None`); the sentinel lets those still collide correctly. The same sentinel/value is reused in the Redis key format for continuity. |
| `holder_type` | String, default `pipeline` | which kind of caller holds this lease — currently only one value is ever issued |
| `holder_ref` | String | opaque identifier the holder threads back into `renew()`/`release()` — `exotel_call_id`/Twilio `call_sid`, not a new identifier invented for this |
| `expires_at` | DateTime(timezone=True) | lazy expiry — a lease past this is simply treated as not-active the next time it's read; no sweep job |
| `released_at` | DateTime(timezone=True), nullable | `NULL` while the lease is active; set once the call ends (or reclaimed lazily via `expires_at` if a holder crashed without releasing) |

### `leads` (`Lead`, `app/models/lead.py`)

`call_session_id` is unique — at most one lead was ever *created by* a given call session. This no longer means "the only call associated with this lead", though: a returning guest's follow-up call, while this lead is still `status` `open`/`contacted`, reuses this same row via `CallSession.lead_id` (see above) instead of creating a new one — `call_session_id` just records where it was born. Once the host marks a lead `booked`/`closed`, it's no longer reusable; the next call from that guest starts a fresh `Lead`. See `lead_service._get_or_create_lead_for_call` for the full lookup/reuse/safety-guard logic (including the name-conflict guard for a shared/family phone).

| Column | Type | Notes |
|---|---|---|
| `user_id` | UUID FK → users, cascade delete | |
| `call_session_id` | UUID FK → call_sessions, `SET NULL`, unique, nullable | the call that **originally created** this lead — never repointed afterward |
| `guest_profile_id` | UUID FK → guest_profiles, `SET NULL`, nullable | not every lead resolves to a guest profile |
| `guest_name`, `phone`, `email` | String, nullable | |
| `check_in`, `check_out` | Date, nullable | |
| `num_guests` | Integer, nullable | |
| `purpose_of_stay` | String(255), nullable | |
| `budget` | Numeric(10,2), nullable | guest-stated nightly budget — the basis for the `pipeline_value` analytics metric |
| `preferred_location` | String(255), nullable | |
| `properties_discussed`, `questions_asked`, `support_requests` | JSONB list, default `[]` | `properties_discussed` stores human-readable **names**, never raw property IDs (resolved server-side in `tool_handlers._resolve_property_names` if the model echoes a UUID) |
| `lead_temperature` | String(16), nullable | `very_hot`/`hot`/`warm`/`cold` — **intent/qualification**, set by the voice agent (raise-only), with deterministic floors from get_pricing/negotiate_rate/check_calendar; the host can override from the dashboard. Definitions: `app/services/lead_temperature.py` |
| `lead_source` | String(64), default `voice_call` | which subsystem/flow created the row (voice call, manual entry, import, ...) |
| `entry_channel` | String(32), default `phone_call` | how the guest reached Mira — every lead today is `phone_call`, the field exists for future non-voice entry points (WhatsApp-inbound, web widget) |
| `recovery_reason` | String(32), nullable | why this lead needed system-driven recovery instead of coming from a normal completed conversation — `NULL` for the common case. Values (Pydantic-validated, not DB-constrained — see `schemas/lead.py`'s `RecoveryReason`): `BUSY_CALL` (set by `recovery_service.py` when `CallCoordinator` rejects a call as busy), `AFTER_HOURS`, `HOST_CALLBACK`, `GUEST_CALLBACK` (reserved, no producer yet). Deliberately separate from `lead_source`/`status` — see the model's own comment for the full three-field split |
| `conversation_summary` | Text, nullable | |
| `next_follow_up` | String(255), nullable | |
| `escalated`, `transferred_to_host` | Boolean, default `false` | |
| `status` | String(16), default `open` | `open`/`contacted`/`booked`/`closed` — **host-managed follow-up lifecycle**, distinct from `lead_temperature`. The voice agent never sets this; only the dashboard's Leads page edit dialog does. Overview's "Open Leads" card = count where `status == "open"` |
| `occasion` | String(255), nullable | free text (not an enum) — guest phrasing for a birthday/anniversary/honeymoon/etc, recorded verbatim, never host-facing suggestions |
| `busy_recovery_availability_status` | String(16), nullable, **indexed** | Whether Mira still owes this busy-recovery guest an "I'm available now" WhatsApp — `pending` / `processing` / `notified`, or `NULL` for every lead with no `recovery_reason`. Set by `recovery_service.py`'s `process_availability_recovery`, triggered from `app/voice/pipeline.py`'s `_run_pipeline` finally block only when `call_coordinator.release()` returns `True` (this call's own token actually freed the lease). Deliberately separate from `status` (sales lifecycle) and `recovery_reason` (why, not follow-up state) — see the model's own comment |
| `busy_recovery_at` | DateTime(tz), nullable | When the (most recent) busy call happened — not `created_at`/`updated_at`, both of which can be inaccurate for a reused Lead (see migration `8f1c4b9e2a67`'s own comment). Basis for `process_availability_recovery`'s `AVAILABILITY_WINDOW` (30 min, conservative default — no existing convention for this specific question; see that module's own comment) |
| `busy_recovery_claimed_at` | DateTime(tz), nullable | Set only while `busy_recovery_availability_status == "processing"` — lets a crashed worker's stuck claim become reclaimable after `STALE_CLAIM_THRESHOLD` (2 min) instead of blocking that guest's notification forever |
| `busy_recovery_callback_due_at` | DateTime(tz), nullable, indexed | Set when Mira tells a busy-call guest she is free (callback_invite mode): when to check they rang back. Cleared by a sweeper (`recovery_service.check_missed_callbacks`) or when the guest gets through; a guest who didn't gives the host a `missed_call` ticket |

### `guest_profiles` (`GuestProfile`, `app/models/guest_profile.py`)

Unique on `(phone, host_id)` — the same phone number calling two different hosts gets two independent profiles, never shared/leaked across hosts. Cross-call, per-host continuity (Guest Memory) — deliberately does **not** duplicate `Lead.status`/`lead_temperature`/`occasion` (those stay single-sourced per `Lead`); this table aggregates *across* a guest's calls to one host.

| Column | Type | Notes |
|---|---|---|
| `host_id` | UUID FK → users, cascade delete, nullable at column level | nullable only for pre-Guest-Memory legacy rows; every new row must set it |
| `phone` | String(32), indexed, not null | |
| `name` | String(255), nullable | |
| `call_count` | Integer, default 0 | Calls from this guest that produced a Lead (migration `d1a7c3e9b5f4`). `0` means this row was just created for the current call — a genuinely first-time caller |
| `total_stays` | Integer, default 0 | **Deprecated.** Always counted calls, never stays; written as a mirror of `call_count` so old readers keep working. Completed stays are computed from bookings (`guest_booking_service.completed_stays`: check-out passed, matched by phone, per host), not stored |
| `preferences` | JSONB dict, default `{}` | |
| `notes` | Text, nullable | |
| `last_property_id` | UUID FK → properties, `SET NULL` | |
| `preferred_language` | String(32), nullable | inferred at call-end from the transcript, not guest-declared |
| `last_outcome`, `last_follow_up` | String, nullable | |
| `last_call_at` | DateTime, nullable | |
| `conversation_summaries` | JSONB list, default `[]` | short summaries pulled directly from each call's `Lead.conversation_summary` — never raw transcripts, never a new LLM summarization call. Entry shape: `{call_session_id, property_id, property_name, date, summary, lead_temperature}`; capped in the write path |

### `negotiation_rules` (`NegotiationRule`, `app/models/negotiation_rule.py`)

A host's single, unified negotiation/pricing policy. It replaced two earlier tables (`host_discount_rules` and the pricing half of `property_pricing_rules`) in migration `9c3f2a7e5d41`. Rules are derived from `User.discount_policy_text` by an LLM parse (`POST /negotiation-rules/parse`) into `pending_validation` drafts; **only `status="approved"` rows are ever read** by `pricing_engine` — see [research-flow.md](research-flow.md).

| Column | Type | Notes |
|---|---|---|
| `host_id` | UUID FK → users, cascade delete | |
| `rule_type` | String(64), not null | `discount_no_ask` / `discount_guest_requests` / `discount_repeat_guest` (host-wide negotiation triggers), or `length_of_stay` / `minimum_stay_nights` / `early_checkin_fee` / `late_checkout_fee` / `custom` (stay-pricing rules) |
| `condition` | JSONB dict, default `{}` | type-specific data, e.g. `{"min_nights": 5}`, `{"fee": 500}`; empty for discount triggers |
| `discount_percent` | Numeric(5,2), nullable | discount triggers store their percent here; unchanged meaning when `stages` is also set |
| `label` | String(255), nullable | host-facing name |
| `property_ids` | JSONB list, default `[]` | properties the rule applies to; **empty = host-wide** (how the three discount triggers round-trip). Stay-pricing rule types need an explicit non-empty subset before they take effect |
| `source` | String(16), default `ai_parsed` | |
| `status` | String(32), default `pending_validation` | `approved` is the only state `pricing_engine` reads |
| `raw_source_text` | Text, nullable | the host's own wording the rule was parsed from |
| `stages` | JSONB list, nullable | optional host-defined negotiation ladder, `[{"order": 0, "value": 5}, …]`; `NULL` = flat `discount_percent`. When both are set on approved rules of the same type/scope, `stages` wins (`negotiation_policy.resolve_staged_or_flat`) |

### `pricing_rules` (`PricingRule`, `app/models/pricing_rule.py`)

Per-property pricing rules (distinct from the host-level `NegotiationRule` above).

| Column | Type | Notes |
|---|---|---|
| `property_id` | UUID FK → properties, cascade delete | |
| `rule_type` | String(64), not null | e.g. `length_of_stay`, `loyalty_discount`, `occupancy_discount` — only `length_of_stay` is currently consumed by `pricing_engine.calculate_price` |
| `condition` | JSONB dict, default `{}` | e.g. `{"min_nights": 5}` for a `length_of_stay` rule |
| `discount_percent` | Numeric(5,2), not null, default 0 | |
| `active` | Boolean, default `true` | |

### `faq_entries` (`FaqEntry`, `app/models/faq_entry.py`)

Verified, host-authored FAQ knowledge base (distinct from `Property.faq`, the legacy inline JSON list).

| Column | Type | Notes |
|---|---|---|
| `user_id` | UUID FK → users, cascade delete | |
| `property_id` | UUID FK → properties, cascade delete, nullable | `NULL` = portfolio-wide entry |
| `group_id` | UUID, nullable, indexed | rows sharing a `group_id` are one FAQ applied to several properties (one row per property so retrieval and fact-syncing stay per-property); `NULL` = standalone |
| `question`, `answer` | Text, not null | |
| `category` | String(64), nullable | |
| `status` | String(16), default `pending` | |
| `verified_by` | String(255), nullable | |
| `question_embedding` | JSONB list, nullable | computed once at verification time; plain float array, not pgvector (production DB extension availability unverified, and per-host comparison sets are small enough for in-Python cosine similarity). `NULL` = no semantic match possible for this entry, never an error |

### `unanswered_questions` (`UnansweredQuestion`, `app/models/unanswered_question.py`)

"Mira couldn't answer this" — the host's FAQ Learning Engine (`GET /faq/gaps`), always with the property it was about. Written by `app/services/kb_gap_service.log_kb_gap` (deduped per call on `normalized_question`, plus one aggregated low-urgency `system` notification per call) from three paths, recorded in `source`: `search_miss` (`search_faq`'s knowledge-base search found nothing on file), `guard_blocked` (the grounding guard replaced an unsupported spoken claim — enforce mode only), `miss_line_spoken` (Mira said the not-on-file line after a "possible" result or without searching). One row per occurrence; frequency is computed at query time via `GROUP BY normalized_question`. When the host answers a gap, `faq_service.answer_faq_gap` creates a verified `FaqEntry` and re-syncs that property's fact rows, so the answer is live on the next call.

Indexes: `(user_id, normalized_question, status)` and `(user_id, property_id)`.

| Column | Type | Notes |
|---|---|---|
| `user_id` | UUID FK → users, cascade delete | |
| `property_id` | UUID FK → properties, `SET NULL`, nullable | |
| `call_session_id` | UUID FK → call_sessions, `SET NULL`, nullable | |
| `question` | Text, not null | verbatim guest question |
| `normalized_question` | String(500), not null | trimmed/lowercased, used for grouping and for finding all rows to mark answered together |
| `status` | String(16), default `pending` | |
| `resolved_faq_entry_id` | UUID FK → faq_entries, `SET NULL`, nullable | |
| `question_embedding` | JSONB list, nullable | same semantics as `FaqEntry.question_embedding` |
| `source` | String(24), default `search_miss` | `search_miss` \| `guard_blocked` \| `miss_line_spoken` (see above) |

### `property_chunks` (`PropertyChunk`, `app/models/property_chunk.py`)

Two layers share this table. **Coarse chunks** (`chunk_type` `overview`/`amenities`/`location`/`house_rules`) feed `recommend_properties`' semantic re-ranking. **Knowledge-base facts** (`chunk_type = "fact"`) are what `search_faq` answers from: one small statement per row, built by `chunking.build_fact_chunks` from verified FAQ rows, the property's effective active policies (see `policies`), the property's own fields (house rules, neighborhood sentences, landmarks, amenity groups, description, check-in/out, capacity) and seasonal notes. Fact-only columns: `source_kind` (`faq_entry`/`policy`/`house_rules`/`neighborhood`/`amenity`/`description`/`seasonal_note`/`structured`), `source_ref` (FaqEntry id, `policy_<id>`, or field name), `meta` (JSONB — a seasonal note's `start_month`/`end_month`). `embedding` is a JSONB float array as elsewhere. The two layers are synced independently (`sync_property_chunks` never deletes facts; `sync_property_facts` never deletes coarse chunks); facts are rebuilt on property import/PATCH and on every FaqEntry create/update/delete/gap-answer, reusing stored embeddings for unchanged text. A property with no (or stale) fact rows is answered from facts built in memory (`kb_retrieval.load_property_facts`). Index `(property_id, chunk_type)`.

### `tickets` (`Ticket`, `app/models/ticket.py`)

An open obligation behind something the agent told a guest ("I've flagged this to the host"). The `notifications` row is the alert; the ticket is what stays open until the host marks it done.

| Column | Type | Notes |
|---|---|---|
| `user_id` | UUID FK → users, cascade delete | the host |
| `property_id`, `call_session_id`, `notification_id` | UUID FK, nullable, `SET NULL` | what it is about / the alert raised with it |
| `kind` | String(24) | `escalation` / `transfer` / `technician` / `photos` / `whatsapp` / `promise` / `missed_call` / `payment` |
| `summary` | String(255) | what the host has to do, one line |
| `detail` | Text, nullable | |
| `urgency` | String(16), default `medium` | `low` / `medium` / `high` / `emergency` |
| `status` | String(16), default `open` | `open` / `done` / `dismissed` |
| `source` | String(16), default `tool` | `tool` = opened as the tool ran; `post_call` = the end-of-call check found an unrecorded promise |
| `resolved_at` | timestamptz, nullable | |

Indexes: `(user_id, status)`, `call_session_id`. The same `(call_session_id, kind, summary)` is never opened twice.

### `policies` (`Policy`, `app/models/policy.py`)

One booking/house policy in the host's words. Host-wide (`property_id` NULL) or a property's own version that replaces the host-wide one of the same `topic` for that property. Only `active` rows reach the agent (as `property_chunks` facts with `source_kind = "policy"`); `draft` rows came from an uploaded document and wait for the host.

| Column | Type | Notes |
|---|---|---|
| `user_id` | UUID FK → users, cascade delete | the host |
| `property_id` | UUID FK → properties, cascade delete, nullable | NULL = host-wide |
| `source_document_id` | UUID FK → policy_documents, `SET NULL`, nullable | which upload it was read from |
| `topic` | String(32) | `check_in_out` / `cancellation` / `payment` / `damage_deposit` / `booking_limits` / `age_restrictions` / `id_requirements` / `pets` / `smoking` / `parties_events` / `visitors` / `quiet_hours` / `other` (list lives in `policy_service.TOPICS`) |
| `title` | String(120) | defaults to the topic's label; the name of an `other` note |
| `text` | Text (≤ 800 chars enforced by the API) | |
| `status` | String(12), default `active` | `draft` / `active` |
| `source_excerpt` | Text, nullable | the document's own wording |
| `review_notes` | JSONB list | things to check before approving |

Indexes: `(user_id, status)`; partial unique `(user_id, topic)` WHERE host-wide AND active AND topic ≠ `other`; partial unique `(property_id, topic)` WHERE property-level AND active AND topic ≠ `other`.

### `policy_documents` (`PolicyDocument`, `app/models/policy.py`)

A record that a host uploaded a file for Mira to read: `filename`, `content_type`, `size_bytes`, `item_count`, `truncated`. The file itself is never stored.

### `payment_requests` (`PaymentRequest`, `app/models/payment.py`)

A payment link sent to a guest **and** the hold on their dates. While `status` is `active` or `paid`, a mirror row in `bookings` (`kind = "blocked"`, `platform = "mira_hold"`, no `source_uid` so the iCal sync never deletes it) blocks the dates for everyone, so every existing availability check respects it; on payment that row becomes the reservation (`platform = "mira"`). Lifecycle `active → paid | expired | cancelled`; every transition is one atomic `UPDATE … WHERE status = <from> RETURNING`.

| Column | Notes |
|---|---|
| `user_id`, `property_id` | host and property; `lead_id`, `call_session_id`, `booking_id` nullable (`SET NULL`) |
| `guest_name`, `guest_phone`, `check_in`, `check_out` | |
| `total_amount`, `amount_due`, `currency` | rupees: the stay total Mira quoted, and what the link charges (all, or the advance) |
| `kind` | `full` / `advance` ; `confirm_by` (`host` / `payment`) and `balance_due_on` snapshot the host's rules at the time |
| `razorpay_link_id`, `short_url`, `razorpay_payment_id`, `link_closed` | `link_closed` = cancelled/expired at Razorpay, so a late payment is impossible and polling stops |
| `hold_expires_at`, `paid_at`, `link_sent_at`, `success_sent_at`, `host_notified_at`, `conflict_notified_at` | each message / escalation is stamped so it is sent once |
| `link_message_sid`, `link_delivery_checked_at` | the WhatsApp message carrying the link, and when its delivery was last confirmed |
| `last_error` | |

Indexes: `(status, hold_expires_at)`, `(user_id, status)`, `(property_id, status)`. A per-property Postgres advisory lock (`hold:<property_id>`) serialises "check availability, then hold".

### `hold_waiters` (`HoldWaiter`)

A second guest who asked for dates held for someone else and was promised an update. Unique `(payment_request_id, guest_phone)`; `notified_at` is claimed with one atomic UPDATE so they are told exactly once when the hold lapses.

`users.billing_config` (JSONB, nullable): `razorpay` (`key_id`, `secret_enc` — Fernet-encrypted, `mode`, `verified_at`), `templates` (`approved` / `draft` per message), `notify_host_on_payment`. Kept apart from `agent_config` so reading the Agent rules can never carry a secret.

### `technicians` (`Technician`, `app/models/technician.py`)

| Column | Type | Notes |
|---|---|---|
| `property_id` | UUID FK → properties, cascade delete | |
| `name` | String(255), not null | |
| `specialty` | String(32), not null | `plumbing`/`electrical`/`ac`/`wifi`/`lock`/`general` |
| `phone` | String(32), not null | |
| `rating` | Numeric(2,1), default 5.0 | |

### `notifications` (`Notification`, `app/models/notification.py`)

Backs the dashboard's Live Requests feed (polled/streamed via `GET /notifications` and `GET /notifications/stream`). Also the interim stand-in for a real WhatsApp Business API — see [agents.md](agents.md).

| Column | Type | Notes |
|---|---|---|
| `property_id` | UUID FK → properties, cascade delete, nullable | `NULL` for Lead Agent-originated notifications |
| `call_session_id` | UUID FK → call_sessions, cascade delete, nullable | |
| `lead_id` | UUID FK → leads, set null on delete, nullable, **indexed** | Only set by `recovery_service.py`/`whatsapp_reply_service.py`'s `busy_recovery`/`busy_recovery_reply` notifications — Recovery Analytics' (`GET /analytics/recovery`) join key back to the recovery `Lead`. `NULL` for every other channel. |
| `channel` | String(32), not null, **indexed** | `whatsapp` \| `escalation` \| `system` \| `busy_recovery` \| `busy_recovery_reply` |
| `urgency` | String(16), default `low` | |
| `message` | Text, not null | |
| `status` | String(16), default `new` | |
| `responded_at` | DateTime(timezone=True), nullable | Set once, the first time this notification is marked read (`notification_service.mark_read`) — never overwritten by a later read. The "host responded" signal `GET /analytics/recovery`'s `avg_host_response_seconds` reads; deliberately not derived from `updated_at`, which is a generic mixin field. |

Computed property `property_name` (not a column) — requires eager-loading the `property` relationship since it can run after the fetching session has closed.

## Common pitfalls specific to this schema

- `CallSession.urgency` and `CallSession.revenue_attributed` are dead columns — nothing writes them. Don't build a new feature assuming they're populated; use `Notification` (urgency) or `Lead.budget` (pipeline value) instead.
- Dashboard queries involving Lead Agent calls must filter by `CallSession.user_id`, not by joining through `property_id` — Lead Agent calls have `property_id IS NULL`.
- `Lead.status` and `Lead.lead_temperature` are two independent fields with different owners (dashboard vs. voice agent) — never conflate them.
- A `Lead` can now span multiple `CallSession`s (a returning guest's follow-up calls while still `open`/`contacted` reuse the same lead) — any code reading `Lead.call_session_id` to mean "the one call this lead is about" is now wrong; use `CallSession.lead_id` to find which lead a given call is currently linked to, and never assume a 1:1.
- `lead_service.delete_for_unqualified_call`/`delete_if_empty` must never delete a *reused* lead just because the one follow-up call that triggered them classified poorly or added nothing — they check `Lead.call_session_id == call_session_id` (this call originated it) before deleting; a reused lead is only ever detached (`CallSession.lead_id = None`), never removed.
