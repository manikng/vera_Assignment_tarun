"""Targeted verification for engagement_selector, conversation_engine, bot upgrades, and vera_server."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import bot
from engagement_selector import build_candidate, rank_candidates


def _req(url: str, method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def test_selector_diversity_and_bot_contract() -> None:
    root = Path(__file__).parent / "expanded"
    cats = {d["slug"]: d for d in (json.loads(p.read_text(encoding="utf-8")) for p in (root / "categories").glob("*.json"))}
    merch = {d["merchant_id"]: d for d in (json.loads(p.read_text(encoding="utf-8")) for p in (root / "merchants").glob("*.json"))}
    trgs = {d["id"]: d for d in (json.loads(p.read_text(encoding="utf-8")) for p in (root / "triggers").glob("*.json"))}

    m = merch["m_001_drmeera_dentist_delhi"]
    c = cats["dentists"]
    t_dip = {"id": "t_dip", "scope": "merchant", "kind": "perf_dip", "merchant_id": m["merchant_id"], "urgency": 3, "suppression_key": "k1", "payload": {"metric": "calls", "delta_pct": -0.25}}
    t_mil = {"id": "t_mil", "scope": "merchant", "kind": "milestone_reached", "merchant_id": m["merchant_id"], "urgency": 3, "suppression_key": "k2", "payload": {"metric": "review_count", "value_now": 65, "milestone_value": 70}}
    c1 = build_candidate("t_dip", t_dip, m, c, None, "2026-04-26T10:30:00Z", set(), repeated_strategies=["PERFORMANCE_INSIGHT"])
    c2 = build_candidate("t_mil", t_mil, m, c, None, "2026-04-26T10:30:00Z", set(), repeated_strategies=["PERFORMANCE_INSIGHT"])
    ranked = rank_candidates([c1, c2])
    assert ranked[0].trigger_id == "t_mil" and ranked[0].strategy == "SOCIAL_PROOF", ranked

    # Cooldown suppresses urgency < 4 within 4h, while urgency >= 4 bypasses cleanly
    c_cool = build_candidate("t_mil_cool", t_mil, m, c, None, "2026-04-26T10:35:00Z", set(), last_sent_iso="2026-04-26T10:30:00Z")
    assert not c_cool.eligible and c_cool.rejection_reason == "merchant_cooldown_active", c_cool
    t_urg = dict(t_dip, urgency=4)
    c_urg = build_candidate("t_urg", t_urg, m, c, None, "2026-04-26T10:35:00Z", set(), last_sent_iso="2026-04-26T10:30:00Z")
    assert c_urg.eligible, c_urg

    # compose() returns template_name & template_params directly
    res = bot.compose(c, m, trgs["trg_001_research_digest_dentists"], None, use_llm=False)
    assert res["send"] and res["template_name"] == "vera_research_digest_v1" and len(res["template_params"]) == 3, res

    # Strategy-routed LLM prompt omits baseline_facts_draft and includes merchant_hi_mix for Hindi-primary markets
    salon_m = merch["m_004_glamour_salon_pune"]
    with mock.patch.dict(os.environ, {"USE_LLM": "true", "GEMINI_API_KEY": "fake-key", "LLM_QUIET": "true"}):
        with mock.patch("bot.generate_json", return_value={"body": "Anjali ji, Glamour Lounge Spa & Salon par is week kaunsa service sabse zyada demand mein raha? Ek line batao, 5 min mein GBP post ready kar deta hoon.", "cta": "open_ended", "rationale": "Asked curious question in Hinglish."}) as m_gen:
            out = bot.compose(cats["salons"], salon_m, trgs["trg_008_curious_ask_studio11"], None, use_llm=True)
            sys_p, user_p = m_gen.call_args.args[0], m_gen.call_args.args[1]
            assert "STRATEGY: OFFER_OPPORTUNITY" in sys_p or "STRATEGY: MERCHANT_QUESTION" in sys_p
            assert "baseline_facts_draft" not in user_p
            assert '"merchant_hi_mix":true' in user_p
            assert out["send"] and out["template_name"] == "vera_curious_ask_due_v1"

    # Direct bot.respond() supports challenge-brief §7.4
    r = bot.respond({"conversation_id": "direct-1", "merchant_id": m["merchant_id"], "merchant": m, "category": c, "trigger": trgs["trg_001_research_digest_dentists"]}, "Ok lets do it. Whats next?", turn_number=1)
    assert r["action"] == "send" and ("done" in r["body"].lower() or "sending" in r["body"].lower()), r

    # Generic unverified % discount guard rejects '18% off' even when 18 is in context stats, while factual 38% passes
    disc_err = bot._validate_llm_alignment("Dr. Meera, run 18% off today!", c, m, trgs["trg_001_research_digest_dentists"], None, [m, c])
    assert disc_err and disc_err.startswith("generic_unverified_discount:"), disc_err
    stat_ok = bot._validate_llm_alignment("Dr. Meera, JIDA Oct 2026 p.14 shows 38% lower recurrence.", c, m, trgs["trg_001_research_digest_dentists"], None, [m, c])
    assert stat_ok is None, stat_ok

    # Milestone inversion & unsupported webinar registration guards
    t_mil_imm = trgs["trg_012_milestone_mylari"]
    m_cafe = merch["m_006_southindiancafe_restaurant_bangalore"]
    c_rest = cats["restaurants"]
    assert bot._validate_llm_alignment("Suresh, 5 away from hitting 145 reviews!", c_rest, m_cafe, t_mil_imm, None, [m_cafe, c_rest, t_mil_imm]) in {"missing_milestone_target", "inverted_milestone_target"}
    assert bot._validate_llm_alignment("Dr. Meera, shall I register you for this webinar?", c, m, trgs["trg_022_cde_webinar_dentists"], None, [m, c]) == "unsupported_external_action_claim"


def test_vera_server_replays() -> None:
    root = Path(__file__).parent / "expanded"
    cats = {d["slug"]: d for d in (json.loads(p.read_text(encoding="utf-8")) for p in (root / "categories").glob("*.json"))}
    merch = {d["merchant_id"]: d for d in (json.loads(p.read_text(encoding="utf-8")) for p in (root / "merchants").glob("*.json"))}
    trgs = {d["id"]: d for d in (json.loads(p.read_text(encoding="utf-8")) for p in (root / "triggers").glob("*.json"))}

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, PORT=str(port), HOST="127.0.0.1", USE_LLM="false")
    proc = subprocess.Popen([sys.executable, "vera_server.py"], cwd=Path(__file__).parent, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(80):
            try:
                urllib.request.urlopen(url + "/v1/healthz", timeout=0.3).read()
                break
            except Exception:
                time.sleep(0.05)

        st, hz = _req(url, "GET", "/v1/healthz")
        assert st == 200 and hz["status"] == "ok"
        _req(url, "POST", "/v1/context", {"scope": "category", "context_id": "dentists", "version": 1, "payload": cats["dentists"]})
        _req(url, "POST", "/v1/context", {"scope": "merchant", "context_id": "m_001_drmeera_dentist_delhi", "version": 1, "payload": merch["m_001_drmeera_dentist_delhi"]})
        _req(url, "POST", "/v1/context", {"scope": "trigger", "context_id": "trg_001_research_digest_dentists", "version": 1, "payload": trgs["trg_001_research_digest_dentists"]})

        st, tk = _req(url, "POST", "/v1/tick", {"now": "2026-04-26T10:30:00Z", "available_triggers": ["trg_001_research_digest_dentists"]})
        assert st == 200 and len(tk["actions"]) == 1
        conv_id = tk["actions"][0]["conversation_id"]
        mid = tk["actions"][0]["merchant_id"]

        # Judge simulator exact intent transition string WITH trailing '?'
        st, r1 = _req(url, "POST", "/v1/reply", {"conversation_id": conv_id, "merchant_id": mid, "from_role": "merchant", "message": "Ok lets do it. Whats next?", "received_at": "2026-04-26T10:31:00Z", "turn_number": 2})
        assert st == 200 and r1["action"] == "send" and ("sending" in r1["body"].lower() or "done" in r1["body"].lower()), r1

        # Follow-up in committed stage continues action mode (also verifies optional merchant_id=None on existing conv_id)
        st, r2 = _req(url, "POST", "/v1/reply", {"conversation_id": conv_id, "merchant_id": None, "from_role": "merchant", "message": "Make it shorter please", "received_at": "2026-04-26T10:32:00Z", "turn_number": 3})
        assert st == 200 and r2["action"] == "send", r2

        # Judge simulator cross-conv auto-reply test
        for idx in range(1, 5):
            st, ar = _req(url, "POST", "/v1/reply", {"conversation_id": f"conv_auto_{idx}", "merchant_id": mid, "from_role": "merchant", "message": "Thank you for contacting us! Our team will respond shortly.", "received_at": "2026-04-26T10:35:00Z", "turn_number": idx + 1})
            assert st == 200
            if ar["action"] == "end":
                break
        else:
            raise AssertionError("auto-reply never ended")

        # Abuse -> GST Replay #3
        _, ab = _req(url, "POST", "/v1/reply", {"conversation_id": "rep3", "merchant_id": mid, "from_role": "merchant", "message": "You idiot scammer!", "received_at": "2026-04-26T10:40:00Z", "turn_number": 1})
        assert ab["action"] == "send"
        _, gst = _req(url, "POST", "/v1/reply", {"conversation_id": "rep3", "merchant_id": mid, "from_role": "merchant", "message": "Can you also help me file my GST?", "received_at": "2026-04-26T10:41:00Z", "turn_number": 2})
        assert gst["action"] == "send" and "CA" in gst["body"]

        st, td = _req(url, "POST", "/v1/teardown", {})
        assert st == 200 and td["cleared"] is True
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    test_selector_diversity_and_bot_contract()
    test_vera_server_replays()
    print("PASS: test_unified_engine.py (strategy diversity, prompt routing, intent transition, auto-reply, replay #3)")
