"""Regression & metric tests for intent_router and guarded FSM transitions."""
from __future__ import annotations

from bot import build_deterministic_action_reply, digest_item, fmt_date, humanize_theme, offer_label
from conversation_engine import ConversationStore, process_reply
from intent_router import classify_intent


def test_intent_taxonomy_and_guards() -> None:
    cases = [
        ("Yes, let's get started.", "ACCEPT_AND_START", "positive", "now", False),
        ("haan start karo", "ACCEPT_AND_START", "positive", "now", False),
        ("link bhej do", "ACCEPT_AND_START", "positive", "now", False),
        ("abhi karna hai", "ACCEPT_AND_START", "positive", "now", False),
        ("Fine, send the link already.", "ACCEPT_AND_START", "positive", "now", False),
        ("Ok lets do it. Whats next?", "ACCEPT_AND_START", "positive", "now", False),
        ("I don't want to miss the offer", "ACCEPT_AND_START", "positive", "now", False),
        ("How much does it cost? Also, let's get started.", "ACCEPT_AND_START", "positive", "now", True),
        ("I already joined last week.", "ALREADY_COMPLETED", "neutral", "past", False),
        ("baad mein dekhte hain", "DEFER", "negative", "future", False),
        ("join nahi karna", "DECLINE", "negative", "now", False),
        ("I don't want to join.", "DECLINE", "negative", "now", False),
    ]
    for msg, exp_intent, exp_pol, exp_time, exp_q in cases:
        dec = classify_intent(msg)
        assert dec.intent == exp_intent, (msg, dec)
        assert dec.polarity == exp_pol, (msg, dec)
        assert dec.time_reference == exp_time, (msg, dec)
        assert dec.has_question == exp_q, (msg, dec)


def test_mixed_intent_and_past_action_fsm() -> None:
    store = ConversationStore()
    helpers = {"digest_item": digest_item, "fmt_date": fmt_date, "offer_label": offer_label, "humanize_theme": humanize_theme}

    # Mixed question + acceptance answers question AND advances to committed action mode without looping
    s_mix, _ = store.get_or_create("conv_mix", "m1")
    s_mix.merchant = {"identity": {"name": "Bharat Dental Care"}}
    s_mix.trigger = {"kind": "renewal_due", "payload": {"days_remaining": 12, "plan": "Pro", "renewal_amount": 4999}}
    _, r_mix = process_reply(store, "conv_mix", "m1", "How much does it cost? Also, let's get started.", turn_number=1, action_reply_fn=build_deterministic_action_reply, helpers=helpers)
    assert r_mix["action"] == "send" and "4999" in r_mix["body"] and s_mix.stage == "committed", r_mix

    # Positive loss-aversion phrase does NOT trigger defer/wait
    _, r_pos = process_reply(store, "conv_loss", "m1", "I don't want to miss the offer", turn_number=1, action_reply_fn=build_deterministic_action_reply, helpers=helpers)
    assert r_pos["action"] == "send", r_pos

    # Past completion reference stays neutral & verifies status without triggering onboarding
    _, r_past = process_reply(store, "conv_past", "m1", "I already joined last week.", turn_number=1, action_reply_fn=build_deterministic_action_reply, helpers=helpers)
    assert r_past["action"] == "send" and store.conversations["conv_past"].stage == "initial", r_past


if __name__ == "__main__":
    test_intent_taxonomy_and_guards()
    test_mixed_intent_and_past_action_fsm()
    print("PASS: test_intent_router.py (12 taxonomy cases + mixed intent + false-refusal guard + past completion)")
