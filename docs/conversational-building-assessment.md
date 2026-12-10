# Conversational Building: assessment of the plan against the codebase

Date: 2026-12-09. Reviews `docs/conversational-building.md` task by task against the code as it is on `dev`.
Verdicts: **GO** (build as written), **GO, REVISED** (build with the change noted), **DEFER** (not now, reason given),
**HUMAN** (needs data or a decision the code cannot supply).

## 0. What I verified (and where the plan is right)

| Plan claim | Verified | Evidence |
|---|---|---|
| `total_stays` counts calls, not stays | Yes | `guest_memory_service.update_guest_memory_from_call` increments it once per call that produced a Lead |
| It drives the repeat-guest discount | Yes | `pricing_engine._is_repeat_guest_for_host` -> `total_stays >= 2` |
| Prompt says "never bring up past stays" | Yes | `system_prompt._guest_memory_section` |
| `GuestProfile.preferences/notes` never written | Yes | no writers in `app/` |
| Prompt size ~17K (Lead) / ~15K (Guest Support) | Yes | `python -m scripts.prompt_budget`: 17,300 / 15,416 tokens (chars/4) |
| Embedding route never warmed; 1.0s timeout cancels the request | Yes | `main._ping_llm_routes` pings chat only; `kb_retrieval._embed_query` uses `wait_for` |
| `find_active_booking` already loads past stays | Yes | `guest_booking_service.find_bookings` returns past + future with `is_past()` |
| Baseline | 3266 passed, 11 skipped, **1 failing** (`test_agent_change_tracker::test_test_status_flow`, unrelated, pre-existing); ruff clean |

## 1. Where the plan needs correcting (product / architecture review)

1. **"Host-marked booked Lead" is not the whole definition of a booking.** `find_bookings` / `lead_service.get_active_booking`
   only look at `Lead.status == "booked"`. The newer `active_booking_service` defines a booking as a `closed` OR `booked` lead
   (closed leads count when they carry a payment request or a calendar block). Counting completed stays through the old matcher
   alone silently drops every host-closed booking. C1 therefore reuses `find_bookings` AND adds the closed-lead branch,
   with the same keep-rules as `active_booking_service._active_leads`.
2. **A stay can appear twice** (a booked Lead and an imported calendar Booking). `find_bookings` de-duplicates on
   (property name, dates) but the two sources spell property names differently (`display_name or name` vs
   `properties_discussed[-1]`), so one stay can count as two and a one-time guest becomes LOYAL (and gets the discount).
   C1 counts distinct (check_in, check_out) pairs per phone. Under-counting is the safe error; over-counting is not.
3. **Match completed stays by phone only.** `find_bookings` can also match by name (substring). Past-stay counting feeds a
   discount and a "welcome back" line, so a name-only match ("Rahul") is not good enough. Phone match only, as
   `find_active_booking` already does.
4. **Greeting callbacks conflict with R6.** R6 says a callback only "when it helps the guest's current goal", but at the
   greeting the goal is unknown. Resolution: the greeting may only reference the *stay relationship* (an upcoming booking,
   a stay that just ended, "welcome back"); occasion/companion facts are offered later, only once the guest's goal
   overlaps them. This also handles the shared-phone case (a spouse, an agent or an assistant calling from a number that
   stayed before): a stay reference is safe to be wrong about, "your anniversary" is not.
5. **F3 as written is too heavy for the live path.** It adds a structured argument to `update_lead`, which sits in the tool
   schema sent on every request (against R8) and asks a model that is already juggling 76 rules to tag facts. `Lead.occasion`,
   `purpose_of_stay`, `num_guests`, `preferred_location` and `properties_discussed` are *already* captured by `update_lead`.
   Revised F3: derive facts after the call from those existing fields in `update_guest_memory_from_call` (no new tool
   argument, no extra live-call tokens, no inference), through a code-side sensitive filter. "liked / concern / need" are
   dropped from v1: they are the highest creep risk and nothing in the code captures them reliably.
