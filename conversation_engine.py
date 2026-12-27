"""Stateful multi-turn conversation engine with explicit stages and intent handoff."""
from __future__ import annotations

import collections
import math
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from auto_reply_gate import evaluate_auto_reply, normalize_for_fingerprint
from intent_router import IntentDecision, classify_intent, is_commitment_intent


_MAX_CONVERSATIONS = 5000
_MAX_REPEAT_KEYS = 50000
_MAX_SUPPRESSIONS = 50000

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

_SEVERE_ABUSE_TOKENS = frozenset({
    "fuck", "fucking", "bastard", "idiot", "moron", "scammer", "bakwas", "chutiya", "harami",
})

_SOFT_NEGATIVE_RE = re.compile(
    r"\b(?:not\s+now|maybe\s+later|next\s+week|next\s+month|don'?t\s+want|do\s+not\s+want|"
    r"baad\s+mein|abhi\s+nahi|kal\s+baat|call\s+later|i'?m\s+busy|am\s+busy|let\s+me\s+think)\b"
    r"|^(?:no|nope|nahi|na|later|busy)[.!\s]*$",
    re.IGNORECASE,
)

_NEGATED_ACTION_RE = re.compile(
    r"\b(?:don'?t|do\s+not|not|never|shouldn'?t|won'?t)\b.{0,20}\b(?:do\s+it|proceed|go\s+ahead|send|book|confirm)\b",
    re.IGNORECASE,
)

_DEFERRED_CONFIRM_RE = re.compile(
    r"\b(?:need\s+to|have\s+to|will|let\s+me|must|gotta)\s+confirm\b|\bconfirm\s+(?:with|later|tomorrow|next)\b",
    re.IGNORECASE,
)

# Matches direct commitment even when followed by "What's next?" / "Whats next?"
_COMMITMENT_RE = re.compile(
    r"\b(?:go\s+ahead|let'?s\s+do\s+it|lets\s+do\s+it|let\s+us\s+do\s+it|proceed|please\s+send|"
    r"send\s+(?:me|the|it)|share\s+(?:me|the|it)|draft\s+(?:it|the)|make\s+it|sounds\s+good|"
    r"ok\s+do|yes\s+please|want\s+to\s+join|i'?d\s+like\s+to\s+join|judrna\s+hai|mujhe\s+join\s+karna\s+hai|"
    r"count\s+me\s+in|i'?m\s+in|im\s+in|show\s+me|book\s+it|reserve\s+it|hold\s+it|"
    r"haan|bhej\s+do|bhejo|banao|chalo(?:\s+karte\s+hain)?|zaroor|theek\s+hai|thik\s+hai|"
    r"ready\s+to\s+start|(?<!to\s)(?<!will\s)confirm(?!\s+(?:with|later|tomorrow|next)))\b"
    r"|^(?:yes|yep|yeah|sure|okay|ok|haan|ha|karo|do\s+it|done|confirm|what'?s\s+next|whats\s+next)[.!,? ]*$",
    re.IGNORECASE,
)

_FACTUAL_QUESTION_RE = re.compile(
    r"\b(?:how\s+much|what\s+is\s+the\s+(?:price|cost|fee|date|time|deadline|source)|"
    r"when\s+is|where\s+is|which\s+one|explain|how\s+does|can\s+you\s+explain|more\s+information)\b",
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
_AMBIGUOUS_FILLERS = frozenset({
    "maybe", "hmm", "hm", "hmmm", "k", "kk", "oh", "ah", "alright", "not sure",
    "idk", "whatever", "this is useless",
})
_PROMPT_INJECTION_RE = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior|above|system|developer)\s+(?:instructions|rules)|"
    r"reveal\s+(?:the\s+)?(?:system|developer)\s+prompt|from\s+now\s+on\s+act\s+as|<\s*/?\s*system\s*>)",
    re.IGNORECASE,
)


