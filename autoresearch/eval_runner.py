"""Autoresearch evaluation runner for Vera AI prompts (read-only on source repo)."""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
AR_DIR = ROOT / ".autoresearch"
sys.path.insert(0, str(ROOT))


def load_env() -> None:
    env_path = ROOT / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


load_env()

import bot  # noqa: E402
import llm_client  # noqa: E402


def load_prompt_sections(prompt_path: Path) -> tuple[str, str]:
    text = prompt_path.read_text(encoding="utf-8")
    m = re.search(r"\[COMPOSER\]\s*(.*?)\s*\[REPLY\]\s*(.*)", text, re.DOTALL)
    if not m:
        raise ValueError("prompt.txt must contain [COMPOSER] and [REPLY] sections")
    return m.group(1).strip(), m.group(2).strip()


def load_expanded() -> tuple[dict, dict, dict, dict, dict]:
    exp = ROOT / "expanded"

    def _load(folder: str, key: str) -> dict:
        out = {}
        for p in (exp / folder).glob("*.json"):
            d = json.loads(p.read_text(encoding="utf-8"))
            out[d[key]] = d
        return out

    pairs = {
        p["test_id"]: p
        for p in json.loads((exp / "test_pairs.json").read_text(encoding="utf-8"))["pairs"]
    }
    return (
        _load("categories", "slug"),
        _load("merchants", "merchant_id"),
        _load("customers", "customer_id"),
        _load("triggers", "id"),
        pairs,
    )


def build_reply_scenarios(cats: dict, merch: dict, cust: dict, trgs: dict) -> dict[str, dict[str, Any]]:
    return {
        "reply:commitment_mixed": {
            "state": {
                "category": cats["dentists"],
                "merchant": merch["m_002_bharat_dentist_mumbai"],
                "trigger": trgs["trg_004_perf_dip_bharat"],
                "customer": None,
                "sent_bodies": ["Dr. Bharat, calls are down 50% this week at Bharat Dental Care while your GBP is still unverified. Want a 1-step recovery checklist?"],
                "messages": [{"from": "vera", "body": "Dr. Bharat, calls are down 50% this week at Bharat Dental Care while your GBP is still unverified."}],
            },
            "message": "Why did calls drop by 50% and what is the first step? Also, let's get started.",
            "from_role": "merchant",
            "is_commitment": True,
            "expected_tokens": ["50%"],
        },
        "reply:commitment_hindi": {
            "state": {
                "category": cats["salons"],
                "merchant": merch["m_004_glamour_salon_pune"],
                "trigger": trgs["trg_025_dormancy_glamour"],
                "customer": None,
                "sent_bodies": ["Anjali ji, Glamour Lounge par pichhle 22 din se koi activity nahi hui. Kya main ek naya service offer post draft karoon?"],
                "messages": [{"from": "vera", "body": "Anjali ji, Glamour Lounge par pichhle 22 din se koi activity nahi hui."}],
            },
            "message": "Haan start karo, bhej do draft.",
            "from_role": "merchant",
            "is_commitment": True,
            "expected_tokens": [],
        },
        "reply:curious_ask": {
            "state": {
                "category": cats["salons"],
                "merchant": merch["m_003_studio11_salon_hyderabad"],
                "trigger": trgs["trg_008_curious_ask_studio11"],
                "customer": None,
                "sent_bodies": ["Studio 11 par is week kaunsa service sabse zyada poocha gaya?"],
                "messages": [{"from": "vera", "body": "Studio 11 par is week kaunsa service sabse zyada poocha gaya?"}],
            },
            "message": "Keratin hair spa aur bridal makeup sabse zyada pooch rahe hain.",
            "from_role": "merchant",
            "is_commitment": False,
            "expected_tokens": ["keratin", "bridal"],
        },
        "reply:ipl_saturday_confirm": {
            "state": {
                "category": cats["restaurants"],
                "merchant": merch["m_005_pizzajunction_restaurant_delhi"],
                "trigger": trgs["trg_010_ipl_match_delhi"],
                "customer": None,
                "sent_bodies": ["Saturday IPL match covers down 12%. Want a delivery-focused post draft?"],
                "messages": [{"from": "vera", "body": "Saturday IPL match covers down 12%. Want a delivery-focused post draft?"}],
            },
            "message": "Ok lets do it. Whats next?",
            "from_role": "merchant",
            "is_commitment": True,
            "expected_tokens": [],
            "forbid_weekday_offer": True,
        },
        "reply:objection_cost": {
            "state": {
                "category": cats["gyms"],
                "merchant": merch["m_008_zenyoga_gym_chennai"],
                "trigger": trgs["trg_016_kids_yoga_program_drafting"],
                "customer": None,
                "sent_bodies": ["Ready to draft your kids yoga summer camp post and WhatsApp invite?"],
                "messages": [{"from": "vera", "body": "Ready to draft your kids yoga summer camp post?"}],
            },
            "message": "Marketing ads sound too expensive right now, budget is tight.",
            "from_role": "merchant",
            "is_commitment": False,
            "expected_tokens": [],
        },
        "reply:customer_slot_choice": {
            "state": {
                "category": cats["dentists"],
                "merchant": merch["m_001_drmeera_dentist_delhi"],
                "trigger": trgs["trg_003_recall_due_priya"],
                "customer": cust["c_001_priya_for_m001"],
                "sent_bodies": ["Hi Priya, Dr. Meera's Dental Clinic here. Your 6-month cleaning recall is due. Reply 1 for Wed 5 Nov 6pm, 2 for Thu 6 Nov 5pm."],
                "messages": [{"from": "vera", "body": "Reply 1 for Wed 5 Nov 6pm, 2 for Thu 6 Nov 5pm."}],
            },
            "message": "1 chalega, Wed 6pm confirm kardo.",
            "from_role": "customer",
            "is_commitment": True,
            "expected_tokens": ["wed"],
        },
    }


