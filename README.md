# Vera AI Challenge Bot (Unified Hybrid Architecture)

Strategy-routed hybrid **Gemini 3.5 Flash-Lite** (`thinkingLevel=MINIMAL`, strict JSON) + **Deterministic Guardrail & Fallback Engine**, built with zero third-party runtime dependencies (Python 3.10+ stdlib).

- **Endpoints (`vera_server.py`):** `GET /v1/healthz`, `GET /v1/metadata`, `POST /v1/context`, `POST /v1/tick`, `POST /v1/reply`, `POST /v1/teardown`

## Architecture
1. **Trigger Portfolio & Diversity Selector (`engagement_selector.py`):** Ranks eligible triggers across 5 strategies (`PERFORMANCE_INSIGHT`, `CATEGORY_KNOWLEDGE`, `SOCIAL_PROOF`, `MERCHANT_QUESTION`, `OFFER_OPPORTUNITY`) + `FUNCTIONAL_ASSISTANCE`, enforcing per-merchant cooldowns (`urgency >= 4` bypass), strategy/kind repetition penalties, grounded evidence checks, and consent/expiry pre-gates.
2. **Strategy-Routed Hybrid Composer (`bot.py` & `llm_client.py`):** Routes prompts by strategy without template-draft anchoring, honors `category.voice`, `offer_catalog` audience (`new_user` vs `repeat_user`), `conversation_history`, and regional/Hinglish language preferences (`en`, `hi`, `te`, `ta`, `kn`), returning `template_name` and `template_params` alongside grounded `body`, `cta`, `send_as`, `suppression_key`, and `rationale`.
3. **Hardened Post-Validation (`bot.py`):** Enforces `<untrusted_context_json>` isolation, LLM02 customer-reply privacy isolation, entity-scoped numeric provenance, generic `% off` discount blocking, milestone target consistency, unsupported external-action blocking, and non-weeknight IPL rules.
4. **3-Outcome Auto-Reply Gate & Guarded Intent FSM (`auto_reply_gate.py`, `intent_router.py`, `conversation_engine.py`):**
   - Pre-LLM auto-reply gate normalizes volatile numbers/times/phones and overrides with human intent/questions (Stage D) so mixed messages aren't dropped; pauses at 1–2x and stops retries at 3x without corrupting conversation stage.
   - Structured intent router handles mixed question+acceptance (`"How much does it cost? Also, let's get started."`), positive loss-aversion (`"I don't want to miss the offer"`), past-completion (`"I already joined"`), and commitment-over-question (`"Ok lets do it. Whats next?"`) transitions directly into concrete action drafts.

## Verification & Submission
```bash
python dataset/generate_dataset.py --seed-dir dataset --out expanded
python test_intent_router.py
python test_auto_reply_gate.py
python test_unified_engine.py
python test_bot.py
python adversarial_tests.py
python generate_submission.py
python vera_server.py
```
