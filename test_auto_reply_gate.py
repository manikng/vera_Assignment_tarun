"""Unit & benchmark tests for the 3-outcome auto_reply_gate and conversation_engine state preservation."""
from __future__ import annotations

from auto_reply_gate import evaluate_auto_reply, get_gate_stats, normalize_for_fingerprint
from conversation_engine import ConversationStore, process_reply


def test_gate_benchmark_and_stages() -> None:
    automated_samples = [
        "Thank you for contacting us! Our team will respond shortly.",
        "Thanks for reaching out. We will get back to you soon.",
        "We're currently closed. Business hours are 10 AM to 7 PM.",
        "Aapki jaankari ke liye shukriya, hamari team jaldi contact karegi.",
        "Thank you for contacting Dr. Meera Clinic! Our team will respond shortly.",
        "Ticket #4812: Thanks for your message, our team will respond shortly.",
    ]
    human_samples = [
        # Mixed template + genuine human intent (Stage D override)
        "Thank you for contacting us. Please send me the onboarding link",
        "Thanks for reaching out! How much does this plan cost?",
        "Thank you for contacting us, go ahead and draft the post",
        # Direct human messages
        "Ok lets do it. Whats next?",
        "Not now, maybe next week",
        "Stop messaging me. This is useless spam.",
        "Can you also help me file my GST?",
    ]

    tp = sum(1 for msg in automated_samples if evaluate_auto_reply(msg).outcome == "likely_automated")
    fp = sum(1 for msg in human_samples if evaluate_auto_reply(msg).outcome == "likely_automated")
    precision = tp / max(1, tp + fp)
    recall = tp / len(automated_samples)
    false_suppression = fp / len(human_samples)

    assert recall == 1.0, (tp, len(automated_samples))
    assert precision == 1.0, (tp, fp)
    assert false_suppression == 0.0, fp

    # Stage A metadata override when text is generic
    meta_dec = evaluate_auto_reply("Noted with thanks.", metadata={"is_auto_reply": True})
    assert meta_dec.outcome == "likely_automated" and meta_dec.reason == "provider_metadata_flag", meta_dec

    # Volatile numbers/times normalize to the same fingerprint (Stage B)
    fp1 = normalize_for_fingerprint("Ticket #1042: Closed till 7:00 PM, call 9876543210")
    fp2 = normalize_for_fingerprint("Ticket #9999: Closed till 8:30 PM, call 9123456780")
    assert fp1 == fp2, (fp1, fp2)
    assert get_gate_stats()["human_intent_overrides"] >= 3


def test_state_preservation_and_resumption() -> None:
    store = ConversationStore()
    mid = "m_test"
    cid = "conv_resume"

    # 1. Merchant commits -> stage becomes 'committed'
    _, r1 = process_reply(store, cid, mid, "Ok lets do it. Whats next?", turn_number=1)
    assert r1["action"] == "send"
    assert store.conversations[cid].stage == "committed"

    # 2. Three auto-replies arrive with changing ticket numbers -> wait, wait, end
    for turn in (2, 3, 4):
        _, ra = process_reply(store, cid, mid, f"Ticket #{100 + turn}: Thank you for contacting us. Our team will respond shortly.", turn_number=turn)
        expected = "end" if turn == 4 else "wait"
        assert ra["action"] == expected, (turn, ra)

    # Stage MUST still be 'committed' (not corrupted to 'ended')
    assert store.conversations[cid].stage == "committed"

    # 3. Genuine human returns later -> resumes cleanly and resets auto_count!
    _, rh = process_reply(store, cid, mid, "Sorry I was away — please send the draft now", turn_number=5)
    assert rh["action"] == "send", rh
    assert store.conversations[cid].auto_count == 0


if __name__ == "__main__":
    test_gate_benchmark_and_stages()
    test_state_preservation_and_resumption()
    print("PASS: test_auto_reply_gate.py (precision=1.0, recall=1.0, false_suppression=0.0, state preserved)")