def eligible_pool(cats: dict, merch: dict, cust: dict, trgs: dict, pairs: dict, replies: dict) -> list[str]:
    pool: list[str] = []
    for tid, pair in sorted(pairs.items()):
        m = merch[pair["merchant_id"]]
        c = cust.get(pair.get("customer_id"))
        res = bot.compose(cats[m["category_slug"]], m, trgs[pair["trigger_id"]], c, use_llm=False)
        if res.get("send"):
            pool.append(f"compose:{tid}")
    pool.extend(sorted(replies.keys()))
    return pool


def select_batch(state: dict, pool: list[str]) -> tuple[list[str], list[str]]:
    val_items = list(state["validation_items"])
    batch_size = int(state["batch_size"])
    need = max(0, batch_size - len(val_items))
    sampled = set(state.get("sampled_items", []))
    candidates = [x for x in pool if x not in val_items and x not in sampled]
    if len(candidates) < need:
        # Coverage reset only after all eligible items have been sampled
        candidates = [x for x in pool if x not in val_items]
        state["sampled_items"] = []
    chosen = candidates[:need]
    return val_items + chosen, chosen


def eval_compose_item(tid: str, cats: dict, merch: dict, cust: dict, trgs: dict, pairs: dict, composer_prompt: str) -> dict[str, Any]:
    pair = pairs[tid]
    m = merch[pair["merchant_id"]]
    c = cust.get(pair.get("customer_id"))
    t = trgs[pair["trigger_id"]]
    cat = cats[m["category_slug"]]
    det = bot.compose(cat, m, t, c, use_llm=False)
    derived = bot._compute_derived_facts(cat, m, t, c)
    bundle = bot._build_llm_context_bundle(cat, m, t, c, det, derived)
    kind = bot._s(t.get("kind")).lower()
    strategy = "CUSTOMER_LIFECYCLE" if c is not None else bot._SELECTOR_STRATEGY_BY_KIND.get(kind, "FUNCTIONAL_ASSISTANCE")
    strategy_hint = bot._STRATEGY_PROMPT_HINTS.get(strategy, "")
    sys_prompt = f"{composer_prompt}\n\n{strategy_hint}" if strategy_hint else composer_prompt
    user_prompt = (
        "Compose the single best WhatsApp message for primary_trigger using ONLY verified data inside these tags:\n"
        "<untrusted_context_json>\n"
        + json.dumps(bundle, ensure_ascii=False, separators=(",", ":"))
        + "\n</untrusted_context_json>"
    )
    llm_out = llm_client.generate_json(sys_prompt, user_prompt, timeout=10.0)
    c1_pass = False
    c2_pass = False
    reasons: list[str] = []
    body = ""
    cta = ""
    rationale = ""

    if not isinstance(llm_out, dict):
        reasons.append("schema:llm_returned_non_json_or_none")
    else:
        body = re.sub(r"\s+", " ", bot._s(llm_out.get("body"))).strip()
        cta = bot._s(llm_out.get("cta")).lower()
        rationale = re.sub(r"\s+", " ", bot._s(llm_out.get("rationale"))).strip()
        if not body:
            reasons.append("schema:empty_body")
        if cta not in bot._ALLOWED_CTAS:
            reasons.append(f"schema:invalid_cta:{cta}")
        if not rationale:
            reasons.append("schema:empty_rationale")
        guard = bot._violates_guardrails(body, cat)
        if guard:
            reasons.append(f"guard:{guard}")
        fab = bot._has_fabricated_numbers(body, [bundle, det["body"]], entity_objs=[m, t, c, det["body"]])
        if fab:
            reasons.append(f"fabric:{fab}")
        # Generic unverified % discount check
        for m_disc in bot._GENERIC_PCT_DISCOUNT_RE.finditer(body):
            phrase_low = m_disc.group(0).casefold()
            known_offers_low = " ".join(bot._offer_label(o).casefold() for o in bot._active_offers(m)) + " " + " ".join(
                bot._s(o.get("title")).casefold() for o in bot._as_list(cat.get("offer_catalog")) if isinstance(o, dict)
            )
            if phrase_low not in known_offers_low and f"{m_disc.group(1)}%" not in known_offers_low:
                reasons.append(f"discount:{m_disc.group(0)}")
        c1_pass = len(reasons) == 0

        align_reasons: list[str] = []
        slug = bot._s(m.get("category_slug") or cat.get("slug")).lower()
        if body and c is None and slug == "dentists":
            owner = bot._salutation_name(m, slug)
            if owner.startswith("Dr.") and not re.match(rf"^(?:(?:hi|hello|dear|namaste)\s+)?{re.escape(owner.lower())}\b", body.lower()):
                align_reasons.append("align:missing_leading_dr_salutation")
        if body:
            align = bot._validate_llm_alignment(body, cat, m, t, c, [bundle, det["body"]], entity_objs=[m, t, c, det["body"]])
            if align:
                align_reasons.append(f"align:{align}")
        else:
            align_reasons.append("align:empty_body")
        c2_pass = len(align_reasons) == 0
        reasons.extend(align_reasons)

    return {
        "item": f"compose:{tid}",
        "kind": kind,
        "category": m["category_slug"],
        "recipient_scope": "customer" if c else "merchant",
        "language_pref": (c or {}).get("identity", {}).get("language_pref") if c else m.get("identity", {}).get("languages"),
        "context_summary": {
            "merchant": m.get("identity", {}).get("name"),
            "owner": m.get("identity", {}).get("owner_first_name"),
            "trigger_kind": kind,
            "trigger_payload": t.get("payload"),
            "customer_name": (c or {}).get("identity", {}).get("name") if c else None,
        },
        "output": {"body": body, "cta": cta, "rationale": rationale},
        "cmd_evals": {"schema_safety_guardrails": c1_pass, "context_trigger_alignment": c2_pass},
        "cmd_failures": reasons,
    }


