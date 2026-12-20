"""CallContext profile selection and lead routing between the owner's and the sales team's number. Pure logic."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.schemas.notification_preferences import NotificationPreferencesUpdate
from app.services import call_context as cc
from app.services.lead_routing import route_for_lead

OWNER, SALES = "+919800000001", "+919800000002"


def _host(owner=OWNER, **prefs):
    return SimpleNamespace(id=uuid4(), phone=owner, notification_preferences=prefs)


# -- which call type, which profile ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phase, open_inquiry, expected",
    [
        (None, False, "new_inquiry"),
        (None, True, "returning_inquiry"),
        ("in_stay", False, "in_stay"),
        ("in_stay", True, "in_stay"),  # a guest staying with us is not a new enquiry, whatever else is open
        ("upcoming", True, "pre_arrival"),
        ("completed", False, "post_stay"),
    ],
)
def test_call_type_follows_the_callers_booking_then_their_inquiry(phase, open_inquiry, expected):
    assert cc.classify_call(phase, open_inquiry) == expected


def test_in_stay_calls_get_the_in_stay_profile_only_when_the_service_is_on():
    assert cc.select_profile("in_stay", frozenset({"in_stay"})) == "in_stay"
    assert cc.select_profile("in_stay", frozenset()) == "sales"


@pytest.mark.parametrize("call_type", ["new_inquiry", "returning_inquiry", "pre_arrival", "post_stay"])
def test_every_other_call_type_is_a_sales_call_until_its_service_exists(call_type):
    assert cc.select_profile(call_type, frozenset({"in_stay"})) == "sales"


def test_the_context_cannot_change_mid_call():
    ctx = cc.CallContext(uuid4(), None, "9876543210", "new_inquiry", "sales", frozenset())
    with pytest.raises(Exception):
        ctx.profile = "in_stay"  # frozen


# -- routing ----------------------------------------------------------------------------------------------------------


def test_default_rule_sends_hot_leads_to_the_owner_and_the_rest_to_sales():
    host = _host(sales_phone=SALES)
    assert route_for_lead(host, None, "very_hot").phone == OWNER
    assert route_for_lead(host, None, "hot").target == "owner"
    for temperature in ("warm", "cold", None):
        route = route_for_lead(host, None, temperature)
        assert route.target == "sales" and route.phone == SALES and not route.fell_back


def test_no_sales_number_means_everything_goes_to_the_owner_as_before():
    route = route_for_lead(_host(), None, "cold")
    assert route.target == "owner" and route.phone == OWNER and route.fell_back and route.wanted == "sales"


def test_no_owner_number_falls_back_to_sales_so_a_lead_still_reaches_somebody():
    route = route_for_lead(_host(owner=None, sales_phone=SALES), None, "hot")
    assert route.target == "sales" and route.phone == SALES and route.fell_back


def test_no_numbers_at_all_has_no_destination():
    route = route_for_lead(_host(owner=None), None, "hot")
    assert route.target is None and route.phone is None


def test_the_rule_is_configurable_per_portfolio():
    host = _host(sales_phone=SALES, lead_routing={"hot": "sales", "warm": "owner"})
    assert route_for_lead(host, None, "hot").phone == SALES
    assert route_for_lead(host, None, "warm").phone == OWNER
    assert route_for_lead(host, None, "cold").phone == SALES  # untouched tiers keep the default


def test_a_property_group_number_is_still_the_owner_side_in_per_property_mode():
    host = _host(sales_phone=SALES, transfer_number_mode="per_property")
    group = SimpleNamespace(host_transfer_phone="+919800000009")
    assert route_for_lead(host, group, "hot").phone == "+919800000009"
    assert route_for_lead(host, group, "cold").phone == SALES


def test_a_malformed_stored_document_does_not_break_routing():
    route = route_for_lead(_host(lead_routing={"hot": "nobody"}), None, "hot")
    assert route.phone == OWNER  # defaults, owner number


def test_the_sales_number_is_validated_when_saved():
    assert NotificationPreferencesUpdate(sales_phone=" +91 98765 43210 ").sales_phone == "+91 98765 43210"
    assert NotificationPreferencesUpdate(sales_phone="  ").sales_phone is None
    with pytest.raises(ValidationError):
        NotificationPreferencesUpdate(sales_phone="call me")
