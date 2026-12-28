import uuid

from app.models.call_session import CallSession
from app.models.lead import Lead
from app.models.user import User
from tests.conftest import auth_headers_for


def _tagged_call_session(user_id, tags):
    return CallSession(
        user_id=user_id,
        status="completed",
        ai_summary={
            "objection_tags": tags,
            "conversation_summary": "x",
            "outcome": {"status": "x", "reason": "x"},
            "booking_snapshot": {},
        },
    )


async def test_objection_insights_empty_for_host_with_no_tagged_calls(client, auth_headers):
    resp = await client.get("/api/v1/analytics/objection-insights", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["by_tag"] == []
    assert body["baseline"] == {
        "total_calls": 0,
        "resolved_count": 0,
        "unresolved_count": 0,
        "conversion_rate": None,
    }


async def test_objection_insights_conversion_rate_and_multi_tag_handling(
    client, auth_headers, test_user, db_session
):
    # A call carrying two tags must count toward BOTH tags' numerator and
    # denominator (Implementation 2's review flagged this ambiguity
    # explicitly) -- not partitioned into one exclusive bucket.
    lost_price = _tagged_call_session(test_user.id, ["PRICE_TOO_HIGH"])
    won_price = _tagged_call_session(test_user.id, ["PRICE_TOO_HIGH"])
    lost_dates = _tagged_call_session(test_user.id, ["DATES_UNAVAILABLE"])
    won_both = _tagged_call_session(test_user.id, ["PRICE_TOO_HIGH", "DATES_UNAVAILABLE"])
    smooth = _tagged_call_session(test_user.id, ["NO_OBJECTION"])
    untagged = CallSession(user_id=test_user.id, status="completed")  # ai_summary=None

    db_session.add_all([lost_price, won_price, lost_dates, won_both, smooth, untagged])
    await db_session.commit()

    for cs in (won_price, won_both, smooth):
        lead = Lead(user_id=test_user.id, call_session_id=cs.id, status="booked")
        db_session.add(lead)
        await db_session.flush()
        cs.lead_id = lead.id
    await db_session.commit()

    resp = await client.get("/api/v1/analytics/objection-insights", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()

    by_tag = {row["tag"]: row for row in body["by_tag"]}
    assert by_tag["PRICE_TOO_HIGH"] == {
        "tag": "PRICE_TOO_HIGH",
        "total_calls": 3,
        "resolved_count": 2,
        "unresolved_count": 1,
        "conversion_rate": round(2 / 3, 3),
    }
    assert by_tag["DATES_UNAVAILABLE"] == {
        "tag": "DATES_UNAVAILABLE",
        "total_calls": 2,
        "resolved_count": 1,
        "unresolved_count": 1,
        "conversion_rate": 0.5,
    }
    # NO_OBJECTION is not an objection -- must not appear in by_tag.
    assert "NO_OBJECTION" not in by_tag

    # baseline covers every call with an ai_summary (5), excluding the
    # untagged call with ai_summary=None entirely.
    assert body["baseline"] == {
        "total_calls": 5,
        "resolved_count": 3,
        "unresolved_count": 2,
        "conversion_rate": 0.6,
    }


async def test_objection_insights_scoped_to_authenticated_host(client, test_user, db_session):
    other_user = User(
        email=f"host-{uuid.uuid4().hex[:8]}@example.com",
        clerk_user_id=f"user_{uuid.uuid4().hex[:16]}",
        name="Other Host",
    )
    db_session.add(other_user)
    await db_session.commit()
    await db_session.refresh(other_user)

    db_session.add(_tagged_call_session(test_user.id, ["PRICE_TOO_HIGH"]))
    await db_session.commit()

    own_resp = await client.get("/api/v1/analytics/objection-insights", headers=auth_headers_for(test_user))
    other_resp = await client.get("/api/v1/analytics/objection-insights", headers=auth_headers_for(other_user))

    assert own_resp.json()["by_tag"] != []
    assert other_resp.json()["by_tag"] == []
    assert other_resp.json()["baseline"]["total_calls"] == 0
