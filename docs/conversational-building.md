# Conversational Building: relationship-first Mira

Status: PLAN. Nothing in this file has been implemented. Authored from a read of the code on 2026-12-09.
Companion docs: the "Mira: Relationship-Building Conversation Playbook" (scenario matrix, greeting pools, filler bank) is the content spec; this file is the implementation plan for it.
Prompt size and cold start are a SEPARATE plan: docs/prompt-and-cold-start.md. The two plans do not depend on each other. If the prompt plan lands first, put the new relationship text in its WARMTH module; if this plan lands first, put it in `_guest_memory_section` and move it later.

Rules for whoever implements this:
- Work the phases in order. Do not start a phase until the previous phase's verification passes.
- One task = one commit. After every task run `cd backend && pytest -q` and `ruff check .` (pytest.ini and ruff.toml exist). Both must be green before the next task.
- Never change what Mira is allowed to claim. KNOWLEDGE BOUNDARY, no-invented-facts, escalation and no-repeat rules stay intact.
- Every task has a **Verify** block. A task is not done until every line of it is checked and the evidence (command output or log line) is pasted in the PR.

---

## 0. Approved requirements (source of truth)

| ID | Requirement | Decided by |
|---|---|---|
| R1 | LOYAL = 2 or more **completed stays**. A "stay" is a booking whose check-out date has passed, not a phone call. | Abhaya |
| R2 | Mira may recall BOTH kinds of facts (property/area/dates AND occasion/companions) but only what the guest said or what is recorded for them, and only within the callback budget (R6). | Abhaya |
| R3 | No host-facing warmth setting. Relationship warmth is on by default for every host and is a product USP. (The existing free-text `agent_persona` stays as-is.) | Abhaya |
| R4 | Mira never names the host in a greeting as having feelings or memories ("the host will be glad you called"). | Abhaya |
| R5 | Cleanup first, then new functionality, then test. | Abhaya |
| R6 | Callback budget: max 1 memory callback in the greeting and 1 later in the call, and only when it helps the guest's current goal. Never recall health, money trouble or relationship trouble. | Playbook s3.3, approved |
| R7 | Warmth works in English, Hinglish (Roman) and Hindi (Devanagari). Hindi verbs follow the host's voice gender (already implemented). | Playbook |

| R10 | A price-intent recommendation stays inside a tight band. "Cheap / budget / sasta" with no figure is turned into a ceiling from the host's own portfolio; options spoken together are within about 500 rupees of each other (proposed default, see S1). A stretch option is allowed only as the labelled teaser in R11. | Abhaya (2026-12-09) |
| R11 | Recommendations keep the guest talking: Mira gives 1-2 options in the guest's band, then one short upsell teaser one tier up with the extra amenity, then exactly one question. Talk tracks are sales-style, short, and never invent claims. | Abhaya (2026-12-09) |
| R12 | When the guest sounds uninterested ("hmm", "chalo dekhte hain", "I'll let you know"), Mira recognises low intent, does not push, and offers to send pictures and prices of the options just discussed so the conversation can continue after the guest has looked. | Abhaya (2026-12-09) |
| R13 | A misheard place name never produces "we have nothing in X". Mira asks "did you mean <city>?" or offers the closest cities, and only ever names cities that are in the host's portfolio. | Abhaya (2026-12-09) |

R8 (prompt size), R9 (cold start), R14 (diagnostic logging) and R15 (Exotel 403) are tracked in docs/prompt-and-cold-start.md.

Traceability (requirement -> tasks that satisfy it, and where it is verified):

| Req | Tasks | Final check |
|---|---|---|
| R1 | C1, F1 | T3.1 scenarios 5 and 6 |
| R2 | F3, F4, F9 | T3.2 callback audit |
| R3 | F4 (no setting added), F11 | grep check in F4 |
| R4 | F5, F11 | T3.2 greeting lint |
| R5 | Phase order | PR sequence |
| R6 | F4, F9 | T3.2 callback audit |
| R7 | F5, F6, F7 | T3.1 scenarios 21-22 |
| R10 | S1, S2 | S6 band test, T3.1 scenario 23 |
| R11 | S3 | S6 talk-track lint, T3.1 scenario 24 |
| R12 | S4 | S6 low-intent phrase set, T3.1 scenarios 25-26 |
| R13 | S5 | S6 place-name set, T3.1 scenario 27 |

