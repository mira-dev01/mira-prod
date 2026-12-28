"""The Mira Lead Agent as the pipecat eval harness drives it.

    python eval/run_suite.py --tier smoke         # spawns this once per scenario
    python scripts/run_eval_bot.py -t eval --port 7900   # by hand, then `pipecat eval run ... --bot-url ws://localhost:7900`

Same prompt builders, LLM service, tool wrappers and guard chain as a live call
(app/voice/pipeline.py's `run_lead_pipeline_on_transport`); only the transport, the
absent STT/TTS and the skipped post-call steps differ (app/voice/eval_mode.py).

It talks to an EVAL database, never a real host's: `DATABASE_URL` defaults to the
local `mira_eval`, and the bot refuses to start against a database whose name does
not contain "eval" or "test". The seeded host is `eval/seed.py`.

Text-mode scenarios send `send-text`, which the RTVI processor appends to the LLM
context directly. So they exercise the prompt, the tools, the state sync and the
output guards, but NOT the speech-to-text transcript path (low-confidence guard,
language sync): those are covered by unit tests, and by audio-mode scenarios once
this suite grows them.
"""

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

# Before anything imports app.config: the .env in backend/ holds real credentials and a
# production ENVIRONMENT, and an eval must not pick up either its database or its mode.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://mira:mira@localhost:5432/mira_eval")
os.environ.setdefault("ENVIRONMENT", "development")
# Nothing in an eval may reach real guests or paid telephony.
os.environ.setdefault("TWILIO_ENABLED", "false")

from loguru import logger  # noqa: E402
from pipecat.runner.types import RunnerArguments  # noqa: E402
from pipecat.runner.utils import create_transport  # noqa: E402
from pipecat.evals.transport import EvalTransportParams  # noqa: E402

from app.config import settings  # noqa: E402
from app.voice.eval_mode import assert_safe_eval_database  # noqa: E402

def _report_only_final_reply_text() -> None:
    """Make the harness see the reply the guest would hear, once.

    The pipecat RTVI observer reports every text frame at the first processor that pushes it, and the guard chain
    (app/voice/kb_grounding_guard.py and others) builds NEW text frames, so each chunk of a reply was reported twice
    or more (seen 2026-11-30: "TakeTake your time your time.."), and a judge reading that fails a good reply. The last
    guard before speech is the one whose output reaches TTS, so only its text frames (and the end-of-reply marker
    that follows them) are reported. Everything else the
    observer reports (function calls, interruptions, response start and stop) is unchanged. This runs only in the eval
    entrypoint, never on a live call."""
    from pipecat.frames.frames import LLMFullResponseEndFrame, LLMTextFrame
    from pipecat.processors.frameworks.rtvi.observer import RTVIObserver

    original = RTVIObserver.on_push_frame

    async def on_push_frame(self, data):
        # The end-of-reply marker moves with the text: the observer would otherwise report "reply finished" at the
        # first hop, before the guards have released the sentences they were holding, and the harness would close
        # the reply with the text still on its way.
        if isinstance(data.frame, (LLMTextFrame, LLMFullResponseEndFrame)) and (
            type(data.source).__name__ != "EndCallReliabilityGuardProcessor"
        ):
            return
        await original(self, data)

    RTVIObserver.on_push_frame = on_push_frame


def _tolerate_a_slow_connection() -> None:
    """Give the eval's model client a longer connect and read allowance than a live call has.

    The live client allows 3 s to connect to Groq, which is right on Railway and wrong from a laptop on Wi-Fi: 9 of 35
    baseline runs on 2026-11-30 died on `ConnectTimeout` before the model saw the prompt, and counted as the agent
    failing. This changes only the eval entrypoint's client, never a live call."""
    import httpx

    from app.voice import pipeline

    original = pipeline._FallbackGroqLLMService.create_client

    def create_client(self, *args, **kwargs):
        client = original(self, *args, **kwargs)
        client.timeout = httpx.Timeout(60.0, connect=20.0)
        return client

    pipeline._FallbackGroqLLMService.create_client = create_client


_report_only_final_reply_text()

transport_params = {
    # Text mode: no audio in or out. An audio-mode scenario turns the virtual mic on per connection.
    "eval": lambda: EvalTransportParams(audio_in_enabled=True, audio_out_enabled=True),
}


async def bot(runner_args: RunnerArguments):
    assert_safe_eval_database(settings.database_url)

    from eval import fake_whatsapp
    from eval.seed import ensure_eval_host
    from app.voice.pipeline import run_lead_pipeline_on_transport

    _tolerate_a_slow_connection()
    if messages_file := os.environ.get("EVAL_MESSAGES_FILE"):
        fake_whatsapp.install(messages_file)

    host = await ensure_eval_host()
    transport = await create_transport(runner_args, transport_params)
    logger.info("eval_bot_ready host={}", host.email)
    await run_lead_pipeline_on_transport(transport, host, eval_mode=True)


if __name__ == "__main__":
    from pipecat.runner.run import main

    main()
