"""Generated adversarial checks for the Magicpin bot (no canonical IDs assumed)."""
from __future__ import annotations

import json
import http.client
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from bot import compose
from judge_simulator import SIMULATION_NOW, JudgeSimulator

ROOT = Path(__file__).parent
DATA = ROOT / "expanded"


def load(folder: str, key: str) -> dict:
    out = {}
    for path in (DATA / folder).glob("*.json"):
        value = json.loads(path.read_text(encoding="utf-8"))
        out[value[key]] = value
    return out


def post(url: str, path: str, value: dict, expect: int = 200) -> dict:
    req = urllib.request.Request(url + path, json.dumps(value).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=4) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        try: raw = exc.read()
        except OSError: raw = b"{}"
    assert status == expect, f"{path}: expected {expect}, got {status}: {raw!r}"
    return json.loads(raw or b"{}")


def main() -> None:
    categories, merchants = load("categories", "slug"), load("merchants", "merchant_id")
    slugs = ("dentists", "salons", "restaurants", "gyms", "pharmacies")
    category_merchants = {slug: [m for m in merchants.values() if m.get("category_slug") == slug][:2] for slug in slugs}
    assert all(len(values) == 2 for values in category_merchants.values())
    by_category = {slug: values[0] for slug, values in category_merchants.items()}
    checks = 0

    # Category-diverse, unseen planning intents; topic and merchant are generated from schemas.
    topics = {"dentists": "weekend cleaning appointments", "salons": "bridal trial bookings",
              "restaurants": "family group dinner", "gyms": "beginner strength classes",
              "pharmacies": "home delivery availability"}
    for slug, group in category_merchants.items():
        for index, merchant in enumerate(group):
            trigger = {"id": f"generated-{slug}-{index}", "kind": "active_planning_intent",
                       "payload": {"intent_topic": topics[slug]}}
            result = compose(categories[slug], merchant, trigger)
            assert result["send"] and topics[slug] in result["body"], (slug, result)
            assert "bulk pricing" not in result["body"].lower(), (slug, result)
            checks += 1

    # Stress diverse generated merchant profiles with stable, schema-shaped inputs.
    for index, merchant in enumerate(merchants.values()):
        slug = merchant["category_slug"]
        trigger = {"id": f"stress-plan-{index}", "kind": "active_planning_intent",
                   "payload": {"intent_topic": f"{slug} offer planning"}}
        first = compose(categories[slug], merchant, trigger)
        replay = compose(categories[slug], merchant, trigger)
        assert first == replay and first["send"] and merchant["identity"]["name"] in first["body"]
        checks += 1
        performance = compose(categories[slug], merchant,
                              {"id": f"stress-perf-{index}", "kind": "perf_dip",
                               "payload": {"metric": "calls", "delta_pct": -0.12, "window": "7d"}})
        assert performance["send"] and "down 12%" in performance["body"]
        checks += 1

    # Consent must be affirmative and scope-specific; a valid winback scope must work.
    m = by_category["gyms"]
    customer = {"customer_id": "generated-customer", "merchant_id": m["merchant_id"],
                "identity": {"name": "Test"}, "consent": {"opted_in_at": "2026-01-01", "scope": []},
                "preferences": {}}
    trg = {"id": "generated-recall", "kind": "recall_due", "payload": {"service_due": "membership"}}
    assert compose(categories["gyms"], m, trg, customer).get("reason") == "customer_consent_scope_mismatch"
    customer["consent"]["scope"] = ["winback_offers"]
    trg["kind"] = "customer_lapsed_hard"
    trg["payload"] = {"days_since_last_visit": 60, "previous_focus": "strength training"}
    assert compose(categories["gyms"], m, trg, customer)["send"]
    checks += 2

    customer["consent"] = {"scope": ["recall_reminders"]}
    assert compose(categories["gyms"], m, trg, customer).get("reason") == "customer_opt_in_not_documented"
    customer["consent"] = {"opted_in": False, "opted_in_at": "2026-01-01", "scope": ["winback_offers"]}
    assert compose(categories["gyms"], m, trg, customer).get("reason") == "customer_not_opted_in"
    customer["consent"] = {"opted_in_at": "2026-01-01", "scope": ["winback_offers"]}
    wrong_customer = dict(customer, merchant_id="another-merchant")
    assert compose(categories["gyms"], m, trg, wrong_customer).get("reason") == "customer_merchant_mismatch"
    checks += 3
    malformed_customer = {"customer_id": "bad", "merchant_id": m["merchant_id"], "identity": [],
                          "consent": {"opted_in_at": "2026-01-01", "scope": [{}]}, "preferences": []}
    malformed_merchant = dict(m, identity=[], offers=5, customer_aggregate=[])
    malformed_category = dict(categories["gyms"], voice=[])
    malformed_result = compose(malformed_category, malformed_merchant,
                               {"id": "malformed", "kind": "recall_due", "payload": {"service_due": "membership"}},
                               malformed_customer)
    assert not malformed_result["send"]
    checks += 1

    # Contradictory metric direction must suppress; inactive offers are never selected.
    bad_metric = compose(categories["gyms"], m, {"id": "metric", "kind": "perf_dip",
                         "payload": {"metric": "calls", "delta_pct": 0.4}})
    assert bad_metric.get("reason") == "performance_direction_conflicts_with_trigger"
    offers = dict(m); offers["offers"] = [{"title": "Draft class", "price": 1, "status": "draft"}]
    planning = compose(categories["gyms"], offers, {"id": "plan", "kind": "active_planning_intent",
                      "payload": {"intent_topic": "new class"}})
    assert planning["send"] and "Draft class" not in planning["body"]
    checks += 2

    assert compose(categories["dentists"], by_category["dentists"],
                   {"id": "missing-customer", "kind": "recall_due", "payload": {"service_due": "cleaning"}}).get("reason") == "customer_context_required"
    assert not compose(categories["dentists"], by_category["dentists"], {"id": "unknown", "kind": "new_kind", "payload": {}})["send"]
    assert not compose(categories["pharmacies"], by_category["pharmacies"], {"id": "empty-season", "kind": "category_seasonal", "payload": {}})["send"]
    seasonal = compose(categories["pharmacies"], by_category["pharmacies"],
                       {"id": "season-generated", "kind": "category_seasonal", "payload": {"season": "summer", "trends": ["ORS demand +40%"]}})
    assert seasonal["send"] and "ORS demand +40%" in seasonal["body"]
    checks += 4

    # Merchant-scoped winback uses merchant aggregates; customer winback
    # remains protected by the customer profile and explicit consent gate.
    seed_merchants = json.loads((ROOT / "dataset" / "merchants_seed.json").read_text(encoding="utf-8"))["merchants"]
    seed_triggers = json.loads((ROOT / "dataset" / "triggers_seed.json").read_text(encoding="utf-8"))["triggers"]
    seed_customers = json.loads((ROOT / "dataset" / "customers_seed.json").read_text(encoding="utf-8"))["customers"]
    merchant_by_id = {item["merchant_id"]: item for item in seed_merchants}
    customer_by_id = {item["customer_id"]: item for item in seed_customers}
    winback = next(item for item in seed_triggers if item["id"] == "trg_009_winback_glamour")
    winback_merchant = merchant_by_id[winback["merchant_id"]]
    winback_result = compose(categories["salons"], winback_merchant, winback)
    assert winback_result["send"] and "24 lapsed customers" in winback_result["body"]
    customer_winback = {"id": "customer-winback", "kind": "winback_eligible", "scope": "customer",
                        "payload": {"days_since_expiry": 38}}
    assert compose(categories["salons"], winback_merchant, customer_winback).get("reason") == "customer_context_required"
    rashmi_trigger = next(item for item in seed_triggers if item["id"] == "trg_015_winback_rashmi")
    rashmi = customer_by_id[rashmi_trigger["customer_id"]]
    assert compose(categories["gyms"], merchant_by_id[rashmi_trigger["merchant_id"]],
                   rashmi_trigger, rashmi)["send"]
    rashmi_no_consent = dict(rashmi, consent={"opted_in_at": "2025-09-10", "scope": ["appointment_reminders"]})
    assert compose(categories["gyms"], merchant_by_id[rashmi_trigger["merchant_id"]],
                   rashmi_trigger, rashmi_no_consent).get("reason") == "customer_consent_scope_mismatch"
    checks += 4

    # Newly supported external trigger families need concrete, payload-backed
    # details and safely suppress incomplete events.
    external_cases = [
        ("weather_heatwave", {"temperature_c": 42, "city": "Delhi", "date": "2026-04-26"}, "42°C"),
        ("local_news_event", {"headline": "Expressway closure", "affected_area": "Mumbai-Pune route",
                               "impact": "traffic diverted for 3 hours"}, "3 hours"),
        ("category_trend_movement", {"query": "clear aligners", "delta_yoy": 0.62,
                                      "area": "Delhi", "source": "category trend digest"}, "62%"),
    ]
    for index, (kind, payload, expected) in enumerate(external_cases):
        result = compose(categories["dentists"], by_category["dentists"],
                         {"id": f"external-grounded-{index}", "kind": kind, "payload": payload})
        assert result["send"] and expected in result["body"], (kind, result)
        missing = compose(categories["dentists"], by_category["dentists"],
                          {"id": f"external-incomplete-{index}", "kind": kind, "payload": {}})
        assert not missing["send"] and missing.get("reason"), (kind, missing)
        checks += 2

    # Full evaluation must use the documented scenario timestamp and push
    # each referenced customer before ticking the corresponding triggers.
    class RecordingClient:
        def __init__(self): self.contexts, self.tick_times = [], []
        def push_context(self, scope, cid, version, payload):
            self.contexts.append((scope, cid, version, payload)); return ({"accepted": True}, None, 0)
        def tick(self, triggers, now=SIMULATION_NOW):
            self.tick_times.append(now); return ({"actions": []}, None, 0)
    simulator = JudgeSimulator(object())
    assert simulator.dataset.load()
    recorder = RecordingClient()
    simulator.client = recorder
    simulator._warmup = lambda: True
    assert simulator._full()
    expected_customer_ids = {trigger["customer_id"] for trigger in simulator.dataset.triggers.values()
                             if trigger.get("scope") == "customer" and trigger.get("customer_id") in simulator.dataset.customers}
    pushed_customer_ids = {cid for scope, cid, _, _ in recorder.contexts if scope == "customer"}
    assert expected_customer_ids == pushed_customer_ids and len(recorder.tick_times) == 5
    assert all(now == SIMULATION_NOW for now in recorder.tick_times)
    assert SIMULATION_NOW == "2026-04-26T10:30:00Z"
    checks += 3

    # run() must confirm teardown before entering each scoring mode.
    class ResetClient:
        def __init__(self): self.events = []
        def teardown(self): self.events.append("teardown"); return ({"cleared": True}, None, 0)
    class FakeLLM:
        def name(self): return "test stub"
    reset_simulator = JudgeSimulator(FakeLLM())
    reset_simulator.client = ResetClient()
    reset_simulator._full = lambda: reset_simulator.client.events.append("evaluation") or True
    assert reset_simulator.run("full_evaluation")
    assert reset_simulator.client.events == ["teardown", "evaluation"]
    checks += 2

    # Saturday case is generated from category evidence, and must not push a weekday offer.
    restaurant = dict(by_category["restaurants"])
    restaurant["offers"] = [{"title": "Weekday pizza deal", "status": "active"}]
    saturday = compose(categories["restaurants"], restaurant,
                       {"id": "match-generated", "kind": "ipl_match_today", "payload":
                        {"match": "Team A vs Team B", "is_weeknight": False}})
    assert "12%" in saturday["body"] and "Saturday" in saturday["body"] and "Weekday pizza deal" not in saturday["body"]
    checks += 1

    # Run real endpoint checks in a separate process to isolate all in-memory state.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]
    env = dict(os.environ, PORT=str(port), HOST="127.0.0.1")
    proc = subprocess.Popen([sys.executable, "server.py"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(80):
            try:
                urllib.request.urlopen(url + "/v1/healthz", timeout=.2).read(); break
            except Exception:
                time.sleep(.05)
        else: raise AssertionError("server did not start")
        metadata = json.loads(urllib.request.urlopen(url + "/v1/metadata").read())
        assert metadata == json.loads(urllib.request.urlopen(url + "/v1/metadata").read())
        checks += 1
        base_trigger = {"id": "trg-low", "scope": "merchant", "merchant_id": "m-a", "kind": "active_planning_intent",
                        "urgency": 1, "suppression_key": "shared-weekly", "payload": {"intent_topic": "table bookings"}}
        high_trigger = dict(base_trigger, id="trg-high", urgency=5, suppression_key="high-key")
        other_trigger = dict(base_trigger, id="trg-other-merchant", merchant_id="m-b", urgency=4)
        for slug, cid in (("restaurants", "m-a"), ("restaurants", "m-b")):
            post(url, "/v1/context", {"scope": "category", "context_id": slug, "version": 1, "payload": categories[slug]})
            merchant = dict(by_category["restaurants"], merchant_id=cid)
            post(url, "/v1/context", {"scope": "merchant", "context_id": cid, "version": 1, "payload": merchant})
        for trigger in (base_trigger, high_trigger, other_trigger):
            post(url, "/v1/context", {"scope": "trigger", "context_id": trigger["id"], "version": 1, "payload": trigger})
        tick = {"now": "2026-09-27T10:00:00Z", "available_triggers": ["trg-low", "trg-high", "trg-other-merchant", "trg-high"]}
        result = post(url, "/v1/tick", tick)
        assert {x["trigger_id"] for x in result["actions"]} == {"trg-high", "trg-other-merchant"}, result
        assert len(post(url, "/v1/tick", tick)["actions"]) == 0
        checks += 2

        # A confirmed teardown resets evaluation-local conversations and
        # deduplication, while ordinary repeat delivery remains suppressed.
        reset = post(url, "/v1/teardown", {})
        assert reset == {"accepted": True, "cleared": True}
        for slug, cid in (("restaurants", "m-a"), ("restaurants", "m-b")):
            post(url, "/v1/context", {"scope": "category", "context_id": slug, "version": 1, "payload": categories[slug]})
            merchant = dict(by_category["restaurants"], merchant_id=cid)
            post(url, "/v1/context", {"scope": "merchant", "context_id": cid, "version": 1, "payload": merchant})
        post(url, "/v1/context", {"scope": "trigger", "context_id": "trg-high", "version": 1, "payload": high_trigger})
        isolated = post(url, "/v1/tick", tick)
        assert any(action["trigger_id"] == "trg-high" for action in isolated["actions"])
        checks += 2

        action = result["actions"][0]
        reply = {"conversation_id": action["conversation_id"], "merchant_id": action["merchant_id"],
                 "from_role": "merchant", "message": "Yes, please", "received_at": "2026-09-27T10:01:00Z", "turn_number": 1}
        first = post(url, "/v1/reply", reply)
        assert first == post(url, "/v1/reply", reply) and first["action"] in {"send", "wait", "end"}
        assert post(url, "/v1/reply", dict(reply, message="maybe", turn_number=2))["action"] == "wait"
        checks += 2

        customer_event = {"id": "customer-event-generated", "scope": "customer", "merchant_id": "m-a",
                          "customer_id": "customer-generated", "kind": "appointment_tomorrow", "urgency": 3,
                          "payload": {"appointment_time": "Tuesday 10:30", "service_due": "consultation",
                                      "available_slots": [{"label": "Tue 10:30"}, {"label": "Wed 15:00"}]}}
        customer_context = {"customer_id": "customer-generated", "merchant_id": "m-a", "identity": {"name": "Casey"},
                            "consent": {"opted_in_at": "2026-01-01", "scope": ["appointment_reminders"]}, "preferences": {}}
        post(url, "/v1/context", {"scope": "customer", "context_id": customer_context["customer_id"], "version": 1, "payload": customer_context})
        post(url, "/v1/context", {"scope": "trigger", "context_id": customer_event["id"], "version": 1, "payload": customer_event})
        customer_action = post(url, "/v1/tick", {"now": "2026-09-27T10:03:00Z", "available_triggers": [customer_event["id"]]})["actions"][0]
        customer_reply = {"conversation_id": customer_action["conversation_id"], "merchant_id": "m-a", "customer_id": "customer-generated",
                          "from_role": "customer", "message": "Yes", "received_at": "2026-09-27T10:04:00Z", "turn_number": 1}
        followup = post(url, "/v1/reply", customer_reply)
        assert followup["action"] == "send" and "Tue 10:30" in followup["body"]
        unknown_price = post(url, "/v1/reply", dict(customer_reply, message="How much does it cost?", turn_number=2))
        assert "don’t have that detail" in unknown_price["body"]
        customer_objection = post(url, "/v1/reply", dict(customer_reply, message="That is too expensive", turn_number=3))
        assert customer_objection["action"] == "send" and "won’t guess" in customer_objection["body"]
        checks += 3

        post(url, "/v1/context", {"scope": "merchant", "context_id": "versioned", "version": 2, "payload": {"merchant_id": "versioned"}})
        assert post(url, "/v1/context", {"scope": "merchant", "context_id": "versioned", "version": 2, "payload": {"merchant_id": "different retry payload"}})["accepted"] is True
        assert post(url, "/v1/context", {"scope": "merchant", "context_id": "versioned", "version": 1, "payload": {}}, 409)["reason"] == "stale_version"
        post(url, "/v1/context", {"scope": "merchant", "context_id": "versioned", "version": 3, "payload": {"merchant_id": "changed"}})
        assert post(url, "/v1/tick", {"now": "2026-09-27T10:00:00Z", "available_triggers": []})["actions"] == []
        checks += 2

        post(url, "/v1/tick", {"now": "bad", "available_triggers": []}, 400)
        post(url, "/v1/tick", {"now": "2026-09-27T10:05:00Z", "available_triggers": ["not-loaded"]})
        post(url, "/v1/tick", {"now": "2026-09-27T10:06:00Z", "available_triggers": []})
        post(url, "/v1/context", {"scope": "unknown", "context_id": "x", "version": 1, "payload": {}}, 400)
        post(url, "/v1/context", {"scope": [], "context_id": "x", "version": 1, "payload": {}}, 400)
        post(url, "/v1/context", {"scope": "merchant", "context_id": "missing-payload", "version": 1}, 400)
        # Send only the declared oversized Content-Length. The server rejects
        # before reading the payload; sending half a megabyte can cause the
        # client socket to reset on Windows while still exercising the same
        # request-size guard.
        oversized = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
        oversized.putrequest("POST", "/v1/context")
        oversized.putheader("Content-Type", "application/json")
        oversized.putheader("Content-Length", "500001")
        oversized.endheaders()
        oversized_response = oversized.getresponse()
        assert oversized_response.status == 400
        oversized_response.read()
        oversized.close()
        post(url, "/v1/reply", {"conversation_id": "x", "from_role": "merchant", "message": "", "received_at": "bad", "turn_number": 0}, 400)
        post(url, "/v1/reply", {"conversation_id": "x", "merchant_id": "m-a", "customer_id": None, "from_role": [], "message": "yes", "received_at": "2026-09-27T10:00:00Z", "turn_number": 1}, 400)
        post(url, "/v1/unknown", {}, 404)
        checks += 10

        expiring = {"id": "expired-generated", "scope": "merchant", "merchant_id": "m-a",
                    "kind": "active_planning_intent", "urgency": 5, "expires_at": "2026-09-27T09:00:00Z",
                    "payload": {"intent_topic": "expired event"}}
        malformed_expiry = dict(expiring, id="malformed-expiry", expires_at="not-a-date")
        for trigger in (expiring, malformed_expiry):
            post(url, "/v1/context", {"scope": "trigger", "context_id": trigger["id"], "version": 1, "payload": trigger})
        expired_result = post(url, "/v1/tick", {"now": "2026-09-27T10:07:00Z", "available_triggers": [expiring["id"], malformed_expiry["id"]]})
        assert expired_result["actions"] == []
        checks += 1

        cap_ids = []
        for index in range(21):
            merchant_id, trigger_id = f"cap-merchant-{index}", f"cap-trigger-{index}"
            merchant = dict(by_category["restaurants"], merchant_id=merchant_id)
            trigger = {"id": trigger_id, "scope": "merchant", "merchant_id": merchant_id,
                       "kind": "active_planning_intent", "urgency": 1,
                       "payload": {"intent_topic": f"table booking {index}"}}
            post(url, "/v1/context", {"scope": "merchant", "context_id": merchant_id, "version": 1, "payload": merchant})
            post(url, "/v1/context", {"scope": "trigger", "context_id": trigger_id, "version": 1, "payload": trigger})
            cap_ids.append(trigger_id)
        capped = post(url, "/v1/tick", {"now": "2026-09-27T10:08:00Z", "available_triggers": cap_ids})
        assert len(capped["actions"]) == 20
        checks += 1

        def reply_case(cid: str, message: str, role: str = "merchant", turn: int = 1, customer_id: str | None = None) -> dict:
            return post(url, "/v1/reply", {"conversation_id": cid, "merchant_id": "reply-merchant",
                         "customer_id": customer_id, "from_role": role, "message": message,
                         "received_at": "2026-09-27T10:02:00Z", "turn_number": turn})
        assert reply_case("r-no", "No thanks")["action"] == "end"
        assert reply_case("r-later", "Not now, maybe next week")["action"] == "wait"
        assert reply_case("r-question", "How much does it cost?")["action"] == "send"
        objection = reply_case("r-objection", "That seems too expensive")
        assert objection["action"] == "send" and "won’t assume" in objection["body"]
        assert reply_case("r-auto", "Thank you for contacting us. We are currently closed.")["action"] == "wait"
        assert reply_case("r-auto", "Thank you for contacting us. We are currently closed.", turn=2)["action"] == "wait"
        assert reply_case("r-auto", "Thank you for contacting us. We are currently closed.", turn=3)["action"] == "end"
        assert reply_case("r-auto-cross-1", "Thank you for contacting us! Our team will respond shortly.")["action"] == "wait"
        assert reply_case("r-auto-cross-2", "Thank you for contacting us! Our team will respond shortly.")["action"] == "wait"
        assert reply_case("r-auto-cross-3", "Thank you for contacting us! Our team will respond shortly.")["action"] == "end"
        assert reply_case("r-offtopic", "Can you help with GST filing?")["action"] == "send"
        assert reply_case("r-hostile", "This is useless")["action"] == "wait"
        assert reply_case("r-stop-customer", "STOP", role="customer", customer_id="cust-1")["action"] == "end"
        checks += 13
    finally:
        proc.terminate()
        try: proc.wait(timeout=3)
        except subprocess.TimeoutExpired: proc.kill()
    print(f"PASS: {checks} generated adversarial assertions")


if __name__ == "__main__":
    main()