6. **`callbacks_used` cannot be counted by code.** Nothing can tell whether the model used a stored fact in a free-text
   reply. Revised F4: the greeting callback is chosen by code (deterministic, counts 1); the prompt states the budget; the
   budget is *audited* after the fact by the style monitor (F11), not enforced by a counter that would always read 0.
7. **Privacy.** Storing occasion/companion facts about a person is personal data (India DPDP Act). Needs: facts expire
   (12 months, matching the callback window), they die with the guest profile, a guest who says "don't remember that"
   is treated as NEW, and the host-facing guest page shows them. Added to F3/F4.
8. **P6 (cap the property list) is not worth a task.** Measured: 3 properties = 18,148 tokens, 15 properties = 18,461
   (about 25 tokens per property). The portfolio is ~3% of the prompt. Dropped.
9. **The Phase 3 gate has no working instrument.** `docs/documentation/golden-eval-suite.md` says the eval "has not yet
   been run against a real model" (7 scenarios, no key that carries the ~19K prompt). T0.3 therefore has no baseline, and
   the Phase 3 exit gate ("slim >= legacy on the golden eval") cannot be evaluated. See the Phase 3 verdict.
10. **P3 (inject modules via the state block) trades one cost for another.** The state block is `messages[1]`, edited in
    place; every edit changes the bytes after the cacheable `messages[0]`, so the whole conversation after it is re-read
    uncached. Moving ~10K tokens of rules from the cached prefix to the per-turn block lowers tokens/request but raises
    *uncached* tokens/request, and a rule the phase detector misses is a rule the model never sees. Both are risks to the
    functionality the brief says must not be hampered.
11. **CS2 (prime the prefix cache) must send the same `tools` as the real request**, or the provider prefix does not match
    and nothing is warmed; it also adds a ~17K-token request per call against the Groq per-minute limit. Only worth it if
    CS0 shows a cold prefix is the cause.
12. **CS1's ping must bypass `embedding_service.get_embedding`**: that function reads a Redis cache first, so a repeated
    "ping" would be answered from Redis and never touch the OpenRouter route.
13. **Process.** The plan says "one task = one commit"; this repo's working rule is no commit without explicit approval.
    Tasks are verified individually and left uncommitted for review.

## 2. Phase verdicts

| Task | Verdict | Notes |
|---|---|---|
| T0.1 baseline | **DONE** | numbers above |
| T0.2 prompt budget | **DONE** | `scripts/prompt_budget.py`, `scripts/prompt_budget.json`, `tests/test_prompt_budget.py`, `docs/prompt-budget-baseline.txt` |
| T0.3 golden eval baseline | HUMAN | eval has never produced a verdict; needs a key that carries the prompt |
| T0.4 20 transcripts / T0.5 cache baseline | HUMAN | needs production data and a human rater |
| C1 completed stays | GO, REVISED | items 1-3; `REPEAT_GUEST_MIN_COMPLETED_STAYS = 2` is one constant (see decision below) |
| C2 contradictions | GO, REDUCED | filler rules are already scoped ("Outside of an interruption"); not a contradiction. The real one is "greet personally" vs "never bring up", fixed in F4. Closing-rule overlap is redundancy, left until measurable |
| C3 dead code | GO, REDUCED | drop `verified_faq_entries`, fix stale "Render" comments; **`_to_delete/` needs the owner's OK, not touched** |
| C4 secrets check | GO | read-only |
| C5 docs | GO | after C1/F4 |
| C6 prompt-contract test | GO | |
| CS0 diagnose | HUMAN | production logs; filters given in the summary |
| CS1 warm embedding route | GO, REVISED | item 12 |
| CS2 prime on call start | DEFER | item 11; decide on CS0 data |
| CS3 shield the embedding task | GO | |
| CS4 first-turn failover | DEFER | Groq prefill of 17K is normally well under 3s; a 9s silent wait is a worse failure than one turn on a smaller model. Only with CS0 evidence |
| CS5 cold-start observability | GO, REDUCED | counters in logs + call scorecard fields, no new dashboard |
| CS6 degraded retrieval | GO | strictly widen "possible", never answer from outside the facts |
| CS7 drill | HUMAN | staging |
| P1-P4, P7 prompt slimming | DEFER | items 9-10. Safe subset kept: P5 (remove incident anecdotes) |
| P5 anecdotes | GO | rules stay, stories move to `prompt-incident-log.md` |
| P6 cap property list | DROP | item 8 |
| F1 relationship stage | GO | pure function, table-tested |
| F3 facts | GO, REVISED | items 5, 7 |
| F4 relationship block | GO, REVISED | items 4, 6 |
| F5 greeting pools | GO | host-written `agent_first_message` still wins; if most hosts write their own, F5 reaches few of them (check) |
| F6 language-aware fillers | GO, REDUCED | pools + selection; the TTS listening test is HUMAN |
| F7 nudges and closings | GO | |
| F8 per-call rapport | DEFER | lowest return; changes tone dynamically on a prompt already carrying tone rules |
| F9 occasion warmth | DEFER | depends on F3 landing and on a prompt change that is hard to verify without the eval |
| F10 | out of scope, as planned | |
| F11 eval + monitor | GO, REDUCED | monitor flags + unit lint tests now; 24 judged scenarios need the eval to run |
| T5.x | HUMAN | |

