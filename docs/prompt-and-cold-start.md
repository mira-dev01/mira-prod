# Prompt size and cold start: investigation and plan

Status: PLAN, partly built. **Built 2026-12-10 (uncommitted, awaiting review):** L1 (`emb.config`, `emb.selftest`, `emb.request`, `emb.fail`, `emb.skipped`), L2 (`kb.search`, `kb.embed_timeout`; guest text hidden unless `DIAGNOSTIC_LOG_TEXT=1`), L5 (`exotel.hangup.start/result`, `exotel.call_state` behind `EXOTEL_DIAGNOSTICS=1`; only the `pipeline_finished` and `finally_safety_net` triggers exist so far), CS1 (embedding route pinged every 60 s as `openrouter/embedding`, folded into the one OpenRouter health state), CS3 (the embedding request is no longer cancelled at the 1 s deadline; shared by `search_faq` and the semantic property search). Tests: `tests/test_diagnostic_logging.py`. **Not built:** L3, L4, L6 (extend `voice/call_metrics.py` rather than a new timeline), everything in phases A2-A4, B, CS0, CS2, CS4-CS8, D and E. Nothing else in this file has been implemented. Authored 2026-12-09 from (a) a read of the code and (b) Railway logs for the mira-backend service. Separate from docs/conversational-building.md; neither plan depends on the other.

Rules for whoever implements this:
- Work the phases in order. Each task has a **Verify** block; paste the evidence in the PR.
- One task = one commit. After every task: `cd backend && pytest -q` and `ruff check .`.
- Never change what Mira is allowed to claim. KNOWLEDGE BOUNDARY, escalation and no-repeat behaviour stay intact.
- Do not paste API keys or Railway variable values into chats, PRs or logs. Rotate keys in the Railway dashboard.

Requirements: **R8** the prompt is audited for size and what code can enforce moves to code. **R9** the worse first call after idle is diagnosed and fixed. **R14** every suspected failure below (embeddings, KB search, recommendations, place names, Exotel hang-up, first-turn latency) has a log line that proves the true cause from a single test call, before any fix is built. **R15** the Exotel 403 is explained, not just tolerated.

The sales-conversation items (tight price bands, talk tracks, low-intent hand-off, city disambiguation) are in docs/conversational-building.md, Phase 2B. Phase L here only adds the logs they need.

---

## 1. What the Railway logs show

Source: Railway project `mira-backend`, service `mira-backend`. I read the deploy logs for the `dev` environment (retained from about 2026-12-02), plus deployment history for both environments. I did not read environment variable values.

### 1.1 Environment facts
1. **Production has no running deployment.** The last five production deployments are FAILED or REMOVED (latest: 2026-10-27 build failure, commit c0c074c; earlier ones failed the healthcheck). Real call traffic in the retained logs runs on the **dev** environment (current deployment e5105451, branch dev, 2026-12-09 06:28 UTC). Confirm this is intended.
2. **The dev environment runs at DEBUG log level** (config.log_level is INFO only when `is_production`; verify there is no `LOG_LEVEL` override). Each LLM request logs the whole system prompt. One search over the logs returned 3.6 MB, and tool arguments with guest names and phone numbers appear in those lines. Cost and privacy problem.
3. **My code read is of an older local copy.** The dev deployment includes commits not present in the local folder I read (for example scripts/eval_baseline.py, eval/report.py, eval/pricing.py, voice/demo_mode.py). Line numbers and some file contents may differ.

### 1.2 Cold start: what the data does and does not support
Only two real calls with timelines were retained: 2026-12-04 09:37-09:44 UTC (two calls two minutes apart, about six minutes of talk) and 2026-12-09 07:36 UTC (first call after five idle days; the caller hung up after 13.7 s). That is too small a sample to rank causes statistically. What it shows:

