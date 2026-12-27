"""Zero-dependency, three-outcome auto-reply gate (Stages A-D)."""
from __future__ import annotations

import difflib
import hashlib
import re
import threading
from dataclasses import dataclass
from typing import Any, Dict, Literal, Optional, Tuple

Outcome = Literal["likely_automated", "likely_human", "uncertain"]

_STATS_LOCK = threading.Lock()
_GATE_STATS: Dict[str, int] = {
    "evaluated": 0,
    "likely_automated": 0,
    "likely_human": 0,
    "uncertain": 0,
    "human_intent_overrides": 0,
}

_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")
_TIME_RE = re.compile(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b", re.IGNORECASE)
_NUM_RE = re.compile(r"\b\d+\b")

# (template_id, normalized_phrase, near_match_threshold)
_CANNED_TEMPLATES: Tuple[Tuple[str, str, float], ...] = (
    ("en_contact_shortly", "thank you for contacting us our team will respond shortly", 0.84),
    ("en_contact_get_back", "thanks for contacting us we will get back to you soon", 0.84),
    ("en_reach_out", "thank you for reaching out we will reply as soon as possible", 0.84),
    ("en_msg_thanks", "thanks for your message our team will get back to you", 0.84),
    ("en_auto_assistant", "i am an automated assistant our team will respond", 0.82),
    ("en_auto_reply", "this is an automatic reply", 0.86),
    ("en_closed", "we are currently closed outside business hours", 0.82),
    ("en_unavailable", "we are unavailable right now away right now", 0.82),
    ("en_business_hours", "our business hours are", 0.88),
    ("en_call_important", "your call is important to us", 0.88),
    ("hi_shukriya_team", "aapki jaankari ke liye shukriya hamari team jaldi contact karegi", 0.80),
    ("hi_band_hai", "abhi band hai hum jaldi contact karenge", 0.82),
)

_AUTO_SUBSTRINGS = (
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
    "automatic reply",
    "we are currently closed",
    "we are unavailable",
    "away right now",
    "currently away",
    "outside business hours",
    "business hours are",
    "your call is important",
    "aapki jaankari ke liye",
    "abhi band hai",
    "hum jaldi contact",
    "auto-reply",
    "auto reply",
)

_HUMAN_REQUEST_RE = re.compile(
    r"\b(?:please\s+send|send\s+(?:me|the|it)|share\s+(?:me|the|it)|how\s+much|what\s+is\s+the|"
    r"can\s+you|could\s+you|need\s+the|want\s+to\s+join|let'?s\s+do\s+it|lets\s+do\s+it|"
    r"go\s+ahead|proceed|stop\s+messaging|unsubscribe|not\s+interested|no\s+thanks|"
    r"gst\s+filing|tax\s+filing|price|cost|fee|when\s+is|confirm)\b",
    re.IGNORECASE,
)
_TEMPLATE_QUESTION_RE = re.compile(r"\b(?:how\s+can\s+we\s+help|how\s+may\s+we\s+help)\b", re.IGNORECASE)


@dataclass(frozen=True)
class GateDecision:
    """Result of the three-outcome auto-reply detection gate."""

    outcome: Outcome
    reason: str
    template_id: Optional[str]
    fingerprint: str


def normalize_for_fingerprint(text: str) -> str:
    """Normalize case, contractions, punctuation, and volatile numbers/times/phones."""
    low = text.strip().lower()
    low = (
        low.replace("we're", "we are")
        .replace("i'm", "i am")
        .replace("don't", "do not")
        .replace("can't", "cannot")
    )
    low = _URL_RE.sub(" <url> ", low)
    low = _PHONE_RE.sub(" <phone> ", low)
    low = _TIME_RE.sub(" <time> ", low)
    low = _NUM_RE.sub(" <num> ", low)
    low = re.sub(r"[^\w\s<>-]", " ", low)
    return " ".join(low.split())


def _record(outcome: Outcome, override: bool = False) -> None:
    with _STATS_LOCK:
        _GATE_STATS["evaluated"] += 1
        _GATE_STATS[outcome] += 1
        if override:
            _GATE_STATS["human_intent_overrides"] += 1


def get_gate_stats() -> Dict[str, int]:
    with _STATS_LOCK:
        return dict(_GATE_STATS)


def evaluate_auto_reply(message: str, metadata: Optional[Dict[str, Any]] = None) -> GateDecision:
    """Classify an inbound message into likely_automated, likely_human, or uncertain."""
    norm = normalize_for_fingerprint(message)
    fp = hashlib.sha256(norm.encode("utf-8")).hexdigest()

    # Stage D check first: explicit human request or non-template question never gets suppressed.
    has_human_req = bool(_HUMAN_REQUEST_RE.search(message))
    has_real_question = "?" in message and not _TEMPLATE_QUESTION_RE.search(message)
    if has_human_req or has_real_question:
        had_auto_phrase = any(s in norm for s in _AUTO_SUBSTRINGS)
        _record("likely_human", override=had_auto_phrase)
        return GateDecision("likely_human", "human_intent_or_question_present", None, fp)

    # Stage A: trustworthy metadata signal if supplied.
    if isinstance(metadata, dict) and any(metadata.get(k) is True for k in ("is_auto_reply", "automated", "auto_reply")):
        _record("likely_automated")
        return GateDecision("likely_automated", "provider_metadata_flag", "metadata_flag", fp)

    # Stage B: exact / normalized template substring match.
    for marker in _AUTO_SUBSTRINGS:
        if marker in norm:
            _record("likely_automated")
            return GateDecision("likely_automated", "normalized_template_match", marker, fp)

    # Stage C: per-template near-match for minor edits/names/hours.
    if 12 <= len(norm) <= 240:
        best_id: Optional[str] = None
        best_ratio = 0.0
        best_thresh = 1.0
        for tid, tpl, thresh in _CANNED_TEMPLATES:
            if abs(len(norm) - len(tpl)) > max(40, int(len(tpl) * 0.65)):
                continue
            ratio = difflib.SequenceMatcher(None, norm, tpl).ratio()
            if ratio > best_ratio:
                best_ratio, best_id, best_thresh = ratio, tid, thresh
        if best_id and best_ratio >= best_thresh:
            _record("likely_automated")
            return GateDecision("likely_automated", f"near_template_match:{best_ratio:.2f}", best_id, fp)
        if best_id and best_ratio >= (best_thresh - 0.10):
            _record("uncertain")
            return GateDecision("uncertain", f"borderline_template_similarity:{best_ratio:.2f}", best_id, fp)

    _record("likely_human")
    return GateDecision("likely_human", "no_automation_signal", None, fp)