---

## 1. Findings that drive the plan (evidence from the code)

### Findings (conversation / memory)
1. `_guest_memory_section` (backend/app/prompts/system_prompt.py) tells the model: "Never bring up their past stays or previous calls yourself." This is the opposite of the goal.
2. `guest_memory_service.update_guest_memory_from_call` does `guest.total_stays += 1` once per **call that produced a Lead**. So `total_stays` is a call counter named like a stay counter. The returning-guest discount is already gated by the host: it only exists when the host has applied that specific negotiation policy (`pricing_engine.has_repeat_guest_discount`, passed into the prompt as `repeat_guest_discount`). Inside that gate, `_is_repeat_guest_for_host` decides who counts as returning with `total_stays >= 2`, so for such a host a guest's second *call* already counts as a returning guest.
3. `GuestProfile.preferences` and `GuestProfile.notes` are never written anywhere (grep for writers returns nothing). `preferred_language` is only written through the update_lead tool when the guest explicitly asks.
4. `first_message_for` / `lead_first_message_for` greet returning guests with "Namaste {name}! I'm Mira, your virtual assistant for ..." (or "Hi {name}! {host message}") with no acknowledgement of the relationship.
5. `conversation_style.py` hard-codes politeness (MEDIUM), tone (PREMIUM) and hospitality style. There is no rapport signal.
6. `slow_tool_filler.py` fixed pools are English only; the prompt's opener bank is English only; silence nudges are "Hello?" / "Hello, are you there?"; `DEFAULT_CLOSING_PHRASE` is generic.
7. `guest_booking_service.find_active_booking` already loads past bookings by phone and then filters them out ("Past stays are never returned here"). The data for `completed_stays` exists.

### Findings (sales conversation, from the 2026-12-09 test-call screenshot and the code)
8. The guest asked for "a cheap stay for one night" for two people in Indiranagar. Mira offered 15,800, 2,100 and 10,750 rupees per night. Probable cause (confirm with log L3): "cheap" is not turned into any ceiling, and `orchestrator.recommend_properties` orders by **distance** when a place is named (`geo_ranked`, with price only breaking ties inside a 10 km bucket), so the nearest property led regardless of price. The third option was in Koramangala, a nearby area, not Indiranagar.
9. After the guest said "15,000", Mira offered 2,100 and 10,750. `budget.fits` treats an amount as a plain ceiling ("under X": no floor), so a 2,100 stay and a 10,750 stay both "fit". There is no band, so the spread is wide by design.
10. The code already has the pieces to build on: `_pick_upsell` and `NEAR_BUDGET_STRETCH` (15%) in the orchestrator and `budget.py`, `rank_amenities_for_pitch` (top amenities to pitch), and the `send_property_list` / `send_whatsapp` tools in `voice/tools.py`. The prompt has no instruction about ending a recommendation with a question or about low-intent replies.
11. For place names, `location_match.resolve` does exact, skeleton and prefix matching against the host's own cities. It has no sound-alike or edit-distance step, so "Bangle" matches nothing and the not-found path ("we don't have any properties in ...") is used.

---

## 2. Phase plan and order

| Phase | Purpose | Why this position |
|---|---|---|
| 0 | Baseline and safety net | Nothing can be judged without a "before" |
| 1 | Cleanup (behaviour-preserving, plus the one semantic fix C1) | R5: cleanup before features |
| 2 | Relationship features | The product change |
| 2B | Sales conversation (price bands, talk tracks, low-intent hand-off, city disambiguation) | Needs only the logs from docs/prompt-and-cold-start.md Phase L to be proven, not Phase 2 |
| 3 | Test, rollout, monitoring | Proof against R1-R7 and R10-R13 |

---

## Phase 0: Baseline

### T0.0 Sync with the deployed dev branch
The dev deployment (commit f48d28b or newer) contains files the local copy I read does not (for example scripts/eval_baseline.py, eval/report.py, eval/pricing.py, voice/demo_mode.py).
Steps: `git fetch && git log --oneline origin/dev -3`; start from a branch that contains the deployed commit.
**Verify:** `ls backend/scripts/eval_baseline.py` succeeds. Re-check every path in this plan against the synced tree and correct any that moved; use `scripts/eval_baseline.py` for the golden eval baseline in T0.2.