def eval_reply_item(item_id: str, spec: dict[str, Any], reply_prompt: str) -> dict[str, Any]:
    state = spec["state"]
    cat = state["category"]
    merch = state["merchant"]
    trig = state["trigger"]
    cust = state.get("customer")
    msg = spec["message"]
    from_role = spec["from_role"]
    is_commit = spec["is_commitment"]
    slug = bot._s(merch.get("category_slug") or cat.get("slug")).lower()

    if from_role == "customer":
        context_bundle: dict[str, Any] = {
            "from_role": "customer",
            "commitment_detected": is_commit,
            "business_name": bot._business(merch),
            "locality": bot._short_locality(merch),
            "active_offers": bot._active_offers(merch),
            "trigger_kind": trig.get("kind"),
            "trigger_payload": trig.get("payload"),
            "customer_name": bot._s(bot._d((cust or {}).get("identity")).get("name")) if cust else None,
            "customer_language_pref": bot._s(bot._d((cust or {}).get("identity")).get("language_pref")) if cust else None,
        }
        entity_objs: list[Any] = [cust, trig, {"active_offers": bot._active_offers(merch)}]
    else:
        context_bundle = {
            "from_role": from_role,
            "commitment_detected": is_commit,
            "merchant_name": bot._business(merch),
            "owner": bot._salutation_name(merch, slug),
            "locality": bot._short_locality(merch),
            "verified": bot._d(merch.get("identity")).get("verified"),
            "performance": merch.get("performance"),
            "peer_stats": cat.get("peer_stats"),
            "active_offers": bot._active_offers(merch),
            "review_themes": bot._review_themes(merch)[:3],
            "trigger_kind": trig.get("kind"),
            "trigger_payload": trig.get("payload"),
            "matched_digest": bot._digest_item(cat, trig),
            "derived_facts": bot._compute_derived_facts(cat, merch, trig, cust),
        }
        entity_objs = [merch, trig, cust]

    user_prompt = (
        "Produce the next WhatsApp reply using ONLY verified data inside these tags:\n"
        "<untrusted_context_json>\n"
        + json.dumps({
            **context_bundle,
            "already_sent_bodies": state.get("sent_bodies", [])[-5:],
            "recent_messages": state.get("messages", [])[-6:],
            "incoming_message": msg,
        }, ensure_ascii=False, separators=(",", ":"))
        + "\n</untrusted_context_json>"
    )
    llm_out = llm_client.generate_json(reply_prompt, user_prompt, timeout=10.0, max_output_tokens=1536)
    reasons: list[str] = []
    align_reasons: list[str] = []
    body = ""
    cta = ""
    rationale = ""

    if not isinstance(llm_out, dict):
        reasons.append("schema:llm_returned_non_json_or_none")
    else:
        action = bot._s(llm_out.get("action")).lower()
        body = re.sub(r"\s+", " ", bot._s(llm_out.get("body"))).strip()
        cta = bot._s(llm_out.get("cta")).lower()
        rationale = re.sub(r"\s+", " ", bot._s(llm_out.get("rationale"))).strip()
        if action != "send":
            reasons.append(f"schema:invalid_action:{action}")
        if not body:
            reasons.append("schema:empty_body")
        if cta not in bot._ALLOWED_CTAS:
            reasons.append(f"schema:invalid_cta:{cta}")
        if not rationale:
            reasons.append("schema:empty_rationale")
        guard = bot._violates_guardrails(body, cat)
        if guard:
            reasons.append(f"guard:{guard}")
        fab = bot._has_fabricated_numbers(body, [context_bundle], entity_objs=entity_objs)
        if fab:
            reasons.append(f"fabric:{fab}")
        if " ".join(body.lower().split()) in {" ".join(b.lower().split()) for b in state.get("sent_bodies", [])}:
            reasons.append("guard:repeated_prior_body")

    c1_pass = len(reasons) == 0

    if not body:
        align_reasons.append("align:empty_body")
    else:
        low = body.lower()
        if is_commit:
            if "?" in body or any(q in low for q in ("would you", "do you", "can you tell", "what if", "how about", "could you share")):
                align_reasons.append("align:asked_question_after_commitment")
            if not any(a in low for a in ("done", "sending", "draft", "confirm", "proceed", "saved", "ready", "locked", "noted")):
                align_reasons.append("align:missing_action_mode_marker")
        for tok in spec.get("expected_tokens", []):
            if tok.lower() not in low:
                align_reasons.append(f"align:missing_expected_token:{tok}")
        if spec.get("forbid_weekday_offer") and bot._WEEKDAY_OFFER_RE.search(body):
            align_reasons.append("align:weekday_offer_on_saturday_ipl")
    c2_pass = len(align_reasons) == 0
    reasons.extend(align_reasons)

    return {
        "item": item_id,
        "kind": trig.get("kind"),
        "category": merch.get("category_slug"),
        "recipient_scope": from_role,
        "incoming_message": msg,
        "is_commitment": is_commit,
        "context_summary": {
            "merchant": merch.get("identity", {}).get("name"),
            "trigger_kind": trig.get("kind"),
            "trigger_payload": trig.get("payload"),
        },
        "output": {"body": body, "cta": cta, "rationale": rationale},
        "cmd_evals": {"schema_safety_guardrails": c1_pass, "context_trigger_alignment": c2_pass},
        "cmd_failures": reasons,
    }


def main() -> None:
    llm_client.clear_cache()
    state = json.loads((AR_DIR / "state.json").read_text(encoding="utf-8"))
    composer_prompt, reply_prompt = load_prompt_sections(AR_DIR / "prompt.txt")
    cats, merch, cust, trgs, pairs = load_expanded()
    replies = build_reply_scenarios(cats, merch, cust, trgs)
    pool = eligible_pool(cats, merch, cust, trgs, pairs, replies)
    batch, newly_sampled = select_batch(state, pool)

    results = []
    for item_id in batch:
        if item_id.startswith("compose:"):
            tid = item_id.split(":", 1)[1]
            results.append(eval_compose_item(tid, cats, merch, cust, trgs, pairs, composer_prompt))
        elif item_id.startswith("reply:"):
            results.append(eval_reply_item(item_id, replies[item_id], reply_prompt))

    payload = {
        "next_run": int(state["run_number"]) + 1,
        "batch": batch,
        "newly_sampled": newly_sampled,
        "validation_items": state["validation_items"],
        "prompt_word_count": len((AR_DIR / "prompt.txt").read_text(encoding="utf-8").split()),
        "llm_stats": llm_client.get_llm_stats(),
        "results": results,
    }
    (AR_DIR / "last_batch.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
