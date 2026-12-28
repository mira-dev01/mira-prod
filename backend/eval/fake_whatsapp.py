"""WhatsApp for eval runs: every send is written to a file and nothing leaves the machine.

Installed by scripts/run_eval_bot.py only when EVAL_MESSAGES_FILE is set (eval/run_suite.py sets it)."""

import json
import uuid

from app.config import settings
from app.integrations import twilio_client


def install(path: str) -> None:
    def record(to_phone: str, body: str) -> dict:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"to": to_phone, "body": body}) + "\n")
        return {"status": "sent", "sid": f"SM{uuid.uuid4().hex[:30]}", "twilio_status": "delivered"}

    async def send_text(to_phone, body, timeout=15.0):
        return record(to_phone, body)

    async def send_template(to_phone, content_sid, content_variables, timeout=15.0):
        return record(to_phone, f"[template {content_sid}] {json.dumps(content_variables)}")

    async def status(message_sid, timeout=10.0):
        return "delivered", None

    twilio_client.send_whatsapp_message = send_text
    twilio_client.send_whatsapp_template = send_template
    twilio_client.fetch_message_status = status
    settings.twilio_enabled = True