## 3. Loyalty and discounts are separate things (owner clarification, 2026-12-09)

- **Loyalty is conversational only.** A guest is loyal from the moment their SECOND stay is completed (check-out
  passed) and not before. It is a flag (`Relationship.loyal`) that holds in every stage, so a guest who checked out
  of their second stay yesterday is POST_STAY and loyal. It only changes how Mira talks (the greeting, the
  relationship block); it never changes what she can offer.
- **A discount is applied only if the host defined one** in their negotiation policy (an approved
  `discount_repeat_guest` rule, applied by `negotiate_rate`). Nothing in the relationship code reads or affects
  that; tests assert the relationship block, the greeting and the loyal flag are identical with and without a
  host rule, and that the discount hint appears only with one.
- The discount's own eligibility signal is still completed stays (`REPEAT_GUEST_MIN_COMPLETED_STAYS`, plan
  step C1.4, replacing the old call counter). It is a separate constant from the loyalty threshold on purpose.

## 4. Implementation status (2026-12-10, nothing committed)

Gate after Phase 2B (2026-12-10): `pytest` 3641 passed, 11 skipped, the same 1 pre-existing failure; prompt budget GOLDEN_RULES 14,367 / 15,500. Earlier gate after Phase 1 and after Phase 4: `pytest` 3278 then 3455 passed (baseline 3266), 11 skipped, the same 1
pre-existing failure (`test_agent_change_tracker::test_test_status_flow`); `ruff check .` clean apart from the
file another session has mid-merge (`app/api/v1/properties.py`, `tests/test_properties_api.py`, not touched here).

