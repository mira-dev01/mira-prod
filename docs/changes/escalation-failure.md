# Escalation ticket failure: fallback, alerts and tracking

Date: 2026-12-28 · Branch: `mira-sales` · Owner request (not a queue row)

```
CHANGE               When an escalation ticket cannot be saved, the guest hears so, a person is still told, developers are emailed and the call is flagged.
WHERE                services/escalation_failure.py (new); tool_handlers, voice/tools, escalation_phrase_guard, pipeline, call_scorecard,
                     call_quality_event, conversation_state, config (SALES_TEAM_WHATSAPP), account_profiles prompt line
NOT DONE ON PURPOSE  Other ticket kinds (promise, WhatsApp/photo follow-up, missed call, knowledge gap); retries on the normal
                     (successful) host message; a scripted scenario in eval/; a WhatsApp template for this message
WHY THIS WAY         Owner's order: sales team WhatsApp, host WhatsApp, automated message (email: there is no SMS sender).
PROOF                tests/test_escalation_failure.py; full suite 4315 passed, 2 failed (held for 1.5b); ruff clean. No live or staging call.
WATCH                Free-text WhatsApp fails outside the 24h window (the chain then moves on). The message does not say a ticket
                     exists, because it failed. "Delivered" means WhatsApp had not reported failure after the delivery check.
```

Settings: `SALES_TEAM_WHATSAPP` (new, empty = step skipped), `ALERT_EMAILS` (already both developers), Resend and Twilio.
