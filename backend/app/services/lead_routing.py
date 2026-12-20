"""Which of a portfolio's two numbers a lead reaches: the owner's or the sales team's.

One client = one portfolio = one `User`, with at most two numbers: the owner's (`User.phone`, or the property's group
number when the host uses a number per group) and the sales team's (`notification_preferences.sales_phone`). The lead's
temperature tier decides which one (`notification_preferences.lead_routing`, default: hot to the owner, the rest to
sales). This is the single place that decides it, so a live transfer and an alert can never disagree.

Rules, in order:
  * the tier's chosen number is used when the host has set it;
  * if it is not set, the other number is used (a lead must always reach somebody);
  * if neither is set there is no destination (None) and the caller falls back to a plain escalation.

Both numbers belong to the same host, so nothing here can send a lead to another portfolio.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.models.property import Property
from app.models.user import User
from app.services import notification_preferences_service as prefs_service


@dataclass(frozen=True)
class Route:
    target: Literal["owner", "sales"] | None  # who actually gets it; None = no number is set at all
    phone: str | None
    wanted: Literal["owner", "sales"]  # what the host's rule asked for
    fell_back: bool  # the wanted number was not set, so the other one was used


def route_for_lead(host: User, property_: Property | None, temperature: str | None) -> Route:
    prefs = prefs_service.get(host)
    bucket = prefs_service.lead_bucket(temperature)
    wanted = getattr(prefs.lead_routing, bucket)
    owner = prefs_service.host_transfer_phone(host, property_)
    sales = (prefs.sales_phone or "").strip() or None
    numbers = {"owner": owner, "sales": sales}
    other = "sales" if wanted == "owner" else "owner"
    if numbers[wanted]:
        return Route(wanted, numbers[wanted], wanted, False)
    if numbers[other]:
        return Route(other, numbers[other], wanted, True)
    return Route(None, None, wanted, False)