| Observation | Evidence | Reading |
|---|---|---|
| OpenRouter API key is rejected | `GET openrouter.ai/api/v1/key` and `/credits` return **401 Unauthorized** every minute from at least 12-09 05:49 UTC, and also in the 12-04 window; health state `openrouter up->down` at 12-09 06:29 | Any embedding request in this environment fails. This is a bad or revoked key, not idleness. Fix first (B1). |
| No embedding request in the logs at all | No POST to the embeddings endpoint, no `kb_query_embedding_unavailable`, no "Embedding request failed" | The retained calls never needed the embedding path (lexical match was enough or no KB question). So the "cold embedding route" theory is untested, not disproved. |
| Chat routes are warm | 60 s pings: gpt-oss-120b 0.12-0.31 s, gpt-oss-20b 0.12-0.18 s, qwen 0.12-0.86 s | The existing warm job works for chat. It pings with a 1-token "hi", not the 25K-token real prompt. |
| First LLM turn is slower after idle, but did not fail over | 12-09 (cold): TTFB 0.82 s, total 2.03 s. 12-04 (warm): TTFB 0.22 s, total 1.33 s. No `llm_failover` lines | Slower, inside the 3 s first-chunk deadline. Failover risk remains on a slower day. |
| Startup delay is the same warm or cold | routing -> guest hears greeting: 11.9 s, 11.2 s, 10.0 s. About 6 s sits between `lease_acquired` and pipeline start in every call | Not a cold-start effect. Probably the ringing tone before the pipeline (ringing_audio.py); confirm it is intentional (CS5). |
| A worse answer unrelated to cold start | 12-04: the STT heard "Bangalore" as "Bangle" and Mira said there are no properties in "Bangle" | Place-name matching gap (task S5 in docs/conversational-building.md; log L4). Can feel like "the first call is worse". |

Revised hypothesis list for "the first call after sleep is worse":
1. **Invalid OpenRouter key (confirmed, certain).** Embeddings cannot work; search falls back to lexical-only. This alone explains degraded knowledge answers whenever the lexical match is weak, on every call, not just the first.
2. **Embedding route cold after idle (plausible, untested).** The route is never warmed (the warm job pings only Groq/chat), the live path gives it 1.0 s (`kb_embedding_timeout_seconds`) and `asyncio.wait_for` cancels the request on timeout, so a cold route is never warmed by the failed attempt.
3. **Cold prompt prefix (observed, mild).** First request of each call was uncached and slower (0.82 s TTFB vs 0.22 s).
4. **Speech-recognition and place-name errors (observed once).** Not cold related.

### 1.3 Prompt size: measured
| Block (source: system_prompt.py) | Chars | ~Tokens (chars/4) |
|---|---|---|
| GOLDEN_RULES (76 rules) | 56,126 | ~14,000 |
| LEAD_AGENT_INSTRUCTIONS | 13,102 | ~3,300 |
| GUEST_SUPPORT_INSTRUCTIONS | 2,939 | ~700 |

**Real per-request prompt on the dev host: 25,016 tokens on the first turn (12-04), 25,027 (12-09), growing to 27,964 by about turn 25.** Subtracting the static rules (~17K), roughly 7-8K tokens are the per-host blocks (property portfolio, locations, persona, guest memory, state block). This is an estimate; P1 measures it exactly.

Provider cache (log field `cache read input tokens`): on the 12-04 call, **17 of 32 LLM requests (53%) read 24,832 cached tokens; 15 read none.** The first request of each call was uncached. So about half of all requests paid a full ~25K-token prefill. A six-minute call sent roughly 840K input tokens in total. I did not find what decides a hit or a miss; P2 investigates.

Does the size cause problems? Supported by data: cost, uneven cache hits, slower cold first turn, very large debug logs. Not proven: that quality drops. The failover chain (gpt-oss-120b, gpt-oss-20b, qwen) puts smaller models on the same 25K prompt, which is where instruction-following is most at risk; test it (P1/P8). Contradictory rules (for example filler allowed vs banned; "greet personally" vs "never bring up past calls") make behaviour inconsistent. The 9 "Confirmed live" incident stories are only about 5% of the prompt, so trimming anecdotes will not solve it.

Code already enforces many things the prompt also states: repetition_guard, escalation_phrase_guard, meta_commentary_guard, premature_end_call_guard, end_call_reliability_guard, response_shape_guard, redundant_context_guard, kb_grounding_guard (still `shadow`), and ConversationState slots injected every turn by state_prompt_sync.

