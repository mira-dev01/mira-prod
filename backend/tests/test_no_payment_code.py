"""Guard (C§8.2: Mira never takes payment): the removed payment and tenant code must not come back."""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BANNED = re.compile(r"razorpay|stripe|spacez|payment_link", re.IGNORECASE)
# Keeps redacting the old billing column from database error logs until the column goes with the 1.8 baseline.
EXEMPT = {"backend/app/observability/db_deadlock.py"}


def test_no_payment_or_tenant_words_in_app_code():
    hits = []
    for root in ("backend/app", "frontend/src"):
        for path in sorted((REPO / root).rglob("*")):
            if path.suffix not in {".py", ".ts", ".tsx", ".js", ".jsx", ".json", ".css"}:
                continue
            name = path.relative_to(REPO).as_posix()
            if name in EXEMPT:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if BANNED.search(line):
                    hits.append(f"{name}:{number}: {line.strip()[:120]}")
    assert not hits, "\n".join(hits)
