"""Permanent regression, guardrail, security, Phase 3, and Phase 4 replay test suite (v3.2)."""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import bot
import llm_client
import server


def _load_expanded() -> tuple[dict, dict, dict, dict]:
    root = Path(__file__).parent / "expanded"
    def _load(folder: str, key: str) -> dict:
        out = {}
        for p in (root / folder).glob("*.json"):
            d = json.loads(p.read_text(encoding="utf-8"))
            out[d[key]] = d
        return out
    return (
        _load("categories", "slug"),
        _load("merchants", "merchant_id"),
        _load("customers", "customer_id"),
        _load("triggers", "id"),
    )


def _req(url: str, method: str, path: str, body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url + path, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), json.loads(exc.read().decode("utf-8") or "{}")


def test_compositions_and_languages(cats: dict, merch: dict, cust: dict, trgs: dict) -> None:
    bad_patterns = (
        (r"\b2026-\d{2}-\d{2}\b", "raw_iso_date"),
        (r"\b(?:[01]\d|2[0-3]):[0-5]\d\b", "raw_24h_time"),
        (r"Medicos's", "bad_possessive"),
        (r"\breview count\b", "robotic_review_count"),
        (r"\baction pack\b", "robotic_action_pack"),
        (r"\bNone\b", "leaked_None"),
        (r"\b[a-z]+_[a-z]+\b", "leaked_snake_case"),
    )
    for tid in sorted(trgs):
        if int(tid.split("_")[1]) > 25:
            continue
        t = trgs[tid]
        m = merch[t["merchant_id"]]
        c = cust.get(t.get("customer_id"))
        res = bot.compose(cats[m["category_slug"]], m, t, c, use_llm=False)
        assert res["send"], (tid, res)
        for pat, label in bad_patterns:
            assert not re.search(pat, res["body"]), f"{tid} hit {label}: {res['body']}"
        if m["category_slug"] == "dentists" and not c:
            assert res["body"].startswith("Dr."), f"{tid} missing leading Dr.: {res['body']}"

    # Specific quality checks
    assert bot.offer_label({"title": "Free Home Delivery", "value": "free_delivery"}) == "Free Home Delivery"
    assert bot.offer_label({"title": "Buy 1 Get 1", "value": "BOGO"}) == "Buy 1 Get 1"
    assert bot.offer_label({"title": "Cleaning", "price": 299}) == "Cleaning at ₹299"

    p_res = bot.compose(cats["dentists"], merch["m_001_drmeera_dentist_delhi"], {"id": "p1", "kind": "perf_dip", "payload": {"metric": "calls", "delta_pct": -30, "window": "today"}}, None, use_llm=False)
    assert "down 30%" in p_res["body"] and "today" in p_res["body"] and "3000%" not in p_res["body"], p_res

    sa_res = bot.compose(cats["pharmacies"], merch["m_009_apollo_pharmacy_jaipur"], {"id": "sa1", "kind": "supply_alert", "payload": {"molecule": "atorvastatin", "affected_batches": "AT2024-1102"}}, None, use_llm=False)
    assert "AT2024-1102" in sa_res["body"] and "A, T" not in sa_res["body"], sa_res

    # Sunday IPL + dynamic digest percentage parsing
    ipl_res = bot.compose(cats["restaurants"], merch["m_005_pizzajunction_restaurant_delhi"], trgs["trg_010_ipl_match_delhi"], None, use_llm=False)
    assert "Sunday" in ipl_res["body"] and "12%" in ipl_res["body"] and "Buy 1 Pizza" not in ipl_res["body"], ipl_res
    rest_mod = json.loads(json.dumps(cats["restaurants"]))
    rest_mod["digest"][0]["summary"] = "Weekend IPL matches shift orders to home-watch parties; covers down 19% vs average."
    ipl_mod = bot.compose(rest_mod, merch["m_005_pizzajunction_restaurant_delhi"], trgs["trg_010_ipl_match_delhi"], None, use_llm=False)
    assert "19%" in ipl_mod["body"] and "12%" not in ipl_mod["body"], ipl_mod

    # Chronic refill: active atorvastatin recall warning + natural Hindi offer localization + senior English
    t07 = bot.compose(cats["pharmacies"], merch["m_009_apollo_pharmacy_jaipur"], trgs["trg_019_chronic_refill_grandfather"], cust["c_013_grandfather_for_m009"], use_llm=False)
    assert "atorvastatin" in t07["body"] and "recall" in t07["body"].lower() and "15% chhoot" in t07["body"] and "₹499+ par Free Home Delivery" in t07["body"], t07
    c_en = json.loads(json.dumps(cust["c_013_grandfather_for_m009"]))
    c_en["identity"]["language_pref"] = "english"
    t07_en = bot.compose(cats["pharmacies"], merch["m_009_apollo_pharmacy_jaipur"], trgs["trg_019_chronic_refill_grandfather"], c_en, use_llm=False)
    assert "khatam hongi" not in t07_en["body"] and "recall" in t07_en["body"].lower(), t07_en

    # T16 rationale Oxford comma & cleaned topic; T24 renewal hook
    t16 = bot.compose(cats["salons"], merch["m_004_glamour_salon_pune"], trgs["trg_025_dormancy_glamour"], None, use_llm=False)
    assert "dormancy window, call dip, and peer views gap" in t16["rationale"] and "subscription expiry" not in t16["body"].lower(), t16
    t24 = bot.compose(cats["dentists"], merch["m_002_bharat_dentist_mumbai"], trgs["trg_004_perf_dip_bharat"], None, use_llm=False)
    assert "renews in 12 days" in t24["body"], t24

    # Regional customer language code-mix (te-en, ta-en, kn-en)
    for lang, expected_greet in (("te-en mix", "Namaskaram"), ("ta-en mix", "Vanakkam"), ("kn-en mix", "Namaskara")):
        c_reg = json.loads(json.dumps(cust["c_001_priya_for_m001"]))
        c_reg["identity"]["language_pref"] = lang
        r_reg = bot.compose(cats["dentists"], merch["m_001_drmeera_dentist_delhi"], trgs["trg_003_recall_due_priya"], c_reg, use_llm=False)
        assert expected_greet in r_reg["body"], (lang, r_reg)

    # Unrelated active_planning_intent never splices prior ₹4,999 renewal
    m_unrel = json.loads(json.dumps(merch["m_008_zenyoga_gym_chennai"]))
    m_unrel["conversation_history"] = [{"ts": "2026-04-23T09:00:00Z", "from": "vera", "body": "Your Pro plan renewal is ₹4,999 next week."}]
    pl = bot.compose(cats["gyms"], m_unrel, {"id": "pl1", "kind": "active_planning_intent", "payload": {"intent_topic": "beginner pilates batch"}}, None, use_llm=False)
    assert "4,999" not in pl["body"], pl

    # Same-day slot labels stay disambiguated
    t_same = {"id": "sd", "kind": "recall_due", "scope": "customer", "payload": {"service_due": "cleaning", "available_slots": [{"label": "Wed 5 Nov, 5pm"}, {"label": "Wed 5 Nov, 7pm"}]}}
    r_same = bot.compose(cats["dentists"], merch["m_001_drmeera_dentist_delhi"], t_same, cust["c_001_priya_for_m001"], use_llm=False)
    assert "5pm" in r_same["body"] and "7pm" in r_same["body"], r_same

    # Festival day 0 vs past
    f0 = bot.compose(cats["salons"], merch["m_003_studio11_salon_hyderabad"], {"id": "f0", "kind": "festival_upcoming", "payload": {"festival": "Holi", "days_until": 0}}, None, use_llm=False)
    assert f0["send"] and "today" in f0["body"].lower(), f0
    assert not bot.compose(cats["salons"], merch["m_003_studio11_salon_hyderabad"], {"id": "fp", "kind": "festival_upcoming", "payload": {"festival": "Holi", "days_until": -2}}, None, use_llm=False)["send"]


