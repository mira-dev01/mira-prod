# Tenant isolation: one voice agent, many hosts

One deployed voice agent serves every host. Each call belongs to exactly one host, and nothing the model says or
passes may reach another host's properties, guests or records. This is the map of how that is enforced, and the
rule for adding a new tool.

## The rule

> Every id the model hands a tool is untrusted. The host on the call, the call id and the guest profile come from
> our side, are bound once when the call starts, and are never taken from the model.

## What is bound per call (trusted)

Bound in `app/voice/pipeline.py` and passed to `build_voice_tools` (`app/voice/tools.py`):

| Value | Source | Used for |
|---|---|---|
| `host_user_id` | the dialled number / the call's CallSession | every query; the only host any tool ever acts for |
| `call_session_id` | the call's row | leads, notifications, tickets, audit events |
| `guest_profile_id` | `get_or_create_guest_profile(phone, host_user_id)` | a guest profile is per host: the same phone under two hosts is two profiles |
| `property_id` (closure) | the call setup (Guest Support only) | the call's own property |
| `ConversationState` | one object per call | never shared between calls |

## What the model supplies (untrusted) and how each is checked

| Tool | Model-supplied id | Check |
|---|---|---|
| `check_calendar`, `get_pricing`, `negotiate_rate`, `dispatch_technician`, `send_photos`, `send_payment_link` | `property_id` | `_get_property(db, id, host_user_id)`; a foreign id is denied |
| `send_property_list` | `property_ids[]` | query filtered by `Property.user_id`; foreign ids dropped and denied, the host's own still sent |
| `search_faq` | `faq_property_id`, plus the call's locked property | scoped lookup; a foreign id is denied, never silently replaced by another property |
| `update_lead` | UUID-shaped entries in `properties_discussed` | resolved only against this host's properties; anything else is dropped, never written |
| `escalate_to_host` | `property_id` (optional) | foreign id is logged and left off; **the escalation still reaches the host** |
| `request_host_transfer` | none, but reads the call's locked property | the locked property is re-checked; a foreign one is ignored |
| `lookup_booking` | `property_name` (free-text hint) | `find_bookings` is already filtered by `host_id` |
| `recommend_properties`, `get_payment_status`, `send_whatsapp`, `request_early_late_checkout` | none | host-scoped queries / call-bound property |

A property id from another host is indistinguishable from one that does not exist as far as the tool result goes:
the agent hears only "I couldn't find that property."

`ConversationState.lock_property` (the call's "current property") is only set after the tool confirmed the host
owns it, so a foreign id can never leak into `search_faq` or `request_host_transfer` through state.

## Caches

* `kb_retrieval._fact_cache` is keyed by property id **and stores its owner**; `load_property_facts(db, property_,
  host_user_id)` refuses (returns nothing, logs `kb_facts_refused`) when the host is not the owner, and a cached
  entry is only served to its owner.
* `property_scope` keeps a process-wide index of property names (refreshed every 5 minutes) for the output guard
  below. It holds names only, grouped by owner.
* `policy_service` / `location_match` `lru_cache`s are pure functions of their string inputs (no host data).

## The output guard: only the host's properties are pitched

`app/voice/property_scope_guard.py` sits between the LLM and the voice. The model can still *say* a property name it
remembers from somewhere else, so the spoken reply is checked too:

* a sentence naming a property that belongs only to another host is not spoken; the guest hears one neutral line
  instead (`SCOPE_FALLBACK_LINE`);
* a raw id (UUID) is never spoken;
* a name the guest said first on this call is allowed back (echoing is not a leak);
* only distinctive names are matched (not "villa", "the lake"), as whole words; a name both hosts use is never
  treated as foreign.

Mode: `settings.property_scope_guard_mode` = `enforce` (default) / `shadow` (record only) / `off`.

## What the operator sees

Both are rows in `call_quality_events`, written with their own session (they survive a rolled-back tool), and are in
`INTERNAL_TELEMETRY_RULES`, so no host-facing analytics query returns them:

| rule | when | metadata |
|---|---|---|
| `property_access_denied` | a tool was handed another host's property id | `tool`, `requested_property_id`, `host_user_id` |
| `property_scope_leak` | the spoken reply named another host's property or an unknown id | `kind`, `matched`, `sentence`, `host_user_id` |

Each also logs a loguru warning (`property_access_denied` / `property_scope_leak` / `property_scope_guard_blocked`).
Query them directly: `select * from call_quality_events where rule in ('property_access_denied','property_scope_leak')`.
(The admin monitor's quality views exclude internal rules by design; surfacing these there is a separate change.)

## Adding a tool: checklist

1. Its handler takes `host_user_id: uuid.UUID`, **required**, no default, not Optional.
2. Any property id from the model goes through `_get_property(db, id, host_user_id)` (or `_property_or_denial`
   to also log the denial). Never `db.get(Property, ...)` in the tool layer.
3. Any `select(Property)` must filter `Property.user_id == host_user_id`.
4. Only call `state.lock_property` for a property the host was confirmed to own.
5. Add a two-host test to `tests/test_tool_property_isolation.py`.

`tests/test_tenant_isolation_contract.py` fails on 1 to 3 automatically.

## Deliberately not changed

* `lookup_booking` by *name only* tells a caller the property and dates of any booking under that name at this
  host (never phone numbers). This is within one host, between guests, and is a product decision.
