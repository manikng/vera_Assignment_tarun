"""Multi-factor trigger scoring and strategy portfolio diversity selector."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple


STRATEGY_BY_KIND: Dict[str, str] = {
    "perf_spike": "PERFORMANCE_INSIGHT",
    "perf_dip": "PERFORMANCE_INSIGHT",
    "seasonal_perf_dip": "PERFORMANCE_INSIGHT",
    "competitor_opened": "PERFORMANCE_INSIGHT",
    "research_digest": "CATEGORY_KNOWLEDGE",
    "category_research_digest_release": "CATEGORY_KNOWLEDGE",
    "research_digest_release": "CATEGORY_KNOWLEDGE",
    "regulation_change": "CATEGORY_KNOWLEDGE",
    "festival_upcoming": "OFFER_OPPORTUNITY",
    "ipl_match_today": "CATEGORY_KNOWLEDGE",
    "category_seasonal": "CATEGORY_KNOWLEDGE",
    "summer_demand_shift": "CATEGORY_KNOWLEDGE",
    "cde_opportunity": "CATEGORY_KNOWLEDGE",
    "category_trend_movement": "CATEGORY_KNOWLEDGE",
    "weather_heatwave": "CATEGORY_KNOWLEDGE",
    "local_news_event": "CATEGORY_KNOWLEDGE",
    "milestone_reached": "SOCIAL_PROOF",
    "review_theme_emerged": "SOCIAL_PROOF",
    "recall_due": "MERCHANT_QUESTION",
    "curious_ask_due": "MERCHANT_QUESTION",
    "dormant_with_vera": "MERCHANT_QUESTION",
    "wedding_package_followup": "MERCHANT_QUESTION",
    "active_planning_intent": "OFFER_OPPORTUNITY",
    "renewal_due": "FUNCTIONAL_ASSISTANCE",
    "winback_eligible": "FUNCTIONAL_ASSISTANCE",
    "customer_lapsed_soft": "FUNCTIONAL_ASSISTANCE",
    "customer_lapsed_hard": "FUNCTIONAL_ASSISTANCE",
    "trial_followup": "FUNCTIONAL_ASSISTANCE",
    "appointment_tomorrow": "FUNCTIONAL_ASSISTANCE",
    "supply_alert": "FUNCTIONAL_ASSISTANCE",
    "chronic_refill_due": "FUNCTIONAL_ASSISTANCE",
    "gbp_unverified": "FUNCTIONAL_ASSISTANCE",
}


@dataclass
class Candidate:
    """Scored candidate action for a single trigger."""

    trigger_id: str
    trigger: Dict[str, Any]
    merchant_id: str
    customer_id: Optional[str]
    merchant: Dict[str, Any]
    category: Dict[str, Any]
    customer: Optional[Dict[str, Any]]
    strategy: str
    kind: str
    evidence_refs: List[str]
    eligible: bool
    rejection_reason: Optional[str]
    expires_at: Optional[str]
    suppressed: bool
    score_components: Dict[str, float]

    @property
    def final_score(self) -> float:
        return sum(self.score_components.values())


def parse_timestamp(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp into UTC, returning None on invalid input."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def evidence_refs_for_trigger(
    trigger: Dict[str, Any],
    merchant: Dict[str, Any],
    category: Dict[str, Any],
    customer: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Collect verifiable evidence pointers available across all active contexts."""
    refs: List[str] = []
    payload = trigger.get("payload")
    if isinstance(payload, dict):
        for key in (
            "top_item_id", "digest_item_id", "alert_id", "source", "deadline_iso",
            "available_slots", "next_session_options", "metric", "delta_pct",
            "molecule_list", "competitor_name", "festival", "intent_topic",
            "theme", "value_now", "milestone_value", "match", "query",
        ):
            if payload.get(key) is not None and payload.get(key) != "":
                refs.append(f"trigger.payload.{key}")
    if merchant.get("performance"):
        refs.append("merchant.performance")
    if merchant.get("offers"):
        refs.append("merchant.offers")
    if merchant.get("signals"):
        refs.append("merchant.signals")
    if merchant.get("review_themes"):
        refs.append("merchant.review_themes")
    if merchant.get("conversation_history"):
        refs.append("merchant.conversation_history")
    if category.get("digest"):
        refs.append("category.digest")
    if category.get("peer_stats"):
        refs.append("category.peer_stats")
    if customer and customer.get("relationship"):
        refs.append("customer.relationship")
    return refs