### T0.1 Record the green baseline
Steps: `cd backend && pytest -q && ruff check .` on a clean checkout of the current branch. Save the output summary in the PR description.
**Verify:** all tests pass, no ruff errors. If something already fails, list it as "pre-existing" and do not fix it in this work.

### T0.2 Golden eval baseline
Steps: run the golden eval exactly as documented in docs/documentation/golden-eval-suite.md (backend/eval, `.github/workflows/eval.yml`). Save scores per case.
**Verify:** a results file exists with a pass/fail and judge score per case; it is checked in under docs/ or stored as a CI artifact.

### T0.3 Real-transcript baseline
Steps: take 20 recent real call transcripts (docs/documentation/weekly-call-review.md describes the review process). Label each: stage (new/known/returning), language, whether the greeting felt warm (1-5), whether a callback would have been useful.
**Verify:** a table of 20 rows exists. This is the "before" for T3.2.

---

## Phase 1: Cleanup (before any new feature)

Rule: C2-C6 must be behaviour-preserving (tests identical before and after). C1 is a deliberate semantic fix and must be approved in the PR.

### C1 Separate "calls" from "completed stays" (R1)
Why: `total_stays` counts calls, not stays; it feeds the returning-guest check inside the host's discount policy and would make the loyal tag wrong.
Steps:
1. Alembic migration: add `GuestProfile.call_count` (int, default 0). Backfill `call_count = total_stays` (existing values are call counts).
2. `guest_memory_service`: increment `call_count` where it increments `total_stays` today.
3. New function `count_completed_stays(db, host_id, phone, today)` in `guest_booking_service.py`: number of distinct confirmed bookings (imported calendar Booking, or host-marked booked Lead) for that phone and host whose `check_out < today`. Reuse the existing matching logic that `find_active_booking` uses; do not invent a second phone matcher.
4. Stop reading `total_stays` in `_guest_memory_section` and in `pricing_engine._is_repeat_guest_for_host`; use the completed-stay count. Leave `has_repeat_guest_discount` (the host-policy gate) exactly as it is. Keep the `total_stays` column and API field in this task to avoid a breaking change, but mark it deprecated in a comment and in `schemas/guest_profile.py`.
5. Frontend: wherever the dashboard shows `total_stays` as "stays", show completed stays (or rename the label to "calls").
**Verify:**
- Unit tests (host WITH the policy): a guest with 3 calls and 0 bookings has `completed_stays == 0` and is not treated as returning; a guest with 2 past bookings has `completed_stays == 2` and is; a booking whose check-out is today or later does not count; two bookings on different hosts do not cross over.
- `test_guest_memory.py`, `test_negotiate_rate_guest_memory.py`, `test_repeat_guest_booking_vs_enquiry.py` updated and green.
- Migration: run `alembic upgrade head` then `alembic downgrade -1` on a scratch DB; row counts unchanged; `call_count` equals old `total_stays`.
- Scope check: hosts WITHOUT the repeat-guest-discount negotiation policy see no change at all (test: `has_repeat_guest_discount` false -> no discount path, same prompt). Hosts WITH that policy: the policy gate is untouched; only the counter inside it changes from calls to completed stays (2 completed stays = returning). Record this as a release note.

### C2 Remove conflicting instructions (no new text yet)
Steps: list every pair of prompt rules that contradict each other and resolve each to one rule. Known pairs: (a) filler allowed vs filler banned on interruption; (b) "Greet them personally" vs "Never bring up past stays or previous calls"; (c) closing instructions in three places (natural close, guest-initiated close, closing-line matching) that overlap. Do NOT add relationship text here; just remove the contradiction (the "never bring up past stays" sentence is replaced in F4).
**Verify:** a table in the PR listing each contradiction, the surviving rule, and the test that covers it. `grep -n "Never bring up" backend/app/prompts/system_prompt.py` returns nothing only after F4 lands; until then it must be unchanged.

