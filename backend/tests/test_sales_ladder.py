"""S3 (R11): the ladder -- option(s), one teaser, one question -- is told to the model by the tool result and
the prompt, and checked by a lint on what is spoken. Also pins the prompt rules and the tool argument."""

import uuid

from app.models.property import Property
from app.prompts import system_prompt
from app.schemas.tool import RecommendPropertiesArgs
from app.services.property.pitch_formatter import render_recommendation_text
from app.services.property.retrieval import orchestrator
from tests.sales_lint import lint_reply


async def _tool_text(db_session, user, rows, **args):
    for name, price, amenities in rows:
        db_session.add(Property(user_id=user.id, name=name, city="Bengaluru", base_price=price, max_guests=4,
                                exophone=f"+9180{uuid.uuid4().int % 10**8:08d}", amenities=amenities))
    await db_session.commit()
    result = await orchestrator.recommend_properties(db_session, RecommendPropertiesArgs(**args), user.id)
    return render_recommendation_text(result)


ROWS = [("Cosy Studio", 2100, ["WiFi"]), ("Garden Room", 2400, ["WiFi"]), ("Pool Villa", 3300, ["WiFi", "Private pool"])]


async def test_a_good_ladder_reply_passes_the_lint(db_session, test_user):
    text = await _tool_text(db_session, test_user, ROWS, price_intent="cheap", num_guests=2, nights=1)
    reply = ("For about 2,100 to 2,400 rupees I have the Cosy Studio and the Garden Room. If you can stretch a "
             "little, the Pool Villa at 3,300 adds a private pool. Does that range feel right?")
    assert lint_reply(text, reply) == []


async def test_the_lint_catches_each_way_a_reply_can_break_the_ladder(db_session, test_user):
    text = await _tool_text(db_session, test_user, ROWS, price_intent="cheap", num_guests=2, nights=1)
    assert any("questions" in p for p in lint_reply(text, "Cosy Studio is 2,100. Want it? Or the Garden Room?"))
    assert any("questions" in p for p in lint_reply(text, "Cosy Studio is 2,100 a night."))
    assert any("not in the tool result" in p for p in lint_reply(text, "Cosy Studio is 1,800. Shall I check it?"))
    assert any("amenity" in p for p in lint_reply(text, "The Cosy Studio has a jacuzzi, 2,100. Shall I check it?"))
    four = "Studio is 2,100, Garden is 2,400, Pool Villa is 3,300 and there is also one at 3,000. Which one?"
    assert any("more than 3" in p for p in lint_reply(text, four))


async def test_a_reply_may_speak_a_price_for_every_option_in_the_band_and_no_more(db_session, test_user):
    text = await _tool_text(db_session, test_user, [("A", 2100, ["WiFi"]), ("B", 2400, ["WiFi"]), ("C", 2450, ["WiFi"])],
                            price_intent="cheap", nights=1)
    assert "STEEPER OPTION" not in text and text.count("property_id:") == 3
    assert lint_reply(text, "I have A at 2,100, B at 2,400 and C at 2,450. Shall I check them?") == []
    extra = "A is 2,100, B is 2,400, C is 2,450 and there is one at 2,300. Which one?"
    assert any("more than 3" in p for p in lint_reply(text, extra))


async def test_the_tool_result_itself_tells_the_model_the_shape(db_session, test_user):
    text = await _tool_text(db_session, test_user, ROWS, price_intent="cheap", num_guests=2, nights=1)
    assert "PRICE BAND" in text and "exactly ONE question" in text and "STEEPER OPTION (one tier up" in text
    assert text.count("property_id:") == 3  # two options + the one teaser, nothing else


# --- the prompt rules and the tool argument cannot silently disappear -----------------------------------


def test_both_agents_carry_the_price_band_and_low_interest_rules():
    for build in (system_prompt.LEAD_AGENT_INSTRUCTIONS, system_prompt.GUEST_SUPPORT_INSTRUCTIONS):
        assert "- PRICE BAND:" in build and "price_intent" in build
        assert "- LOW INTEREST:" in build and "send_property_list with no property_ids" in build
        assert "exactly ONE question" in build or "exactly\n  ONE question" in build or "ONE question" in build


def test_the_tool_exposes_price_intent_to_the_model():
    from app.voice.tools import build_voice_tools
    from app.voice.conversation_state import ConversationState

    tools = {t.__name__: t for t in build_voice_tools(call_session_id=None, property_id=None,
                                                      host_user_id=uuid.uuid4(), conversation_state=ConversationState())}
    doc = tools["recommend_properties"].__doc__ or ""
    assert "price_intent" in doc and "WITHOUT giving any figure" in doc


# --- the real response-shape guard lets a ladder reply through (S3.4) ---------------------------------


def test_the_response_shape_guard_accepts_options_teaser_and_one_question():
    from app.voice.response_shape_guard import validate_response_shape

    replies = [
        "For about 2,100 to 2,400 rupees I have the Cosy Studio and the Garden Room. If you can stretch a little, "
        "the Pool Villa at 3,300 adds a private pool. Does that range feel right?",
        "Do se teen hazaar ke beech mein Cosy Studio aur Garden Room hain. Thoda stretch kar sakein toh Pool Villa "
        "3,300 mein hai, usmein private pool hai. Kya yeh range theek lagti hai?",
        "That is the best I have in that range. Shall I check the Cosy Studio for your dates?",
    ]
    for reply in replies:
        assert validate_response_shape(reply) == [], reply


def test_the_same_guard_does_flag_a_reply_with_two_unconnected_questions():
    from app.voice.response_shape_guard import validate_response_shape

    assert validate_response_shape(
        "I have the Cosy Studio at 2,100. Is it for a family? What dates are you looking at? Do you need parking?"
    )
