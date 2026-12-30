"""Which of a portfolio's two numbers a lead reaches: the owner's, the sales team's, or both.

One client = one portfolio = one `User`, with at most two numbers: the owner's (`User.phone`, or the property's group
number when the host uses a number per group) and the sales team's (`notification_preferences.sales_phone`). The lead's
temperature tier decides who is told (`notification_preferences.lead_routing`). Default: hot and very hot leads go to
the owner AND the sales team, everything else to the sales team. This is the single place that decides it, so a live
transfer and an alert can never disagree.

A `Route` has two parts:
  * `phones`: everyone to ALERT (one entry per distinct number, owner first);
  * `phone`: the one number a LIVE TRANSFER dials. A call can only be connected to one person, so when both are
    wanted the owner is dialled and the sales team is alerted at the same moment.

Fallbacks: a number that is not set is skipped; if the wanted number is missing, the other one is used (a lead must
always reach somebody); if neither is set there is no destination (None) and the caller falls back to a plain
escalation. Both numbers belong to the same host, so nothing here can reach another portfolio.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.models.property import Property
from app.models.user import User
from app.services import notification_preferences_service as prefs_service


@dataclass(frozen=True)
class Route:
    target: Literal["owner", "sales", "both"] | None  # who actually gets it; None = no number is set at all
    phone: str | None  # the number a live transfer dials
    phones: tuple[str, ...]  # every number to alert
    wanted: Literal["owner", "sales", "both"]  # what the host's rule asked for
    fell_back: bool  # a wanted number was not set, so the other one was used


def route_for_lead(host: User, property_: Property | None, temperature: str | None) -> Route:
    prefs = prefs_service.get(host)
    wanted = getattr(prefs.lead_routing, prefs_service.lead_bucket(temperature))
    owner = prefs_service.host_transfer_phone(host, property_)
    sales = (prefs.sales_phone or "").strip() or None
    if wanted == "both":
        chosen = [("owner", owner), ("sales", sales)]
    else:
        chosen = [(wanted, owner if wanted == "owner" else sales)]
    have = [(who, number) for who, number in chosen if number]
    fell_back = len(have) < len(chosen)
    if not have:  # the wanted number(s) are missing: use the other one
        other = "sales" if wanted == "owner" else "owner"
        number = sales if other == "sales" else owner
        have = [(other, number)] if number else []
    phones = tuple(dict.fromkeys(number for _, number in have))  # one alert per distinct number
    target = None if not have else ("both" if len(have) == 2 and len(phones) == 2 else have[0][0])
    return Route(target, phones[0] if phones else None, phones, wanted, fell_back)


def route_emergency(host: User, property_: Property | None) -> Route:
    """An emergency reaches the owner and the sales team whatever the lead's tier; a transfer dials the owner."""
    owner = prefs_service.host_transfer_phone(host, property_)
    sales = (prefs_service.get(host).sales_phone or "").strip() or None
    phones = tuple(dict.fromkeys(number for number in (owner, sales) if number))
    target = "both" if len(phones) == 2 else ("owner" if owner else "sales" if sales else None)
    return Route(target, phones[0] if phones else None, phones, "both", not (owner and sales))
