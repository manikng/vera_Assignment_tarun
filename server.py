"""Zero-dependency HTTP server for the Magicpin Vera AI Challenge (v3.2 Hardened Hybrid)."""
from __future__ import annotations

import collections
import concurrent.futures
import hashlib
import hmac
import json
import math
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from bot import (
    ENGINE_VERSION,
    build_deterministic_action_reply,
    check_customer_consent,
    compose,
    compose_deterministic,
    compose_llm_reply,
    deterministic_conversation_id,
    digest_item,
    fmt_date,
    get_guardrail_stats,
    humanize_theme,
    offer_label,
    suppression_key,
)
from llm_client import clear_cache, get_llm_config, get_llm_stats

STARTED = time.monotonic()
LOCK = threading.RLock()
SCOPES = {"category", "merchant", "customer", "trigger"}
_MAX_CONVERSATIONS = 5000
_MAX_TICKS = 5000
_MAX_CONTEXTS = 5000
_MAX_REPEAT_KEYS = 50000
_MAX_SUPPRESSIONS = 50000
_MAX_AVAILABLE_TRIGGERS = 500
_MAX_ID_LEN = 256
_MAX_MESSAGE_LEN = 4000

contexts: dict[tuple[str, str], dict[str, Any]] = {}
sent_suppressions: collections.OrderedDict[str, None] = collections.OrderedDict()
ended_conversations: collections.OrderedDict[str, None] = collections.OrderedDict()
opted_out_merchants: set[str] = set()
opted_out_customers: set[tuple[str, str]] = set()
merchant_auto_replies: collections.OrderedDict[tuple[str, str], int] = collections.OrderedDict()
conv_repeat_counts: collections.OrderedDict[tuple[str, str], int] = collections.OrderedDict()
conversations: collections.OrderedDict[str, dict[str, Any]] = collections.OrderedDict()
processed_ticks: collections.OrderedDict[str, None] = collections.OrderedDict()
_TEARDOWN_EPOCH = 0

# Single bounded executor shared across ticks so slow urllib calls cannot leak threads per tick.
_TICK_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="vera-tick")

_AUTO_MARKERS = (
    "thank you for contacting",
    "thanks for contacting",
    "thank you for reaching out",
    "thanks for reaching out",
    "thanks for your message",
    "thank you for your message",
    "our team will respond",
    "our team will get back",
    "will get back to you",
    "reply as soon as possible",
    "automated assistant",
    "automated message",
    "we are currently closed",
    "we're currently closed",
    "we are unavailable",
    "away right now",
    "outside business hours",
    "your call is important",
    "aapki jaankari ke liye",
    "abhi band hai",
    "hum jaldi contact",
    "auto-reply",
    "auto reply",
)