### 1.4 Which model does the embedding call use? (checked in code)
You noticed an LLM model name where an embedding model should be. The code already does what you suggest:
- `services/embedding_service.py` sets `EMBEDDING_MODEL = "openai/text-embedding-3-small"` and calls `client.embeddings.create(model=EMBEDDING_MODEL, ...)` on the **OpenRouter** client with the `EMBEDDING` profile (10 s timeout, no retries). Groq serves the chat models only; it has no embeddings endpoint. **Updated 2026-12-15:** the model is now `settings.embedding_model` (`EMBEDDING_MODEL`, same default), not a module constant.
- The LLM name you saw is most likely `OPENROUTER_MODEL=openai/gpt-oss-120b` in `backend/.env`, which is the **chat** fallback model, or chat requests in the OpenRouter activity page. That variable is not used for embeddings. **Updated 2026-12-15:** `OPENROUTER_MODEL` and the OpenRouter chat fallback were removed; OpenRouter now serves embeddings only, so no chat request can show in its activity page.
- What is missing is proof. No log line records the model requested, the model the provider answered with, or the vector length. `get_embedding` also returns `None` **silently** (no log) when `OPENROUTER_API_KEY` is empty. L1 adds that proof (expected: model `openai/text-embedding-3-small`, vector length 1536).

Two things to know about the key change:
- The deployed dev service reads **Railway variables**, not your local `backend/.env`. Updating `.env` fixes only local runs. Set `OPENROUTER_API_KEY` in the Railway `dev` environment too, then redeploy (B1).
- The retained logs showed the old key rejected (401); L1 logs a key fingerprint (last 4 characters only) so you can see that the new key is the one in use.

---

## 2. Phase order

| Phase | Purpose |
|---|---|
| L | Diagnostic logging, then one test call that names the true cause of each problem (runs right after B1 and B3) |
| A | Baseline and a way to measure |
| B | Stop the bleeding (key, log level, environment) |
| C | Cold-start fixes |
| D | Prompt slimming |
| E | Gates, rollout, monitoring |

Phase B comes before L, C and D because a rejected key and DEBUG logs distort every measurement. Phase L comes before any fix other than B1 so the fixes are aimed at proven causes.

---

## Phase L: Diagnostic logging, then one test call (R14, R15)

Goal: after this phase one real test call tells us, from the logs alone, which cause is true for each symptom. No behaviour changes in this phase; logs only.

Log rules for every task below:
- INFO level (so they survive B3), one line per event, `key=value` pairs, same prefix per area so a single grep finds it.
- Always include `call_session_id` (or `-` if none) and elapsed milliseconds where a request is made.
- Never log full prompts, API keys, full phone numbers or guest names. Key = last 4 characters only; phone = last 4 digits only.
- Cap any logged provider error body at 300 characters.
- Each task adds one unit test (caplog) proving the line is emitted and contains no secret.

### L1 Embeddings (`emb.`)
Files: `services/embedding_service.py`, `integrations/llm_clients.py`, `main.py` (startup).
Lines:
- At startup: `emb.config model=<EMBEDDING_MODEL setting> provider=<EMBEDDING_PROVIDER setting> key_present=<bool> key_tail=<last4> timeout_s=<> retries=<>`.
- At startup (background, never blocks boot): one live `get_embedding("ping")` logging `emb.selftest ok=<bool> status=<http or exc> dims=<len> served_model=<response.model> ms=<>`. Expected: ok=True, dims=1536, served_model contains `text-embedding-3-small`. A chat model name or a different length here is the answer to your question.
- Every request: `emb.request cache=<hit|miss> model=<requested> served_model=<response.model> dims=<len> ms=<> call=<id>`.
- Every failure: `emb.fail exc=<class> http_status=<> body=<300 chars> ms=<> model=<>` (today only a bare `logger.exception` with the query text).
- No key: `emb.skipped reason=no_key` (today silent).
**Verify:** run with the key blank, with a bad key, and with a good key; each case produces exactly the expected line; startup shows `emb.config` once.

