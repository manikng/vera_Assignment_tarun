"""
Evidence-grounded WhatsApp message composition.

Context values are treated as data only. The composer does not execute
instructions found in merchant, trigger, category, or customer fields.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, Optional


SUPPORTED_TRIGGER_KINDS = frozenset({
    "research_digest",
    "regulation_change",
    "recall_due",
    "perf_dip",
    "renewal_due",
    "festival_upcoming",
    "wedding_package_followup",
    "curious_ask_due",
    "winback_eligible",
    "ipl_match_today",
    "review_theme_emerged",
    "milestone_reached",
    "active_planning_intent",
    "seasonal_perf_dip",
    "customer_lapsed_hard",
    "trial_followup",
    "supply_alert",
    "chronic_refill_due",
    "category_seasonal",
    "gbp_unverified",
    "cde_opportunity",
    "competitor_opened",
    "perf_spike",
    "dormant_with_vera",
})

URL_PATTERN = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
CONTROL_PATTERN = re.compile(r"[\x00-\x1f\x7f]")
PROMPT_INJECTION_PATTERN = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior|above|system|developer)\s+"
    r"(?:instructions|rules)|reveal\s+(?:the\s+)?(?:system|developer)\s+prompt|"
    r"change\s+(?:your\s+)?(?:rules|instructions)|from\s+now\s+on\s+act\s+as)",
    re.IGNORECASE,
)
CUSTOMER_CONSENT_SCOPE_BY_TRIGGER = {
    "recall_due": "recall_reminders",
    "wedding_package_followup": "bridal_package_followup",
    "customer_lapsed_hard": "winback_offers",
    "trial_followup": "kids_program_updates",
    "chronic_refill_due": "refill_reminders",
}


def _mapping(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _safe_text(value: Any, limit: int = 180) -> str:
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip()
    if PROMPT_INJECTION_PATTERN.search(text):
        return ""
    text = (
        text.replace("â€”", "-")
        .replace("â€“", "-")
        .replace("â€™", "'")
        .replace("â€œ", '"')
        .replace("â€\x9d", '"')
    )
    text = URL_PATTERN.sub("", text)
    text = CONTROL_PATTERN.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit].rstrip()


def _human_label(value: Any, limit: int = 100) -> str:
    label = _safe_text(value, limit).replace("_", " ")
    return re.sub(
        r"\b(\d+)\s+(month|day|week|year)\b",
        r"\1-\2",
        label,
        flags=re.IGNORECASE,
    )


def _human_date(value: Any) -> str:
    text = _safe_text(value, 40)
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return f"{parsed.day} {parsed.strftime('%b %Y')}"
    except ValueError:
        return text


def _human_datetime(value: Any) -> str:
    text = _safe_text(value, 40)
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        offset = parsed.strftime("%z")
        offset_text = f" ({offset[:3]}:{offset[3:]})" if offset else ""
        return f"{parsed.day} {parsed.strftime('%b %Y at %H:%M')}{offset_text}"
    except ValueError:
        return text


def _amount(value: Any) -> str:
    if isinstance(value, bool):
        return ""
    try:
        amount = int(value)
    except (TypeError, ValueError):
        return _safe_text(value, 40)
    if amount < 0:
        return ""
    return f"{amount:,}"


def _salutation(category: Dict[str, Any], merchant: Dict[str, Any]) -> str:
    identity = _mapping(merchant.get("identity"))
    name = _safe_text(identity.get("name"), 80) or "your business"
    owner = _safe_text(identity.get("owner_first_name"), 50)
    if category.get("slug") == "dentists":
        salutation = f"Dr. {owner}" if owner else name
    else:
        salutation = owner or name
    languages = identity.get("languages")
    if isinstance(languages, list) and any(
        _safe_text(language, 20).lower() in {"hi", "hindi"}
        for language in languages
    ):
        salutation += " ji"
    return salutation


def _result(
    body: str,
    trigger: Dict[str, Any],
    merchant: Dict[str, Any],
    customer: Optional[Dict[str, Any]],
    template_name: str,
    cta: str = "open_ended",
    rationale: str = "Uses only facts supplied in the current context.",
    template_params: Optional[list[str]] = None,
) -> Dict[str, Any]:
    trigger_scope = trigger.get("scope")
    merchant_id = merchant.get("merchant_id")
    customer_merchant_id = _mapping(customer).get("merchant_id") if customer else None
    consent = _mapping(_mapping(customer).get("consent")) if customer else {}
    consent_scopes = consent.get("scope")
    required_consent_scope = CUSTOMER_CONSENT_SCOPE_BY_TRIGGER.get(
        _safe_text(trigger.get("kind"), 80)
    )
    valid_customer = (
        customer is not None
        and trigger_scope == "customer"
        and not _mapping(customer).get("consent_restricted")
        and bool(_safe_text(consent.get("opted_in_at"), 40))
        and isinstance(consent_scopes, list)
        and required_consent_scope in consent_scopes
        and (not customer_merchant_id or not merchant_id or customer_merchant_id == merchant_id)
    )

    if trigger_scope == "customer" and not valid_customer:
        body = ""
    elif trigger_scope not in {"merchant", "customer"}:
        body = ""

    safe_body = _safe_text(body, 900)
    return {
        "body": safe_body,
        "cta": cta if safe_body else "none",
        "send_as": "merchant_on_behalf" if safe_body and valid_customer else "vera",
        "template_name": template_name,
        "template_params": template_params or [],
        "suppression_key": _safe_text(trigger.get("suppression_key"), 160),
        "rationale": rationale,
    }


def _digest_item(
    category: Dict[str, Any], trigger: Dict[str, Any], item_id_key: str = "top_item_id"
) -> Dict[str, Any]:
    payload = _mapping(trigger.get("payload"))
    item_id = payload.get(item_id_key)
    digest = category.get("digest")
    if not item_id or not isinstance(digest, list):
        return {}
    for item in digest:
        if isinstance(item, dict) and item.get("id") == item_id:
            return item
    return {}


def _percent(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    amount = abs(float(value))
    if amount > 100:
        return None
    return round(amount * 100 if amount <= 1 else amount)


def _date(value: Any) -> str:
    return _human_date(value)


def _customer_name(customer: Dict[str, Any]) -> str:
    return _safe_text(_mapping(customer.get("identity")).get("name"), 60) or "there"


def _customer_greeting(customer: Dict[str, Any]) -> str:
    identity = _mapping(customer.get("identity"))
    name = _customer_name(customer)
    language = _safe_text(identity.get("language_pref"), 30).lower()
    return f"Namaste {name} ji" if language in {"hi", "hindi", "hi-en mix", "hinglish"} else f"Hi {name}"


def _slot_labels(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    labels = []
    for item in value[:2]:
        if isinstance(item, dict):
            label = _safe_text(item.get("label"), 60)
            if label:
                labels.append(label)
    return labels


def heuristic_fallback_compose(
    category: Dict[str, Any],
    merchant: Dict[str, Any],
    trigger: Dict[str, Any],
    customer: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compose only when the trigger has enough grounded evidence."""
    kind = _safe_text(trigger.get("kind"), 80)
    if kind not in SUPPORTED_TRIGGER_KINDS:
        return _result("", trigger, merchant, customer, "vera_suppressed_v1")

    payload = _mapping(trigger.get("payload"))
    identity = _mapping(merchant.get("identity"))
    merchant_name = _safe_text(identity.get("name"), 80) or "your business"
    salutation = _salutation(category, merchant)
    body = ""
    template_name = f"vera_{kind}_v1"
    cta = "open_ended"
    rationale = "Uses only facts supplied in the current context."
    params: list[str] = []

    if kind in {"research_digest", "regulation_change"}:
        item = _digest_item(category, trigger)
        title = _safe_text(item.get("title"), 240)
        source = _safe_text(item.get("source"), 100)
        if title and source:
            deadline = _date(payload.get("deadline_iso"))
            if kind == "regulation_change":
                deadline_text = f" The listed effective date is {deadline}." if deadline else ""
                body = f"{salutation}, the regulatory update is \"{title}\" ({source}).{deadline_text} Would a short checklist help?"
            else:
                body = f"{salutation}, this research item may be relevant: \"{title}\" ({source}). Would a concise summary be useful?"
            rationale = "References the trigger-selected category digest item and its supplied source."
            params = [title, source]

    elif kind == "recall_due" and customer:
        service = _human_label(payload.get("service_due"), 80)
        due_date = _date(payload.get("due_date"))
        slots = _slot_labels(payload.get("available_slots"))
        if service and due_date:
            if len(slots) == 2:
                slot_text = (
                    f" Apke liye {slots[0]} ya {slots[1]} hain. Kaunsa time theek rahega?"
                    if _customer_greeting(customer).startswith("Namaste ")
                    else f" Would {slots[0]} or {slots[1]} work?"
                )
            else:
                slot_text = " Kaunsa time aapke liye theek rahega?" if _customer_greeting(customer).startswith("Namaste ") else " What time would suit you?"
            body = f"{_customer_greeting(customer)}, {merchant_name} here. Your {service} is due on {due_date}.{slot_text}"
            cta = "multi_choice_slot" if len(slots) == 2 else "open_ended"
            rationale = "Uses the supplied service due date and, when present, the trigger's available slots."
            params = [_customer_name(customer), service, due_date, *slots]

    elif kind in {"perf_dip", "perf_spike", "seasonal_perf_dip"}:
        metric = _human_label(payload.get("metric"), 50)
        delta = _percent(payload.get("delta_pct"))
        window = _safe_text(payload.get("window"), 30).lower()
        if metric and delta is not None:
            direction = "down" if float(payload["delta_pct"]) < 0 else "up"
            window = re.sub(r"^(\d+)\s*d$", r"\1 days", window)
            window_text = f" over {window}" if window else ""
            labels = {
                "calls": ("call volume", "is"),
                "views": ("profile views", "are"),
                "ctr": ("click-through rate", "is"),
            }
            label, verb = labels.get(metric, (metric, "are" if metric.endswith("s") else "is"))
            body = f"{salutation}, your {label} {verb} {direction} {delta}%{window_text}. Want to review the change and choose one next step?"
            rationale = "States only the trigger's reported metric, percentage and measurement window."
            params = [metric, f"{delta}%"]

    elif kind == "renewal_due":
        days = payload.get("days_remaining")
        plan = _safe_text(payload.get("plan"), 60)
        amount = _amount(payload.get("renewal_amount"))
        if isinstance(days, int) and not isinstance(days, bool) and plan:
            amount_text = f" Renewal is INR {amount}." if amount else ""
            body = f"{salutation}, your {plan} plan has {days} days remaining.{amount_text} Would a brief renewal summary help?"
            rationale = "Uses only the plan, remaining days and optional amount present in the renewal trigger."
            params = [plan, str(days)]

    elif kind == "festival_upcoming":
        festival = _safe_text(payload.get("festival"), 80)
        date = _date(payload.get("date"))
        if festival and date:
            body = f"{salutation}, {festival} is on {date}. Would a timely customer-message draft be useful?"
            rationale = "Connects the supplied festival date and category relevance to an optional draft."
            params = [festival, date]

    elif kind == "wedding_package_followup" and customer:
        wedding_date = _date(payload.get("wedding_date"))
        trial_date = _date(payload.get("trial_completed"))
        if wedding_date and trial_date:
            body = f"Hi {_customer_name(customer)}, {merchant_name} here. Your wedding is on {wedding_date}, and your trial was on {trial_date}. Would you like to discuss the next appointment?"
            rationale = "Uses the wedding and completed-trial dates provided for this customer."
            params = [_customer_name(customer), wedding_date, trial_date]

    elif kind == "curious_ask_due":
        body = f"{salutation}, which service have customers asked you about most this week? I can help turn your answer into a focused draft."
        rationale = "Asks one category-relevant question without assuming demand or inventing an offer."
        params = [salutation]

    elif kind == "winback_eligible":
        count = payload.get("lapsed_customers_added_since_expiry")
        days = payload.get("days_since_expiry")
        if isinstance(count, int) and not isinstance(count, bool) and isinstance(days, int) and not isinstance(days, bool):
            body = f"{salutation}, {count} additional lapsed customers are listed since the expiry {days} days ago. Would a re-engagement draft be useful?"
            rationale = "Uses the trigger's lapsed-customer count and expiry age without claiming an offer exists."
            params = [str(count), str(days)]

    elif kind == "ipl_match_today":
        match = _safe_text(payload.get("match"), 100)
        match_time = _human_datetime(payload.get("match_time_iso"))
        if match and match_time:
            body = f"{salutation}, {match} is scheduled for {match_time}. Would a match-specific menu or update draft help?"
            rationale = "Uses the supplied match and time without assuming an impact on demand."
            params = [match, match_time]

    elif kind == "review_theme_emerged":
        theme = _safe_text(payload.get("theme"), 80).replace("_", " ")
        count = payload.get("occurrences_30d")
        if theme and isinstance(count, int) and not isinstance(count, bool):
            body = f"{salutation}, {count} reviews in the last 30 days mention \"{theme}\". Would a concise response draft help address that feedback?"
            rationale = "References the supplied review theme and count without quoting customer text."
            params = [theme, str(count)]

    elif kind == "milestone_reached":
        metric = _safe_text(payload.get("metric"), 50).replace("_", " ")
        current = payload.get("value_now")
        target = payload.get("milestone_value")
        if metric and isinstance(current, int) and isinstance(target, int) and not isinstance(current, bool) and not isinstance(target, bool):
            if target > current:
                detail = f"only {target - current} away from {target}"
            else:
                detail = f"at {current}, past the listed milestone of {target}"
            body = f"{salutation}, your {metric} is {current} - {detail}. Would a thank-you message draft be useful?"
            rationale = "Uses the current and target values supplied by the milestone trigger."
            params = [metric, str(current), str(target)]

    elif kind == "active_planning_intent":
        topic = _human_label(payload.get("intent_topic"), 100)
        if topic:
            body = f"{salutation}, I can help shape a first-pass plan for {topic} using details you confirm. Which audience should it be for?"
            rationale = "Acknowledges the supplied planning topic without inventing prices, schedules or package terms."
            params = [topic]

    elif kind == "customer_lapsed_hard" and customer:
        days = payload.get("days_since_last_visit")
        if isinstance(days, int) and not isinstance(days, bool):
            body = f"Hi {_customer_name(customer)}, {merchant_name} here. Your last recorded visit was {days} days ago. Would you like to check a time for another visit?"
            rationale = "Uses the supplied visit-history interval and makes no offer or health claim."
            params = [_customer_name(customer), str(days)]

    elif kind == "trial_followup" and customer:
        trial_date = _date(payload.get("trial_date"))
        slots = _slot_labels(payload.get("next_session_options"))
        if trial_date:
            slot_text = f" The next available option is {slots[0]}." if slots else ""
            body = f"Hi {_customer_name(customer)}, your trial was on {trial_date}.{slot_text} Does that time work for you?"
            rationale = "Uses the supplied trial date and optional next-session time."
            params = [_customer_name(customer), trial_date, *slots]

    elif kind == "supply_alert":
        alert_id = _safe_text(payload.get("alert_id"), 80)
        manufacturer = _safe_text(payload.get("manufacturer"), 80)
        molecule = _safe_text(payload.get("molecule"), 80)
        batches = payload.get("affected_batches")
        safe_batches = [_safe_text(value, 40) for value in batches[:4]] if isinstance(batches, list) else []
        safe_batches = [value for value in safe_batches if value]
        if alert_id and molecule and safe_batches:
            batch_text = ", ".join(safe_batches)
            manufacturer_text = f" from {manufacturer}" if manufacturer else ""
            body = f"{salutation}, supplier alert {alert_id} names {molecule}{manufacturer_text}, batch(es) {batch_text}. Please verify the stock before dispensing. Would a customer update draft help?"
            rationale = "Repeats only the supplier alert identifier, molecule, manufacturer and affected batches supplied by the trigger."
            params = [alert_id, molecule, batch_text]

    elif kind == "chronic_refill_due" and customer:
        runs_out = _date(payload.get("stock_runs_out_iso"))
        if runs_out:
            body = f"{_customer_greeting(customer)}, this is a reminder from {merchant_name}: your regular medicine supply may run out by {runs_out}. Would you like to check availability with the pharmacy?"
            rationale = "Uses the trigger's estimated run-out date and does not claim stock, prescription or delivery availability."
            params = [_customer_name(customer), runs_out]

    elif kind == "category_seasonal":
        season = _human_label(payload.get("season"), 60)
        trends = payload.get("trends")
        safe_trends = [_human_label(value, 50) for value in trends[:3]] if isinstance(trends, list) else []
        safe_trends = [value for value in safe_trends if value]
        if season and safe_trends:
            body = f"{salutation}, the {season} demand notes list {', '.join(safe_trends)}. Which of these, if any, fits your current stock?"
            rationale = "Uses the category trends listed by the trigger without assuming the merchant carries those products."
            params = [season, *safe_trends]

    elif kind == "gbp_unverified":
        verified = payload.get("verified")
        path = _human_label(payload.get("verification_path"), 100)
        if verified is False and path:
            body = f"{salutation}, your business profile is marked unverified. The listed verification path is {path}. Would a checklist draft help?"
            rationale = "Uses the supplied verification status and path, omitting the unverified uplift estimate."
            params = [path]

    elif kind == "cde_opportunity":
        item = _digest_item(category, trigger, "digest_item_id")
        title = _safe_text(item.get("title"), 160)
        source = _safe_text(item.get("source"), 100)
        credits = payload.get("credits")
        fee = _safe_text(payload.get("fee"), 40)
        if title and source:
            detail = f" The event details list {credits} credits." if isinstance(credits, int) and not isinstance(credits, bool) else ""
            detail += f" Fee: {_human_label(fee)}." if fee else ""
            body = f"{salutation}, the calendar lists \"{title}\" ({source}).{detail} Would a summary be useful?"
            rationale = "Uses the digest item, source and optional event details supplied by the contexts."
            params = [title, source]

    elif kind == "competitor_opened":
        competitor = _safe_text(payload.get("competitor_name"), 80)
        distance = payload.get("distance_km")
        opened = _date(payload.get("opened_date"))
        if competitor and isinstance(distance, (int, float)) and not isinstance(distance, bool) and opened:
            body = f"{salutation}, {competitor} opened {distance:g} km away on {opened}. Would a factual profile update draft be useful?"
            rationale = "Uses only the competitor name, distance and opening date supplied by the trigger."
            params = [competitor, f"{distance:g} km", opened]

    elif kind == "dormant_with_vera":
        days = payload.get("days_since_last_merchant_message")
        if isinstance(days, int) and not isinstance(days, bool):
            topic = _human_label(payload.get("last_topic"), 60)
            topic_text = f" about {topic}" if topic else ""
            body = f"{salutation}, it has been {days} days since our last conversation{topic_text}. What would be most useful to work on this week?"
            rationale = "Uses the actual gap since the last message and asks one open-ended, non-promotional question."
            params = [str(days), topic]

    return _result(body, trigger, merchant, customer, template_name, cta, rationale, params)


class EngagementComposer:
    """Deterministic, evidence-only message composer."""

    def compose(
        self,
        category: Dict[str, Any],
        merchant: Dict[str, Any],
        trigger: Dict[str, Any],
        customer: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return heuristic_fallback_compose(category, merchant, trigger, customer)
