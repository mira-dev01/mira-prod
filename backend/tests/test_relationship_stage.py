"""F1 (docs/conversational-building.md): the relationship stage, table-driven. Pure function, no database."""

from datetime import date, timedelta

import pytest

from app.models.guest_profile import GuestProfile
from app.services.call_service import BROWSER_TEST_CALLER_NUMBER
from app.services.guest_booking_service import BookingMatch, CompletedStays
from app.services.relationship_service import Relationship, Stage, build_relationship, relationship_stage

TODAY = date(2026, 12, 9)


def _guest(**overrides) -> GuestProfile:
    defaults = dict(phone="+919999999999", name="Priya", call_count=0)
    defaults.update(overrides)
    return GuestProfile(**defaults)


def _booking(check_in_offset, check_out_offset, name="Sea View Villa") -> BookingMatch:
    return BookingMatch(
        property_name=name,
        check_in=TODAY + timedelta(days=check_in_offset) if check_in_offset is not None else None,
        check_out=TODAY + timedelta(days=check_out_offset) if check_out_offset is not None else None,
        guest_name="Priya",
        matched_by="phone",
    )


def _ago(days):
    return TODAY - timedelta(days=days)


CASES = [
    # (id, guest, completed_stays, active_booking, last_check_out, expected)
    ("no guest at all", None, 0, None, None, Stage.NEW),
    ("brand-new profile, no name", _guest(name=None), 0, None, None, Stage.NEW),
    ("named but never called", _guest(), 0, None, None, Stage.KNOWN),
    ("called before, no stay", _guest(call_count=2, last_outcome="cold"), 0, None, None, Stage.KNOWN),
    ("called before, no outcome", _guest(call_count=1), 0, None, None, Stage.KNOWN),
    ("enquired hot, never booked", _guest(call_count=1, last_outcome="hot"), 0, None, None, Stage.LAPSED_LEAD),
    ("enquired warm, never booked", _guest(call_count=3, last_outcome="Warm"), 0, None, None, Stage.LAPSED_LEAD),
    ("one completed stay, long ago", _guest(call_count=2), 1, None, _ago(200), Stage.RETURNING),
    ("two completed stays, long ago", _guest(call_count=4), 2, None, _ago(200), Stage.LOYAL),
    ("five completed stays", _guest(call_count=9), 5, None, _ago(90), Stage.LOYAL),
    ("booking coming up", _guest(call_count=1), 0, _booking(5, 8), None, Stage.UPCOMING),
    ("booking with no dates yet", _guest(call_count=1), 0, _booking(None, None), None, Stage.UPCOMING),
    ("check-in is today", _guest(call_count=1), 0, _booking(0, 3), None, Stage.IN_STAY),
    ("mid-stay", _guest(call_count=1), 0, _booking(-1, 2), None, Stage.IN_STAY),
    ("checks out today (still in the stay)", _guest(call_count=1), 0, _booking(-3, 0), None, Stage.IN_STAY),
    # boundaries
    ("checked out yesterday", _guest(call_count=2), 1, None, _ago(1), Stage.POST_STAY),
    ("post-stay day 14 is still post-stay", _guest(call_count=2), 1, None, _ago(14), Stage.POST_STAY),
    ("post-stay day 15 is returning", _guest(call_count=2), 1, None, _ago(15), Stage.RETURNING),
    ("one vs two stays: one", _guest(call_count=2), 1, None, _ago(60), Stage.RETURNING),
    ("one vs two stays: two", _guest(call_count=2), 2, None, _ago(60), Stage.LOYAL),
    # precedence conflicts
    ("loyal guest with a booking coming up is UPCOMING", _guest(call_count=6), 3, _booking(10, 12), _ago(60), Stage.UPCOMING),
    ("loyal guest mid-stay is IN_STAY", _guest(call_count=6), 3, _booking(-1, 1), _ago(60), Stage.IN_STAY),
    ("loyal guest just checked out of another stay is POST_STAY", _guest(call_count=6), 3, None, _ago(3), Stage.POST_STAY),
    ("a lapsed lead who has stayed is not LAPSED_LEAD", _guest(call_count=3, last_outcome="hot"), 1, None, _ago(100), Stage.RETURNING),
    ("a first-time caller who already holds a booking", _guest(call_count=0, name=None), 0, _booking(4, 6), None, Stage.UPCOMING),
    ("post-stay beats a lapsed lead", _guest(call_count=3, last_outcome="hot"), 1, None, _ago(5), Stage.POST_STAY),
]