### L2 KB search (`kb.`)
Files: `services/property/kb_retrieval.py`, `retrieval/semantic_search.py`.
Per `search_faq` call, one summary line: `kb.search q="<first 60 chars>" lexical_n=<> lexical_top=<score> embed=<used|timeout|unavailable|skipped> embed_ms=<> embed_timeout_s=<> semantic_n=<> semantic_top=<score> decision=<answered|no_match|escalated> reason=<> first_after_idle=<bool>`.
Plus `kb.embed_timeout` when the 1.0 s wait expires (with whether the underlying request later finished), and one line when a result is dropped by the grounding guard.
**Verify:** one test call asking three FAQ-style questions (one worded exactly as in the KB, one paraphrased, one unrelated) shows, per question, which signal drove the decision. A paraphrase that gets `embed=unavailable` or `timeout` is the "agent does not understand the meaning" cause.

### L3 Recommendations (`reco.`)
Files: `services/property/retrieval/orchestrator.py` (extend `_log_decision`), `voice/tools.py` wrapper.
Lines:
- `reco.input budget_amount=<> basis=<> budget_text_intent=<cheap|none|...> cheaper_flag=<> location=<> guests=<> nights=<> purpose=<>`.
- `reco.order mode=<geo|price|boost> city_named=<> candidates=<n> pool=<n>`: this shows whether distance, not price, set the order.
- `reco.shown rank=<1..3> property=<id8> area=<> city=<> price_per_night=<> distance_km=<> in_band=<bool> why=<primary|nearby|near_budget|upsell>` one line per option spoken.
- `reco.band floor=<> ceil=<> source=<stated|derived_cheap|none>` once the S-tasks exist (L3 adds the field now with `source=none`).
**Verify:** replay the screenshot case (Indiranagar, two guests, one night, "cheap", then "15,000"). The log must show why a 15,800 option led and why 2,100 and 10,750 shared one answer.

### L4 Place names (`loc.`)
Files: `retrieval/location_match.py`, the `resolve` caller in `orchestrator.py`, `voice/tools.py`.
Line per location lookup: `loc.resolve heard="<token>" normalized="<>" match=<city|locality|geo|none> score=<> alternatives=[<top3 name:score>] portfolio_cities=<n> decision=<matched|ask|not_found>`.
Also log the raw STT text for the turn that contained the place (`stt.final text="<first 80 chars>" conf=<if provided>`), so STT errors and matching errors can be told apart.
**Verify:** say "Bangalore" three ways (clear, mumbled, spelled "Bangle") and check the line for each.

### L5 Exotel hang-up 403 (`exotel.`) (R15)
Why: `exotel_client.hangup_call` calls `raise_for_status()`, which throws away Exotel's response body, so the log only says 403 and the error code 34009 "Action forbidden". The hang-up still works because closing the Voicebot WebSocket ends the leg. The 403 therefore has at least two possible causes, and only the body and timing can separate them:
1. The call had already ended (the stream closed first), so the REST "completed" request is refused. Harmless race.
2. The API key/token has no permission to modify calls on this account or subdomain. A real misconfiguration that could also break Connect routing.
Files: `integrations/exotel_client.py` (`hangup_call`), `voice/pipeline.py` (the single caller), `observability/probes.py`.
Lines:
- `exotel.hangup.start call_sid=<last8> trigger=<end_call|caller_hangup|silence|error> since_ws_close_ms=<or none> subdomain=<> sid_tail=<> key_tail=<>`.
- Before the POST, one read-only `GET .../Calls/<sid>.json` logged as `exotel.call_state status=<> direction=<> duration=<> http=<>`; this shows whether the call was already `completed`.
- After: `exotel.hangup.result http=<> exotel_code=<> body=<300 chars> ms=<> call_state_before=<>`.
- The health probe logs the same fields for its credential check, so a bad key and a refused action look different.
**Verify:** one test call hung up by Mira and one hung up by you; the two `exotel.hangup.result` lines plus `call_state_before` decide between cause 1 and cause 2. Write the conclusion in the PR. If cause 1: skip the POST when `call_state_before` is `completed` and log it at INFO. If cause 2: fix permissions in the Exotel dashboard.

### L6 First-turn and startup timeline (`call.`)
Link to CS5/CS6. Add `call.timeline` with ms offsets for: webhook received, lease acquired, pipeline started, ringing tone start/end, greeting TTS first audio, first STT final, first LLM token, first TTS audio of reply; and tags `first_after_idle`, `seconds_since_prev_call`, `prompt_tokens`, `cached_tokens`, `model`.
**Verify:** one line per call; offsets monotonic.

