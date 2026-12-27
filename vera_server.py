"""Unified zero-dependency HTTP server combining engagement_selector, bot, and conversation_engine."""
from __future__ import annotations

import collections
import concurrent.futures
import hashlib
import hmac
import json
import os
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
from conversation_engine import ConversationState, ConversationStore, process_reply
from engagement_selector import build_candidate, parse_timestamp, select_candidates
from llm_client import clear_cache, get_llm_config, get_llm_stats

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass

STARTED = time.monotonic()
LOCK = threading.RLock()
SCOPES = {"category", "merchant", "customer", "trigger"}
_MAX_TICKS = 5000
_MAX_CONTEXTS = 5000
_MAX_SUPPRESSIONS = 50000
_MAX_AVAILABLE_TRIGGERS = 500
_MAX_ID_LEN = 256
_MAX_MESSAGE_LEN = 4000

contexts: dict[tuple[str, str], dict[str, Any]] = {}
sent_suppressions: collections.OrderedDict[str, None] = collections.OrderedDict()
strategy_history: dict[str, list[str]] = {}
kind_history: dict[str, list[str]] = {}
engagement_records: dict[str, list[dict[str, Any]]] = {}
processed_ticks: collections.OrderedDict[str, None] = collections.OrderedDict()
conv_store = ConversationStore()
_TEARDOWN_EPOCH = 0

_TICK_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="vera-unified-tick")


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _check_optional_bearer(handler: BaseHTTPRequestHandler, env_var: str) -> bool:
    expected = os.getenv(env_var, "").strip()
    if not expected:
        return True
    auth = handler.headers.get("Authorization", "")
    parts = auth.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    return hmac.compare_digest(parts[1].strip(), expected)


def _sync_state_contexts(state: ConversationState) -> str | None:
    """Sync latest Phase 3 context updates into active conversation state under lock."""
    with LOCK:
        eff_cid = state.customer_id
        if eff_cid:
            crec = contexts.get(("customer", eff_cid))
            if crec and isinstance(crec["payload"], dict):
                cmid = crec["payload"].get("merchant_id")
                if cmid and cmid != state.merchant_id:
                    return "customer_merchant_mismatch"
                state.customer = crec["payload"]
        mrec = contexts.get(("merchant", state.merchant_id))
        if mrec and isinstance(mrec["payload"], dict):
            state.merchant = mrec["payload"]
            slug = mrec["payload"].get("category_slug")
            if isinstance(slug, str) and slug and ("category", slug) in contexts:
                state.category = contexts[("category", slug)]["payload"]
        trig_id = (state.trigger or {}).get("id")
        if isinstance(trig_id, str) and trig_id and ("trigger", trig_id) in contexts:
            state.trigger = contexts[("trigger", trig_id)]["payload"]
    return None


