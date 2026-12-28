"""What each Overview number means, how it is calculated and where it comes
from -- the text behind the hover info on every Overview card.

GET /analytics/overview returns this alongside the numbers, so the card and its
explanation come from one response and cannot drift apart.
Keep each `formula` in step with the function in analytics_service.py that
computes the number.

window:
  "period" -- follows the date range picked in the header.
  "now"    -- current state; the date range does not change it.
"""

from dataclasses import asdict, dataclass
from typing import Literal

Window = Literal["period", "now"]


@dataclass(frozen=True)
class OverviewMetricInfo:
    id: str
    label: str
    definition: str
    formula: str
    source: str
    window: Window


OVERVIEW_METRIC_INFO: tuple[OverviewMetricInfo, ...] = (
    OverviewMetricInfo(
        "revenue",
        'Revenue',
        'Confirmed booking revenue earned in this period.',
        'Σ confirmed final price × (nights in this period ÷ stay length), for stays overlapping the period.',
        "Bookings (confirmed final price)",
        "period",
    ),
    OverviewMetricInfo(
        "upcoming_revenue",
        'Upcoming revenue',
        "Revenue from confirmed stays that haven't finished yet.",
        'Σ confirmed final price of reservations checking out after today.',
        "Bookings (confirmed final price)",
        "now",
    ),
    OverviewMetricInfo(
        "booked_value",
        "Booked value",
        "What the reservations made in this period are worth, whenever the guests stay.",
        "Sum of the confirmed final price of confirmed reservations created in the period (full stay price). "
        "Reservations without a confirmed price are not counted. Revenue, by contrast, only counts nights that fall "
        "inside the period.",
        "Bookings (confirmed final price)",
        "period",
    ),
    OverviewMetricInfo(
        "occupancy",
        'Occupancy',
        'Share of available nights that were booked.',
        'Booked nights ÷ available nights. Available nights = properties × days in range − blocked nights.',
        "Bookings and blocked dates on your property calendars",
        "period",
    ),
    OverviewMetricInfo(
        "adr",
        'ADR',
        'Average daily rate: what a booked night earned.',
        'Revenue ÷ booked nights with a confirmed price.',
        "Bookings (confirmed final price)",
        "period",
    ),
    OverviewMetricInfo(
        "leads",
        "Leads",
        "Guests Mira captured as leads in this period.",
        "Leads created in the period. Open = still open or contacted. Hot = hot or very hot. "
        "Browser test calls are left out unless you include them.",
        "Leads",
        "period",
    ),
    OverviewMetricInfo(
        "open_actions",
        "Open actions",
        "Things you still have to do after a call: escalations, transfers, follow-ups and payments.",
        "Count of tickets with status open, right now. Escalations are the tickets raised by an escalation.",
        "Tickets",
        "now",
    ),
    OverviewMetricInfo(
        "resolution_rate",
        "Resolution rate",
        "Share of finished conversations that left nothing open for you.",
        "Resolved conversations ÷ finished conversations. A conversation is resolved when every ticket it raised "
        "is done or dismissed, every question Mira couldn't answer on it has since been answered, and any "
        "escalation has a closed ticket. Conversations still in progress are not counted.",
        "Call sessions, tickets and unanswered questions",
        "period",
    ),
    OverviewMetricInfo(
        "booking_funnel",
        'Booking funnel',
        'How Mira conversations progress to bookings.',
        'Conversations at each of six stages, from first call to confirmed booking; each shows its share of the previous stage.',
        "Mira conversations, leads and confirmed bookings",
        "period",
    ),
    OverviewMetricInfo(
        "recent_calls",
        "Recent call activity",
        "The latest calls in this period.",
        "The 5 most recent calls by start time, each tagged Incoming, Outgoing, Missed or Failed. Open the Calls tab for the summary, transcript and details.",
        "Call sessions",
        "period",
    ),
    OverviewMetricInfo(
        "needs_attention",
        "Tickets raised",
        "Work waiting on you.",
        "Open tickets, plus bookings waiting for you to confirm a price or a Mira match.",
        "Tickets and bookings",
        "now",
    ),
    OverviewMetricInfo(
        "unanswered_questions",
        "Questions Mira couldn't answer",
        "Guest questions Mira had no verified answer for.",
        "Pending unanswered questions, grouped when the text is identical. Answering one adds it to your FAQ.",
        "Unanswered questions",
        "now",
    ),
)

OVERVIEW_METRIC_INFO_BY_ID: dict[str, OverviewMetricInfo] = {m.id: m for m in OVERVIEW_METRIC_INFO}


def as_payload() -> dict[str, dict]:
    """{metric id: {label, definition, formula, source, window}} for the response."""
    return {m.id: {k: v for k, v in asdict(m).items() if k != "id"} for m in OVERVIEW_METRIC_INFO}
