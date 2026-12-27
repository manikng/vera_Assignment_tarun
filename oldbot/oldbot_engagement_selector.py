from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from composer import SUPPORTED_TRIGGER_KINDS


@dataclass
class Candidate:
    trigger_id: str
    trigger: Dict[str, Any]
    merchant_id: str
    customer_id: Optional[str]
    merchant: Dict[str, Any]
    category: Dict[str, Any]
    customer: Optional[Dict[str, Any]]
    strategy: str
    evidence_refs: List[str]
    eligible: bool
    rejection_reason: Optional[str]
    expires_at: Optional[str]
    suppressed: bool
    score_components: Dict[str, float]

    @property
    def final_score(self) -> float:
        return sum(self.score_components.values())


STRATEGY_BY_KIND = {
    "perf_spike": "PERFORMANCE_INSIGHT",
    "perf_dip": "PERFORMANCE_INSIGHT",
    "seasonal_perf_dip": "PERFORMANCE_INSIGHT",
    "research_digest": "CATEGORY_KNOWLEDGE",
    "regulation_change": "CATEGORY_KNOWLEDGE",
    "milestone_reached": "SOCIAL_PROOF",
    "review_theme_emerged": "SOCIAL_PROOF",
    "recall_due": "MERCHANT_QUESTION",
    "curious_ask_due": "MERCHANT_QUESTION",
    "festival_upcoming": "CATEGORY_KNOWLEDGE",
    "renewal_due": "FUNCTIONAL_ASSISTANCE",
    "dormant_with_vera": "MERCHANT_QUESTION",
    "wedding_package_followup": "MERCHANT_QUESTION",
    "winback_eligible": "FUNCTIONAL_ASSISTANCE",
    "ipl_match_today": "CATEGORY_KNOWLEDGE",
    "active_planning_intent": "MERCHANT_QUESTION",
    "customer_lapsed_hard": "FUNCTIONAL_ASSISTANCE",
    "trial_followup": "FUNCTIONAL_ASSISTANCE",
    "supply_alert": "FUNCTIONAL_ASSISTANCE",
    "chronic_refill_due": "FUNCTIONAL_ASSISTANCE",
    "category_seasonal": "CATEGORY_KNOWLEDGE",
    "gbp_unverified": "FUNCTIONAL_ASSISTANCE",
    "cde_opportunity": "CATEGORY_KNOWLEDGE",
    "competitor_opened": "PERFORMANCE_INSIGHT",
}


def _parse_timestamp(value: Optional[str]) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def evidence_refs_for_trigger(trigger: Dict[str, Any], merchant: Dict[str, Any], category: Dict[str, Any]) -> List[str]:
    refs: List[str] = []
    payload = trigger.get("payload", {})
    if isinstance(payload, dict):
        for key in ("top_item_id", "top_item", "source", "deadline_iso", "available_slots", "metric", "delta_pct"):
            if payload.get(key) is not None:
                refs.append(f"trigger.payload.{key}")
    merchant_performance = merchant.get("performance")
    if merchant_performance:
        refs.append("merchant.performance")
    if merchant.get("offers"):
        refs.append("merchant.offers")
    if merchant.get("signals"):
        refs.append("merchant.signals")
    if category.get("digest"):
        refs.append("category.digest")
    if category.get("peer_stats"):
        refs.append("category.peer_stats")
    return refs


def build_candidate(
    trigger_id: str,
    trigger: Dict[str, Any],
    merchant: Dict[str, Any],
    category: Dict[str, Any],
    customer: Optional[Dict[str, Any]],
    now_iso: str,
    suppressed_keys: Iterable[str],
    repeated_strategies: Iterable[str] = (),
) -> Candidate:
    kind = str(trigger.get("kind", ""))
    merchant_id = str(trigger.get("merchant_id") or merchant.get("merchant_id") or "")
    customer_id = trigger.get("customer_id")
    if customer_id is not None:
        customer_id = str(customer_id)
    strategy = STRATEGY_BY_KIND.get(kind, "FUNCTIONAL_ASSISTANCE")
    suppression_key = str(trigger.get("suppression_key") or "")
    expires_at = trigger.get("expires_at")
    refs = evidence_refs_for_trigger(trigger, merchant, category)

    eligible = True
    rejection_reason = None
    if merchant.get("opt_out") is True or merchant.get("consent_restricted") is True:
        eligible = False
        rejection_reason = "merchant opt-out or consent restriction"
    if customer is not None and customer.get("consent_restricted") is True:
        eligible = False
        rejection_reason = "customer consent restriction"
    if not merchant_id or not merchant:
        eligible = False
        rejection_reason = "missing merchant evidence"
    if kind not in SUPPORTED_TRIGGER_KINDS or kind not in STRATEGY_BY_KIND:
        eligible = False
        rejection_reason = "unsupported trigger kind"
    if not suppression_key:
        eligible = False
        rejection_reason = "missing suppression key"

    if trigger.get("merchant_id") and merchant_id and str(trigger.get("merchant_id")) != merchant_id:
        eligible = False
        rejection_reason = "merchant context mismatch"

    suppressed = bool(suppression_key and suppression_key in set(suppressed_keys))
    if suppressed:
        eligible = False
        rejection_reason = "duplicate suppression key or active cooldown"

    now = _parse_timestamp(now_iso)
    expiry = _parse_timestamp(expires_at)
    if expires_at and expiry is None:
        eligible = False
        rejection_reason = "invalid trigger expiry"
    if now_iso and now is None:
        eligible = False
        rejection_reason = "invalid current time"
    if expiry is not None and now is not None and expiry < now:
        eligible = False
        rejection_reason = "trigger expired"

    completeness = min(1.0, len(refs) / 4.0)
    urgency_value = trigger.get("urgency", 1)
    try:
        urgency = max(1, min(5, int(urgency_value)))
    except (TypeError, ValueError):
        urgency = 1
    if expiry is not None and now is not None:
        remaining = (expiry - now).total_seconds()
        freshness = 1.0 if remaining >= 0 and remaining <= 86400 * 7 else max(0.0, 1.0 - remaining / (86400 * 30))
    else:
        freshness = 0.5

    relevance = 1.0 if kind in STRATEGY_BY_KIND else 0.4
    repetition_penalty = -2.0 if strategy in set(repeated_strategies) else 0.0
    score_components = {
        "trigger_relevance": relevance * 4.0,
        "urgency": urgency * 1.0,
        "merchant_fit": 2.0 if merchant_id else 0.0,
        "freshness": freshness * 2.0,
        "repetition_penalty": repetition_penalty,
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
        evidence_refs=refs,
        eligible=eligible,
        rejection_reason=rejection_reason,
        expires_at=expires_at,
        suppressed=suppressed,
        score_components=score_components,
    )


def rank_candidates(candidates: Iterable[Candidate]) -> List[Candidate]:
    return sorted(
        candidates,
        key=lambda candidate: (
            -1 if candidate.eligible else 0,
            -candidate.final_score,
            candidate.trigger_id,
        ),
    )