| Task | Status | Evidence |
|---|---|---|
| T0.1, T0.2 | done | `scripts/prompt_budget.py` + `.json`, `tests/test_prompt_budget.py`, `docs/prompt-budget-baseline.txt` |
| C1 | done | `completed_stays` (+10 tests), migration `d1a7c3e9b5f4` up/backfill/down/up verified on a scratch schema, 13 old tests moved to the new rule, dashboard says "Calls" |
| C2 | reduced, see section 2 | the real contradiction is removed by F4 |
| C3 | done | `verified_faq_entries` and its per-call FAQ query removed; stale "Render" comments fixed. `_to_delete/` (3 unreferenced frontend files) deleted on the owner's approval 2026-12-10 |
| C4 | done, finding | not tracked; BUT a real `backend/.env` was committed in June 2026 (`85479a4`, removed in `98c3b5d`) and is reachable from `origin/main`. Its secrets differ from today's `.env` (checked by hash only). The owner confirmed 2026-12-10 that the old values are revoked; history was not rewritten |
| C5, C6 | done | docs updated; `tests/test_prompt_guard_contract.py` (proven to fail when the knowledge-boundary rule is removed) |
| F1 | done | 28-case table test |
| F3 (revised) | done | `services/guest_facts.py`, migration `e2b8d4f6a1c3` verified, 26 tests, API shows facts read-only |
| F4 (revised) | done | block <= 150 tokens (tested); old sentence gone from `app/` (tested); first-time caller's prompt byte-identical |
| F5 | done | 68 tests incl. lint list, gendered-form check, consecutive-call rotation, host template wins. **Greeting copy is mine, not the playbook's (it is not in the repo): needs a native-speaker read and a Sarvam listening test** |
| F6 (reduced) | done | Hinglish + Hindi pools in the inclusive "hum" form, selected by the smoothed style; the old "gap" test replaced |
| F7 (reduced) | done for silence nudges; closings deferred (guard coupling) | |
| F11 (reduced) | done | observation-only flags in the existing monitor, each broken on purpose in a test |
| S1 | done | `services/property/price_band.py` (pure; spread 500 up to 5,000, 10% above, named constants), `price_intent` tool arg, band in the tool result text (`PRICE BAND`) and the decision log (`reco.band`, `reco.band_source`). Eligibility is unchanged: the budget filter still decides who is eligible, the band only decides who is spoken together. 20 + 18 tests; proven to fail with the banding switched off. Behaviour change: "under X" / a plain X now speaks the options nearest X (a 2,100 stay is no longer read beside a 10,750 one); an explicit range, "something cheaper/more premium/larger", amenity- or party-led searches are not banded |
| S2 | done | the band is derived from ALL candidates, then the guest's named area leads inside it; a nearby stay joins only inside the band; `_geo_order` puts the named locality first; "near <landmark>" still orders by distance. Slots the band leaves empty are NOT refilled with just-over-budget alternatives |
| S3 | done | at most 2 banded options, ONE teaser a tier up (`_pick_teaser`: real extra amenity or host-flagged premium only, <= 1.5x the band top, none if nothing real), per-person figure supplied by code, one-question shape in the tool text, `PRICE BAND` prompt rule, `tests/sales_lint.py` (<= 2/3 prices, exactly one question, no price/amenity not in the tool result) |
| S4 | done | `voice/interest_signal.py` (English/Hinglish/Hindi, 30+ phrase set incl. negatives), `ConversationState.note_guest_turn` (score, threshold, one-reply hint, offered once), `LOW INTEREST` prompt rule, `send_property_list` limited to what was discussed after the offer, lead tagged warm (raise-only) with the follow-up note; nothing sent without the guest's yes |
| S5 | done | `location_match.suggest` (sound key + spelling + `data/place_aliases.json`), only against the host's own places; "confident" asks "Did you mean X?", "ambiguous" asks which; "Juhu Bangalore" stays "area not on file"; the mis-heard word is never stored as the area |
| S6 | done, not run with a model | 5 scenarios in `eval/scenarios/sales_conversation/` (23-27) registered in `eval/manifest.yaml`; their premises are asserted against the eval seed in `tests/test_eval_sales_scenarios.py`. No judge key here, so the scenarios themselves have not produced a verdict |
| Phase 2, Phase 3 | NOT done here | `docs/prompt-and-cold-start.md` (written from Railway logs the same day) covers the same ground with real evidence (invalid OpenRouter key, 25K-token real prompt, 47% cache misses); building both would collide. Its task A3 is the script already built here |
| F8, F9, F10 | deferred | section 2 |
| T0.3-T0.5, CS0, CS7, T5.x | human / ops | need production data, a judge key, a listener |
