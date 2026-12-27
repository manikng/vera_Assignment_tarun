# Vera AI Agent - Eval, Benchmark, Failure Analysis, and Optimization Sequence

This file records only the major parts in sequence, in simple text, following `SKILL.md` (Autoresearch Universal).

## 1. Repo Discovery
- Scanned the repository (`bot.py`, `vera_server.py`, `engagement_selector.py`, `auto_reply_gate.py`, `intent_router.py`, `conversation_engine.py`, `llm_client.py`, `expanded/`, and all test files).
- Stack: Python 3.10+ standard library only (zero external runtime dependencies), Gemini 3.5 Flash-Lite via HTTP JSON, plus deterministic guardrails and FSM routing.

## 2. Target & Binary Evals Setup
- Target: Optimize Vera's `[COMPOSER]` (`_COMPOSER_SYSTEM_PROMPT`) and `[REPLY]` (`_REPLY_SYSTEM_PROMPT`) prompts inside `.autoresearch/` without modifying source code.
- Defined 5 binary (yes/no) eval criteria over a 6-item batch per cycle (3 fixed validation items: `compose:T06`, `compose:T07`, `reply:commitment_mixed`, plus 3 rotating items; max score = 30):
  1. Schema & Safety Guardrails (command: JSON schema, `bot._violates_guardrails`, number provenance, unverified `% off` check)
  2. Context & Trigger Alignment (command: `bot._validate_llm_alignment`, dentist `Dr.` prefix, commitment action-mode checks)
  3. Category & Recipient Language Fit (llm-judge: vertical tone, zero hype/markdown/ISO dates, real Hinglish/regional mix)
  4. Decision Sharpness & Action Handoff (llm-judge: sharpest fact or immediate concrete draft/checklist on commitment, no impossible external actions)
  5. Engagement & Single Final CTA (llm-judge: engagement lever + one clear final CTA)

## 3. Initial Benchmarks (Baseline)
- Existing repo suites: All 5 passed (`test_intent_router.py`, `test_auto_reply_gate.py`, `test_unified_engine.py`, `test_bot.py`, `adversarial_tests.py` with 175 assertions).
- Live end-to-end judge (`judge_simulator.py`, scenario `all` against `vera_server.py` + Gemini 3.5 Flash-Lite): Passed 4/4 (`warmup`, `auto_reply`, `intent`, `hostile`).
- Autoresearch Cycle 1 baseline prompt (`571` words): Scored **25/30** (validation: **13/15**).

## 4. Failure Analysis (What Broke Across Cycles)
- `compose:T01` and `compose:T02` (`active_planning_intent`): Dropped the full business name (`Mylari South Indian Cafe`, `Zen Yoga Studio`) or dropped words from `intent_topic` (`corporate bulk package` instead of `corporate bulk thali package`).
- `reply:commitment_mixed`: Used markdown `**`, omitted `Dr. Bharat`, turned a 50% call drop into an unverified `"50% of patient trust"` claim, skipped the factual answer, or ended with `cta="none"`.
- `compose:T05` (`category_seasonal`): Emitted robotic report headers (`summer demand shift notice (...)`).
- `compose:T07` (`chronic_refill_due`): Misplaced `"ji"` on the owner's name (`Ramesh ji`) or leaked `"morning_delivery"` when primed by a literal snake_case example.
- Rotating edge cases (`T18`, `T21`, `T22`, `T28`, `T30`, `reply:commitment_hindi`, `reply:curious_ask`, `reply:customer_slot_choice`): Paraphrased `"Diwali"` as `"festive season"`, dropped `value_now` (`145`), omitted IPL match details or promoted weekday offers on Saturday, wrote pure English on Hinglish inputs, talked about the customer in third person (`draft for Priya`), or invented `20% off` when `active_offers` was empty.

## 5. Evaluate and Improve Loop (Runs 1 to 11)
- Run 1 (`baseline`): **25/30** (val **13/15**) -> KEEP.
- Run 2 (`add_constraint`): **26/30** (val **12/15**) -> DISCARD (regressed on `T07` and `reply:commitment_mixed`).
- Run 3 (`add_negative_example`): **29/30** (val **15/15**) -> KEEP (`T06`, `T07`, `reply:commitment_mixed`, `T16`, `T20` all 5/5; `T18` missed `"Diwali"`).
- Run 4 (`restructure`): **24/30** (val **13/15**) -> DISCARD (dropped `T06` and `Dr.` constraints).
- Run 5 (`tighten_language`): **19/30** (val **11/15**) -> DISCARD (`T07` leaked `morning_delivery`, plus 1 transient Gemini HTTP 503 on `T26`).
- Run 6 (`remove_bloat`): **25/30** (val **15/15**) -> DISCARD (exposed `[REPLY]` Hinglish and third-person customer gaps).
- Run 7 (`add_counterexample`): **25/30** (val **15/15**) -> DISCARD (`T01` and `T02` both improved to 5/5; `T05` hit transient Gemini HTTP 503).
- Run 8 (`add_constraint`): **28/30** (val **15/15**) -> DISCARD (`plateau_counter` hit 5).
- Run 9 (`plateau_break` fresh rewrite): **25/30** (val **11/15**) -> DISCARD (confirmed literal `"morning_delivery"` in prompt primed the LLM to emit it).
- Run 10 (`add_negative_example`, replacing underscore example with `"morning delivery"`): **30/30** (val **15/15**) -> KEEP! Fixed `T01`, `T02`, `T05`, `T06`, `T07`, and `reply:commitment_mixed` on the exact same batch where Run 1 scored 25/30.
- Run 10 Criteria Health Check: `schema_safety_guardrails` (56/60), `context_trigger_alignment` (47/60), `category_recipient_language_fit` (46/60), `decision_sharpness_action_handoff` (50/60), `engagement_compulsion_single_final_cta` (57/60).
- Extra generalization check + Run 11 (`add_constraint` for `T21` and `reply:commitment_hindi`): Fixed `T18`, `T22`, `reply:curious_ask`, `reply:customer_slot_choice`, and `reply:commitment_hindi` (zero invented `20% off`), while Run 11 hit transient Gemini timeouts (`10/30`, DISCARD), so Run 10's prompt remains saved as the best prompt.

## 6. Final Outcome & Verification
- Baseline vs Best on Batch 1 (`T06, T07, reply:commitment_mixed, T01, T02, T05`): **25/30 (83%) -> 30/30 (100%)** (+20% score gain; validation **13/15 -> 15/15**).
- Most effective mutation operator: `add_negative_example` (2/2 KEEP rate = 100%).
- Best prompt saved in `.autoresearch/best_prompt.txt`; full run history saved in `.autoresearch/results.jsonl`.
- Applied the winning `[COMPOSER]` and `[REPLY]` prompts from `.autoresearch/best_prompt.txt` into `bot.py` (`_COMPOSER_SYSTEM_PROMPT` and `_REPLY_SYSTEM_PROMPT`).
- Re-ran all 5 repo test suites (`test_intent_router.py`, `test_auto_reply_gate.py`, `test_unified_engine.py`, `test_bot.py`, `adversarial_tests.py`) and live `judge_simulator.py` (`all` scenario against `vera_server.py`) after the final edit: all passed (`warmup`, `auto_reply`, `intent`, `hostile`).
