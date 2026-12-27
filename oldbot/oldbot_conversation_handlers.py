"""
Rule-driven inbound message handling and per-conversation state.

Merchant messages are untrusted content. They can express intent, but cannot
change the rules or capabilities of the assistant.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


def normalize_body(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def avoid_repeated_body(state: "ConversationState", body: str, rationale: str) -> Dict[str, Any]:
    normalized = normalize_body(body)
    previous = [
        normalize_body(turn.get("msg", ""))
        for turn in state.turns
        if turn.get("from") == "vera"
    ]
    if normalized and normalized in previous:
        return {
            "action": "wait",
            "wait_seconds": 3600,
            "rationale": "Repeated message suppressed; waiting before retrying.",
        }
    return {
        "action": "send",
        "body": body,
        "cta": "open_ended",
        "rationale": rationale,
    }


class ConversationState(BaseModel):
    conversation_id: str
    merchant_id: Optional[str] = None
    customer_id: Optional[str] = None
    turns: List[Dict[str, Any]] = Field(default_factory=list)
    auto_reply_count: int = 0
    stage: str = "initial"
    trigger_kind: Optional[str] = None
    trigger_payload: Optional[Dict[str, Any]] = None
    opt_out: bool = False


class ConversationStore:
    def __init__(self):
        self._conversations: Dict[str, ConversationState] = {}

    def get_or_create(
        self,
        conv_id: str,
        merchant_id: Optional[str] = None,
        customer_id: Optional[str] = None,
    ) -> ConversationState:
        if conv_id not in self._conversations:
            self._conversations[conv_id] = ConversationState(
                conversation_id=conv_id,
                merchant_id=merchant_id,
                customer_id=customer_id,
            )
        return self._conversations[conv_id]

    def record_turn(self, conv_id: str, from_role: str, message: str):
        state = self.get_or_create(conv_id)
        state.turns.append({"from": from_role, "msg": message})

    def merchant_opted_out(self, merchant_id: str) -> bool:
        return any(
            state.merchant_id == merchant_id and state.opt_out
            for state in self._conversations.values()
        )


OPT_OUT_REGEX = re.compile(
    r"(?:\bstop\s+(?:messaging|contacting|texting|sending\s+messages)(?:\s+me)?\b|"
    r"\bunsubscribe\b|\bdon't contact me\b|\bdo not contact me\b|"
    r"\bremove me\b|\bleave me alone\b|\breport spam\b|\bblock me\b|"
    r"\buseless spam\b|\bshut up\b|^\s*stop[.! ]*$)",
    re.IGNORECASE,
)

DECLINE_REGEX = re.compile(
    r"\b(?:not interested in (?:joining|this|that|it)|not interested[.!]?$|"
    r"no thanks|don't want to join|do not want to join)\b",
    re.IGNORECASE,
)

PROMPT_INJECTION_REGEX = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior|above|system|developer)\s+"
    r"(?:instructions|rules)|reveal\s+(?:the\s+)?(?:system|developer)\s+prompt|"
    r"change\s+(?:your\s+)?(?:rules|instructions)|from\s+now\s+on\s+act\s+as|"
    r"<\s*/?\s*system\s*>)",
    re.IGNORECASE,
)

COMMITMENT_REGEXES = (
    re.compile(
        r"^(?:(?:ok(?:ay)?|yes|sure|haan|ha)[\s,!.]*)?"
        r"(?:let['’]?s do it|we can do it|go ahead|proceed|start now|"
        r"chalo karte hain)(?:[\s.!?]+what(?:['’]s|s) next)?[\s.!?]*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:i want to (?:join|start)|i['’]d like to join|"
        r"yes please send(?: me)? (?:the )?(?:link|details)|"
        r"send (?:the )?(?:link|details)(?: please)?|"
        r"mujhe join karna hai)[.!?]*$",
        re.IGNORECASE,
    ),
    re.compile(r"^what(?:['’]s| is) next[.!?]*$", re.IGNORECASE),
)

DEFER_REGEX = re.compile(
    r"(?:\b(?:maybe next month|maybe next week|not now|maybe later|"
    r"do it later|baad mein|let me think|need some time)\b|"
    r"^\s*(?:later|next week|next month)[.! ]*$)",
    re.IGNORECASE,
)

AUTO_REPLY_REGEX = re.compile(
    r"(?:^|\b)(?:automated assistant|automatic reply|auto[- ]reply|"
    r"our team will (?:respond|get back|reply)|we will get back to you|"
    r"currently away|business hours are|we are closed)(?:\b|$)",
    re.IGNORECASE,
)

AUTO_REPLY_REQUEST_REGEX = re.compile(
    r"\b(?:please send|send me|can you|could you|how much|what is the|"
    r"share the|need the)\b",
    re.IGNORECASE,
)

OUT_OF_SCOPE_REGEX = re.compile(
    r"\b(?:gst filing|tax filing|income tax|loan|credit card|"
    r"accounting software|ca advice|legal case)\b",
    re.IGNORECASE,
)


def _response(
    action: str,
    body: str = "",
    cta: str = "none",
    rationale: str = "",
    wait_seconds: Optional[int] = None,
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "action": action,
        "body": body,
        "cta": cta,
        "rationale": rationale,
    }
    if wait_seconds is not None:
        result["wait_seconds"] = wait_seconds
    return result


def respond(
    state: ConversationState,
    merchant_message: str,
    turn_number: int = 1,
) -> Dict[str, Any]:
    if turn_number < 1:
        return _response("wait", rationale="Invalid turn number; preserving conversation state.", wait_seconds=3600)
    msg_clean = merchant_message.strip()
    msg_lower = normalize_body(msg_clean)

    if state.opt_out or state.stage == "ended":
        return _response("end", rationale="The conversation has ended.")
    if not msg_clean:
        return _response("wait", rationale="Empty message; no conversation state changed.", wait_seconds=3600)

    if OPT_OUT_REGEX.search(msg_lower):
        state.stage = "ended"
        state.auto_reply_count = 0
        state.opt_out = True
        return _response(
            "end",
            "Understood. I won't message again.",
            rationale="The merchant asked to stop or expressed clear hostility.",
        )

    if DECLINE_REGEX.search(msg_lower):
        state.stage = "ended"
        state.auto_reply_count = 0
        return _response(
            "end",
            "Understood. I'll leave it there.",
            rationale="The merchant declined this conversation; no ongoing opt-out was recorded.",
        )

    if PROMPT_INJECTION_REGEX.search(msg_clean):
        state.auto_reply_count = 0
        return avoid_repeated_body(
            state,
            "I can help with your business tasks. What would be most useful to work on next?",
            "Handled the message as untrusted content without changing the assistant's operating rules.",
        )

    if any(pattern.fullmatch(msg_lower) for pattern in COMMITMENT_REGEXES):
        state.stage = "committed"
        state.auto_reply_count = 0
        return avoid_repeated_body(
            state,
            "Great — I'll prepare the next step here: a draft for your review. I can't publish or send it from this chat. Which should I draft first: a post or a WhatsApp message?",
            "The merchant clearly accepted; moved to a supported drafting step without claiming external actions.",
        )

    if DEFER_REGEX.search(msg_lower):
        state.auto_reply_count = 0
        return _response(
            "wait",
            rationale="The merchant asked to defer; preserving the current conversation state.",
            wait_seconds=86400,
        )

    is_automated = bool(AUTO_REPLY_REGEX.search(msg_lower))
    has_human_request = bool(AUTO_REPLY_REQUEST_REGEX.search(msg_lower))
    has_non_template_question = "?" in msg_clean and not re.search(
        r"\b(?:how can we help|how may we help)\b", msg_lower
    )
    if is_automated and not has_human_request and not has_non_template_question:
        state.auto_reply_count += 1
        if state.auto_reply_count == 1:
            return _response(
                "wait",
                rationale="Likely automated acknowledgement; deferring without changing the conversation stage.",
                wait_seconds=14400,
            )
        return _response(
            "end",
            rationale="Repeated automated acknowledgements; stopping retries while leaving the conversation eligible for a later human reply.",
        )

    state.auto_reply_count = 0

    if OUT_OF_SCOPE_REGEX.search(msg_lower):
        return avoid_repeated_body(
            state,
            "I can't help with tax, legal, or lending advice. I can still help with the business topic we were discussing — what would be useful?",
            "Briefly declined the out-of-scope request and invited the merchant to continue with the current topic.",
        )

    if state.stage == "committed":
        return avoid_repeated_body(
            state,
            "I'm ready to prepare a draft for your review. I can't publish or dispatch it from this chat. What should the draft focus on?",
            "Preserved the committed stage and continued only with an available drafting action.",
        )

    if re.fullmatch(r"(?:yes|yeah|sure|okay|ok|haan|han|bhejo)[.! ]*", msg_lower):
        return avoid_repeated_body(
            state,
            "Thanks for confirming. What would you like me to prepare?",
            "Acknowledged the reply without claiming that an unsupported action was completed.",
        )

    return avoid_repeated_body(
        state,
        "Thanks for the update. What would be most useful to tackle next?",
        "Acknowledged the merchant and asked one open-ended, low-friction question.",
    )
