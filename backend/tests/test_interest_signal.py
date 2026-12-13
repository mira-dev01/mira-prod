"""S4 (R12): a non-committal guest after the options is recognised -- never pushed -- and offered the
pictures and prices on WhatsApp, once. Phrase set: English, Hinglish, Hindi; positives AND negatives."""

import pytest

from app.voice import interest_signal
from app.voice.conversation_state import ConversationState

LOW = [
    "Hmm, chalo dekhte hain", "dekhte hain", "I'll think about it", "let me think", "I will let you know",
    "baad mein batata hoon", "baad me batati hu", "sochna padega", "soch ke batata hoon", "abhi nahi",
    "just looking for now", "maybe later", "let me check with my family", "ghar pe puch ke batata hoon",
    "देखते हैं", "चलो देखते हैं", "बाद में बताता हूँ", "सोचना पड़ेगा", "अभी नहीं",
]
ACK = ["hmm", "okay", "OK.", "hmm okay", "achha", "theek hai", "haan ji", "fine", "ठीक है", "हम्म", "अच्छा"]
HIGH = [
    "Kitne ka hoga for two nights?", "what is the price", "is it available this weekend", "does it have a pool",
    "okay but what about the dates", "can you send me the photos", "I want to book it", "how far is the beach",
    "kya wifi hai", "pool hai kya", "कितने का होगा", "बुक करना है", "which one is cheaper",
    "hmm, how much for 3 nights", "dekhte hain, but kitna hai",
]
NEUTRAL = ["", "   ", "my name is Rohan", "we are coming from Pune"]


@pytest.mark.parametrize("text", LOW)
def test_a_brush_off_is_low(text):
    assert interest_signal.classify(text) == "low", text


@pytest.mark.parametrize("text", ACK)
def test_a_bare_acknowledgement_is_ack(text):
    assert interest_signal.classify(text) == "ack", text


@pytest.mark.parametrize("text", HIGH)
def test_a_sign_of_interest_is_high_even_with_a_brush_off_word_in_it(text):
    assert interest_signal.classify(text) == "high", text


@pytest.mark.parametrize("text", NEUTRAL + [None])
def test_everything_else_is_neutral(text):
    assert interest_signal.classify(text) == "neutral"


def test_the_phrase_set_is_big_enough_to_mean_something():
    assert len(LOW) + len(ACK) + len(HIGH) >= 30


# --- the per-call score ------------------------------------------------------------------------------


def _shown(state, n=2):
    state.record_recommendations([{"property_id": f"p{i}", "name": f"Villa {i}", "price": 3000 + i, "guests": 4}
                                  for i in range(n)])


def test_hmm_chalo_dekhte_hain_after_two_options_triggers_the_offer_once():
    state = ConversationState()
    _shown(state)
    state.note_guest_turn("Hmm, chalo dekhte hain")
    assert state.low_interest_pending is True and state.handoff_offered is False
    state.note_guest_turn("haan ji")  # the offer lived for one reply
    assert state.low_interest_pending is False and state.handoff_offered is True
    state.note_guest_turn("I'll think about it")
    assert state.low_interest_pending is False  # never offered twice in one call


def test_a_keen_guest_never_triggers_the_offer():
    state = ConversationState()
    _shown(state)
    state.note_guest_turn("Kitne ka hoga for two nights?")
    assert state.low_interest_pending is False and state.interest_score == 0


def test_two_bare_oks_in_a_row_cross_the_threshold_but_one_does_not():
    state = ConversationState()
    _shown(state)
    state.note_guest_turn("okay")
    assert state.low_interest_pending is False and state.interest_score == 1
    state.note_guest_turn("hmm")
    assert state.low_interest_pending is True


def test_a_question_between_the_oks_resets_the_score():
    state = ConversationState()
    _shown(state)
    state.note_guest_turn("okay")
    state.note_guest_turn("is there parking")
    state.note_guest_turn("okay")
    assert state.low_interest_pending is False and state.interest_score == 1


def test_nothing_triggers_before_any_option_was_shown():
    state = ConversationState()
    state.note_guest_turn("dekhte hain")
    state.note_guest_turn("hmm")
    assert state.low_interest_pending is False and state.interest_score == 0


def test_no_offer_after_an_escalation():
    state = ConversationState()
    _shown(state)
    state.escalated = True
    state.note_guest_turn("dekhte hain")
    assert state.low_interest_pending is False


# --- what the model is told, and the send that follows ---------------------------------------------------


def test_the_state_block_carries_the_offer_for_exactly_one_reply():
    from app.voice.state_prompt_sync import build_state_block_content

    state = ConversationState()
    _shown(state)
    assert "non-committal" not in build_state_block_content(state)
    state.note_guest_turn("Hmm, chalo dekhte hain")
    block = build_state_block_content(state)
    assert "non-committal" in block and "Villa 0, Villa 1" in block and "ONCE" in block
    state.note_guest_turn("haan ji")
    assert "non-committal" not in build_state_block_content(state)


async def _tools(state, user, call_session):
    from app.voice.tools import build_voice_tools

    return {t.__name__: t for t in build_voice_tools(
        call_session_id=call_session.id, property_id=None, host_user_id=user.id, conversation_state=state,
        caller_number="+919876500001")}


class _Params:
    def __init__(self):
        self.result = None

    async def result_callback(self, result):
        self.result = result


async def _three_properties(db_session, user):
    from app.models.property import Property

    props = [Property(user_id=user.id, name=f"Villa {i}", city="Goa", base_price=3000 + i, max_guests=4)
             for i in range(3)]
    db_session.add_all(props)
    await db_session.commit()
    return props