### L7 Keep volume sane
Steps: confirm the new lines add under about 5 KB per minute of call; keep the existing DEBUG-only prompt dump off at INFO (B3).
**Verify:** a 2-minute test call at INFO produces readable logs under about 200 KB total.

### L8 Test-call protocol (you run this once, after L1-L7 are deployed)
Place one call and do these in order. Say each sentence in a normal voice.
1. Wait 20 minutes idle first (so the call is a "first after idle").
2. "I want to stay in Indiranagar for one night, two people, something cheap." (price band and ordering)
3. After the options: "Hmm, chalo dekhte hain." (low-intent handling, once S4 exists; before that it only shows the log)
4. "Do you have anything in Bangalore?" spoken fast and unclear. (STT and city matching)
5. Ask two property questions: one exactly as in the KB, one paraphrased. (KB search and embeddings)
6. End the call by letting Mira say goodbye, and place a second call that you hang up yourself. (Exotel)
Then read these in the Railway `dev` logs for those times:

| Symptom | Grep | The line that names the cause |
|---|---|---|
| Agent misses the meaning of KB answers | `emb.` and `kb.search` | `emb.selftest`/`emb.fail` (key, model, length), `embed=timeout|unavailable` on the paraphrase |
| First call worse | `call.timeline`, `emb.request`, `kb.embed_timeout` | `first_after_idle=true` with embed timeout or low `cached_tokens` |
| Expensive options for a cheap request | `reco.` | `reco.order mode=geo`, `reco.shown ... in_band=false` |
| "No properties in Bangle" | `stt.final`, `loc.resolve` | whether the heard text or the match failed |
| Exotel 403 | `exotel.` | `call_state_before` and `body` |

**Gate:** each symptom row has a log line that explains it. If any row does not, add the missing log and repeat the call before building any fix.

---

## Phase A: Baseline

### A0 Sync with the deployed dev branch
Steps: `git fetch && git log --oneline origin/dev -3`; make your working branch contain commit f48d28b or newer (it adds scripts/eval_baseline.py, eval/report.py, eval/pricing.py).
**Verify:** `ls backend/scripts/eval_baseline.py backend/eval/report.py backend/eval/pricing.py` succeeds. Re-check every file path in this plan against the synced tree and correct any that moved.

### A1 Green test baseline
`cd backend && pytest -q && ruff check .`
**Verify:** all pass; list pre-existing failures separately (the dev commit message mentions 4 known unrelated failures in test_policies.py and test_agent_change_tracker.py in an earlier build).

### A2 Quality, speed and cost baseline
Use the repo's own runner, `scripts/eval_baseline.py` (added in dev commit f48d28b to check "a cost-cutting change against a saved baseline"). Read its docstring for the exact command and save the baseline file.
**Verify:** a saved baseline with per-case quality, latency and cost exists in the repo or CI artifacts.

### A3 Prompt token script (new file `backend/scripts/prompt_budget.py`)
Steps: build `build_system_prompt` and `build_lead_system_prompt` for a fixture host, count tokens per section with a real tokenizer, print a table, exit non-zero if a budget file is exceeded. Include a fixture with 15+ properties.
**Verify:** output matches the log numbers within 10% (about 25K for the dev host). Commit the output as docs/prompt-budget-baseline.txt.

### A4 Cache-hit report
Steps: a script that reads the `prompt tokens ... cache read input tokens` log lines (or call metrics) and prints, per call: requests, cached share, first-request cached yes/no, gap since previous request.
**Verify:** reproduces the 17 of 32 figure for the 12-04 call from the same logs.

---

## Phase B: Stop the bleeding

### B1 Replace the OpenRouter key
Steps (owner action): create a fresh key in OpenRouter, set `OPENROUTER_API_KEY` in **both** your local `backend/.env` and the Railway `dev` environment (and later `production`), redeploy. The deployed service never reads your local `.env`. Do not paste the key anywhere else.
**Verify:** logs show `GET openrouter.ai/api/v1/key` returning 200 and `/credits` returning 200; the admin health page shows OpenRouter up; run one `get_embedding("ping")` from a shell or test and see a vector back.

