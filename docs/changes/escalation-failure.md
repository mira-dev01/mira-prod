# Escalation ticket failure: fallback, alerts and tracking

Date: 2026-12-28 · Branch: `mira-sales` · Owner request (not a queue row)

```
CHANGE               When an escalation ticket cannot be saved, the guest hears so, a person is still told, developers are emailed and the call is flagged.
WHERE                services/escalation_failure.py (new); tool_handlers, voice/tools, escalation_phrase_guard, pipeline, call_scorecard,
                     call_quality_event, conversation_state, account_profiles prompt line; Settings > Host transfer number card (sales number)
NOT DONE ON PURPOSE  Other ticket kinds (promise, WhatsApp/photo follow-up, missed call, knowledge gap); retries on the normal
                     (successful) host message; a scripted scenario in eval/; wiring lead_routing (unused) into transfers
WHY THIS WAY         Owner's order: sales team WhatsApp, host WhatsApp, automated message (email: there is no SMS sender).
PROOF                tests/test_escalation_failure.py; full suite 4319 passed, 2 failed (held for 1.5b); ruff clean; tsc and next build pass; lint unchanged. No live or staging call.
WATCH                Uses the mira_escalation template, free text only if refused. The message does not say a ticket
                     exists, because it failed. "Delivered" means WhatsApp had not reported failure after the delivery check.
```

Sales number: the host's Settings page (`notification_preferences.sales_phone`). Developer emails: `ALERT_EMAILS`.