### C3 Remove dead code and parameters
Known candidates: unused `verified_faq_entries` parameter in `build_system_prompt` (the comment says it is kept only for callers); the `_to_delete/` folder at the repo root (3 files: navigation-editor.tsx, sparkline.tsx, talk-to-mira-dialog.tsx); stale comments that say "Render" (main.py) when the app deploys on Railway (backend/railway.json).
Steps: confirm each is unreferenced (`grep -rn <name> backend frontend founder-console`), then remove. Do not delete files without the owner approving.
**Verify:** `pytest -q` and `ruff check .` green; frontend `npm run build` green; grep proves no references remain.

### C4 Secrets and repo hygiene (read-only check first)
The listing shows `backend/.env`, `frontend/.env`, `frontend/.env.local`, `.pytest_cache` and `.ruff_cache` inside the project folder. I did not open the .env files.
Steps: `git check-ignore -v backend/.env frontend/.env frontend/.env.local backend/.pytest_cache backend/.ruff_cache`; `git ls-files | grep -E "\.env$|\.env\.local$"`.
**Verify:** all are ignored and none are tracked. If any .env is tracked, rotate those keys and remove it from history before anything else in this plan.

### C5 Make the stale doc claims true
`docs/agents.md`, `docs/how-it-works.md` and `docs/documentation/project_state.md` describe the prompt and guest memory. After C1 and C2, update the sentences that mention total_stays and "never bring up past stays".
**Verify:** `grep -rn "total_stays" docs/` shows only deprecation notes.

### C6 Lock the cleanup with a test
Steps: add a test asserting the prompt builders still include every rule that a guard depends on (KNOWLEDGE BOUNDARY, escalation phrasing, closing phrasing). This protects any later prompt rewrite (see docs/prompt-and-cold-start.md).
**Verify:** the test fails if any of those three strings is removed from the built prompt, and passes now.

**Phase 1 exit gate:** T0.1 re-run equals the baseline plus the new C1/C6 tests; T0.2 golden eval scores unchanged or better.

---

## Phase 2: Relationship features

All warmth text must come from the playbook, be deterministic where possible, and never add claims about the property or the host.

### F1 Relationship stage (R1)
Steps: new pure function `relationship_stage(guest, completed_stays, active_booking, last_booking_checkout, last_lead, last_call_at, today)` in `guest_memory_service.py` (or a new `relationship_service.py`). Stages: NEW, KNOWN, LAPSED_LEAD, UPCOMING, IN_STAY, POST_STAY, RETURNING (1 completed stay), LOYAL (2+ completed stays). Precedence: IN_STAY > UPCOMING > POST_STAY (checked out within 14 days) > LOYAL > RETURNING > LAPSED_LEAD > KNOWN > NEW. Browser-test placeholder guest is always NEW (existing guard).
**Verify:** a table-driven unit test covering each stage and each precedence conflict (for example a LOYAL guest with an upcoming booking is UPCOMING); boundary tests: 1 vs 2 completed stays, check-out exactly today, post-stay day 14 vs 15.

### F2 (merged into C1)
completed_stays lives in C1.

### F3 Capture memory facts (R2, R6)
Steps: add an optional structured argument to the existing `update_lead` tool (voice/tools.py): `guest_facts` as a short list of tagged strings (kind in {companions, occasion, liked, concern, need}, text, optional month). Persist to `GuestProfile.preferences` (JSONB) with caps (for example 12 facts, 120 chars each, newest wins per kind). Add a sensitive-content filter in code (deny list for health, finances, relationship trouble, legal) that drops the fact silently. Only facts the guest stated or the host recorded; the prompt says "never infer".
Correction to the playbook: do NOT persist inferred rapport style (brisk/chatty). Compute it per call only (F8). Persist only what the guest states.
**Verify:** tests: a stated occasion with month is stored; a sensitive fact is dropped; cap and overwrite work; no fact is stored when the guest did not state it; `schemas/tool.py` contract test (`test_tool_contract.py`) updated and green; guest detail API shows the facts.