async def test_a_yes_sends_exactly_the_shown_properties_and_tags_the_lead_warm(
    db_session, test_user, test_call_session, monkeypatch
):
    from sqlalchemy import select

    from app.models.lead import Lead
    from app.services import tool_handlers

    shown_props = await _three_properties(db_session, test_user)
    state = ConversationState()
    state.record_recommendations([{"property_id": str(p.id), "name": p.name, "price": p.base_price, "guests": 4}
                                  for p in shown_props[:2]])
    state.handoff_offered = True
    sent = {}

    async def fake_send(db, args, call_session_id, host_user_id):
        sent["ids"], sent["phone"] = list(args.property_ids), args.guest_phone
        return "Got it, I've sent the list."

    monkeypatch.setattr(tool_handlers, "handle_send_shortlist", fake_send)
    tools = await _tools(state, test_user, test_call_session)
    params = _Params()
    # the model also tries to include a property that was never discussed
    await tools["send_property_list"](params, property_ids=[str(p.id) for p in shown_props])

    assert sent["ids"] == [str(shown_props[0].id), str(shown_props[1].id)]  # never more than was discussed
    assert sent["phone"].endswith("9876500001")  # the caller's own number, as normalised by the args model
    lead = (await db_session.execute(select(Lead).where(Lead.call_session_id == test_call_session.id))).scalar_one()
    await db_session.refresh(lead)
    assert lead.lead_temperature == "warm" and lead.status == "open"
    assert "pictures and prices" in lead.next_follow_up and "WhatsApp" in lead.next_follow_up


async def test_a_plain_send_request_with_no_handoff_is_not_restricted_or_tagged(
    db_session, test_user, test_call_session, monkeypatch
):
    from sqlalchemy import select

    from app.models.lead import Lead
    from app.services import tool_handlers

    props = await _three_properties(db_session, test_user)
    state = ConversationState()
    state.record_recommendations([{"property_id": str(props[0].id), "name": props[0].name, "price": 3000, "guests": 4}])
    sent = {}

    async def fake_send(db, args, call_session_id, host_user_id):
        sent["ids"] = list(args.property_ids)
        return "Got it, I've sent the list."

    monkeypatch.setattr(tool_handlers, "handle_send_shortlist", fake_send)
    tools = await _tools(state, test_user, test_call_session)
    await tools["send_property_list"](_Params(), property_ids=[str(props[2].id)])

    assert sent["ids"] == [str(props[2].id)]  # the guest-requested path is exactly as before
    rows = (await db_session.execute(select(Lead).where(Lead.call_session_id == test_call_session.id))).scalars().all()
    assert rows == []


async def test_a_failed_send_does_not_tag_the_lead(db_session, test_user, test_call_session, monkeypatch):
    from sqlalchemy import select

    from app.models.lead import Lead
    from app.schemas.tool import ToolBusinessError
    from app.services import tool_handlers

    props = await _three_properties(db_session, test_user)
    state = ConversationState()
    state.record_recommendations([{"property_id": str(props[0].id), "name": props[0].name, "price": 3000, "guests": 4}])
    state.handoff_offered = True

    async def fake_send(db, args, call_session_id, host_user_id):
        return ToolBusinessError("I couldn't find those properties to send.")

    monkeypatch.setattr(tool_handlers, "handle_send_shortlist", fake_send)
    tools = await _tools(state, test_user, test_call_session)
    await tools["send_property_list"](_Params())
    rows = (await db_session.execute(select(Lead).where(Lead.call_session_id == test_call_session.id))).scalars().all()
    assert rows == []


# --- 2026-12-13: a tier overview returns every option but names only a few ---------------------------------


async def test_a_send_with_no_ids_after_an_overview_sends_only_the_properties_that_were_named(
    db_session, test_user, test_call_session, monkeypatch
):
    from app.services import tool_handlers

    props = await _three_properties(db_session, test_user)
    state = ConversationState()
    state.record_recommendations(
        [
            {"property_id": str(p.id), "name": p.name, "price": 3000, "guests": 4, "name_aloud": i < 2}
            for i, p in enumerate(props)
        ]
    )
    sent = {}

    async def fake_send(db, args, call_session_id, host_user_id):
        sent["ids"] = list(args.property_ids)
        return "Got it, I've sent the list."

    monkeypatch.setattr(tool_handlers, "handle_send_shortlist", fake_send)
    tools = await _tools(state, test_user, test_call_session)
    await tools["send_property_list"](_Params())

    assert sent["ids"] == [str(props[0].id), str(props[1].id)]  # the third was returned but never read out
    assert len(state.recommendations_shown) == 3, "it is still remembered, for photos / pricing / 'cheaper than shown'"


def test_the_state_block_only_calls_the_named_properties_already_recommended():
    from app.voice.state_prompt_sync import build_state_block_content

    state = ConversationState()
    state.record_recommendations(
        [
            {"property_id": "1", "name": "Named Villa", "price": 3000, "guests": 4, "name_aloud": True},
            {"property_id": "2", "name": "Held Back Villa", "price": 4000, "guests": 4, "name_aloud": False},
        ]
    )
    block = build_state_block_content(state)
    assert "Already recommended: Named Villa." in block
    assert "Held Back Villa" not in block
    assert [o["name"] for o in state.named_recommendations()] == ["Named Villa"]


def test_an_option_stored_without_the_flag_counts_as_named():
    state = ConversationState()
    state.record_recommendations([{"property_id": "1", "name": "Old Style", "price": 3000, "guests": 4}])
    assert [o["name"] for o in state.named_recommendations()] == ["Old Style"]