### B2 Read why the nightly KB audit fails
`kb_audit_failed host_id=884a35be-...` is logged every night at 20:30 UTC (since at least 12-02) for 1 of 2 hosts. The retained lines carry no exception text.
Steps: find the exception (logger.exception output or run `_scheduled_kb_audit` locally against that host).
**Verify:** root cause written in the PR. If it is embedding-related, re-run after B1 and confirm `failed_hosts: 0`.

### B3 Quiet the logs
Steps: set `LOG_LEVEL=INFO` (or the equivalent setting in config.py) on every environment that takes real calls; make sure the full system prompt and phone numbers are not logged above DEBUG.
**Verify:** a 2-minute test call produces under about 200 KB of logs; `grep -c "Generating chat from context"` returns 0 at INFO; no phone number appears in tool-argument log lines.

### B4 Decide the environment story (owner decision)
Production has no healthy deployment. Decide whether real calls should stay on `dev` or whether to repair production (the failed builds are in the build logs, `get-logs type build`).
**Verify:** a written decision; if production is repaired, a healthy deployment and a passing `/health`.

### B5 Exotel API 403 (now handled in L5)
Every call logs `POST api.exotel.com/.../Calls/<id>.json` -> 403 "Action forbidden" (code 34009) when Mira tries to hang up, and the Exotel health probe reports credentials rejected. The call still ends through the websocket, but the API hang-up and Connect routing (`resolved to MIRA, not HOST -- refusing to route`) are affected.
**Verify:** see L5; do not open a ticket with Exotel until L5's log shows the response body.

---

## Phase C: Cold start (R9)

### CS0 Cold-start drill, before fixes (after B1 and B3)
Steps: restart the service, flush the Redis embedding cache, wait 20 minutes with the warm job running, then place a call and ask three knowledge questions and one pricing question. Do it 5 times on different days. Record from logs: time from routing to first audible greeting, turn-1 TTFB and total, whether turn 1 was cached, any `kb_query_embedding_unavailable`, any failover.
**Verify:** a table of 5 rows. This is the "before"; the fixes below are ordered by what it shows.

### CS1 Warm the embedding route
Steps: in `main._ping_llm_routes`, add an embedding ping through the PROBE client regardless of `llm_provider`; record it in `llm_health` as `openrouter/embedding`; surface it in `probes.record_llm_health`.
**Verify:** logs show an OK line for the embedding route every minute; the health page lists it; a unit test with fake providers asserts it is pinged when provider is groq.

### CS2 Prime on call start, hidden behind the greeting
Steps: in `run_voice_pipeline`, after the call is accepted, spawn background tasks (never awaited by the pipeline, cancelled when the call ends, exceptions swallowed): one embedding request, and one LLM request carrying the real `messages[0]` with `max_tokens=1` to the first healthy model.
**Verify:** on a cold call, first-turn TTFB and cached-token share (A4) improve against CS0; a test proves a failing prime never affects the call.

### CS3 Do not cancel the embedding request on timeout
Steps: in `kb_retrieval._embed_query` and `semantic_search`, run `get_embedding` as a task and wait on `asyncio.shield(task)` with the existing timeout; on timeout let it finish in the background so the vector reaches the Redis cache; swallow errors in a done-callback.
**Verify:** with a fake 1.5 s embedding, the first search returns lexical-only within 1.0 s as today; afterwards the cache holds the vector and the next identical query is served from cache with `used_embedding=True`; no unhandled-task warnings.

### CS4 First-turn model failover policy
Only if CS0 shows a first-turn failover. Options: a larger first-chunk deadline for turn 1; or no timeout-based failover on turn 1 when the primary's last probe was fresh and OK (real errors still fail over).
**Verify:** with a simulated 4 s first chunk on the primary, turn 1 stays on it; with a 429/5xx, failover still happens; `test_llm_failover.py` green plus new cases.

### CS5 Explain the ~6 s startup gap
Steps: trace `lease_acquired` to pipeline start. Check whether it is the ringing tone (ringing_audio.py / `play_ringing_tone`), prompt building, or DB loads. Add timing logs per stage.
**Verify:** a stage-by-stage timing table from a real call. If it is the intentional ringing tone, document it and stop; if not, open a follow-up task with the numbers.