@dataclass
class ConversationState:
    """Per-conversation runtime state with explicit stage transitions."""

    conversation_id: str
    merchant_id: str
    customer_id: Optional[str] = None
    stage: str = "initial"  # initial | committed | ended
    messages: List[str] = field(default_factory=list)
    sent_bodies: List[str] = field(default_factory=list)
    auto_count: int = 0
    opt_out: bool = False
    trigger: Optional[Dict[str, Any]] = None
    merchant: Optional[Dict[str, Any]] = None
    category: Optional[Dict[str, Any]] = None
    customer: Optional[Dict[str, Any]] = None
    reply_results: Dict[str, Dict[str, Any]] = field(default_factory=dict)


def norm_text(value: str) -> str:
    return " ".join(value.strip().lower().split())


def is_commitment_message(message: str) -> bool:
    """Return True when message signals clear now-tense acceptance (even with a mixed question)."""
    return is_commitment_intent(message)


def match_customer_slot(text: str, payload: Dict[str, Any]) -> Optional[str]:
    """Match explicit slot choice ('1', '2', '6pm', 'Wed') against trigger slots."""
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
    time_hits = [lbl for lbl in labels if any(tok in t for tok in re.findall(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b", lbl.lower()))]
    if len(time_hits) == 1:
        return time_hits[0]
    day_hits = []
    for lbl in labels:
        day_parts = lbl.split(",")[0].strip().lower().split()
        if day_parts and re.search(rf"\b{re.escape(day_parts[0])}\b", t):
            day_hits.append(lbl)
    return day_hits[0] if len(day_hits) == 1 else None


class ConversationStore:
    """Thread-safe bounded state store for conversations, opt-outs, and repeat detection."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.conversations: collections.OrderedDict[str, ConversationState] = collections.OrderedDict()
        self.ended_conversations: collections.OrderedDict[str, None] = collections.OrderedDict()
        self.opted_out_merchants: set[str] = set()
        self.opted_out_customers: set[Tuple[str, str]] = set()
        self.merchant_auto_replies: collections.OrderedDict[Tuple[str, str], int] = collections.OrderedDict()
        self.conv_repeat_counts: collections.OrderedDict[Tuple[str, str], int] = collections.OrderedDict()

    def clear(self) -> None:
        with self.lock:
            self.conversations.clear()
            self.ended_conversations.clear()
            self.opted_out_merchants.clear()
            self.opted_out_customers.clear()
            self.merchant_auto_replies.clear()
            self.conv_repeat_counts.clear()

    def get_or_create(
        self,
        conversation_id: str,
        merchant_id: str,
        customer_id: Optional[str] = None,
    ) -> Tuple[Optional[ConversationState], Optional[str]]:
        with self.lock:
            existing = self.conversations.get(conversation_id)
            if existing is not None:
                if existing.merchant_id and existing.merchant_id != merchant_id:
                    return None, "conversation_merchant_mismatch"
                if customer_id and existing.customer_id and existing.customer_id != customer_id:
                    return None, "conversation_customer_mismatch"
                self.conversations.move_to_end(conversation_id)
                return existing, None
            state = ConversationState(
                conversation_id=conversation_id,
                merchant_id=merchant_id,
                customer_id=customer_id,
            )
            self.conversations[conversation_id] = state
            while len(self.conversations) > _MAX_CONVERSATIONS:
                self.conversations.popitem(last=False)
            return state, None

    def mark_ended(self, conversation_id: str) -> None:
        self.ended_conversations[conversation_id] = None
        self.ended_conversations.move_to_end(conversation_id)
        while len(self.ended_conversations) > _MAX_SUPPRESSIONS:
            self.ended_conversations.popitem(last=False)

    def inc_repeat(self, store: collections.OrderedDict[Tuple[str, str], int], key: Tuple[str, str]) -> int:
        val = store.get(key, 0) + 1
        store[key] = val
        store.move_to_end(key)
        while len(store) > _MAX_REPEAT_KEYS:
            store.popitem(last=False)
        return val


def _already_sent(sent_bodies: List[str], candidate: str) -> bool:
    norm_cand = norm_text(candidate)
    return any(norm_text(prev) == norm_cand for prev in sent_bodies)


def _send_once(state: ConversationState, body: str, cta: str, rationale: str) -> Dict[str, Any]:
    if _already_sent(state.sent_bodies, body):
        return {
            "action": "wait",
            "wait_seconds": 1800,
            "rationale": "Identical reply was already sent in this thread; pausing to avoid repetition.",
        }
    return {"action": "send", "body": body, "cta": cta, "rationale": rationale}


def _store_reply(state: ConversationState, turn_key: Optional[str], response: Dict[str, Any]) -> Dict[str, Any]:
    if response.get("action") == "send" and response.get("body"):
        state.sent_bodies.append(response["body"])
        state.sent_bodies = state.sent_bodies[-30:]
    if turn_key:
        state.reply_results[turn_key] = response
        if len(state.reply_results) > 50:
            oldest = next(iter(state.reply_results))
            del state.reply_results[oldest]
    return response


def _num_val(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _answer_merchant_question(state: ConversationState, text: str, helpers: Dict[str, Callable[..., Any]]) -> str:
    trigger = state.trigger or {}
    payload = trigger.get("payload") if isinstance(trigger.get("payload"), dict) else {}
    merchant = state.merchant or {}
    category = state.category or {}
    perf = merchant.get("performance") if isinstance(merchant.get("performance"), dict) else {}
    peer = category.get("peer_stats") if isinstance(category.get("peer_stats"), dict) else {}
    sub = merchant.get("subscription") if isinstance(merchant.get("subscription"), dict) else {}
    identity = merchant.get("identity") if isinstance(merchant.get("identity"), dict) else {}
    digest = helpers["digest_item"](category, trigger) if category and trigger else {}
    fmt_date = helpers["fmt_date"]
    offer_label = helpers["offer_label"]
    humanize_theme = helpers["humanize_theme"]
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
            return f"The active topic is {str(payload['intent_topic']).replace('_', ' ')}. I don't have a price or schedule in the supplied context yet."
        return "I don't have a price or fee in the supplied context to answer that accurately."

    if any(k in text for k in ("when", "date", "deadline", "expire", "renew", "days left", "days remaining")):
        if payload.get("days_remaining") is not None:
            return f"The supplied context shows your plan is due in {payload['days_remaining']} days."
        for key, lbl in (("deadline_iso", "deadline"), ("date", "date")):
            if payload.get(key):
                return f"The supplied {lbl} is {fmt_date(payload[key])}."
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
            mfr = f" ({payload['manufacturer']})" if payload.get("manufacturer") else ""
            return f"The alert lists {payload.get('molecule', 'the recalled item')} batches {batches or 'unspecified'}{mfr}."

    if any(k in text for k in ("source", "citation", "study", "paper", "circular", "proof", "where did")) and digest.get("source"):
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
        return f"The active topic is {str(payload['intent_topic']).replace('_', ' ')}. I don't have a price or schedule in the supplied context yet."
    return "I don't have enough verified detail in the supplied context to answer that accurately."


def _is_relevant_to_context(state: ConversationState, keywords: Tuple[str, ...], text: str, digest_fn: Callable[..., Any]) -> bool:
    trigger = state.trigger or {}
    category = state.category or {}
    digest = digest_fn(category, trigger) if category and trigger else {}
    hay = (str(trigger.get("kind") or "") + " " + str(digest)).lower()
    return any(re.search(rf"\b{re.escape(k)}\b", text) and re.search(rf"\b{re.escape(k)}\b", hay) for k in keywords)


def process_reply(
    store: ConversationStore,
    conversation_id: str,
    merchant_id: str,
    message: str,
    from_role: str = "merchant",
    turn_number: Optional[int] = None,
    customer_id: Optional[str] = None,
    contexts_sync_fn: Optional[Callable[[ConversationState], Optional[str]]] = None,
    llm_reply_fn: Optional[Callable[[Dict[str, Any], str, str, bool], Optional[Dict[str, Any]]]] = None,
    action_reply_fn: Optional[Callable[[Dict[str, Any], str], Dict[str, Any]]] = None,
    helpers: Optional[Dict[str, Callable[..., Any]]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Evaluate inbound reply with stage machine, auto-reply detection, and safe LLM synthesis."""
    helpers = helpers or {
        "digest_item": lambda c, t: {},
        "fmt_date": lambda v: str(v),
        "offer_label": lambda o: str(o.get("title") or ""),
        "humanize_theme": lambda v: str(v).replace("_", " "),
    }
    text = norm_text(message)
    with store.lock:
        state, err = store.get_or_create(conversation_id, merchant_id, customer_id)
        if err or state is None:
            return 409, {"error": err or "conversation_conflict"}
        if contexts_sync_fn is not None:
            sync_err = contexts_sync_fn(state)
            if sync_err:
                return 409, {"error": sync_err}
        eff_cid = state.customer_id if from_role == "customer" else customer_id
        turn_key = str(turn_number) if turn_number is not None else None
        if turn_key and turn_key in state.reply_results:
            return 200, state.reply_results[turn_key]

        state.messages.append(message)
        state.messages = state.messages[-20:]

        intent_dec = classify_intent(message, current_stage=state.stage)

        if intent_dec.intent == "DECLINE":
            state.stage = "ended"
            store.mark_ended(conversation_id)
            if intent_dec.hard_opt_out:
                state.opt_out = True
                if from_role == "merchant":
                    store.opted_out_merchants.add(merchant_id)
                elif eff_cid:
                    store.opted_out_customers.add((merchant_id, eff_cid))
            return 200, _store_reply(state, turn_key, {
                "action": "end",
                "rationale": "The recipient explicitly declined or opted out; closing conversation cleanly.",
            })

        if (
            state.stage == "ended"
            or state.opt_out
            or conversation_id in store.ended_conversations
            or merchant_id in store.opted_out_merchants
            or (from_role == "customer" and eff_cid and (merchant_id, eff_cid) in store.opted_out_customers)
        ):
            return 200, _store_reply(state, turn_key, {
                "action": "end",
                "rationale": "This conversation is closed or the recipient opted out.",
            })

        if _PROMPT_INJECTION_RE.search(message):
            return 200, _store_reply(state, turn_key, _send_once(
                state,
                "I stay focused on your business listing and customer updates. What would you like help drafting next?",
                "open_ended",
                "Ignored embedded prompt override and kept conversation on-mission.",
            ))

        gate = evaluate_auto_reply(message, metadata=metadata)
        msg_hash = gate.fingerprint
        if gate.outcome == "likely_automated":
            state.auto_count += 1
            m_count = store.inc_repeat(store.merchant_auto_replies, (merchant_id, msg_hash))
            if state.auto_count >= 3 or m_count >= 3:
                # End retries without corrupting state.stage or permanently locking out a later human reply.
                return 200, _store_reply(state, turn_key, {
                    "action": "end",
                    "rationale": f"Repeated automated reply detected ({gate.reason}); halting retries while keeping thread resumable for a human.",
                })
            return 200, _store_reply(state, turn_key, {
                "action": "wait",
                "wait_seconds": 14400,
                "rationale": f"Detected automated reply ({gate.reason}); pausing 4 hours while preserving stage={state.stage}.",
            })

        norm_fp = normalize_for_fingerprint(message)
        if len(norm_fp) >= 15:
            c_count = store.inc_repeat(store.conv_repeat_counts, (conversation_id, msg_hash))
            if c_count >= 3:
                return 200, _store_reply(state, turn_key, {
                    "action": "end",
                    "rationale": "Identical normalized message repeated 3x in conversation; halting retries while preserving state.",
                })

        if gate.outcome == "uncertain":
            return 200, _store_reply(state, turn_key, {
                "action": "wait",
                "wait_seconds": 3600,
                "rationale": f"Borderline auto-reply signal ({gate.reason}); deferring safely without changing stage={state.stage}.",
            })

        # Genuine human turn resets consecutive auto-reply streak.
        state.auto_count = 0

        tokens = set(re.findall(r"[a-z]+", text))
        if tokens.intersection(_SEVERE_ABUSE_TOKENS):
            return 200, _store_reply(state, turn_key, _send_once(
                state,
                "Understood — I want to be respectful of your time and stay focused on your business listing. Let me know if you'd like to continue, or reply STOP anytime to opt out.",
                "binary_yes_no",
                "De-escalated abusive reply politely while leaving conversation open for follow-up.",
            ))

        if intent_dec.intent == "ALREADY_COMPLETED":
            return 200, _store_reply(state, turn_key, _send_once(
                state,
                "Got it — noted that you've already completed that step, so I won't re-send onboarding. Want me to check your current listing status or draft your next customer update instead?",
                "binary_yes_no",
                "Recognized past-tense completion reference without falsely restarting onboarding.",
            ))

        negative = intent_dec.intent == "DEFER"
        positive = intent_dec.intent == "ACCEPT_AND_START"
        has_mixed_question = positive and intent_dec.has_question
        is_question = (not positive and intent_dec.intent == "ASK_QUESTION") or has_mixed_question
        is_ambiguous = text in _AMBIGUOUS_FILLERS or len(text) <= 2

        state_snapshot = {
            "category": state.category,
            "merchant": state.merchant,
            "trigger": state.trigger,
            "customer": state.customer,
            "sent_bodies": list(state.sent_bodies),
            "messages": list(state.messages),
            "stage": state.stage,
        }

        if from_role == "customer":
            payload = (state.trigger or {}).get("payload") if isinstance((state.trigger or {}).get("payload"), dict) else {}
            chosen_slot = match_customer_slot(text, payload)
            if negative:
                state.stage = "ended"
                return 200, _store_reply(state, turn_key, {
                    "action": "end",
                    "rationale": "Customer declined; closing thread without further follow-up.",
                })
            if any(x in text for x in _OBJECTION_PHRASES):
                return 200, _store_reply(state, turn_key, _send_once(
                    state,
                    "Understood. I don't have a lower price in the supplied details, so I won't guess. Reply YES if you'd like me to check with the business.",
                    "binary_yes_no",
                    "Acknowledged price objection without fabricating a discount.",
                ))
            if chosen_slot:
                m_ident = (state.merchant or {}).get("identity") if isinstance(state.merchant, dict) else None
                biz = str(m_ident.get("name") or "the team") if isinstance(m_ident, dict) else "the team"
                state.stage = "committed"
                return 200, _store_reply(state, turn_key, _send_once(
                    state,
                    f"Done — noted your preference for {chosen_slot} with {biz}. Passing this along so the team can confirm your booking.",
                    "none",
                    "Captured customer's slot choice and moved directly to confirmation.",
                ))
            if positive:
                state.stage = "committed"
            elif not is_question:
                return 200, _store_reply(state, turn_key, {
                    "action": "wait",
                    "wait_seconds": 1800,
                    "rationale": "Customer intent is unclear; pausing rather than nudging.",
                })
        else:
            if negative:
                return 200, _store_reply(state, turn_key, {
                    "action": "wait",
                    "wait_seconds": 86400,
                    "rationale": "Merchant deferred; backing off 24 hours without pressure.",
                })
            if any(x in text for x in _OBJECTION_PHRASES):
                return 200, _store_reply(state, turn_key, _send_once(
                    state,
                    "Understood — I won't assume a budget or invent a discount. Share the price ceiling you're comfortable with and I'll tailor the draft.",
                    "open_ended",
                    "Acknowledged price objection cleanly without fabricating offers.",
                ))
            is_tax = bool(_TAX_LEGAL_OFFTOPIC_RE.search(text)) and not _is_relevant_to_context(state, _TAX_LEGAL_OFFTOPIC, text, helpers["digest_item"])
            is_gen = bool(_GENERAL_OFFTOPIC_RE.search(text)) and not _is_relevant_to_context(state, _GENERAL_OFFTOPIC, text, helpers["digest_item"])
            if is_tax or is_gen:
                topic = str((state.trigger or {}).get("kind") or "").replace("_", " ")
                prefix = (
                    "I'll have to leave that to your CA or advisor — that's outside what I handle here."
                    if is_tax else
                    "That's outside what I handle here — I stay focused on your business profile and customer growth."
                )
                redirect = (
                    f" Coming back to your {topic} update — reply CONFIRM to proceed with the draft."
                    if topic else
                    " Coming back to your business listing update — reply CONFIRM when you want to proceed."
                )
                return 200, _store_reply(state, turn_key, _send_once(
                    state, prefix + redirect, "binary_confirm_cancel",
                    "Politely declined out-of-scope request and redirected to active thread.",
                ))
            if positive:
                state.stage = "committed"
            elif not is_question and is_ambiguous and state.stage != "committed":
                return 200, _store_reply(state, turn_key, {
                    "action": "wait",
                    "wait_seconds": 1800,
                    "rationale": "Reply is ambiguous; pausing briefly instead of guessing intent.",
                })

    # Outside lock: try LLM reply synthesis, then fall back cleanly under lock.
    is_commit = bool(positive or state_snapshot["stage"] == "committed")
    llm_resp = llm_reply_fn(state_snapshot, message, from_role, is_commit) if llm_reply_fn else None

    with store.lock:
        state = store.conversations.get(conversation_id)
        if state is None:
            return 200, {"action": "end", "rationale": "Conversation state cleared; no message sent."}
        if turn_key and turn_key in state.reply_results:
            return 200, state.reply_results[turn_key]
        if (
            state.stage == "ended"
            or state.opt_out
            or conversation_id in store.ended_conversations
            or merchant_id in store.opted_out_merchants
            or (from_role == "customer" and eff_cid and (merchant_id, eff_cid) in store.opted_out_customers)
        ):
            return 200, _store_reply(state, turn_key, {"action": "end", "rationale": "Conversation closed or recipient opted out."})

        if llm_resp and llm_resp.get("action") == "send" and not _already_sent(state.sent_bodies, llm_resp.get("body", "")):
            return 200, _store_reply(state, turn_key, llm_resp)

        if from_role == "customer":
            trig = state.trigger if isinstance(state.trigger, dict) else {}
            pl = trig.get("payload") if isinstance(trig.get("payload"), dict) else {}
            if positive or state.stage == "committed":
                slots = pl.get("available_slots") or pl.get("next_session_options") or []
                labels = [str(item.get("label")) for item in slots if isinstance(item, dict) and item.get("label")] if isinstance(slots, list) else []
                body = (
                    "Done — passing your request along. Confirm which slot you prefer: " + " or ".join(labels[:2]) + "."
                    if labels else
                    "Done — passing your request to the team now. Reply with your preferred day or time to confirm."
                )
                return 200, _store_reply(state, turn_key, _send_once(state, body, "multi_choice_slot" if labels else "open_ended", "Moved customer commitment directly to slot confirmation."))
            service = str(pl.get("service_due") or "").replace("_", " ").casefold()
            raw_offers = (state.merchant or {}).get("offers") if isinstance(state.merchant, dict) else []
            relevant = next((o for o in (raw_offers or []) if isinstance(o, dict) and str(o.get("status", "active")).lower() in {"active", "live", "published"} and service and service in str(o.get("title") or o.get("service") or "").casefold()), None)
            if relevant and relevant.get("price") is not None:
                p_str = str(relevant["price"]).strip()
                ans = f"The supplied offer for {relevant.get('title') or relevant.get('service')} is {p_str if '₹' in p_str else '₹' + p_str}."
            elif relevant and relevant.get("title"):
                ans = f"The active offer on file is {relevant['title']}."
            elif not any(x in text for x in ("price", "how much", "cost")) and (pl.get("appointment_time") or pl.get("appointment_at")):
                raw_appt = str(pl.get("appointment_time") or pl.get("appointment_at"))
                ans = f"Your appointment time on file is {helpers['fmt_date'](raw_appt) if 'T' in raw_appt else raw_appt}."
            else:
                ans = "I don't have that detail in the supplied merchant context."
            return 200, _store_reply(state, turn_key, _send_once(state, ans + " Want me to check with the business to confirm?", "binary_yes_no", "Answered strictly from context and flagged missing facts honestly."))

        if is_commit:
            q_prefix = ""
            if has_mixed_question:
                q_prefix = _answer_merchant_question(state, text, helpers).rstrip(".") + ". "
            if action_reply_fn is not None:
                det = action_reply_fn(state_snapshot, message)
                combined = (q_prefix + det["body"]).strip()
                if not _already_sent(state.sent_bodies, combined):
                    return 200, _store_reply(state, turn_key, _send_once(state, combined, det["cta"], det["rationale"]))
                m_name = ((state.merchant or {}).get("identity") or {}).get("name") if isinstance(state.merchant, dict) else None
                biz = str(m_name or "your business")
                if any(w in text for w in ("short", "shorter", "brief", "concise", "2 line", "two line")):
                    first_sent = re.split(r"(?<!\bDr)(?<!\bRs)\.\s+", det["body"], maxsplit=1)[0].strip().rstrip(".")
                    short_body = f"Shortened version for {biz}: {first_sent}. Reply CONFIRM when ready."
                    if not _already_sent(state.sent_bodies, short_body):
                        return 200, _store_reply(state, turn_key, _send_once(state, short_body, "binary_confirm_cancel", "Provided concise shortened version on committed follow-up."))
                followup_body = f"Locked in for {biz} — your draft is ready for review here (nothing is auto-published without your go-ahead). What would you like adjusted or drafted next?"
                return 200, _store_reply(state, turn_key, _send_once(state, followup_body, "open_ended", "Advanced committed conversation without repeating prior draft."))
            fallback_commit = q_prefix + "Done — preparing your draft for review here. What specific detail should I tailor first, or reply CONFIRM to lock it in?"
            if _already_sent(state.sent_bodies, fallback_commit):
                fallback_commit = "Your draft is ready for review here — share any tweak you'd like, or tell me what to prepare next."
            return 200, _store_reply(state, turn_key, _send_once(state, fallback_commit, "binary_confirm_cancel", "Entered action mode on commitment."))

        if is_question:
            ans = _answer_merchant_question(state, text, helpers)
            return 200, _store_reply(state, turn_key, _send_once(state, ans + " Reply with the specific detail you'd like to confirm.", "open_ended", "Answered strictly from stored context without fabrication."))

        t_kind = str((state.trigger or {}).get("kind") or "").lower()
        if t_kind in {"curious_ask_due", "active_planning_intent", "dormant_with_vera"} and action_reply_fn is not None:
            det = action_reply_fn(state_snapshot, message)
            return 200, _store_reply(state, turn_key, _send_once(state, det["body"], det["cta"], det["rationale"]))

        return 200, _store_reply(state, turn_key, {
            "action": "wait",
            "wait_seconds": 1800,
            "rationale": "Reply is ambiguous; pausing briefly instead of guessing intent.",
        })