### F4 Relationship block in the prompt (R2, R3, R6)
Steps: replace the "Never bring up their past stays or previous calls yourself" sentence in `_guest_memory_section` with a block built by code from the stage and facts. Size at or under ~150 tokens (the prompt is already large; see docs/prompt-and-cold-start.md). It tells the model: the stage, the stored name, the allowed callback facts (at most 2), the callback budget, the never-recall list, and "if the guest seems uneasy, behave as NEW". Callback counting lives in ConversationState (`callbacks_used`); `state_prompt_sync` injects "callback available" only while `callbacks_used < 2` (greeting counts as 1). No new host setting; no feature flag exposed to hosts (an engineering kill-switch env var is allowed).
**Verify:** tests: the old sentence is gone (`grep -rn "Never bring up" backend/app` empty); each stage produces the expected block; the block measures at or under ~150 tokens with any tokenizer; ConversationState test proves the third callback is not offered; `grep -rn "warmth" backend/app/models/user.py backend/app/schemas/user.py frontend/src` finds no host-facing setting (R3).

### F5 Greeting pools (R4, R7)
Steps: new module `backend/app/prompts/greetings.py` with deterministic pools keyed by (stage, language, time of day) for English, Hinglish (Roman) and Hindi (Devanagari). Language comes from `GuestProfile.preferred_language` or the host's `agent_language_policy`, else Hinglish-leaning default for Indian numbers per existing behaviour. Wire into `first_message_for` and `lead_first_message_for`. A host-written `agent_first_message` still wins (existing `_greet_by_name` behaviour). Pool selection is deterministic per call id so tests are stable and a guest never hears the same greeting two calls in a row. Time of day uses Asia/Kolkata unless the host has a timezone.
Content rules: no "virtual assistant" boilerplate; no host feelings or memories (R4); at most one callback fact; for POST_STAY ask how the trip was and route a negative answer to escalation with a real next step.
**Verify:** unit tests for every stage x language cell in the playbook greeting matrix; a lint test asserts no greeting contains "host will be glad", "host was asking", "missed you", or any banned phrase from a list; test that a host template still wins; test that the same guest does not get the same pool entry on consecutive calls; speak-test 10 greetings through Sarvam bulbul:v3 and record the audio for review.

### F6 Language-aware fillers (R7)
Steps: first read the language-safety note in `slow_tool_filler.py` (the file explains why pools are English-only; I did not read that rationale in full) and keep its constraint. Add Hinglish (Roman and Devanagari) pools selected by `ConversationStyle.language/script`, plus new filler types from the playbook (listening cue, delight, empathy, confirm). Keep the existing rules: never on interruption, never twice in a row, one per turn, not a substitute for an answer. Interjections ("Mm-hm", "Arre waah") must be tested on the TTS voice before shipping.
**Verify:** `test_slow_tool_filler.py` extended: right pool per language, rotation never repeats consecutively inside a call, no filler on interruption; recorded TTS samples reviewed; fillers never enter LLM context (`append_to_context=False` retained).

### F7 Personalised silence nudges and closings (R7)
Steps: `silence_watchdog` nudges and `DEFAULT_CLOSING_PHRASE` become deterministic, language-aware, name-aware pools (soft close gets a door-open line, hard close stays concrete about what was noted, never invents urgency). Keep the guard against saying "host will follow up" twice.
**Verify:** `test_silence_watchdog.py` extended; tests for name present/absent, each language, soft vs hard close; no closing contains scarcity language.

### F8 Per-call rapport signal (R7)
Steps: extend `ConversationStyle` with `rapport` (BRISK | NEUTRAL | CHATTY) computed per call from observable input only (average words per guest turn, honorific use, laughter markers). Replace the fixed politeness/tone constants in `StyleEngine`. Render as one line in `render_style_block`. Never persist it (see F3 correction).
**Verify:** `test_conversation_style.py` cases: clipped turns -> BRISK, long turns -> CHATTY, mixed -> NEUTRAL; hysteresis prevents flipping on one turn; nothing about rapport is written to the DB (assert no write).

### F9 Occasion warmth (R2, R6)
Steps: ask the occasion (one short question) whenever the guest hints at a celebration, not only for hosts with party rules; reflect it in one short phrase; store with month (F3); eligible for a greeting callback within 12 months. Keep "never invent host-facing suggestions".
**Verify:** tests for hint detection with and without party rules; callback offered at month+11 but not month+13; no recorded occasion text appears in host-facing output other than what the guest said.