### CS6 Observe cold starts permanently
Steps: tag each call with `seconds_since_previous_call` and `first_after_idle` (idle over 10 min); record per call: embedding timeouts, semantic-search timeouts, failover count, model on turn 1, turn-1 cached share. Show them in the call scorecard and admin monitor.
**Verify:** the fields appear in the API for a simulated cold call; a test asserts they are populated.

### CS7 Better fallback when embeddings are down
Steps: when the embedding is unavailable, search_faq should return the top lexical candidates as "possible" instead of "none" (a spurious KB-miss plus escalation hurts more than a hedged answer). Never answer from model knowledge.
**Verify:** run `tests/kb_golden_set.py` and `scripts/tune_kb_retrieval.py` with embeddings off: recall improves; kb_grounding tests stay green.

### CS8 Acceptance drill
Repeat CS0 on the final build.
**Verify:** in 5 of 5 runs: no embedding timeout on the first question, no failover on turn 1, answer quality equal to a warm call, first-reply latency within 1 s of a warm call.

---

## Phase D: Prompt slimming (R8)

Targets (to be confirmed by A3/A4, not promises): a static core at or under ~6K tokens; phase modules of ~300-600 tokens injected only when relevant; a Lead call at or under ~8K tokens of instructions per turn, including the per-host blocks. Do not slim any rule that a shadow-mode guard (kb_grounding_guard) still depends on.

### P1 Measure exactly
Use A3 and A4 to produce a per-section token table for the dev host and for a 15-property host.
**Verify:** the table is committed; it shows the real size of portfolio, locations, persona, guest memory and state blocks.

### P2 Find out why the cache misses 47% of requests
Steps: correlate misses with the gap since the previous request, with tool calls, with turns where the state block changed, and with which model answered. Check the provider's documented cache behaviour (TTL, minimum prefix, ordering) rather than guessing.
**Verify:** a written finding with data. Acceptance for any fix: cached share on turn 2 and later rises above 90% in the A4 report, and messages[0] is byte-identical across turns (test).

### P3 Split GOLDEN_RULES into core plus modules
Steps: keep in messages[0] only what must always apply (knowledge boundary, place names, one response per turn, language/style, no invented facts, tool basics). Create modules: PRICING, BUDGET_PARSING, REFINE, CLOSING, ESCALATION, NEGOTIATION, SCOPE_ABUSE, PAYMENTS, and later WARMTH (from docs/conversational-building.md).
**Verify:** each module has a token count; A3 passes its budget; a test asserts the core text hash is stable across a call.

