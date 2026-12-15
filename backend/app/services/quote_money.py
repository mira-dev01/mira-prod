"""The sums behind a quote, done in code -- the model never adds, rounds or splits a number.

A host with `advance_payment_percent` on file takes that share of the stay total up front; the rest is the
balance. Both are rupee amounts worked out here and handed to the agent (and recorded on the stored quote), so
the only advance or balance ever spoken is one a tool returned.
"""

from decimal import ROUND_CEILING, Decimal


def advance_and_balance(total: float, advance_percent: float | None) -> tuple[int | None, int | None]:
    """(advance, balance) in whole rupees for this total, or (None, None) when the host has no advance on file.

    The advance is rounded UP to a whole rupee (the host is never short-changed), the balance is the remainder,
    so advance + balance always equals the total."""
    if not advance_percent or advance_percent <= 0 or not total or total <= 0:
        return None, None
    whole_total = int(Decimal(str(total)).quantize(Decimal("1"), rounding=ROUND_CEILING))
    advance = int(
        (Decimal(whole_total) * Decimal(str(advance_percent)) / Decimal(100)).quantize(
            Decimal("1"), rounding=ROUND_CEILING
        )
    )
    advance = min(advance, whole_total)
    return advance, whole_total - advance


def advance_sentence(advance: int | float | None, balance: int | float | None) -> str:
    """The one sentence that states the advance and balance, or "" when the host defines none."""
    if advance is None or balance is None:
        return ""
    return f"The advance is ₹{advance:,.0f} and the balance is ₹{balance:,.0f}."