class UnifiedHandler(BaseHTTPRequestHandler):
    server_version = "VeraUnifiedBot"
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
                self._send(200, {
                    "service": "Vera AI Unified Bot",
                    "status": "ok",
                    "version": ENGINE_VERSION,
                    "llm_enabled": cfg["enabled"],
                    "llm_stats": get_llm_stats(),
                    "guardrail_rejects": get_guardrail_stats(),
                })
            elif path == "/v1/healthz":
                with LOCK:
                    counts = {scope: 0 for scope in SCOPES}
                    for scope, _ in contexts:
                        counts[scope] += 1
                self._send(200, {
                    "status": "ok",
                    "uptime_seconds": int(time.monotonic() - STARTED),
                    "contexts_loaded": counts,
                })
            elif path == "/v1/metadata":
                cfg = get_llm_config()
                team_members = [x.strip() for x in os.getenv("TEAM_MEMBERS", "Tarun Yadav, Manish Singh").split(",") if x.strip()]
                model_name = cfg["model"] if cfg["enabled"] else f"hybrid-rules-v{ENGINE_VERSION}"
                self._send(200, {
                    "team_name": os.getenv("TEAM_NAME", "Vera Unified"),
                    "team_members": team_members,
                    "model": model_name,
                    "approach": (
                        f"Strategy-routed hybrid {model_name} composer with portfolio diversity ranking, "
                        "3-outcome auto-reply gate, guarded intent-stage FSM, and provenance guardrails"
                    ),
                    "contact_email": os.getenv("CONTACT_EMAIL", "tarunyadav_23cs436@dtu.ac.in"),
                    "version": ENGINE_VERSION,
                    "submitted_at": os.getenv("SUBMITTED_AT", "2026-12-26T08:30:00Z"),
                })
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
                    strategy_history.clear()
                    kind_history.clear()
                    engagement_records.clear()
                    processed_ticks.clear()
                conv_store.clear()
                clear_cache()
                self._send(200, {"accepted": True, "cleared": True})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            print(f"[vera_server] error on {path}: {type(exc).__name__}", file=sys.stderr, flush=True)
            self._send(500, {"error": "internal_error"})

    def _context(self, body: dict[str, Any]) -> None:
        scope, raw_cid, version, payload = body.get("scope"), body.get("context_id"), body.get("version"), body.get("payload")
        if not isinstance(scope, str) or scope not in SCOPES:
            self._send(400, {"accepted": False, "reason": "invalid_scope", "details": "scope must be category, merchant, customer, or trigger"})
            return
        if (
            not isinstance(raw_cid, str) or not raw_cid.strip() or len(raw_cid.strip()) > _MAX_ID_LEN
            or not isinstance(version, int) or isinstance(version, bool) or not (1 <= version <= 1_000_000_000)
            or not isinstance(payload, dict)
        ):
            self._send(400, {"accepted": False, "reason": "invalid_context", "details": "context_id, positive integer version, and object payload required"})
            return
        cid = raw_cid.strip()
        key = (scope, cid)
        with LOCK:
            current = contexts.get(key)
            if current and version < current["version"]:
                self._send(409, {"accepted": False, "reason": "stale_version", "current_version": current["version"]})
                return
            if current and version == current["version"]:
                self._send(200, {"accepted": True, "ack_id": f"ack_{cid}_v{version}", "stored_at": current["stored_at"]})
                return
            if current is None and len(contexts) >= _MAX_CONTEXTS:
                self._send(507, {"accepted": False, "reason": "context_capacity_exceeded"})
                return
            stored_at = _utcnow()
            contexts[key] = {"version": version, "payload": payload, "stored_at": stored_at}
        self._send(200, {"accepted": True, "ack_id": f"ack_{cid}_v{version}", "stored_at": stored_at})

    def _tick(self, body: dict[str, Any]) -> None:
        tick_start = time.monotonic()
        now_dt = parse_timestamp(body.get("now"))
        ids = body.get("available_triggers", [])
        if (
            not isinstance(body.get("now"), str) or now_dt is None
            or not isinstance(ids, list) or len(ids) > _MAX_AVAILABLE_TRIGGERS
            or any(not isinstance(x, str) or len(x) > _MAX_ID_LEN for x in ids)
        ):
            self._send(400, {"error": "invalid_request", "details": "now must be ISO timestamp and available_triggers bounded list"})
            return

        ignore_expiry = os.getenv("IGNORE_TRIGGER_EXPIRY", "false").strip().lower() in {"1", "true", "yes"}
        norm_now = now_dt.isoformat()
        clean_ids = tuple(sorted({x.strip() for x in ids if x.strip()}))

        with LOCK:
            start_epoch = _TEARDOWN_EPOCH
            snapshot = dict(contexts)
            relevant_fp = tuple(sorted((s, c, v["version"]) for (s, c), v in snapshot.items() if s != "trigger" or c in clean_ids))
            tick_fp = hashlib.sha256(json.dumps([norm_now, list(clean_ids), relevant_fp], separators=(",", ":")).encode("utf-8")).hexdigest()
            if tick_fp in processed_ticks:
                self._send(200, {"actions": []})
                return
            supps = set(sent_suppressions)
            strat_snap = {k: list(v) for k, v in strategy_history.items()}
            kind_snap = {k: list(v) for k, v in kind_history.items()}
            last_sent_snap = {
                mid: recs[-1]["sent_at"]
                for mid, recs in engagement_records.items()
                if recs and recs[-1].get("sent_at")
            }

        with conv_store.lock:
            opted_m = set(conv_store.opted_out_merchants)
            opted_c = set(conv_store.opted_out_customers)
            ended_c = set(conv_store.ended_conversations)

        candidates = []
        for tid in clean_ids:
            t_rec = snapshot.get(("trigger", tid))
            if not t_rec:
                continue
            trig = t_rec["payload"]
            if trig.get("id") and trig["id"] != tid:
                continue
            t_payload = trig.get("payload") if isinstance(trig.get("payload"), dict) else {}
            mid = trig.get("merchant_id") or t_payload.get("merchant_id")
            if not isinstance(mid, str) or not mid:
                continue
            m_rec = snapshot.get(("merchant", mid))
            if not m_rec:
                continue
            merch = m_rec["payload"]
            if mid in opted_m:
                merch = dict(merch, opt_out=True)
            slug = merch.get("category_slug")
            cat = snapshot.get(("category", slug), {}).get("payload", {}) if isinstance(slug, str) and slug else {}
            cid = trig.get("customer_id") or t_payload.get("customer_id")
            cust = snapshot.get(("customer", cid), {}).get("payload") if isinstance(cid, str) and cid else None
            if cid and (mid, cid) in opted_c:
                continue
            cand = build_candidate(
                tid, trig, merch, cat, cust, norm_now, supps,
                repeated_strategies=strat_snap.get(mid, ()),
                repeated_kinds=kind_snap.get(mid, ()),
                last_sent_iso=last_sent_snap.get(mid),
                ignore_expiry=ignore_expiry,
                consent_check_fn=check_customer_consent,
            )
            if cand.eligible:
                conv_id = deterministic_conversation_id(mid, trig, cust)
                if conv_id in ended_c:
                    continue
                det = compose_deterministic(cat, merch, trig, cust)
                if det.get("send"):
                    c_rec = snapshot.get(("category", slug)) if isinstance(slug, str) and slug else None
                    cu_rec = snapshot.get(("customer", cid)) if isinstance(cid, str) and cid else None
                    versions = (
                        t_rec["version"],
                        m_rec["version"],
                        c_rec["version"] if c_rec else None,
                        cu_rec["version"] if cu_rec else None,
                    )
                    candidates.append((cand, det, conv_id, versions))

        chosen_cands = select_candidates([c for c, _, _, _ in candidates], limit=20)
        cand_map = {c.trigger_id: (c, det, conv_id, versions) for c, det, conv_id, versions in candidates}
        chosen = [cand_map[c.trigger_id] for c in chosen_cands if c.trigger_id in cand_map]

        cfg = get_llm_config()
        composed_results = [det for _, det, _, _ in chosen]
        if cfg["enabled"] and chosen:
            deadline = tick_start + 11.5
            future_map = {}
            for idx, (cand, det, _, _) in enumerate(chosen):
                rem = deadline - time.monotonic()
                if rem <= 1.2:
                    break
                fut = _TICK_POOL.submit(compose, cand.category, cand.merchant, cand.trigger, cand.customer, True, min(cfg["timeout"], 7.5, rem), det)
                future_map[fut] = idx
            if future_map:
                done, not_done = concurrent.futures.wait(future_map.keys(), timeout=max(0.3, deadline - time.monotonic()))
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

        actions = []
        with LOCK:
            if _TEARDOWN_EPOCH != start_epoch or tick_fp in processed_ticks:
                self._send(200, {"actions": []})
                return
            for idx, (cand, _, conv_id, cand_versions) in enumerate(chosen):
                res = composed_results[idx]
                live_trig = contexts.get(("trigger", cand.trigger_id))
                live_merch = contexts.get(("merchant", cand.merchant_id))
                live_slug = (
                    live_merch["payload"].get("category_slug")
                    if live_merch and isinstance(live_merch["payload"], dict)
                    else None
                )
                live_cat = contexts.get(("category", live_slug)) if isinstance(live_slug, str) and live_slug else None
                live_cust = contexts.get(("customer", cand.customer_id)) if cand.customer_id else None
                live_versions = (
                    live_trig["version"] if live_trig else None,
                    live_merch["version"] if live_merch else None,
                    live_cat["version"] if live_cat else None,
                    live_cust["version"] if live_cust else None,
                )
                if live_versions != cand_versions:
                    if not (live_trig and live_merch and live_cat) or (cand.customer_id and not live_cust):
                        continue
                    fresh_cand = build_candidate(
                        cand.trigger_id,
                        live_trig["payload"],
                        live_merch["payload"],
                        live_cat["payload"],
                        live_cust["payload"] if live_cust else None,
                        norm_now,
                        set(sent_suppressions),
                        repeated_strategies=strategy_history.get(cand.merchant_id, ()),
                        repeated_kinds=kind_history.get(cand.merchant_id, ()),
                        ignore_expiry=ignore_expiry,
                        consent_check_fn=check_customer_consent,
                    )
                    if not fresh_cand.eligible:
                        continue
                    res = compose_deterministic(
                        fresh_cand.category, fresh_cand.merchant, fresh_cand.trigger, fresh_cand.customer
                    )
                    cand = fresh_cand
                if not res.get("send"):
                    continue
                target_id = cand.customer_id or "merchant"
                s_key = f"{cand.merchant_id}:{target_id}:{suppression_key(cand.trigger, cand.customer)}"
                if s_key in sent_suppressions:
                    continue
                with conv_store.lock:
                    if conv_id in conv_store.conversations or conv_id in conv_store.ended_conversations:
                        continue
                    if cand.merchant_id in conv_store.opted_out_merchants or (cand.customer_id and (cand.merchant_id, cand.customer_id) in conv_store.opted_out_customers):
                        continue
                    state, _ = conv_store.get_or_create(conv_id, cand.merchant_id, cand.customer_id)
                    if state is None:
                        continue
                    state.sent_bodies.append(res["body"])
                    state.trigger = cand.trigger
                    state.merchant = cand.merchant
                    state.customer = cand.customer
                    state.category = cand.category
                sent_suppressions[s_key] = None
                sent_suppressions.move_to_end(s_key)
                while len(sent_suppressions) > _MAX_SUPPRESSIONS:
                    sent_suppressions.popitem(last=False)
                sh = strategy_history.setdefault(cand.merchant_id, [])
                sh.append(cand.strategy)
                del sh[:-5]
                kh = kind_history.setdefault(cand.merchant_id, [])
                kh.append(cand.kind)
                del kh[:-3]
                er = engagement_records.setdefault(cand.merchant_id, [])
                er.append({
                    "merchant_id": cand.merchant_id,
                    "trigger_id": cand.trigger_id,
                    "strategy_type": cand.strategy,
                    "sent_at": norm_now,
                    "suppression_key": res["suppression_key"],
                    "response_status": "sent",
                })
                del er[:-20]
                actions.append({
                    "conversation_id": conv_id,
                    "merchant_id": cand.merchant_id,
                    "customer_id": cand.customer_id,
                    "send_as": res["send_as"],
                    "trigger_id": cand.trigger_id,
                    "template_name": res.get("template_name", f"vera_{cand.kind}_v1"),
                    "template_params": res.get("template_params", []),
                    "body": res["body"],
                    "cta": res["cta"],
                    "suppression_key": res["suppression_key"],
                    "rationale": res["rationale"],
                })
            processed_ticks[tick_fp] = None
            while len(processed_ticks) > _MAX_TICKS:
                processed_ticks.popitem(last=False)
        self._send(200, {"actions": actions})

    def _reply(self, body: dict[str, Any]) -> None:
        required = ("conversation_id", "from_role", "message", "received_at", "turn_number")
        role = body.get("from_role")
        raw_conv, raw_mid, raw_cust = body.get("conversation_id"), body.get("merchant_id"), body.get("customer_id")
        if (
            any(k not in body for k in required)
            or not isinstance(raw_conv, str) or not raw_conv.strip() or len(raw_conv.strip()) > _MAX_ID_LEN
            or (raw_mid is not None and (not isinstance(raw_mid, str) or not raw_mid.strip() or len(raw_mid.strip()) > _MAX_ID_LEN))
            or (raw_cust is not None and (not isinstance(raw_cust, str) or len(raw_cust.strip()) > _MAX_ID_LEN))
            or not isinstance(body.get("message"), str)
            or not isinstance(role, str) or role not in {"merchant", "customer"}
            or not isinstance(body.get("turn_number"), int) or isinstance(body.get("turn_number"), bool) or body.get("turn_number") < 1
            or parse_timestamp(body.get("received_at")) is None
        ):
            self._send(400, {"error": "invalid_request", "details": "invalid /v1/reply payload"})
            return
        conv_id = raw_conv.strip()
        if isinstance(raw_mid, str) and raw_mid.strip():
            eff_mid = raw_mid.strip()
        else:
            with conv_store.lock:
                existing = conv_store.conversations.get(conv_id)
                eff_mid = existing.merchant_id if existing and existing.merchant_id else ""
            if not eff_mid:
                self._send(400, {"error": "invalid_request", "details": "merchant_id is required for unknown conversation_id"})
                return
        message = body["message"].strip()
        if not message or len(message) > _MAX_MESSAGE_LEN:
            self._send(400, {"error": "invalid_request", "details": "message must be 1..4000 chars"})
            return
        cust_id = raw_cust.strip() if isinstance(raw_cust, str) and raw_cust.strip() else None
        status, resp = process_reply(
            conv_store, conv_id, eff_mid, message,
            from_role=role, turn_number=body["turn_number"],
            customer_id=cust_id if role == "customer" else None,
            contexts_sync_fn=_sync_state_contexts,
            llm_reply_fn=compose_llm_reply,
            action_reply_fn=build_deterministic_action_reply,
            helpers={"digest_item": digest_item, "fmt_date": fmt_date, "offer_label": offer_label, "humanize_theme": humanize_theme},
            metadata=body.get("metadata") if isinstance(body.get("metadata"), dict) else body,
        )
        if status == 200:
            with LOCK:
                recs = engagement_records.get(eff_mid)
                if recs:
                    action = resp.get("action")
                    recs[-1]["response_status"] = "opted_out_or_ended" if action == "end" else ("replied" if action == "send" else "waiting")
        self._send(status, resp)


def serve(host: str = "0.0.0.0", port: int = 8080) -> None:
    cfg = get_llm_config()
    server = ThreadingHTTPServer((host, port), UnifiedHandler)
    server.daemon_threads = True
    mode = f"HYBRID ({cfg['provider']}:{cfg['model']})" if cfg["enabled"] else "DETERMINISTIC FALLBACK"
    print(f"Vera unified bot v{ENGINE_VERSION} listening on http://{host}:{port} [{mode}]", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    raw_port = os.getenv("PORT", "8080").strip()
    port = int(raw_port) if raw_port.isdigit() and 1 <= int(raw_port) <= 65535 else 8080
    serve(os.getenv("HOST", "0.0.0.0"), port)