### P4 Inject modules through the per-turn state block
Steps: extend `state_prompt_sync` (one in-place system message after messages[0]) to add a module when ConversationState enters that phase; remove the module text from messages[0].
**Verify:** `test_state_prompt_sync.py` asserts no module text before its phase, the module appears in the first turn of its phase and stays for it, and the message count never grows and no extra keys appear on the message dict (the P0 bug described in that file's docstring).

### P5 Move enforceable logic to code (one task per row, each behind a test)
| Rule today (approx chars) | Move to | Keep in prompt |
|---|---|---|
| Natural close + guest-initiated close + closing-line match (~4.6K) | ConversationState closing state machine + existing premature_end_call_guard / end_call_reliability_guard | 3 lines, only in closing state |
| Greeting already delivered / mid-call "hello" (~0.9K) | state flag `greeting_delivered`; deterministic short reply | 1 line |
| "Loop in the host" ban (~0.9K) | escalation_phrase_guard already enforces | 1 line |
| Name-use cadence and opener rotation (part of ~3.4K warmth rule) | code picks `use_name_now` and an `avoid_openers` list, delivered in the state block | 3 lines |
| Never re-ask (~2.5K) | `ConversationState.slots` already injected each turn | 5 lines |
| Budget amount+basis (~2.3K) and vague-timeline pricing (~3.6K) | server-side normalization in `services/property/budget.py` and the tool wrappers; tool schema descriptions carry the rest | ~400-token module, only in the pricing phase |
| Scope / spam / prank / abuse (~3K) | `call_classification_service` and existing handling | 6 lines |
**Verify per row:** the guard/state test exists and passes; golden-eval cases for that behaviour do not regress (A2 comparison); the A3 token count drops by the expected amount.

### P6 Cap the per-host blocks
Steps: the Lead prompt lists every property and a locations block on every request. On the dev host this is an estimated 7-8K tokens. Cap listed properties (those matching the locations the guest named, others reachable through `recommend_properties`) and set a maximum token size per variable block.
**Verify:** a host with 15+ properties stays under the per-turn budget in A3; recommendation quality does not regress on the golden eval.

### P7 Move incident stories out of the live prompt
Steps: move the 9 "Confirmed live ..." stories to docs/documentation/prompt-incident-log.md, each linked to the test that covers it.
**Verify:** `grep -c "Confirmed live" backend/app/prompts/system_prompt.py` is 0; each removed story has a test reference.

### P8 Migrate tests that assert prompt text
`tests/test_system_prompt.py` (about 124 tests) asserts prose in the prompt. As rules move, assert behaviour (guard output or state-block content) instead.
**Verify:** no test is deleted without a replacement covering the same behaviour; a table in the PR maps old test to new test.

### P9 A/B behind an engineering flag
Steps: `prompt_profile` config (`legacy` or `slim`, internal only, not a host setting); run both through A2 and the replayed transcripts at a fixed temperature.
**Verify:** `slim` scores at least as well as `legacy` on quality, and better on cost and latency. Only then make it the default; keep `legacy` for one release as rollback.

---

## Phase E: Gates, rollout, monitoring

### E1 Budget gate in CI
**Verify:** A3 runs in CI and fails the build if a Lead call exceeds the agreed token budget.

### E2 Cold-start gate
**Verify:** CS8 passes on the final build.

### E3 Metrics
| Metric | Target direction |
|---|---|
| Input tokens per LLM request | down |
| Cached share of prompt tokens on turn 2+ | above 90% |
| First-turn TTFB after idle vs warm | within 0.3 s |
| Embedding timeouts per 100 calls | near 0 |
| LLM failovers per 100 calls | no higher than baseline |
| KB-miss rate on the first call after idle | equal to warm calls |
| Log volume per call | down by an order of magnitude after B3 |

---

## 5. Other things seen in the logs (not part of this plan)
- Exotel hang-up API 403 (now L5) and routing refusals (`resolved to MIRA, not HOST`; log them in L5's `exotel.` family and ask in the same test whether Connect is used).
- Sarvam TTS error "Text must contain at least one character from the allowed languages" when a punctuation-only trailing fragment is flushed (non-fatal, logged as warning); strip punctuation-only fragments before TTS.
- STT mishearing a city ("Bangalore" -> "Bangle"): approved as a requirement (R13) and planned in docs/conversational-building.md task S5. Logging for it is L4.
- `ResponseShapeValidatorProcessor` cut a response for `multiple_unconnected_questions` and flushed a mid-clause fragment on 12-04 (working as designed; review whether the fragment flush produced the punctuation-only TTS error above).

## Appendix: files you will touch
backend/app/main.py, backend/app/config.py, backend/app/integrations/exotel_client.py, backend/app/integrations/llm_clients.py, backend/app/services/property/retrieval/location_match.py, backend/app/services/property/retrieval/orchestrator.py, backend/app/voice/tools.py, backend/app/services/embedding_service.py, backend/app/services/property/kb_retrieval.py, backend/app/services/property/retrieval/semantic_search.py, backend/app/voice/pipeline.py, backend/app/voice/state_prompt_sync.py, backend/app/voice/conversation_state.py, backend/app/prompts/system_prompt.py, backend/app/services/call_scorecard.py, backend/app/observability/probes.py, new backend/scripts/prompt_budget.py, backend/scripts/eval_baseline.py (existing on dev), tests listed per task.

## What I did not verify
- I read only two retained calls; conclusions about cold start are provisional until CS0 and CS8.
- I did not read Railway variable values, so I do not know whether the OpenRouter key is missing, expired, or revoked; the 401 only shows it is rejected.
- The cache-hit pattern (P2) is unexplained.
- I did not read call recordings or the full golden-eval documentation.
- The local folder I read is older than the deployed dev branch.