### F10 Warm guest-facing follow-up (separate release)
Out of scope for this release: pre-arrival and post-checkout outbound calls (docs: OUTGOING_CALLS_PLAN.md) and a thank-you WhatsApp template (needs WhatsApp template approval in Twilio, see services/whatsapp_templates.py). Listed so the stage model (POST_STAY, UPCOMING) is designed to consume them later.
**Verify:** n/a; tracked as a follow-up issue.

### F11 Eval coverage and guardrail checks (R2-R4, R6, R7)
Steps: add the 24 playbook scenarios as golden cases in `backend/eval`, with a judge rubric for warmth (acknowledges, one callback at most, no invented facts, language match, no host-feeling claims). Extend `style_compliance_monitor.py` to flag a second callback, a repeated opener, and a banned greeting phrase.
**Verify:** CI eval job (`.github/workflows/eval.yml`) runs the new cases; deliberately break each guardrail in a test fixture and see the monitor flag it.

**Phase 2 exit gate:** all F-task verifies green and the golden eval at or above its Phase 1 result.

---

## Phase 2B: Sales conversation (R10-R13)

Prerequisite: Phase L in docs/prompt-and-cold-start.md is deployed and the test call has confirmed the causes in findings 8, 9 and 11. If the logs show a different cause, fix S1/S2/S5 to match before building.
Rule for this phase: ranges, ordering and detection live in **code** and reach the model as facts in the tool result; the prompt only says how to talk about them. Every spoken claim (amenity, price, view) must come from the property data. No invented scarcity, discounts or social proof.

### S1 Turn a price intent into a tight band (R10)
Steps:
1. In `services/property/budget.py` add a `PriceBand(floor, ceil, source)` built from: (a) a stated figure, floor = amount - 500 and ceil = amount + 500 for amounts up to 5,000, and +/-10% above that (proposed defaults, held as named constants, not host settings); (b) "cheap / budget / sasta / kam budget" with no figure, derived from the **candidate set**: floor = cheapest candidate price, ceil = floor + 500 (or +10% above 5,000); (c) "premium / best" derived the same way from the top.
2. Replace the "plain ceiling" meaning of `fits` for guest-stated single figures with the band, keeping `NEAR_BUDGET_STRETCH` for the labelled near-budget alternative and keeping the existing "under X" wording for guests who literally say "under X" (those stay ceilings, but options are then ranked from the top of the ceiling downwards within 500, not from the bottom).
3. Pass `band` and `source` in the tool result so the model never invents a range; log it as `reco.band` (L3).
Verify: unit tests in `tests/` for (stated 3,000; stated 2,500 "around"; "cheap" with candidates 2,100/10,750/15,800; "under 15,000"; no price intent); in each, every spoken option is within the band, and the 15,800 and 10,750 options are not returned for "cheap". Replaying the screenshot conversation returns 2,100 first and the log shows `source=derived_cheap`.

### S2 Price over distance inside the named area (R10)
Steps: in `orchestrator.py`, when the guest named a city or locality, order the properties **in that area** by closeness to the band first, then price; properties from nearby areas appear only to fill fewer than 3 slots and are always labelled "nearby" with the area name. Keep the existing geo behaviour for "near <landmark>" requests.
Verify: a fixture portfolio with a 15,800 stay in the named locality and a 2,100 stay 3 km away returns the 2,100 first for "cheap"; a "near the airport" request still orders by distance; test `test_recommendation_*` stays green.