@pytest.mark.parametrize("label,guest,stays,booking,last_out,expected", CASES, ids=[c[0] for c in CASES])
def test_relationship_stage(label, guest, stays, booking, last_out, expected):
    assert relationship_stage(guest, stays, booking, last_out, TODAY) is expected


def test_the_browser_test_placeholder_is_always_new_whatever_it_has_accumulated():
    placeholder = _guest(phone=BROWSER_TEST_CALLER_NUMBER, name="Browser test guest", call_count=40, last_outcome="hot")
    assert relationship_stage(placeholder, 5, _booking(2, 4), _ago(2), TODAY) is Stage.NEW
    assert build_relationship(placeholder, CompletedStays(count=5), _booking(2, 4), TODAY) == Relationship()


def test_build_relationship_carries_the_property_the_stage_is_about():
    guest = _guest(call_count=2)
    upcoming = build_relationship(guest, CompletedStays(), _booking(5, 8, name="Sea View Villa"), TODAY)
    assert (upcoming.stage, upcoming.property_name, upcoming.name) == (Stage.UPCOMING, "Sea View Villa", "Priya")

    post = build_relationship(
        guest, CompletedStays(count=1, last_check_out=_ago(4), last_property_name="Pine Cottage"), None, TODAY
    )
    assert (post.stage, post.property_name, post.completed_stays) == (Stage.POST_STAY, "Pine Cottage", 1)

    loyal = build_relationship(guest, CompletedStays(count=3, last_check_out=_ago(90), last_property_name="X"), None, TODAY)
    assert (loyal.stage, loyal.property_name) == (Stage.LOYAL, None)  # a callback to a property is for the stage that needs it


# --- loyalty: from the second COMPLETED stay, and never before -----------------------------------------------


def _loyal(stays: int, booking=None, last_out=None) -> bool:
    guest = _guest(call_count=3)
    stays_info = CompletedStays(count=stays, last_check_out=last_out, last_property_name="Pine Cottage")
    return build_relationship(guest, stays_info, booking, TODAY).loyal


def test_loyal_only_from_the_second_completed_stay():
    assert [_loyal(n, last_out=_ago(60) if n else None) for n in (0, 1, 2, 3)] == [False, False, True, True]


def test_a_second_stay_that_is_only_booked_or_in_progress_does_not_make_a_guest_loyal():
    # One completed stay plus a second one coming up, or happening right now: not loyal yet.
    assert _loyal(1, booking=_booking(10, 12), last_out=_ago(60)) is False
    assert _loyal(1, booking=_booking(-1, 2), last_out=_ago(60)) is False


def test_the_day_after_the_second_stay_ends_the_guest_is_loyal_and_in_post_stay():
    guest = _guest(call_count=3)
    relationship = build_relationship(
        guest, CompletedStays(count=2, last_check_out=_ago(1), last_property_name="Pine Cottage"), None, TODAY
    )
    assert (relationship.stage, relationship.loyal) == (Stage.POST_STAY, True)  # asked about the stay AND loyal


def test_the_second_stay_ending_today_is_not_complete_yet():
    guest = _guest(call_count=3)
    booking = _booking(-2, 0)  # checks out today: still in the stay
    relationship = build_relationship(guest, CompletedStays(count=1, last_check_out=_ago(60)), booking, TODAY)
    assert (relationship.stage, relationship.loyal) == (Stage.IN_STAY, False)


def test_loyal_holds_in_every_stage_once_two_stays_are_done():
    guest = _guest(call_count=6)
    two = CompletedStays(count=2, last_check_out=_ago(90))
    for booking, expected in ((None, Stage.LOYAL), (_booking(10, 12), Stage.UPCOMING), (_booking(-1, 1), Stage.IN_STAY)):
        relationship = build_relationship(guest, two, booking, TODAY)
        assert (relationship.stage, relationship.loyal) == (expected, True)


def test_a_new_caller_or_the_browser_placeholder_is_never_loyal():
    placeholder = _guest(phone=BROWSER_TEST_CALLER_NUMBER, call_count=40)
    assert build_relationship(placeholder, CompletedStays(count=9, last_check_out=_ago(5)), None, TODAY).loyal is False
    assert build_relationship(None, CompletedStays(count=9), None, TODAY).loyal is False