def _has_grounded_strategy_evidence(
    kind: str,
    trigger: Dict[str, Any],
    merchant: Dict[str, Any],
    category: Dict[str, Any],
) -> bool:
    """Verify actual context evidence exists for the trigger's strategy (no blind flags)."""
    payload = trigger.get("payload") if isinstance(trigger.get("payload"), dict) else {}
    if kind in {"research_digest", "category_research_digest_release", "research_digest_release", "regulation_change", "cde_opportunity"}:
        wanted = payload.get("top_item_id") or payload.get("digest_item_id")
        digest = category.get("digest") if isinstance(category.get("digest"), list) else []
        if wanted:
            return any(isinstance(d, dict) and d.get("id") == wanted for d in digest)
        return bool(digest)
    if kind in {"perf_dip", "perf_spike", "seasonal_perf_dip"}:
        return payload.get("delta_pct") is not None or bool((merchant.get("performance") or {}).get("delta_7d"))
    if kind == "review_theme_emerged":
        return bool(payload.get("theme"))
    if kind == "milestone_reached":
        return payload.get("value_now", payload.get("milestone_value")) is not None
    return True


def build_candidate(
    trigger_id: str,
    trigger: Dict[str, Any],
    merchant: Dict[str, Any],
    category: Dict[str, Any],
    customer: Optional[Dict[str, Any]],
    now_iso: str,
    suppressed_keys: Iterable[str],
    repeated_strategies: Iterable[str] = (),
    repeated_kinds: Iterable[str] = (),
    last_sent_iso: Optional[str] = None,
    cooldown_seconds: int = 14400,
    ignore_expiry: bool = False,
    consent_check_fn: Optional[Callable[[str, Dict[str, Any], Dict[str, Any]], Optional[str]]] = None,
) -> Candidate:
    """Evaluate eligibility and compute multi-factor priority score for a trigger."""
    kind = str(trigger.get("kind") or "").strip().lower()
    payload = trigger.get("payload") if isinstance(trigger.get("payload"), dict) else {}
    merchant_id = str(trigger.get("merchant_id") or payload.get("merchant_id") or merchant.get("merchant_id") or "")
    raw_cid = trigger.get("customer_id") or payload.get("customer_id")
    customer_id = str(raw_cid) if raw_cid else None
    strategy = STRATEGY_BY_KIND.get(kind, "FUNCTIONAL_ASSISTANCE")
    suppression_key = str(trigger.get("suppression_key") or "")
    expires_at = trigger.get("expires_at")
    refs = evidence_refs_for_trigger(trigger, merchant, category, customer)

    eligible = True
    rejection_reason: Optional[str] = None

    if payload.get("placeholder"):
        eligible, rejection_reason = False, "placeholder_payload"
    elif not merchant_id or not merchant:
        eligible, rejection_reason = False, "missing_merchant_context"
    elif not category:
        eligible, rejection_reason = False, "missing_category_context"
    elif merchant.get("opt_out") is True or merchant.get("consent_restricted") is True:
        eligible, rejection_reason = False, "merchant_opt_out"
    elif trigger.get("scope") == "customer" and customer is None:
        eligible, rejection_reason = False, "customer_context_required"
    elif customer is not None:
        if customer.get("consent_restricted") is True:
            eligible, rejection_reason = False, "customer_consent_restricted"
        elif customer.get("merchant_id") and customer.get("merchant_id") != merchant_id:
            eligible, rejection_reason = False, "customer_merchant_mismatch"
        elif consent_check_fn is not None:
            consent_err = consent_check_fn(kind, merchant, customer)
            if consent_err:
                eligible, rejection_reason = False, consent_err

    if eligible and trigger.get("merchant_id") and str(trigger.get("merchant_id")) != merchant_id:
        eligible, rejection_reason = False, "merchant_context_mismatch"

    supp_set = set(suppressed_keys)
    scoped_key = f"{merchant_id}:{customer_id or 'merchant'}:{suppression_key}" if suppression_key else ""
    suppressed = bool(
        (suppression_key and suppression_key in supp_set)
        or (scoped_key and scoped_key in supp_set)
    )
    if eligible and suppressed:
        eligible, rejection_reason = False, "suppressed"

    now = parse_timestamp(now_iso)
    expiry = parse_timestamp(expires_at)
    if eligible:
        if expires_at and expiry is None:
            eligible, rejection_reason = False, "invalid_trigger_expiry"
        elif now_iso and now is None:
            eligible, rejection_reason = False, "invalid_current_time"
        elif not ignore_expiry and expiry is not None and now is not None and now > expiry:
            eligible, rejection_reason = False, "trigger_expired"

    try:
        urgency = max(1, min(5, int(trigger.get("urgency", 1))))
    except (TypeError, ValueError):
        urgency = 1

    # Enforce cooldown between proactive merchant contacts when simulated time advances,
    # allowing urgency >= 4 alerts (e.g., recall, compliance, severe dip) to bypass.
    if eligible and trigger.get("scope", "merchant") == "merchant" and last_sent_iso and now is not None and cooldown_seconds > 0:
        last_dt = parse_timestamp(last_sent_iso)
        if last_dt is not None:
            elapsed = (now - last_dt).total_seconds()
            if 0 < elapsed < cooldown_seconds and urgency < 4:
                eligible, rejection_reason = False, "merchant_cooldown_active"

    if eligible and not _has_grounded_strategy_evidence(kind, trigger, merchant, category):
        eligible, rejection_reason = False, "missing_grounded_strategy_evidence"

    completeness = min(1.0, len(refs) / 4.0)

    if expiry is not None and now is not None:
        remaining = max(0.0, (expiry - now).total_seconds())
        freshness = 1.0 if remaining <= 86400 * 7 else max(0.0, 1.0 - remaining / (86400 * 30))
    else:
        freshness = 0.5

    relevance = 1.0 if kind in STRATEGY_BY_KIND else 0.45
    rep_penalty = -2.0 if strategy in set(repeated_strategies) else 0.0
    if kind in set(repeated_kinds):
        rep_penalty -= 1.0

    # Boost underused levers (social proof / merchant question) when merchant had unanswered history.
    hist = merchant.get("conversation_history") if isinstance(merchant.get("conversation_history"), list) else []
    last_unanswered = bool(hist and isinstance(hist[-1], dict) and hist[-1].get("engagement") == "merchant_no_reply")
    diversity_bonus = 0.8 if (last_unanswered and strategy in {"SOCIAL_PROOF", "MERCHANT_QUESTION", "CATEGORY_KNOWLEDGE"}) else 0.0

    merchant_fit = 2.0 if (merchant.get("offers") or merchant.get("signals") or merchant.get("review_themes")) else 1.2
    score_components = {
        "trigger_relevance": relevance * 4.0,
        "urgency": float(urgency),
        "merchant_fit": merchant_fit,
        "freshness": freshness * 2.0,
        "diversity_bonus": diversity_bonus,
        "repetition_penalty": rep_penalty,
        "evidence_completeness": completeness * 3.0,
    }

    return Candidate(
        trigger_id=trigger_id,
        trigger=trigger,
        merchant_id=merchant_id,
        customer_id=customer_id,
        merchant=merchant,
        category=category,
        customer=customer,
        strategy=strategy,
        kind=kind,
        evidence_refs=refs,
        eligible=eligible,
        rejection_reason=rejection_reason,
        expires_at=str(expires_at) if expires_at else None,
        suppressed=suppressed,
        score_components=score_components,
    )


def rank_candidates(candidates: Iterable[Candidate]) -> List[Candidate]:
    """Sort candidates with eligible items first, descending by composite score."""
    return sorted(
        candidates,
        key=lambda c: (0 if c.eligible else 1, -c.final_score, c.trigger_id),
    )


def select_candidates(candidates: Iterable[Candidate], limit: int = 20) -> List[Candidate]:
    """Pick the top eligible candidate per recipient up to the tick cap."""
    chosen: List[Candidate] = []
    seen_recipients: set[Tuple[str, str]] = set()
    for cand in rank_candidates(candidates):
        if not cand.eligible:
            continue
        recipient = (cand.merchant_id, cand.customer_id or "merchant")
        if recipient in seen_recipients:
            continue
        seen_recipients.add(recipient)
        chosen.append(cand)
        if len(chosen) >= limit:
            break
    return chosen