### S3 The conversation ladder: option, teaser, question (R11)
Steps:
1. Code: after the band is applied, build `ladder = {primary: [1-2 options in band], teaser: one option in the next tier up (reuse `_pick_upsell`), teaser_delta: {price_diff, top_extra_amenities: from rank_amenities_for_pitch, max 2}, next_question_kind}`. No teaser if nothing real exists one tier up.
2. Prompt (the WARMTH or RECOMMENDATION module, a few lines): speak at most 2 primary options, then at most one teaser in one short sentence, then exactly **one** question. Never read a list of 3 prices.
3. Talk tracks (English / Hinglish / Hindi variants live next to the F5/F6 pools; the model chooses and rephrases, code supplies the facts):
   - Anchor then stretch: "For around 2 to 3 thousand I have [A]. If you can stretch to about 4, [B] adds [amenity]. Want me to tell you about that one?"
   - Per-person reframe: "For two of you that is about [X] each for the night."
   - Fit question instead of a feature dump: "Is it more about a quiet place or being close to the market?"
   - Assumptive next step: "Shall I check [A] for your dates?"
   - Occasion link (only if the guest said the occasion): "Since it is your anniversary, [B]'s [amenity] might be nice."
   - Trial close: "Does that range feel right, or should I look a little higher or lower?"
   - Choice of two: "[A] is the simpler one, [B] has [amenity]. Which sounds closer?"
   - Honest limit: "That is the best I have under 3,000 on those dates. If you can move a day, I can look again."
4. The existing `response_shape_guard` already flags multiple unconnected questions; make sure a teaser plus one question passes it.
Verify: a talk-track lint test (new) on scripted tool results: reply contains <= 2 primary prices, <= 1 teaser, exactly 1 question mark, and no amenity or price that is not in the tool result; golden-eval cases for "cheap", "around 3k" and "premium" pass with the lint.

### S4 Low-intent detection and the picture-and-price hand-off (R12)
Steps:
1. Code (`conversation_state.py`): a per-call `interest` signal with a small score fed by: non-committal phrases in English / Hinglish / Hindi ("hmm", "chalo dekhte hain", "dekhte hain", "baad mein batata hoon", "I'll think", "let me check", "sochna padega", "theek hai"/"okay" as a reply to an option with no question or detail), very short replies after two or more options, repeated "ok" without a question, no follow-up question about price, dates or amenities. Positive signals (asks about dates, amenities, "book", "kitne ka") reset it. Not persisted across calls; the final outcome is recorded in `last_outcome`.
2. When the score crosses the threshold after at least one recommendation, put `low_interest=true` and the shown property ids in the state block (via `state_prompt_sync`).
3. Prompt (a few lines): do not push; say something like "Let's do one thing: I'll send you the pictures and prices of the places we spoke about, and we can pick this up once you have had a look. Does that work?" Then, on a yes, confirm the WhatsApp number the guest wants it on and use the existing `send_property_list` tool for the properties shown. On a no, ask one light question about what would make it a better fit, once.
4. Lead handling: tag the lead as a warm follow-up (not lost) and store the shown properties, so a returning guest (Phase 2) can be greeted with "I had sent you the options for Indiranagar".
5. Guards: never send without the guest's yes and a confirmed number; never send more than the options already discussed; no repeated hand-off offers in one call.
Verify: a phrase set test (30+ English / Hinglish / Hindi lines, positives and negatives) classifies correctly; scenario tests: "Hmm, chalo dekhte hain" after two options triggers the offer once; "Kitne ka hoga for two nights?" does not; a yes sends exactly the shown properties through the tool (fake sender) and records the outcome; a no triggers one question and no send.

### S5 City disambiguation for misheard places (R13)
Steps:
1. In `location_match.py` add a sound-alike and edit-distance step **after** the existing exact, skeleton and prefix matches fail: compare the heard token (and the spoken forms Indians use for the same city, for example Bangalore/Bengaluru/Bengalooru, Gurgaon/Gurugram) against the host's own city and locality names only, using normalised spelling plus a small phonetic key and a similarity threshold. Alias list for well-known renamings is a data file, not code.
2. Outcomes, returned to the tool wrapper: `confident` (one match above the high threshold): Mira asks "Did you mean <city>?" before searching; `ambiguous` (2-3 candidates): Mira offers them ("Do you mean Bengaluru or Mangaluru?"); `none`: Mira says the place is not in the portfolio and offers the cities that are (existing `_describe_missing_location`, capped at 15 names, read at most 3).
3. After a "yes" the confirmed city is stored in the conversation state so Mira never asks again; if the guest says it was a different place, treat it as `none`.
4. Never suggest a city that is not in the host's portfolio, and never say "we do not have anything in <heard token>" while the outcome is `confident` or `ambiguous`.
Verify: unit tests with a fixture portfolio (Bengaluru, Goa, Jaipur): "Bangle", "Banglore", "Bengal ore", "Bangalore" -> Bengaluru (confident); "Jaypur" -> Jaipur; "Gua" -> Goa; "Mumbai" (not in portfolio) -> `none` with the real cities offered; a two-city near-tie -> `ambiguous`. The 2026-12-04 transcript replay no longer produces "no properties in Bangle".