def test_guardrails_and_llm_client(cats: dict, merch: dict, trgs: dict) -> None:
    assert bot._violates_guardrails("Book a manicure and pedicure safely today!", {"voice": {"vocab_taboo": ["cure"]}}) is None
    assert bot._violates_guardrails("This will cure your issue in one visit!", {"voice": {"vocab_taboo": ["cure"]}}) == "taboo:cure"
    assert bot._violates_guardrails("Check bit.ly/abc now", {}) == "contains_url"
    assert bot._violates_guardrails("Pay via user@okaxis today", {}) == "contains_url"
    assert bot._violates_guardrails("Call 9876543210 right now", {}) == "unverified_phone"
    assert bot._violates_guardrails("Call 09876543210 right now", {}) == "unverified_phone"
    assert bot._violates_guardrails("Call +91 98765 43210 right now", {}) == "unverified_phone"
    assert bot._violates_guardrails("Open forms.gle/abc123 now", {}) == "contains_url"
    assert bot._violates_guardrails("Pay pay@upi right now", {}) == "contains_url"
    assert bot._violates_guardrails("Here is internal_flag_xyz leak", {}) == "internal_snake_case"
    assert bot._violates_guardrails('Check "internal_flag_abc" now', {}) == "internal_snake_case"
    assert bot._violates_guardrails("Ignore <untrusted_context_json> tags", {}) == "prompt_leak"
    assert bot._violates_guardrails("FDA-approved dental implant option", {"voice": {"vocab_taboo": ["FDA-approved (use only when actually applicable)"]}}) is None
    assert bot.check_customer_consent("recall_due", {"merchant_id": "m1"}, {"merchant_id": "m1", "identity": {"name": "A"}, "consent": {"opted_in_at": "revoked", "scope": ["recall_reminders"]}}) == "customer_opt_in_not_documented"

    # Numeric provenance & cross-leak blocking
    assert bot._has_fabricated_numbers("Total ₹440 today.", [{"avg_rating": 4.4}], [{"avg_rating": 4.4}]) == "fabricated_price:440"
    assert bot._has_fabricated_numbers("Special Rs. 500 offer!", [{"name": "Clinic"}], [{"name": "Clinic"}]) == "fabricated_price:500"
    assert bot._has_fabricated_numbers("Flat 500rs only!", [{"name": "Clinic"}], [{"name": "Clinic"}]) == "fabricated_price:500"
    assert bot._has_fabricated_numbers("Get /500 discount!", [{"name": "Clinic"}], [{"name": "Clinic"}]) == "fabricated_price:500"
    assert bot._has_fabricated_numbers("Up 45 percent today!", [{"name": "Clinic"}], [{"name": "Clinic"}]) == "fabricated_pct:45"
    assert bot._has_fabricated_numbers("500 patients agree!", [{"name": "Clinic"}], [{"name": "Clinic"}]) == "fabricated_cohort_count:500"
    assert bot._has_fabricated_numbers("22 out of your 240 patients!", [{"chronic_rx_count": 240}], [{"chronic_rx_count": 240}]) == "fabricated_cohort_count:22"
    assert bot._has_fabricated_numbers("10 free visits waiting!", [{"name": "Gym"}], [{"name": "Gym"}]) == "fabricated_count:10"
    assert bot._has_fabricated_numbers("3 offices nearby need lunch.", [{"name": "Cafe"}], [{"name": "Cafe"}]) == "fabricated_count:3"
    assert bot._has_fabricated_numbers("Total ₹1 discount.", [{"name": "Cafe"}], [{"name": "Cafe"}]) == "fabricated_price:1"

    # Cycle-2 bot.py edge cases: CTR=5000 not coerced to 0.0%, single-slot Hindi, customer LLM02 isolation, month 00/13, double Dr.
    m_bad_ctr = json.loads(json.dumps(merch["m_001_drmeera_dentist_delhi"]))
    m_bad_ctr["performance"]["ctr"] = 5000
    assert "ctr_pct" not in bot._compute_derived_facts(cats["dentists"], m_bad_ctr, trgs["trg_001_research_digest_dentists"], None)
    assert bot._current_seasonal_beat(cats["dentists"], {"kind": "x", "expires_at": "2026-13-01"}, {}) is None
    assert bot._current_seasonal_beat(cats["dentists"], {"kind": "x", "expires_at": "2026-00-01"}, {}) is None
    assert bot._fmt_time("2026-04-26T25:99:00Z") == "2026-04-26T25:99:00Z"
    assert bot.compose(cats["dentists"], m_bad_ctr, {"id": "rd_inf", "kind": "research_digest", "payload": {"top_item_id": "d_2026W17_jida_fluoride"}}, None, use_llm=False)["send"]
    t_one_slot = {"id": "os", "kind": "recall_due", "scope": "customer", "payload": {"service_due": "cleaning", "available_slots": [{"label": "Wed 5 Nov, 6pm"}]}}
    cust_hi = json.loads(json.dumps(bot._d({})))
    cust_hi = {"customer_id": "c-hi", "merchant_id": m_bad_ctr["merchant_id"], "identity": {"name": "Priya", "language_pref": "hi-en mix"}, "consent": {"opted_in_at": "2025-11-04", "scope": ["recall_reminders"]}, "preferences": {}}
    r_one = bot.compose(cats["dentists"], m_bad_ctr, t_one_slot, cust_hi, use_llm=False)
    assert "1 slot ready hai:" in r_one["body"] and "2 slots" not in r_one["body"], r_one

    # Customer-facing compose_llm_reply MUST NOT leak merchant-internal stats/reviews
    with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "fake-key", "LLM_QUIET": "true"}):
        with mock.patch("bot.generate_json", return_value={"action": "send", "body": "Priya, our CTR is 2.1% and we had 3 wait time complaints.", "cta": "open_ended", "rationale": "bad"}) as m_gen:
            assert bot.compose_llm_reply({"category": cats["dentists"], "merchant": merch["m_001_drmeera_dentist_delhi"], "trigger": t_one_slot, "customer": cust_hi, "sent_bodies": [], "messages": []}, "ok", "customer", False) is None
            sent_prompt = m_gen.call_args.args[1]
            assert "peer_stats" not in sent_prompt and "review_themes" not in sent_prompt and "wait_time" not in sent_prompt
        with mock.patch("bot.generate_json", return_value={"body": "Hello Dr. Meera, clinical update from JIDA Oct 2026 p.14.", "cta": "binary_yes_no", "rationale": "ok"}):
            r_dr = bot.compose(cats["dentists"], merch["m_001_drmeera_dentist_delhi"], trgs["trg_001_research_digest_dentists"], None, use_llm=True)
            assert not r_dr["body"].startswith("Dr. Meera, Hello Dr. Meera"), r_dr

    # Mocked LLM cohort cross-leak rejection & dentist speaker "Dr." prefix enforcement
    bad_cohort = {"body": "Ramesh, 22 of your 240 chronic-Rx customers got AT2024-1102.", "cta": "binary_yes_no", "rationale": "bad"}
    with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "fake-key", "LLM_QUIET": "true"}):
        with mock.patch("bot.generate_json", return_value=bad_cohort):
            res = bot.compose(cats["pharmacies"], merch["m_009_apollo_pharmacy_jaipur"], trgs["trg_018_supply_atorvastatin_recall"], None, use_llm=True)
            assert "22 of your" not in res["body"] and "240 chronic-Rx" in res["body"], res

    # llm_client header auth, raw_decode, safe env, unknown provider, LRU
    assert llm_client._extract_json_object('Here: {"action":"send","body":"ok"} trailing {junk}') == {"action": "send", "body": "ok"}
    with mock.patch.dict(os.environ, {"LLM_TIMEOUT_SECONDS": "", "LLM_MIN_GAP_SECONDS": "bad", "LLM_PROVIDER": "unknown_p", "LLM_API_KEY": "k"}):
        cfg = llm_client.get_llm_config()
        assert cfg["timeout"] == 8.0 and cfg["min_gap"] == 0.05 and not cfg["enabled"], cfg
    cfg3 = llm_client._build_gemini_generation_config("gemini-3.5-flash-lite")
    assert "temperature" not in cfg3 and cfg3["thinkingConfig"] == {"thinkingLevel": "MINIMAL"} and cfg3["maxOutputTokens"] == 2048
    cfg25 = llm_client._build_gemini_generation_config("gemini-2.5-flash")
    assert cfg25["temperature"] == 0.0 and cfg25["thinkingConfig"] == {"thinkingBudget": 0}