_EXPLICIT_STOP_RE = re.compile(
    r"^(?:please\s+)?(?:stop|unsubscribe|opt\s*out)[.!\s]*$"
    r"|\b(?:unsubscribe|opt\s*out|remove\s+me|do\s+not\s+(?:contact|message|text)|don'?t\s+(?:contact|message|text)|"
    r"stop\s+(?:messaging|sending|spamming|calling|texting)|useless\s+spam|leave\s+me\s+alone|"
    r"not\s+interested|no\s+thanks|band\s+karo|mat\s+bhejo|block\s+kar(?:\s+dunga|\s+dungi)?)\b",
    re.IGNORECASE,
)
_HARD_OPTOUT_RE = re.compile(
    r"^(?:please\s+)?(?:stop|unsubscribe|opt\s*out)[.!\s]*$"
    r"|\b(?:unsubscribe|opt\s*out|remove\s+me|do\s+not\s+(?:contact|message|text)|don'?t\s+(?:contact|message|text)|"
    r"stop\s+(?:messaging|sending|spamming|calling|texting)|useless\s+spam|leave\s+me\s+alone|"
    r"band\s+karo|mat\s+bhejo|block\s+kar(?:\s+dunga|\s+dungi)?)\b",
    re.IGNORECASE,
)
_SEVERE_ABUSE_TOKENS = {
    "fuck", "fucking", "bastard", "idiot", "moron", "scammer", "bakwas", "chutiya", "harami",
}
_SOFT_NEGATIVE_RE = re.compile(
    r"\b(?:not\s+now|maybe\s+later|next\s+week|don'?t\s+want|do\s+not\s+want|"
    r"baad\s+mein|abhi\s+nahi|kal\s+baat|call\s+later|i'?m\s+busy|am\s+busy)\b"
    r"|^(?:no|nope|nahi|na|later|busy)[.!\s]*$",
    re.IGNORECASE,
)
_NEGATED_ACTION_RE = re.compile(
    r"\b(?:don'?t|do\s+not|not|never|shouldn'?t|won'?t)\b.{0,20}\b(?:do\s+it|proceed|go\s+ahead|send|book|confirm)\b",
    re.IGNORECASE,
)
_POSITIVE_PHRASES_RE = re.compile(
    r"\b(?:go\s+ahead|let'?s\s+do\s+it|let\s+us\s+do\s+it|proceed|please\s+send|send\s+(?:me|the|it)|"
    r"share\s+(?:me|the|it)|draft\s+(?:it|the)|make\s+it|sounds\s+good|ok\s+do|yes\s+please|"
    r"what'?s\s+next|want\s+to\s+join|judrna\s+hai|count\s+me\s+in|i'?m\s+in|im\s+in|"
    r"show\s+me|book\s+it|reserve\s+it|hold\s+it|haan|bhej\s+do|bhejo|banao|chalo|zaroor|"
    r"theek\s+hai|thik\s+hai|ready\s+to\s+start|(?<!to\s)(?<!will\s)confirm(?!\s+(?:with|later|tomorrow|next)))\b"
    r"|^(?:yes|yep|yeah|sure|okay|ok|haan|ha|karo|do\s+it|done|confirm)[.!,]*$",
    re.IGNORECASE,
)
_DEFERRED_CONFIRM_RE = re.compile(
    r"\b(?:need\s+to|have\s+to|will|let\s+me|must|gotta)\s+confirm\b|\bconfirm\s+(?:with|later|tomorrow|next)\b",
    re.IGNORECASE,
)
_OBJECTION_PHRASES = (
    "too expensive", "too costly", "over budget", "budget is", "price is high",
    "can't afford", "cannot afford", "mahanga", "mehenga", "too much price", "costly",
)
_TAX_LEGAL_OFFTOPIC = ("gst", "tax filing", "income tax", "itr", "accounting", "legal advice", "court case")
_GENERAL_OFFTOPIC = (
    "personal loan", "home loan", "insurance claim", "crypto", "bitcoin",
    "stock tip", "weather forecast", "cricket score", "recipe", "homework",
    "visa", "passport", "unrelated",
)
_TAX_LEGAL_OFFTOPIC_RE = re.compile(r"\b(?:" + "|".join(re.escape(x) for x in _TAX_LEGAL_OFFTOPIC) + r")\b", re.IGNORECASE)
_GENERAL_OFFTOPIC_RE = re.compile(r"\b(?:" + "|".join(re.escape(x) for x in _GENERAL_OFFTOPIC) + r")\b", re.IGNORECASE)
_AMBIGUOUS_FILLERS = {
    "maybe", "hmm", "hm", "hmmm", "k", "kk", "oh", "ah", "alright", "not sure",
    "idk", "whatever", "this is useless",
}


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_date(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result
    except ValueError:
        return None


def _norm_text(value: str) -> str:
    return " ".join(value.lower().split())


def _first_sentence(text: str, limit: int = 140) -> str:
    """Split on real sentence boundaries and truncate cleanly on a word boundary."""
    clean = " ".join(text.split())
    abbrev = r"(?<!\bDr)(?<!\bMr)(?<!\bMrs)(?<!\bMs)(?<!\bJr)(?<!\bRs)(?<!\bvs)(?<!\be\.g)(?<!\bi\.e)(?<!\bp)(?<!\bNo)"
    parts = re.split(rf"{abbrev}(?<!\d)\.\s+", clean, maxsplit=1)
    first = parts[0].strip() if parts else clean
    if len(first) <= limit:
        return first
    cut = first[:limit].rsplit(" ", 1)[0].strip()
    return cut or first[:limit]


def _already_sent(sent_bodies: list[str], candidate: str) -> bool:
    norm_cand = _norm_text(candidate)
    return any(_norm_text(prev) == norm_cand for prev in sent_bodies)


def _match_customer_slot(text: str, payload: dict[str, Any]) -> str | None:
    slots = payload.get("available_slots") or payload.get("next_session_options") or []
    if not isinstance(slots, list):
        return None
    labels = [str(item.get("label")).strip() for item in slots if isinstance(item, dict) and str(item.get("label") or "").strip()]
    if not labels:
        return None
    t = text.strip().lower()
    if t in {"1", "option 1", "slot 1", "first", "first one"} and len(labels) >= 1:
        return labels[0]
    if t in {"2", "option 2", "slot 2", "second", "second one"} and len(labels) >= 2:
        return labels[1]
    for lbl in labels:
        if lbl.lower() in t:
            return lbl
    # Prefer matching explicit time tokens (e.g., "6pm", "5pm") before day tokens to disambiguate same-day slots.
    time_hits = [lbl for lbl in labels if any(tok in t for tok in re.findall(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b", lbl.lower()))]
    if len(time_hits) == 1:
        return time_hits[0]
    day_hits = []
    for lbl in labels:
        day_parts = lbl.split(",")[0].strip().lower().split()
        if day_parts and re.search(rf"\b{re.escape(day_parts[0])}\b", t):
            day_hits.append(lbl)
    if len(day_hits) == 1:
        return day_hits[0]
    return None


def _num_val(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _answer_merchant_question(state: dict[str, Any], text: str) -> str:
    trigger = state.get("trigger") or {}
    payload = trigger.get("payload") if isinstance(trigger.get("payload"), dict) else {}
    merchant = state.get("merchant") or {}
    category = state.get("category") or {}
    perf = merchant.get("performance") if isinstance(merchant.get("performance"), dict) else {}
    peer = category.get("peer_stats") if isinstance(category.get("peer_stats"), dict) else {}
    sub = merchant.get("subscription") if isinstance(merchant.get("subscription"), dict) else {}
    identity = merchant.get("identity") if isinstance(merchant.get("identity"), dict) else {}
    digest = digest_item(category, trigger) if category and trigger else {}
    raw_offers = merchant.get("offers") if isinstance(merchant.get("offers"), list) else []
    offers = [
        offer_label(o)
        for o in raw_offers
        if isinstance(o, dict) and str(o.get("status", "active")).lower() in {"active", "live", "published"}
    ]
    offers = [o for o in offers if o]

    if any(k in text for k in ("price", "cost", "how much", "amount", "fee", "charge")):
        if payload.get("renewal_amount") is not None:
            amt = str(payload["renewal_amount"]).strip()
            return f"The supplied renewal amount is {amt if '₹' in amt else '₹' + amt}."
        if payload.get("fee"):
            return f"The supplied fee is {str(payload['fee']).replace('_', ' ')}."
        if digest.get("actionable") and "₹" in str(digest.get("actionable")):
            return f"From the supplied notice: {digest['actionable']}."
        if offers:
            return f"Your active offer on file is {', '.join(offers[:2])}."
        if payload.get("intent_topic"):
            return f"The active topic is {str(payload['intent_topic']).replace('_', ' ')}. I don’t have a price or schedule in the supplied context yet."
        return "I don’t have a price or fee in the supplied context to answer that accurately."

    if any(k in text for k in ("when", "date", "deadline", "expire", "renew", "days left", "days remaining")):
        if payload.get("days_remaining") is not None:
            return f"The supplied context shows your plan is due in {payload['days_remaining']} days."
        if payload.get("deadline_iso"):
            return f"The supplied deadline is {fmt_date(payload['deadline_iso'])}."
        if payload.get("date"):
            return f"The supplied date is {fmt_date(payload['date'])}."
        if digest.get("date"):
            return f"The supplied date is {fmt_date(digest['date'])}."
        if sub.get("days_remaining") is not None:
            return f"Your {sub.get('plan', 'current')} plan shows {sub['days_remaining']} days remaining."

    if any(k in text for k in ("ctr", "views", "calls", "performance", "stats", "benchmark", "peer")):
        bits = []
        if _num_val(perf.get("views")):
            bits.append(f"{int(perf['views']):,} views")
        if _num_val(perf.get("calls")):
            bits.append(f"{int(perf['calls'])} calls")
        if _num_val(perf.get("ctr")):
            ctr_pct = perf["ctr"] * 100 if abs(perf["ctr"]) <= 1 else perf["ctr"]
            ctr_str = f"{ctr_pct:.1f}% CTR"
            if _num_val(peer.get("avg_ctr")):
                p_pct = peer["avg_ctr"] * 100 if abs(peer["avg_ctr"]) <= 1 else peer["avg_ctr"]
                ctr_str += f" (peer avg {p_pct:.1f}%)"
            bits.append(ctr_str)
        if bits:
            return f"Your supplied 30-day snapshot shows {', '.join(bits)}."

    if any(k in text for k in ("batch", "molecule", "recall", "manufacturer")):
        raw_batches = payload.get("affected_batches")
        batches = ", ".join(map(str, raw_batches if isinstance(raw_batches, list) else ([raw_batches] if raw_batches else [])))
        if batches or payload.get("molecule"):
            return f"The alert lists {payload.get('molecule', 'the recalled item')} batches {batches or 'unspecified'}" + (f" ({payload['manufacturer']})" if payload.get("manufacturer") else "") + "."

    if any(k in text for k in ("source", "citation", "study", "paper", "circular", "proof", "where did")):
        if digest.get("source"):
            return f"The source on file is: {digest['source']}."

    if any(k in text for k in ("verify", "verified", "verification")):
        if identity.get("verified") is False:
            path = str(payload.get("verification_path") or "your Google Business Profile").replace("_", " ")
            return f"Your Google listing is currently unverified. Available route on file: {path}."
        if identity.get("verified") is True:
            return "Your Google listing is marked verified in the supplied context."

    raw_reviews = merchant.get("review_themes") if isinstance(merchant.get("review_themes"), list) else []
    if any(k in text for k in ("review", "feedback", "complaint")) and raw_reviews:
        top = raw_reviews[0]
        if isinstance(top, dict) and top.get("theme"):
            return f"The top review theme on file is {humanize_theme(top['theme'])} ({top.get('occurrences_30d', '?')} mentions in 30 days)."

    if payload.get("intent_topic"):
        return f"The active topic is {str(payload['intent_topic']).replace('_', ' ')}. I don’t have a price or schedule in the supplied context yet."
    return "I don’t have enough verified detail in the supplied context to answer that accurately."


def _is_relevant_to_context(state: dict[str, Any], keywords: tuple[str, ...], text: str) -> bool:
    """Don't treat a keyword (e.g. 'gst') as off-topic when the active trigger/digest covers it."""
    trigger = state.get("trigger") or {}
    category = state.get("category") or {}
    digest = digest_item(category, trigger) if category and trigger else {}
    hay = (str(trigger.get("kind") or "") + " " + json.dumps(digest, ensure_ascii=False)).lower()
    return any(re.search(rf"\b{re.escape(k)}\b", text) and re.search(rf"\b{re.escape(k)}\b", hay) for k in keywords)


def _mark_lru_set(store: collections.OrderedDict[str, None], key: str, max_size: int) -> None:
    store[key] = None
    store.move_to_end(key)
    while len(store) > max_size:
        store.popitem(last=False)


def _inc_lru_count(store: collections.OrderedDict[tuple[str, str], int], key: tuple[str, str], max_size: int) -> int:
    val = store.get(key, 0) + 1
    store[key] = val
    store.move_to_end(key)
    while len(store) > max_size:
        store.popitem(last=False)
    return val


def _bound_ordered_dict(store: collections.OrderedDict[str, Any], max_size: int) -> None:
    while len(store) > max_size:
        store.popitem(last=False)


def _store_and_return(state: dict[str, Any], turn_key: str | None, response: dict[str, Any]) -> dict[str, Any]:
    if response.get("action") == "send" and response.get("body"):
        state.setdefault("sent_bodies", []).append(response["body"])
        state["sent_bodies"] = state["sent_bodies"][-30:]
    if turn_key:
        cache = state.setdefault("reply_results", {})
        cache[turn_key] = response
        if len(cache) > 50:
            oldest = next(iter(cache))
            del cache[oldest]
    return response


def _try_llm_reply_locked(
    conversation_id: str,
    turn_key: str | None,
    state_copy: dict[str, Any],
    message: str,
    from_role: str,
    is_commitment: bool,
    fallback_fn: Any,
) -> dict[str, Any]:
    """Run LLM reply outside LOCK, then safely re-validate state, opt-outs, and cache before committing."""
    llm_resp = compose_llm_reply(state_copy, message, from_role, is_commitment=is_commitment, llm_timeout=6.0)
    with LOCK:
        state = conversations.get(conversation_id)
        if state is None:
            return {"action": "end", "rationale": "Conversation state was cleared; no message sent."}
        if turn_key and turn_key in (state.get("reply_results") or {}):
            return state["reply_results"][turn_key]
        mid = state.get("merchant_id") or ""
        cid = state.get("customer_id")
        if (
            state.get("ended")
            or conversation_id in ended_conversations
            or (mid and mid in opted_out_merchants)
            or (from_role == "customer" and cid and (mid, cid) in opted_out_customers)
        ):
            return _store_and_return(
                state,
                turn_key,
                {"action": "end", "rationale": "Conversation closed or recipient opted out while composing reply."},
            )
        if llm_resp and llm_resp.get("action") == "send" and not _already_sent(state.get("sent_bodies") or [], llm_resp["body"]):
            return _store_and_return(state, turn_key, llm_resp)
        response = fallback_fn(state)
        return _store_and_return(state, turn_key, response)


def _reply(
    message: str,
    conversation_id: str,
    merchant_id: str,
    from_role: str = "merchant",
    turn_number: int | None = None,
    customer_id: str | None = None,
) -> tuple[int, dict[str, Any]]:
    text = _norm_text(message)
    with LOCK:
        existing = conversations.get(conversation_id)
        if existing is not None:
            owner_mid = existing.get("merchant_id")
            if owner_mid and owner_mid != merchant_id:
                return 409, {"error": "conversation_merchant_mismatch"}
            owner_cid = existing.get("customer_id")
            if customer_id and owner_cid and owner_cid != customer_id:
                return 409, {"error": "conversation_customer_mismatch"}
            conversations.move_to_end(conversation_id)
            state = existing
        else:
            state = {
                "merchant_id": merchant_id,
                "customer_id": customer_id,
                "messages": [],
                "auto_count": 0,
                "sent_bodies": [],
                "ended": False,
            }
            conversations[conversation_id] = state
            _bound_ordered_dict(conversations, _MAX_CONVERSATIONS)

        # Validate customer ownership before attaching/syncing profile.
        eff_cid = customer_id or state.get("customer_id")
        if eff_cid:
            crec = contexts.get(("customer", eff_cid))
            if crec and isinstance(crec["payload"], dict):
                cmid = crec["payload"].get("merchant_id")
                if cmid and cmid != merchant_id:
                    return 409, {"error": "customer_merchant_mismatch"}
                state["customer"] = crec["payload"]
            state["customer_id"] = eff_cid
            if from_role == "customer":
                customer_id = eff_cid

        # Always sync the LATEST pushed contexts so Phase 3 mid-test updates take effect immediately.
        mrec = contexts.get(("merchant", merchant_id))
        if mrec and isinstance(mrec["payload"], dict):
            state["merchant"] = mrec["payload"]
            slug = mrec["payload"].get("category_slug")
            if isinstance(slug, str) and slug and ("category", slug) in contexts:
                state["category"] = contexts[("category", slug)]["payload"]
        trig_id = (state.get("trigger") or {}).get("id")
        if isinstance(trig_id, str) and trig_id and ("trigger", trig_id) in contexts:
            state["trigger"] = contexts[("trigger", trig_id)]["payload"]

        result_cache = state.setdefault("reply_results", {})
        turn_key = str(turn_number) if turn_number is not None else None
        if turn_key and turn_key in result_cache:
            return 200, result_cache[turn_key]

        state["messages"].append(message)
        state["messages"] = state["messages"][-20:]

        if _EXPLICIT_STOP_RE.search(text):
            state["ended"] = True
            _mark_lru_set(ended_conversations, conversation_id, _MAX_SUPPRESSIONS)
            if _HARD_OPTOUT_RE.search(text):
                if from_role == "merchant":
                    opted_out_merchants.add(merchant_id)
                elif customer_id:
                    opted_out_customers.add((merchant_id, customer_id))
            return 200, _store_and_return(
                state,
                turn_key,
                {
                    "action": "end",
                    "rationale": "The recipient explicitly declined or opted out; closing conversation and honoring the request.",
                },
            )

        if (
            state.get("ended")
            or conversation_id in ended_conversations
            or merchant_id in opted_out_merchants
            or (from_role == "customer" and customer_id and (merchant_id, customer_id) in opted_out_customers)
        ):
            return 200, _store_and_return(
                state,
                turn_key,
                {"action": "end", "rationale": "This conversation is closed or the recipient opted out; no further messages will be sent."},
            )

        def send_once(st: dict[str, Any], body: str, cta: str, rationale: str) -> dict[str, Any]:
            if _already_sent(st.get("sent_bodies") or [], body):
                return {
                    "action": "wait",
                    "wait_seconds": 1800,
                    "rationale": "A verbatim response was already sent in this conversation; pausing to avoid repetition.",
                }
            return {"action": "send", "body": body, "cta": cta, "rationale": rationale}

        # Auto-reply detection:
        # 1) Known WA Business auto-reply markers tracked across merchant threads (3x -> end).
        # 2) Non-marker verbatim repetition (>=15 chars) scoped to THIS conversation only (3x -> end).
        msg_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        is_auto_marker = any(marker in text for marker in _AUTO_MARKERS)
        if is_auto_marker:
            state["auto_count"] += 1
            m_count = _inc_lru_count(merchant_auto_replies, (merchant_id, msg_hash), _MAX_REPEAT_KEYS)
            if state["auto_count"] >= 3 or m_count >= 3:
                state["ended"] = True
                _mark_lru_set(ended_conversations, conversation_id, _MAX_SUPPRESSIONS)
                return 200, _store_and_return(
                    state,
                    turn_key,
                    {"action": "end", "rationale": "Repeated canned auto-reply detected (3x); ending cleanly instead of burning turns."},
                )
            return 200, _store_and_return(
                state,
                turn_key,
                {"action": "wait", "wait_seconds": 14400, "rationale": "Detected WhatsApp Business auto-reply; waiting 4 hours for the owner instead of treating it as real intent."},
            )

        if len(text) >= 15:
            c_count = _inc_lru_count(conv_repeat_counts, (conversation_id, msg_hash), _MAX_REPEAT_KEYS)
            if c_count >= 3:
                state["ended"] = True
                _mark_lru_set(ended_conversations, conversation_id, _MAX_SUPPRESSIONS)
                return 200, _store_and_return(
                    state,
                    turn_key,
                    {"action": "end", "rationale": "Same message repeated verbatim 3 times in this conversation; treating as auto-reply and exiting cleanly."},
                )

        tokens = set(re.findall(r"[a-z]+", text))
        # Abuse without explicit opt-out: de-escalate politely and stay open (supports Phase 4 Replay #3).
        if tokens.intersection(_SEVERE_ABUSE_TOKENS):
            return 200, _store_and_return(
                state,
                turn_key,
                send_once(
                    state,
                    "Understood — I want to be respectful of your time and stay focused on your business listing. Let me know if you'd like to continue, or reply STOP anytime to opt out.",
                    "binary_yes_no",
                    "Responded calmly to abusive message without escalating or permanently closing out a follow-up question.",
                ),
            )

        is_question = "?" in text or bool(
            re.search(r"\b(?:how\s+much|what\s+is|what'?s|how\s+does|can\s+you\s+explain|more\s+information|details|when\s+is|where\s+is|which\s+one)\b", text)
        )
        negative = bool(_SOFT_NEGATIVE_RE.search(text))
        positive = (
            bool(_POSITIVE_PHRASES_RE.search(text))
            and not negative
            and not _NEGATED_ACTION_RE.search(text)
            and not _DEFERRED_CONFIRM_RE.search(text)
            and not is_question
        )
        is_ambiguous = text in _AMBIGUOUS_FILLERS or len(text) <= 2

        state_copy = {
            "category": state.get("category"),
            "merchant": state.get("merchant"),
            "trigger": state.get("trigger"),
            "customer": state.get("customer"),
            "sent_bodies": list(state.get("sent_bodies") or []),
            "messages": list(state.get("messages") or []),
        }

        if from_role == "customer":
            trigger = state.get("trigger") or {}
            payload = trigger.get("payload") if isinstance(trigger.get("payload"), dict) else {}
            chosen_slot = _match_customer_slot(text, payload)
            if negative:
                return 200, _store_and_return(
                    state,
                    turn_key,
                    {"action": "end", "rationale": "The customer declined; closing this customer thread without further promotional follow-up."},
                )
            if any(x in text for x in _OBJECTION_PHRASES):
                return 200, _store_and_return(
                    state,
                    turn_key,
                    send_once(
                        state,
                        "Understood. I don’t have a lower price in the supplied details, so I won’t guess. Reply YES if you'd like me to check with the business for options.",
                        "binary_yes_no",
                        "Acknowledged the price concern without fabricating a discount.",
                    ),
                )
            if chosen_slot:
                m_ident = (state.get("merchant") or {}).get("identity") if isinstance(state.get("merchant"), dict) else None
                biz = str(m_ident.get("name") or "the team") if isinstance(m_ident, dict) else "the team"
                return 200, _store_and_return(
                    state,
                    turn_key,
                    send_once(
                        state,
                        f"Done — noted your preference for {chosen_slot} with {biz}. I'll pass this along so the team can confirm your booking.",
                        "none",
                        "Captured the customer's exact slot selection and moved straight to booking confirmation.",
                    ),
                )
            if positive:
                def _cust_pos_fb(st: dict[str, Any]) -> dict[str, Any]:
                    trig = st.get("trigger") if isinstance(st.get("trigger"), dict) else {}
                    pl = trig.get("payload") if isinstance(trig.get("payload"), dict) else {}
                    slots = pl.get("available_slots") or pl.get("next_session_options") or []
                    labels = [str(item.get("label")) for item in slots if isinstance(item, dict) and item.get("label")] if isinstance(slots, list) else []
                    if labels:
                        body = "Done — I'll pass your request along. Confirm which slot you prefer: " + " or ".join(labels[:2]) + "."
                        cta = "multi_choice_slot"
                    else:
                        body = "Done — I'll pass your request to the team now. Reply with your preferred day or time to confirm."
                        cta = "open_ended"
                    return send_once(st, body, cta, "Acknowledged customer commitment and moved immediately to slot confirmation.")
                if not get_llm_config()["enabled"]:
                    return 200, _store_and_return(state, turn_key, _cust_pos_fb(state))
            elif is_question:
                def _cust_q_fb(st: dict[str, Any]) -> dict[str, Any]:
                    trig = st.get("trigger") if isinstance(st.get("trigger"), dict) else {}
                    pl = trig.get("payload") if isinstance(trig.get("payload"), dict) else {}
                    service = str(pl.get("service_due") or "").replace("_", " ").casefold()
                    raw_offers = (st.get("merchant") or {}).get("offers") if isinstance(st.get("merchant"), dict) else None
                    offers = raw_offers if isinstance(raw_offers, list) else []
                    relevant = next(
                        (
                            item
                            for item in offers
                            if isinstance(item, dict)
                            and str(item.get("status", "active")).lower() in {"active", "live", "published"}
                            and service
                            and service in str(item.get("title") or item.get("service") or "").casefold()
                        ),
                        None,
                    )
                    if relevant and relevant.get("price") is not None:
                        p_str = str(relevant["price"]).strip()
                        p_disp = p_str if "₹" in p_str else f"₹{p_str}"
                        answer = f"The supplied offer for {relevant.get('title') or relevant.get('service')} is {p_disp}."
                    elif relevant and relevant.get("title"):
                        answer = f"The active offer on file is {relevant['title']}."
                    elif not any(x in text for x in ("price", "how much", "cost")) and (pl.get("appointment_time") or pl.get("appointment_at")):
                        raw_appt = str(pl.get("appointment_time") or pl.get("appointment_at"))
                        answer = f"Your appointment time on file is {fmt_date(raw_appt) if 'T' in raw_appt else raw_appt}."
                    else:
                        answer = "I don’t have that detail in the supplied merchant context."
                    return send_once(
                        st,
                        answer + " Want me to check with the business to confirm?",
                        "binary_yes_no",
                        "Answered strictly from stored context and flagged missing facts honestly.",
                    )
                if not get_llm_config()["enabled"]:
                    return 200, _store_and_return(state, turn_key, _cust_q_fb(state))
            else:
                return 200, _store_and_return(
                    state,
                    turn_key,
                    {"action": "wait", "wait_seconds": 1800, "rationale": "The customer’s intent is unclear; pausing rather than sending an unrequested follow-up."},
                )
        else:
            # Merchant-facing deterministic fast paths
            if negative:
                return 200, _store_and_return(
                    state,
                    turn_key,
                    {"action": "wait", "wait_seconds": 86400, "rationale": "Merchant is not ready right now; backing off 24 hours without pressure."},
                )
            if any(x in text for x in _OBJECTION_PHRASES):
                return 200, _store_and_return(
                    state,
                    turn_key,
                    send_once(
                        state,
                        "Understood — I won’t assume a budget or invent a discount. Share the price ceiling you're comfortable with and I'll tailor the next draft to fit.",
                        "open_ended",
                        "Acknowledged price objection cleanly without fabricating offers.",
                    ),
                )
            is_tax_offtopic = bool(_TAX_LEGAL_OFFTOPIC_RE.search(text)) and not _is_relevant_to_context(state, _TAX_LEGAL_OFFTOPIC, text)
            is_gen_offtopic = bool(_GENERAL_OFFTOPIC_RE.search(text)) and not _is_relevant_to_context(state, _GENERAL_OFFTOPIC, text)
            if is_tax_offtopic or is_gen_offtopic:
                topic = str((state.get("trigger") or {}).get("kind") or "").replace("_", " ")
                redirect = (
                    f" Coming back to your {topic} update — reply CONFIRM to proceed with the draft."
                    if topic
                    else " Coming back to your business listing update — reply CONFIRM when you want to proceed."
                )
                prefix = (
                    "I'll have to leave that to your CA or advisor — that's outside what I handle here."
                    if is_tax_offtopic
                    else "That's outside what I handle here — I stay focused on your business profile and customer growth."
                )
                return 200, _store_and_return(
                    state,
                    turn_key,
                    send_once(
                        state,
                        prefix + redirect,
                        "binary_confirm_cancel",
                        "Politely declined out-of-scope request and redirected back to the active merchant thread.",
                    ),
                )
            if not positive and not is_question and is_ambiguous:
                return 200, _store_and_return(
                    state,
                    turn_key,
                    {"action": "wait", "wait_seconds": 1800, "rationale": "The reply is ambiguous; pausing briefly instead of guessing at intent."},
                )

    # Execute LLM-assisted paths outside LOCK with safe re-validation on re-entry.
    if from_role == "customer":
        if positive:
            return 200, _try_llm_reply_locked(conversation_id, turn_key, state_copy, message, from_role, True, _cust_pos_fb)
        return 200, _try_llm_reply_locked(conversation_id, turn_key, state_copy, message, from_role, False, _cust_q_fb)

    if positive:
        def _mx_pos_fb(st: dict[str, Any]) -> dict[str, Any]:
            det_action = build_deterministic_action_reply(st, message)
            return send_once(st, det_action["body"], det_action["cta"], det_action["rationale"])
        return 200, _try_llm_reply_locked(conversation_id, turn_key, state_copy, message, from_role, True, _mx_pos_fb)

    if is_question:
        def _mx_q_fb(st: dict[str, Any]) -> dict[str, Any]:
            answer = _answer_merchant_question(st, text)
            return send_once(
                st,
                answer + " Reply with the specific detail you'd like to confirm.",
                "open_ended",
                "Answered strictly from stored context without fabricating unavailable facts.",
            )
        return 200, _try_llm_reply_locked(conversation_id, turn_key, state_copy, message, from_role, False, _mx_q_fb)

    def _mx_open_fb(st: dict[str, Any]) -> dict[str, Any]:
        trigger_kind = str((st.get("trigger") or {}).get("kind") or "").lower()
        if trigger_kind in {"curious_ask_due", "active_planning_intent", "dormant_with_vera"}:
            det_action = build_deterministic_action_reply(st, message)
            return send_once(st, det_action["body"], det_action["cta"], det_action["rationale"])
        return {"action": "wait", "wait_seconds": 1800, "rationale": "The reply is ambiguous; pausing briefly instead of guessing at intent."}

    return 200, _try_llm_reply_locked(conversation_id, turn_key, state_copy, message, from_role, False, _mx_open_fb)


def _check_optional_bearer(handler: BaseHTTPRequestHandler, env_var: str) -> bool:
    expected = os.getenv(env_var, "").strip()
    if not expected:
        return True
    auth = handler.headers.get("Authorization", "")
    parts = auth.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    return hmac.compare_digest(parts[1].strip(), expected)


class Handler(BaseHTTPRequestHandler):
    server_version = "VeraBot"
    sys_version = ""
    timeout = 15

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, status: int, data: dict[str, Any]) -> None:
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length", "").strip()
        if not raw_length.isascii() or not raw_length.isdigit():
            raise ValueError("invalid Content-Length")
        size = int(raw_length)
        if size <= 0 or size > 500_000:
            raise ValueError("request body must be between 1 and 500000 bytes")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise ValueError("incomplete request body")
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise ValueError("body must be valid UTF-8 JSON within nesting limits")
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        return body

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        try:
            if path in {"/", "/health"}:
                cfg = get_llm_config()
                self._send(
                    200,
                    {
                        "service": "Vera AI Challenge Bot",
                        "status": "ok",
                        "version": ENGINE_VERSION,
                        "llm_enabled": cfg["enabled"],
                        "llm_stats": get_llm_stats(),
                        "guardrail_rejects": get_guardrail_stats(),
                        "endpoints": [
                            "GET /v1/healthz",
                            "GET /v1/metadata",
                            "POST /v1/context",
                            "POST /v1/tick",
                            "POST /v1/reply",
                            "POST /v1/teardown",
                        ],
                    },
                )
            elif path == "/v1/healthz":
                with LOCK:
                    counts = {scope: 0 for scope in SCOPES}
                    for scope, _ in contexts:
                        counts[scope] += 1
                self._send(
                    200,
                    {
                        "status": "ok",
                        "uptime_seconds": int(time.monotonic() - STARTED),
                        "contexts_loaded": counts,
                    },
                )
            elif path == "/v1/metadata":
                cfg = get_llm_config()
                team_members_raw = os.getenv("TEAM_MEMBERS", "Tarun Yadav")
                team_members = [x.strip() for x in team_members_raw.split(",") if x.strip()]
                model_name = cfg["model"] if cfg["enabled"] else f"hybrid-rules-v{ENGINE_VERSION}"
                self._send(
                    200,
                    {
                        "team_name": os.getenv("TEAM_NAME", "Tarun Yadav"),
                        "team_members": team_members,
                        "model": model_name,
                        "approach": (
                            f"Hybrid {model_name} composer with derived peer benchmarks, conversation-history continuity, "
                            "strict provenance & injection guardrails, stateful multi-turn action mode, and deterministic fallback"
                        ),
                        "contact_email": os.getenv("CONTACT_EMAIL", "tarunyadav_23cs436@dtu.ac.in"),
                        "version": ENGINE_VERSION,
                        "submitted_at": os.getenv("SUBMITTED_AT", "2026-12-10T08:30:00Z"),
                    },
                )
            else:
                self._send(404, {"error": "not_found"})
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path not in {"/v1/context", "/v1/tick", "/v1/reply", "/v1/teardown"}:
            self._send(404, {"error": "not_found"})
            return
        auth_env = "TEARDOWN_TOKEN" if (path == "/v1/teardown" and os.getenv("TEARDOWN_TOKEN", "").strip()) else "BOT_AUTH_TOKEN"
        if not _check_optional_bearer(self, auth_env):
            self._send(401, {"error": "unauthorized"})
            return
        try:
            body = self._body()
        except ValueError as exc:
            self._send(400, {"error": "invalid_request", "details": str(exc)})
            return
        try:
            if path == "/v1/context":
                self._context(body)
            elif path == "/v1/tick":
                self._tick(body)
            elif path == "/v1/reply":
                self._reply(body)
            elif path == "/v1/teardown":
                global _TEARDOWN_EPOCH
                with LOCK:
                    _TEARDOWN_EPOCH += 1
                    contexts.clear()
                    sent_suppressions.clear()
                    ended_conversations.clear()
                    opted_out_merchants.clear()
                    opted_out_customers.clear()
                    merchant_auto_replies.clear()
                    conv_repeat_counts.clear()
                    conversations.clear()
                    processed_ticks.clear()
                clear_cache()
                self._send(200, {"accepted": True, "cleared": True})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            print(f"[server] error on {path}: {type(exc).__name__}", file=sys.stderr, flush=True)
            self._send(500, {"error": "internal_error"})

    def _context(self, body: dict[str, Any]) -> None:
        scope, raw_cid, version, payload = (
            body.get("scope"),
            body.get("context_id"),
            body.get("version"),
            body.get("payload"),
        )
        if not isinstance(scope, str) or scope not in SCOPES:
            self._send(
                400,
                {
                    "accepted": False,
                    "reason": "invalid_scope",
                    "details": "scope must be category, merchant, customer, or trigger",
                },
            )
            return
        if (
            not isinstance(raw_cid, str)
            or not raw_cid.strip()
            or len(raw_cid.strip()) > _MAX_ID_LEN
            or not isinstance(version, int)
            or isinstance(version, bool)
            or not (1 <= version <= 1_000_000_000)
            or not isinstance(payload, dict)
        ):
            self._send(
                400,
                {
                    "accepted": False,
                    "reason": "invalid_context",
                    "details": "context_id, positive integer version, and object payload are required",
                },
            )
            return
        cid = raw_cid.strip()
        key = (scope, cid)
        with LOCK:
            current = contexts.get(key)
            if current and version < current["version"]:
                self._send(
                    409,
                    {"accepted": False, "reason": "stale_version", "current_version": current["version"]},
                )
                return
            if current and version == current["version"]:
                self._send(
                    200,
                    {"accepted": True, "ack_id": f"ack_{cid}_v{version}", "stored_at": current["stored_at"]},
                )
                return
            if current is None and len(contexts) >= _MAX_CONTEXTS:
                self._send(507, {"accepted": False, "reason": "context_capacity_exceeded"})
                return
            stored_at = _utcnow()
            contexts[key] = {"version": version, "payload": payload, "stored_at": stored_at}
        self._send(200, {"accepted": True, "ack_id": f"ack_{cid}_v{version}", "stored_at": stored_at})

    def _tick(self, body: dict[str, Any]) -> None:
        tick_start = time.monotonic()
        now = _parse_date(body.get("now"))
        ids = body.get("available_triggers", [])
        if (
            not isinstance(body.get("now"), str)
            or now is None
            or not isinstance(ids, list)
            or len(ids) > _MAX_AVAILABLE_TRIGGERS
            or any(not isinstance(x, str) or len(x) > _MAX_ID_LEN for x in ids)
        ):
            self._send(
                400,
                {
                    "error": "invalid_request",
                    "details": "now must be an ISO timestamp and available_triggers a bounded list of ids",
                },
            )
            return

        ignore_expiry = os.getenv("IGNORE_TRIGGER_EXPIRY", "false").strip().lower() in {"1", "true", "yes"}
        norm_now = now.astimezone(timezone.utc).isoformat()
        clean_ids = tuple(sorted({x.strip() for x in ids if x.strip()}))

        with LOCK:
            start_epoch = _TEARDOWN_EPOCH
            snapshot = dict(contexts)
            version_map = {k: v["version"] for k, v in snapshot.items()}
            relevant_fp = tuple(
                sorted((s, c, ver) for (s, c), ver in version_map.items() if s != "trigger" or c in clean_ids)
            )
            tick_fingerprint = hashlib.sha256(
                json.dumps([norm_now, list(clean_ids), relevant_fp], separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            if tick_fingerprint in processed_ticks:
                self._send(200, {"actions": []})
                return
            current_suppressions = set(sent_suppressions)
            current_opted_out_m = set(opted_out_merchants)
            current_opted_out_c = set(opted_out_customers)
            current_ended = set(ended_conversations)

        def _validate_candidate(
            tid: str,
            store: dict[tuple[str, str], dict[str, Any]],
            opted_m: set[str],
            opted_c: set[tuple[str, str]],
            ended: set[str],
            supps: set[str],
        ) -> tuple[dict[str, Any] | None, bool]:
            rec = store.get(("trigger", tid))
            if not rec:
                return None, False
            trig = rec["payload"]
            if trig.get("id") and trig["id"] != tid:
                return None, False
            t_scope = trig.get("scope")
            if t_scope is not None and (not isinstance(t_scope, str) or t_scope not in ("merchant", "customer")):
                return None, False
            t_payload = trig.get("payload") if isinstance(trig.get("payload"), dict) else {}
            if t_payload.get("placeholder"):
                return None, False
            mid = trig.get("merchant_id") or t_payload.get("merchant_id")
            if not isinstance(mid, str) or not mid:
                return None, False
            m_rec = store.get(("merchant", mid))
            if not m_rec:
                return None, False
            merch = m_rec["payload"]
            sl = merch.get("category_slug")
            if not isinstance(sl, str) or not sl:
                return None, False
            c_rec = store.get(("category", sl))
            if not c_rec:
                return None, False
            exp = _parse_date(trig.get("expires_at"))
            if trig.get("expires_at") and exp is None:
                return None, False
            if not ignore_expiry and exp and now > exp:
                return None, True
            cid = trig.get("customer_id") or t_payload.get("customer_id")
            if cid is not None and not isinstance(cid, str):
                return None, False
            cust = store.get(("customer", cid), {}).get("payload") if cid else None
            if t_scope == "customer" and not cust:
                return None, False
            if cust and cust.get("merchant_id") != mid:
                return None, False
            if mid in opted_m or (cid and (mid, cid) in opted_c):
                return None, False
            conv_id = deterministic_conversation_id(mid, trig, cust)
            if conv_id in ended:
                return None, False
            if cust is not None and check_customer_consent(str(trig.get("kind") or "").lower(), merch, cust):
                return None, False
            det_res = compose_deterministic(c_rec["payload"], merch, trig, cust)
            if not det_res.get("send"):
                return None, False
            target_id = cust.get("customer_id") if cust else "merchant"
            s_key = f"{mid}:{target_id}:{suppression_key(trig, cust)}"
            if s_key in supps:
                return None, False
            raw_p = trig.get("urgency", 0)
            prio = int(raw_p) if _num_val(raw_p) else 0
            versions = (
                rec["version"],
                m_rec["version"],
                c_rec["version"],
                store.get(("customer", cid), {}).get("version") if cid else None,
            )
            return {
                "neg_priority": -prio, "tid": tid, "mid": mid, "cid": cid,
                "customer": cust, "trigger": trig, "merchant": merch,
                "category": c_rec["payload"], "det": det_res, "supp_key": s_key,
                "conv_id": conv_id, "versions": versions, "slug": sl,
            }, False

        # Phase A: Validate, filter, pre-check deterministic sendability, and rank BEFORE calling LLM.
        pre_candidates: list[dict[str, Any]] = []
        expired_skipped = 0
        for tid in clean_ids:
            cand, was_expired = _validate_candidate(
                tid, snapshot, current_opted_out_m, current_opted_out_c, current_ended, current_suppressions
            )
            if was_expired:
                expired_skipped += 1
            elif cand is not None:
                pre_candidates.append(cand)

        if expired_skipped:
            print(
                f"[server] skipped {expired_skipped} expired trigger(s) at now={norm_now} "
                "(set IGNORE_TRIGGER_EXPIRY=true only if testing with an unmocked real-time clock)",
                file=sys.stderr,
                flush=True,
            )

        chosen: list[dict[str, Any]] = []
        selected_recipients: set[tuple[str, str]] = set()
        for cand in sorted(pre_candidates, key=lambda r: (r["neg_priority"], r["tid"])):
            if len(chosen) >= 20:
                break
            recipient = (cand["mid"], cand["cid"] or "merchant")
            if recipient in selected_recipients:
                continue
            selected_recipients.add(recipient)
            chosen.append(cand)

        # Phase B: Compose via shared bounded pool (passing precomputed det to avoid recomputation).
        cfg = get_llm_config()
        composed_results: list[dict[str, Any]] = [c["det"] for c in chosen]
        if cfg["enabled"] and chosen:
            deadline = tick_start + 11.5
            future_map = {}
            for idx, cand in enumerate(chosen):
                remaining = deadline - time.monotonic()
                if remaining <= 1.2:
                    break
                per_call_timeout = min(cfg["timeout"], 7.5, remaining)
                fut = _TICK_POOL.submit(compose, cand["category"], cand["merchant"], cand["trigger"], cand["customer"], True, per_call_timeout, cand["det"])
                future_map[fut] = idx
            if future_map:
                wait_budget = max(0.3, deadline - time.monotonic())
                done, not_done = concurrent.futures.wait(future_map.keys(), timeout=wait_budget)
                for fut in not_done:
                    fut.cancel()
                for fut in done:
                    idx = future_map[fut]
                    try:
                        res = fut.result(timeout=0)
                        if isinstance(res, dict) and res.get("send"):
                            composed_results[idx] = res
                    except Exception:
                        pass

        # Phase C: Commit atomically under lock; abort if teardown ran mid-tick, re-validate fully on version bump.
        actions = []
        with LOCK:
            if _TEARDOWN_EPOCH != start_epoch or tick_fingerprint in processed_ticks:
                self._send(200, {"actions": []})
                return
            for idx, cand in enumerate(chosen):
                tid = cand["tid"]
                merchant_id, customer_id = cand["mid"], cand["cid"]
                trigger, merchant, category, customer = cand["trigger"], cand["merchant"], cand["category"], cand["customer"]
                key, conversation_id = cand["supp_key"], cand["conv_id"]
                result = composed_results[idx]

                live_trig = contexts.get(("trigger", tid))
                live_merch = contexts.get(("merchant", merchant_id))
                live_slug = (live_merch["payload"].get("category_slug") if live_merch and isinstance(live_merch["payload"], dict) else cand["slug"])
                live_cat = contexts.get(("category", live_slug)) if isinstance(live_slug, str) and live_slug else None
                live_cust = contexts.get(("customer", customer_id)) if customer_id else None
                live_versions = (
                    live_trig["version"] if live_trig else None,
                    live_merch["version"] if live_merch else None,
                    live_cat["version"] if live_cat else None,
                    live_cust["version"] if live_cust else None,
                )
                if live_versions != cand["versions"]:
                    if not (live_trig and live_merch and live_cat) or (customer_id and not live_cust):
                        continue
                    fresh, _ = _validate_candidate(
                        tid, contexts, opted_out_merchants, opted_out_customers, set(ended_conversations), set(sent_suppressions)
                    )
                    if fresh is None:
                        continue
                    merchant_id, customer_id = fresh["mid"], fresh["cid"]
                    trigger, merchant, category, customer = fresh["trigger"], fresh["merchant"], fresh["category"], fresh["customer"]
                    key, conversation_id = fresh["supp_key"], fresh["conv_id"]
                    result = fresh["det"]
                if not result.get("send"):
                    continue
                if key in sent_suppressions or conversation_id in conversations or conversation_id in ended_conversations:
                    continue
                if merchant_id in opted_out_merchants or (customer_id and (merchant_id, customer_id) in opted_out_customers):
                    continue
                _mark_lru_set(sent_suppressions, key, _MAX_SUPPRESSIONS)
                conversations[conversation_id] = {
                    "merchant_id": merchant_id,
                    "customer_id": customer_id,
                    "messages": [],
                    "auto_count": 0,
                    "sent_bodies": [result["body"]],
                    "ended": False,
                    "trigger": trigger,
                    "merchant": merchant,
                    "customer": customer,
                    "category": category,
                }
                _bound_ordered_dict(conversations, _MAX_CONVERSATIONS)
                recipient_label = (
                    ((customer.get("identity") or {}).get("name", "") if isinstance(customer.get("identity"), dict) else "")
                    if customer
                    else ((merchant.get("identity") or {}).get("name", "") if isinstance(merchant.get("identity"), dict) else "")
                )
                actions.append(
                    {
                        "conversation_id": conversation_id,
                        "merchant_id": merchant_id,
                        "customer_id": customer_id,
                        "send_as": result["send_as"],
                        "trigger_id": tid,
                        "template_name": (
                            f"merchant_{trigger.get('kind', 'update')}_v1"
                            if customer
                            else f"vera_{trigger.get('kind', 'update')}_v1"
                        ),
                        "template_params": [recipient_label, _first_sentence(result["body"], 140), result["body"]],
                        "body": result["body"],
                        "cta": result["cta"],
                        "suppression_key": result["suppression_key"],
                        "rationale": result["rationale"],
                    }
                )
            processed_ticks[tick_fingerprint] = None
            _bound_ordered_dict(processed_ticks, _MAX_TICKS)
        self._send(200, {"actions": actions})

    def _reply(self, body: dict[str, Any]) -> None:
        required = ("conversation_id", "merchant_id", "from_role", "message", "received_at", "turn_number")
        role = body.get("from_role")
        raw_conv = body.get("conversation_id")
        raw_mid = body.get("merchant_id")
        raw_cust = body.get("customer_id")
        if (
            any(k not in body for k in required)
            or not isinstance(raw_conv, str)
            or not raw_conv.strip()
            or len(raw_conv.strip()) > _MAX_ID_LEN
            or not isinstance(raw_mid, str)
            or not raw_mid.strip()
            or len(raw_mid.strip()) > _MAX_ID_LEN
            or (raw_cust is not None and (not isinstance(raw_cust, str) or len(raw_cust.strip()) > _MAX_ID_LEN))
            or not isinstance(body.get("message"), str)
            or not isinstance(role, str)
            or role not in {"merchant", "customer"}
            or not isinstance(body.get("turn_number"), int)
            or isinstance(body.get("turn_number"), bool)
            or body.get("turn_number") < 1
            or _parse_date(body.get("received_at")) is None
        ):
            self._send(
                400,
                {
                    "error": "invalid_request",
                    "details": "conversation_id, merchant_id, from_role, message, received_at, and turn_number are required",
                },
            )
            return
        message = body["message"].strip()
        if not message or len(message) > _MAX_MESSAGE_LEN:
            self._send(400, {"error": "invalid_request", "details": "message must be between 1 and 4000 characters"})
            return
        cust_id = raw_cust.strip() if isinstance(raw_cust, str) and raw_cust.strip() else None
        role_id = cust_id if role == "customer" else None
        status, resp = _reply(message, raw_conv.strip(), raw_mid.strip(), role, body["turn_number"], role_id)
        self._send(status, resp)


def serve(host: str = "0.0.0.0", port: int = 8080) -> None:
    cfg = get_llm_config()
    if os.getenv("IGNORE_TRIGGER_EXPIRY", "false").strip().lower() in {"1", "true", "yes"}:
        print("[server] WARNING: IGNORE_TRIGGER_EXPIRY=true — expired triggers will NOT be filtered", file=sys.stderr, flush=True)
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    mode = f"HYBRID ({cfg['provider']}:{cfg['model']})" if cfg["enabled"] else "DETERMINISTIC FALLBACK (no API key set)"
    print(f"Vera bot v{ENGINE_VERSION} listening on http://{host}:{port} [{mode}]", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    raw_port = os.getenv("PORT", "8080").strip()
    try:
        listen_port = int(raw_port)
        if not (1 <= listen_port <= 65535):
            raise ValueError("port out of range")
    except ValueError:
        print(f"[server] invalid PORT={raw_port!r}, defaulting to 8080", file=sys.stderr, flush=True)
        listen_port = 8080
    serve(os.getenv("HOST", "0.0.0.0"), listen_port)