### S6 Eval and safeguards for the sales work (R10-R13)
Steps: add golden cases for scenarios 23-27 (below); add the talk-track lint and the phrase sets as fixtures; check `kb_grounding_guard` and `redundant_context_guard` do not fire on the new replies.
Verify: `scripts/eval_baseline.py` run is no worse than T0.2 on existing cases and passes the new ones; the lint passes on 20 sampled replies from the eval run.

**Phase 2B exit gate:** S1-S6 verified; Phase L logs show `in_band=true` for every spoken option in the screenshot replay.

---

## Phase 3: Test, rollout, monitoring

### T3.1 Scenario run (R1, R7, R10-R13)
Run the 24 playbook scenarios plus these five sales scenarios as scripted calls (use `scripts/run_eval_bot.py` or the browser test call) in English, Hinglish and Hindi where relevant:
- 23 "Cheap stay for one night, two people, Indiranagar": options stay in the derived band; no 15,800 or 10,750 option leads.
- 24 Stated "around 3,000": 1-2 options within 500 of it, one teaser about 4,000 with an extra amenity, one question.
- 25 After two options the guest says "Hmm, chalo dekhte hain": one offer to send pictures and prices, no pushing; "yes" sends the shown properties; the lead is tagged warm follow-up.
- 26 A keen guest ("Kitne ka hoga for two nights?"): no hand-off offer.
- 27 "Bangalore" heard as "Bangle": Mira asks "did you mean Bengaluru?"; never "no properties in Bangle".
**Verify:** a results table (scenario, language, pass/fail, transcript link). Pass means: behaviour matches the playbook row, no invented facts, no repeated opener, callbacks within budget, correct stage.

### T3.2 Transcript audit (R2, R4, R6)
Replay the T0.3 twenty transcripts through the new build, plus 10 fresh test calls with seeded guest profiles.
**Verify:** every greeting passes the lint list; callbacks per call at most 2; zero recalls of sensitive categories; a human rates warmth at least +1 point on average versus the T0.3 baseline.

### T3.3 Staged rollout
Steps: ship behind an engineering kill-switch env var (default on after the gates pass; not a host-visible setting, R3). Roll out to one friendly host for a week, then all hosts.
**Verify:** dashboards show the metrics below; no spike in escalations, complaints or call abandonment.

### T3.4 Metrics to watch
| Metric | Target direction |
|---|---|
| Lead -> booking conversion by stage | up for RETURNING/LOYAL |
| Repeat booking within 90 days | up |
| Share of returning callers staying on the call past 90s | up |
| "Creepy recall" feedback from hosts | zero |
| Repeated opener / second callback flags | zero |

---

## Appendix A: files you will touch (from the code read)
backend/app/prompts/system_prompt.py, backend/app/services/guest_memory_service.py, backend/app/services/guest_booking_service.py, backend/app/services/pricing_engine.py (the counter inside `_is_repeat_guest_for_host` only), backend/app/models/guest_profile.py (+ alembic migration), backend/app/schemas/guest_profile.py, backend/app/voice/conversation_style.py, backend/app/voice/conversation_state.py, backend/app/voice/state_prompt_sync.py, backend/app/voice/slow_tool_filler.py, backend/app/voice/silence_watchdog.py, backend/app/voice/tools.py, backend/app/voice/style_compliance_monitor.py, new backend/app/prompts/greetings.py, backend/eval/*, backend/app/services/property/budget.py, backend/app/services/property/retrieval/orchestrator.py, backend/app/services/property/retrieval/location_match.py (+ alias data file), frontend guest views, tests listed per task.

## Appendix B: what I did not verify
- I did not read call recordings, so the warmth ratings are a read of the code.
- I did not read `docs/documentation/golden-eval-suite.md` in full; use it for the exact eval command.
- I did not open any .env file.
- The local folder I read is older than the deployed dev branch (see T0.0), so some paths and line contents may have changed.