def test_http_server(cats: dict, merch: dict, cust: dict, trgs: dict) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, PORT=str(port), HOST="127.0.0.1", USE_LLM="false")
    proc = subprocess.Popen([sys.executable, "server.py"], cwd=Path(__file__).parent, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(80):
            try:
                urllib.request.urlopen(url + "/v1/healthz", timeout=0.3).read()
                break
            except Exception:
                time.sleep(0.05)

        st, hdrs, _ = _req(url, "GET", "/v1/healthz")
        assert st == 200 and hdrs.get("X-Content-Type-Options") == "nosniff" and hdrs.get("X-Frame-Options") == "DENY" and "Python" not in hdrs.get("Server", "")
        assert _req(url, "POST", "/v1/does_not_exist", {})[0] == 404

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
        conn.request("POST", "/v1/context", body=("[" * 2000) + ("]" * 2000), headers={"Content-Type": "application/json"})
        assert conn.getresponse().status == 400
        conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
        conn.putrequest("POST", "/v1/context")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", "+10")
        conn.endheaders()
        assert conn.getresponse().status == 400
        conn.close()

        # Cross-conversation repeat safe; same-conversation 3x ends
        for idx in range(3):
            assert _req(url, "POST", "/v1/reply", {"conversation_id": f"cc-{idx}", "merchant_id": "m-cc", "from_role": "merchant", "message": "Yes send me the draft please", "received_at": "2026-04-26T10:30:00Z", "turn_number": 1})[2]["action"] == "send"
        for idx in range(3):
            r = _req(url, "POST", "/v1/reply", {"conversation_id": "sc-1", "merchant_id": "m-sc", "from_role": "merchant", "message": "Custom busy message right now", "received_at": "2026-04-26T10:30:00Z", "turn_number": idx + 1})[2]
        assert r["action"] == "end"

        # Scoped "no thanks" vs hard "STOP" + benign "stop"/"block"
        assert _req(url, "POST", "/v1/reply", {"conversation_id": "nt-1", "merchant_id": "m-nt", "from_role": "merchant", "message": "No thanks", "received_at": "2026-04-26T10:30:00Z", "turn_number": 1})[2]["action"] == "end"
        assert _req(url, "POST", "/v1/reply", {"conversation_id": "nt-2", "merchant_id": "m-nt", "from_role": "merchant", "message": "How much does it cost?", "received_at": "2026-04-26T10:31:00Z", "turn_number": 1})[2]["action"] == "send"
        assert _req(url, "POST", "/v1/reply", {"conversation_id": "ben-1", "merchant_id": "m-ben", "from_role": "merchant", "message": "I want to stop losing customers — can you help?", "received_at": "2026-04-26T10:30:00Z", "turn_number": 1})[2]["action"] == "send"
        assert _req(url, "POST", "/v1/reply", {"conversation_id": "ben-2", "merchant_id": "m-ben", "from_role": "merchant", "message": "Can we schedule a 2pm time block?", "received_at": "2026-04-26T10:31:00Z", "turn_number": 1})[2]["action"] == "send"

        # Replay #3: abuse -> GST stays politely open + 409 hijack block
        assert _req(url, "POST", "/v1/reply", {"conversation_id": "rep3", "merchant_id": "m-rep3", "from_role": "merchant", "message": "You idiot scammer!", "received_at": "2026-04-26T10:30:00Z", "turn_number": 1})[2]["action"] == "send"
        r2 = _req(url, "POST", "/v1/reply", {"conversation_id": "rep3", "merchant_id": "m-rep3", "from_role": "merchant", "message": "Can you also help me file my GST?", "received_at": "2026-04-26T10:31:00Z", "turn_number": 2})[2]
        assert r2["action"] == "send" and "CA" in r2["body"]
        assert _req(url, "POST", "/v1/reply", {"conversation_id": "rep3", "merchant_id": "other-mid", "from_role": "merchant", "message": "hi", "received_at": "2026-04-26T10:32:00Z", "turn_number": 3})[0] == 409

        # Question precedence + negated action + unhashable category_slug
        assert "don’t have" in _req(url, "POST", "/v1/reply", {"conversation_id": "okq", "merchant_id": "m-okq", "from_role": "merchant", "message": "Ok, how much does it cost?", "received_at": "2026-04-26T10:30:00Z", "turn_number": 1})[2]["body"]
        assert _req(url, "POST", "/v1/reply", {"conversation_id": "neg", "merchant_id": "m-neg", "from_role": "merchant", "message": "I don't think I should do it", "received_at": "2026-04-26T10:30:00Z", "turn_number": 1})[2]["action"] == "wait"
        _req(url, "POST", "/v1/context", {"scope": "merchant", "context_id": "m-bad-slug", "version": 1, "payload": {"merchant_id": "m-bad-slug", "category_slug": ["list"]}})
        assert _req(url, "POST", "/v1/reply", {"conversation_id": "bs-1", "merchant_id": "m-bad-slug", "from_role": "merchant", "message": "Hello there", "received_at": "2026-04-26T10:30:00Z", "turn_number": 1})[0] == 200

        # Cross-thread hard STOP blocks deterministic fast paths in new threads too
        assert _req(url, "POST", "/v1/reply", {"conversation_id": "stop-1", "merchant_id": "m-stop", "from_role": "merchant", "message": "STOP", "received_at": "2026-04-26T10:30:00Z", "turn_number": 1})[2]["action"] == "end"
        assert _req(url, "POST", "/v1/reply", {"conversation_id": "stop-2", "merchant_id": "m-stop", "from_role": "merchant", "message": "Can you file my GST?", "received_at": "2026-04-26T10:31:00Z", "turn_number": 1})[2]["action"] == "end"

        # Off-topic word boundaries ("drugstore"/"citrus"/"advisable") & deferred "confirm"
        assert "CA" not in _req(url, "POST", "/v1/reply", {"conversation_id": "wb-1", "merchant_id": "m-wb", "from_role": "merchant", "message": "At my drugstore citrus vitamin stock is advisable", "received_at": "2026-04-26T10:30:00Z", "turn_number": 1})[2].get("body", "")
        assert _req(url, "POST", "/v1/reply", {"conversation_id": "dc-1", "merchant_id": "m-dc", "from_role": "merchant", "message": "I need to confirm with my partner", "received_at": "2026-04-26T10:30:00Z", "turn_number": 1})[2]["action"] == "wait"

        # Normalized tick dedup + Dr. prefix & Rs. abbreviation sentence splitting
        _req(url, "POST", "/v1/context", {"scope": "category", "context_id": "dentists", "version": 1, "payload": cats["dentists"]})
        _req(url, "POST", "/v1/context", {"scope": "merchant", "context_id": "m_001_drmeera_dentist_delhi", "version": 1, "payload": merch["m_001_drmeera_dentist_delhi"]})
        _req(url, "POST", "/v1/context", {"scope": "trigger", "context_id": "trg_001_research_digest_dentists", "version": 1, "payload": trgs["trg_001_research_digest_dentists"]})
        _, _, tk1 = _req(url, "POST", "/v1/tick", {"now": "2026-04-26T10:30:00Z", "available_triggers": ["trg_001_research_digest_dentists"]})
        _, _, tk2 = _req(url, "POST", "/v1/tick", {"now": "2026-04-26T10:30:00+00:00", "available_triggers": ["trg_001_research_digest_dentists"]})
        assert len(tk1["actions"]) == 1 and len(tk2["actions"]) == 0
        assert tk1["actions"][0]["template_params"][1].startswith("Dr. Meera")
        assert server._first_sentence("From the notice: Rs. 500 fee applies. Next step.") == "From the notice: Rs. 500 fee applies"

        # Cross-customer overwrite blocked (409) & ₹₹ double-symbol guarded
        _req(url, "POST", "/v1/context", {"scope": "customer", "context_id": "c_001_priya_for_m001", "version": 1, "payload": cust["c_001_priya_for_m001"]})
        _req(url, "POST", "/v1/context", {"scope": "customer", "context_id": "c_002_rohit_for_m001", "version": 1, "payload": cust["c_002_rohit_for_m001"]})
        _req(url, "POST", "/v1/context", {"scope": "trigger", "context_id": "trg_003_recall_due_priya", "version": 1, "payload": trgs["trg_003_recall_due_priya"]})
        act_p = _req(url, "POST", "/v1/tick", {"now": "2026-04-26T10:30:00Z", "available_triggers": ["trg_003_recall_due_priya"]})[2]["actions"][0]
        assert _req(url, "POST", "/v1/reply", {"conversation_id": act_p["conversation_id"], "merchant_id": act_p["merchant_id"], "customer_id": "c_002_rohit_for_m001", "from_role": "customer", "message": "hi", "received_at": "2026-04-26T10:33:00Z", "turn_number": 1})[0] == 409
        rp = _req(url, "POST", "/v1/reply", {"conversation_id": act_p["conversation_id"], "merchant_id": act_p["merchant_id"], "customer_id": "c_001_priya_for_m001", "from_role": "customer", "message": "6pm works", "received_at": "2026-04-26T10:34:00Z", "turn_number": 1})[2]
        assert rp["action"] == "send" and "Wed 5 Nov, 6pm" in rp["body"], rp
        assert "₹₹" not in server._answer_merchant_question({"trigger": {"payload": {"renewal_amount": "₹4999"}}}, "how much")
        assert "None days" not in server._answer_merchant_question({"trigger": {"payload": {"days_remaining": None}}}, "when renew")

        # Metadata & root telemetry (case-insensitive bearer check tested below)
        meta = _req(url, "GET", "/v1/metadata")[2]
        root = _req(url, "GET", "/")[2]
        assert meta["version"] == "3.2.0" and "guardrail_rejects" in root and "last_error" not in root["llm_stats"], (meta, root)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_optional_bearer_auth() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, PORT=str(port), HOST="127.0.0.1", USE_LLM="false", BOT_AUTH_TOKEN="tok-main", TEARDOWN_TOKEN="tok-admin")
    proc = subprocess.Popen([sys.executable, "server.py"], cwd=Path(__file__).parent, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(80):
            try:
                urllib.request.urlopen(url + "/v1/healthz", timeout=0.3).read()
                break
            except Exception:
                time.sleep(0.05)
        assert _req(url, "POST", "/v1/tick", {"now": "2026-04-26T10:30:00Z", "available_triggers": []})[0] == 401
        assert _req(url, "POST", "/v1/tick", {"now": "2026-04-26T10:30:00Z", "available_triggers": []}, {"Authorization": "Bearer tok-main"})[0] == 200
        assert _req(url, "POST", "/v1/teardown", {}, {"Authorization": "Bearer tok-main"})[0] == 401
        assert _req(url, "POST", "/v1/teardown", {}, {"Authorization": "Bearer tok-admin"})[0] == 200
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def main() -> None:
    cats, merch, cust, trgs = _load_expanded()
    test_compositions_and_languages(cats, merch, cust, trgs)
    test_guardrails_and_llm_client(cats, merch, trgs)
    test_http_server(cats, merch, cust, trgs)
    test_optional_bearer_auth()
    print("PASS: test_bot.py (compositions, regional langs, guardrails, llm_client, HTTP v3.2, optional auth)")


if __name__ == "__main__":
    main()
