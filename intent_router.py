"""Lightweight structured intent router + polarity/time/capability guards."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, Optional

IntentType = Literal[
    "ACCEPT_AND_START",
    "ASK_QUESTION",
    "OBJECTION",
    "DECLINE",
    "DEFER",
    "ALREADY_COMPLETED",
    "OTHER",
]

_HARD_OPTOUT_RE = re.compile(
    r"^(?:please\s+)?(?:stop|unsubscribe|opt\s*out)[.!\s]*$"
    r"|\b(?:unsubscribe|opt\s*out|remove\s+me|do\s+not\s+(?:contact|message|text)|don'?t\s+(?:contact|message|text)|"
    r"stop\s+(?:messaging|sending|spamming|calling|texting)|useless\s+spam|leave\s+me\s+alone|"
    r"band\s+karo|mat\s+bhejo|block\s+kar(?:\s+dunga|\s+dungi)?)\b",
    re.IGNORECASE,
)

_DECLINE_RE = re.compile(
    r"\b(?:not\s+interested|no\s+thanks|join\s+nahi\s+karna|nahi\s+karna\s+hai|"
    r"(?:don'?t|do\s+not)\s+want\s+to\s+(?:join|start|do\s+this|proceed))\b",
    re.IGNORECASE,
)

# Guard against false refusal on positive loss-aversion ("don't want to miss/lose").
_POSITIVE_NEG_GUARD_RE = re.compile(
    r"\b(?:don'?t|do\s+not)\s+want\s+to\s+(?:miss|lose)\b",
    re.IGNORECASE,
)

_DEFER_RE = re.compile(
    r"\b(?:not\s+now|maybe\s+later|next\s+week|next\s+month|baad\s+mein(?:\s+dekhte\s+hain)?|"
    r"abhi\s+nahi|kal\s+baat|call\s+later|i'?m\s+busy|am\s+busy|let\s+me\s+think)\b"
    r"|^(?:no|nope|nahi|na|later|busy)[.!\s]*$",
    re.IGNORECASE,
)

_NEGATED_ACTION_RE = re.compile(
    r"\b(?:don'?t|do\s+not|not|never|shouldn'?t|won'?t)\b.{0,20}\b(?:do\s+it|proceed|go\s+ahead|send|book|confirm|start|join)\b",
    re.IGNORECASE,
)

_DEFERRED_CONFIRM_RE = re.compile(
    r"\b(?:need\s+to|have\s+to|will|let\s+me|must|gotta)\s+confirm\b|\bconfirm\s+(?:with|later|tomorrow|next)\b",
    re.IGNORECASE,
)

_ALREADY_COMPLETED_RE = re.compile(
    r"\b(?:already\s+(?:joined|started|enrolled|done|verified|completed|registered|paid|sent)|"
    r"joined\s+last\s+(?:week|month)|pehle\s+hi\s+(?:kar|join|ho)|kar\s+liya\s+hai|ho\s+gaya\s+hai)\b",
    re.IGNORECASE,
)

_ACCEPT_RE = re.compile(
    r"\b(?:go\s+ahead|let'?s\s+do\s+it|lets\s+do\s+it|let\s+us\s+do\s+it|let'?s\s+get\s+started|"
    r"get\s+started|start\s+karo|abhi\s+karna\s+hai|proceed|please\s+send|send\s+(?:me|the|it)|"
    r"send\s+the\s+link|link\s+bhej\s+do|share\s+(?:me|the|it)|draft\s+(?:it|the)|make\s+it|"
    r"sounds\s+good|ok\s+do|yes\s+please|want\s+to\s+join|i'?d\s+like\s+to\s+join|judrna\s+hai|"
    r"mujhe\s+join\s+karna\s+hai|count\s+me\s+in|i'?m\s+in|im\s+in|show\s+me|book\s+it|"
    r"reserve\s+it|hold\s+it|haan\s+start\s+karo|bhej\s+do|bhejo|banao|chalo(?:\s+karte\s+hain)?|"
    r"zaroor|theek\s+hai|thik\s+hai|ready\s+to\s+start|(?<!to\s)(?<!will\s)confirm(?!\s+(?:with|later|tomorrow|next)))\b"
    r"|^(?:yes|yep|yeah|sure|okay|ok|haan|ha|karo|do\s+it|done|confirm|what'?s\s+next|whats\s+next)[.!,? ]*$",
    re.IGNORECASE,
)

_QUESTION_RE = re.compile(
    r"\?|\b(?:how\s+much|what\s+is\s+the\s+(?:price|cost|fee|date|time|deadline|source)|"
    r"when\s+is|where\s+is|which\s+one|explain|how\s+does|can\s+you\s+explain|more\s+information|details)\b",
    re.IGNORECASE,
)

_FACTUAL_ONLY_Q_RE = re.compile(
    r"\b(?:how\s+much|what\s+is\s+the\s+(?:price|cost|fee|date|time|deadline|source)|"
    r"when\s+is|where\s+is|which\s+one|explain|how\s+does|can\s+you\s+explain|more\s+information)\b",
    re.IGNORECASE,
)

_OBJECTION_PHRASES = (
    "too expensive", "too costly", "over budget", "budget is", "price is high",
    "can't afford", "cannot afford", "mahanga", "mehenga", "too much price", "costly",
)


@dataclass(frozen=True)
class IntentDecision:
    """Structured intent classification with safety/polarity/time qualifiers."""

    intent: IntentType
    polarity: Literal["positive", "negative", "neutral"]
    time_reference: Literal["now", "past", "future", "unspecified"]
    has_question: bool
    hard_opt_out: bool
    needs_clarification: bool
    confidence: float
    reason: str


def classify_intent(message: str, current_stage: str = "initial") -> IntentDecision:
    """Classify merchant/customer message with polarity, time-reference, and mixed-intent support."""
    text = " ".join(message.strip().lower().split())
    if not text:
        return IntentDecision("OTHER", "neutral", "unspecified", False, False, True, 0.0, "empty_message")

    if _HARD_OPTOUT_RE.search(text):
        return IntentDecision("DECLINE", "negative", "now", False, True, False, 0.99, "hard_opt_out")

    if _DECLINE_RE.search(text) and not _POSITIVE_NEG_GUARD_RE.search(text):
        return IntentDecision("DECLINE", "negative", "now", False, False, False, 0.95, "explicit_decline")

    if _ALREADY_COMPLETED_RE.search(text):
        return IntentDecision("ALREADY_COMPLETED", "neutral", "past", False, False, False, 0.93, "past_completion_reference")

    if _DEFER_RE.search(text) or _DEFERRED_CONFIRM_RE.search(text):
        return IntentDecision("DEFER", "negative", "future", False, False, False, 0.92, "deferred_or_busy")

    if any(p in text for p in _OBJECTION_PHRASES):
        return IntentDecision("OBJECTION", "negative", "now", False, False, False, 0.90, "price_objection")

    negated = bool(_NEGATED_ACTION_RE.search(text)) and not _POSITIVE_NEG_GUARD_RE.search(text)
    if negated:
        return IntentDecision("DEFER", "negative", "now", False, False, False, 0.88, "negated_action")

    # Strip trailing non-factual "what's next?" when checking if there's an actual factual question.
    stripped_q = re.sub(r"\bwhat(?:'?s| is) next\??", "", text).strip()
    has_factual_q = bool(_FACTUAL_ONLY_Q_RE.search(stripped_q)) or (
        "?" in stripped_q and not _ACCEPT_RE.search(stripped_q)
    )

    if _ACCEPT_RE.search(text) or _POSITIVE_NEG_GUARD_RE.search(text):
        return IntentDecision(
            intent="ACCEPT_AND_START",
            polarity="positive",
            time_reference="now",
            has_question=has_factual_q,
            hard_opt_out=False,
            needs_clarification=False,
            confidence=0.94 if not has_factual_q else 0.91,
            reason="mixed_question_and_acceptance" if has_factual_q else "explicit_acceptance",
        )

    if _QUESTION_RE.search(text):
        return IntentDecision("ASK_QUESTION", "neutral", "now", True, False, False, 0.88, "factual_question")

    if current_stage == "committed" and len(text.split()) >= 2:
        return IntentDecision("ACCEPT_AND_START", "positive", "now", False, False, False, 0.78, "committed_followup")

    return IntentDecision("OTHER", "neutral", "unspecified", False, False, True, 0.45, "ambiguous_or_open")


def is_commitment_intent(message: str) -> bool:
    """Convenience guard returning True only when polarity is positive and time is now."""
    d = classify_intent(message)
    return d.intent == "ACCEPT_AND_START" and d.polarity == "positive" and d.time_reference == "now"
