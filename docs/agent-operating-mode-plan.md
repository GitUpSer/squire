# Agent operating mode: updates, persistence, solutions (approach B) + two bugs

Status: Phases 0–4 shipped and live on the founder agent 2026-12-21 (image `tenant-pilot-v0.4.0-rc24`); evaluation and customer rollout still open — see Implementation status at the end. Evidence: founder session `20261121_135207_b3d796` (2026-12-21, ~12h DataBazaar incident-pipeline build). Hermes v2026.9.24, pilot ("squire") runtime path only; the legacy Telegram path is out of scope.

## Why (what the transcript showed)
- Silence: 7h gap (08:21–15:21 UTC). The agent dispatches background `delegate_task` runs and ends its turn; heartbeats only fire inside a running turn. Upstream's delegation notice says "absorb it silently" (`gateway/run_notifications.py:1652,1825`) and it replied a literal `[SILENT]` 3 times.
- Stops after check-ins (5 of 6): check-ins did not interrupt anything (the squire adapter queues mid-run messages). Answering one dispatches no work, so nothing wakes the agent again. Reinforced by `SOUL.md:81` ("do the first useful chunk and report back") and `tools/process_registry_notifications.py:208` ("end your turn after acting on this one").
- Problems without fixes (~6): nothing in its instructions asks for a fix or next step. A USER.md memory demanding end-to-end work was ignored, so prompt text alone is not enough; the harness must carry the goal.

## Principles
- Durable rules live in the cached system prompt, delivered centrally; no per-turn repetition.
- Reminders are event-triggered and turn-scoped (silence nudge only when silent).
- The harness, not the model's memory, owns "is the task finished?" (`/goal`).
- Measure against the founder transcript before and after; one change at a time.

## Phase 0 — Bug A: background agents' tools vetoed (ship first, own PR)
Root cause: `squire_overlay/__init__.py:37-56` keys the durable tool ledger to `_current_event` (`adapter.py:21`). Upstream copies the context into every delegate child, async delegation and cron run (`tools/delegate_tool_dispatch.py:150`, `tools/async_delegation.py:700,1007`). When the parent turn ends its inbox row leaves `running`, `store.tool_start` (`store.py:275`) returns False and every later tool call is blocked: 36 errors, 4 of 26 subagents dead.
- Fix (~6 lines): on the first ledgered call for an event, record `(session_id, turn_id)` from the hook kwargs in `event.metadata["squire_owner"]`. A call from a different `(session_id, turn_id)` is detached background work: skip the ledger in `pre_tool`/`post_tool`. Approval and group checks stay ahead of this, unchanged.
- Test (`overlay/tests/test_runtime.py`): owner call allowed; `store.finish(event)`; child call via `copy_context().run` in a thread is allowed; owner call after finish is still blocked.
- Accepted limit: detached tools are not crash-deduplicated (they never usefully were).

## Phase 0 — Bug B: compaction always falls back and loses the goal (same PR)
The "duplicate history" was not a bug (in-place compaction archives old rows). The real bug: every summary failed and fell back to a deterministic summary, nested three deep, so the goal was lost.
- Founder config carries `auxiliary.compression.model: claude-opus-4-7` / `compression.model: claude-opus-4-8` (kept verbatim by the founder migration). With provider `auto` on openai-codex this returns 400.
- Upstream bug: the fallback-to-main path clears `summary_model` but `call_llm(task="compression")` re-reads the configured model (`agent/context_compressor.py:3716-3736`, `agent/auxiliary_client.py:6034,6051`), so the retry fails the same way.
- Fixes: (1) founder volume: blank both models (live config edit, founder runs it); (2) new patch in `tenant-image/patches/` passing `model=self.model` on fallback, with a marker in `markers.tsv`.

## Phase 1 — Operating rules in the cached system prompt
- Deliver via top-level `platform_hints.squire.append` (corrected: not under `agent:`; `agent/agent_init.py:1394` reads the top-level key) in `overlay/managed/config.yaml`. It is part of the system prompt (`agent/system_prompt.py:56`), cache-stable, and reaches every tenant on the next image without touching SOUL.md. ~150 tokens:
  - Finish the whole task. A check-in gets a one-line answer, then keep working. Milestones are for reporting, not stopping.
  - Before multi-step work, say in one line what you're about to do; send a short plain-language update at each milestone and whenever results come back.
  - Never report a problem alone: give the fix, the exact next step (who, where, link or command), and do every part you can yourself first.
  - Ask only before: spending money, deleting, messaging people outside this chat, or changing credentials. Everything else, just do.
  - Rules about what to notify for a *product* (e.g. "only alert me on fixes") do not silence updates about building it.
- SOUL.md: delete line 81; strip maintainer HTML comments (~500 tokens reach the model today). Existing tenants: `bootstrap.py` removes the exact line-81 sentence only if still present verbatim (never touches customised text).
- Move `onboarding.POLICY` + `connections.GUIDE` from `pre_llm_call` to `ctx.register_system_prompt_section` (keep only the per-turn identity line). Saves ~950 tokens per user message, which accumulate in history.

## Phase 2 — Managed config knobs (no code)
- ~~`agent.intent_ack_continuation: true`~~ Dropped after review: it treats any short "let me / I'll …" reply on a fresh session as a stall, including approval questions ("it costs $20 — want me to go ahead? Let me know"), and nudges the agent to act before the owner answers. Upstream `stall_guards` already covers real stalls; left at `auto`.
- `agent.gateway_timeout: 1800` (template has 600); `agent.budget_warning_ratio: 0.8` so a capped turn ends with a plan.
- `agent.gateway_notify_interval: 120`, `display.busy_ack_detail: true`. Keep `tool_progress: off` (too noisy for beginners).
- Note: managed values become user-immutable; only pin keys we mean to own.

## Phase 3 — Persistence with Hermes `/goal`
- `/goal` (`hermes_cli/goals.py`) re-checks an open goal after every turn, including internal delegation-complete turns (`gateway/run_goals.py:316`), and can `wait` while delegations run. Max 20 turns; user stops with `/goal clear` or `/goal pause`.
- Gap: only users can set it. Add a `squire_set_goal` tool (`ctx.register_tool`) calling `GoalManager(session_id).set(goal)`; the rules tell the agent to set a goal for any task that needs more than a few steps and to clear it when done. Verify which session id the handler receives.
- Judge model: set `auxiliary.goal_judge` to the tenant's main provider/model explicitly (empty has no default on openai-codex). Verify on the canary; track judge cost per turn.
- Override the two upstream notice sentences in `SquireAdapter.handle_message` when `event.internal`: replace "absorb it silently" / "end your turn after acting on this one" with "if this moves the task forward, tell the user in one line, then take the next step". No patch needed (internal events bypass `pre_gateway_dispatch`).

## Phase 4 — Silence nudge
- `transform_tool_result` hook: if more than 5 min have passed since the last user-visible send (track via `on_interim_message` and adapter `send`), append one line: "The user hasn't heard from you in a while: say in a few words what you're doing, then continue." At most 2 per turn.
- Skip a separate idle heartbeat for now; Phases 3 and 4 should cover the gaps. Revisit if the eval still shows waits over 10 min with nothing sent.

## Evaluation
- Scripted scenarios on `pilot-runtime-canary-founder`, taken from the transcript: (1) big multi-step task with background delegation; (2) "how's it going?" mid-task; (3) a blocker the agent can fix itself (placeholder git email); (4) a blocker the owner must fix (GitHub App permission).
- Measure: longest gap with nothing sent; whether work resumes after a check-in; whether every blocker message has a next step; tokens per turn. Baseline on the current image first.

## Rollout
- PR 1: Phase 0 (both bugs). PR 2: Phases 1–2. PR 3: Phases 3–4. Each gets a reviewer subagent and tenant-image CI.
- One image tag per PR; canary-founder first, then the founder's live agent (per `docs/runbooks/pilot-runtime-canary.md`), then the standard tenants.

## Open questions and risks
- Persistence vs safety: the approval list must stay narrow and explicit so "keep going" never overrides it.
- Goal judge cost and false "done"/"not done" verdicts; cap stays at 20 turns.
- `register_system_prompt_section` freezes per session: policy text changes apply to new sessions only (the founder's session has run since 2026-11-21, so start a fresh one after rollout).

## Implementation status (2026-12-21)

### Shipped
- **PR #21 — Phase 0 (`49e02cf`).** Bug A: the overlay tool ledger's owner is the first `turn_id` to reach it (`squire_overlay/__init__.py` `ledger_event_id`); other callers (delegates, async delegations, cron) skip the ledger, while approval and group checks still run first. Keyed on `turn_id` alone after review, because mid-turn compaction rotates `session_id`. Bug B: `patches/010-compression-fallback-main-model.patch` routes the fallback summary call to `provider="auto", model=self.model`, with a marker row and a `compression_fallback_gate` in `compatibility.py`. The founder volume's `compression.model` and `auxiliary.compression.model` were blanked by hand (backup at `/opt/data/config.yaml.bak-compression`).
- **PR #22 — Phases 1–2 (`1cac1b9`).** Rules text in `overlay/managed/config.yaml` under `platform_hints.squire.append`; managed knobs `budget_warning_ratio: 0.8` and `gateway_notify_interval: 120`; `gateway_timeout: 1800` set by `bootstrap.py` for private runtimes only (groups keep 300; the template is aligned). The SOUL.md line-81 sentence is deleted and maintainer comments are stripped (new tenants); `bootstrap.py` removes that exact sentence from existing private volumes. Onboarding POLICY + identity and `connections.GUIDE` moved from `pre_llm_call` to `register_system_prompt_section` (about 900 tokens per user message saved), and the per-turn hook is removed. `display.busy_ack_detail` was not set because upstream already defaults it to true.
- **PR #23 — Phases 3–4 (`d9c5c33`).** `squire_set_goal` tool (`persistence.py`, dm only) wraps Hermes `GoalManager` for the current session; the hint tells the agent to set a goal for multi-step tasks. No judge config was needed: the default `auxiliary.goal_judge` `provider: auto` resolves to the tenant's main route. `SquireAdapter.handle_message` rewrites the "absorb it silently" and "end your turn after acting on this one" sentences on internal events. A `transform_tool_result` nudge fires after 5 min without a user-visible send, at most 2 per turn; the "⏳ Working" heartbeat does not count as a send. Not in the original plan: goal continuations are parked behind the durable inbox so owner check-ins run first, and resume only if the goal is still active; `/approve`, `/deny`, `/stop`, `/cancel` and clarify answers now also reach goal and background-result turns.
- **Rollout.** Image `tenant-pilot-v0.4.0-rc24`: founder `sha256:5929856dbb5377eb28b9bcbb6eb0c3f78288d55fa639d479d9b1cd6fa2710e66`, standard `sha256:0bba03288fa75e04e69ea3ae5f7148e6929bc1762bde3166af9d96230b928c57`. `pilot-runtime-canary-founder` and the founder's live agent `tenant-454b261928a88ef2` (previously rc23 `sha256:8d2dbe67…`) are verified in-container: vault, gateway and Hindsight up; rules present; SOUL sentence removed; timeout 1800; patch 010 applied; no plugin errors.
- Each PR had an independent review; the findings were fixed before merge.

### Open
- **Evaluation not run.** The canary has no working messaging connection, so the four scripted scenarios and their baseline never ran. Next: the founder sends `/new`, restates the DataBazaar goal, and the resulting transcript is compared with session `20261121_135207_b3d796` (longest silence, resume after a check-in, a next step with every blocker, tokens per turn).
- **Goal-judge cost per turn** has not been measured.
- **Customer rollout:**
  - Move `tenant-31683b60d4327c22393e9088` and `pilot-runtime-canary-standard` to rc24 (they are on rc18/rc20 with a dead registry token).
  - Repoint control-api `TENANT_IMAGE` and `PILOT_FOUNDER_IMAGE`, and the founder's DB `image_ref`.
  - Send `/new` on each customer agent (prompt sections freeze per session).

### Known limits
- A background agent's `execute_code` RPC tool calls carry no `turn_id`, so they are still vetoed after the parent turn ends (`shortcut:` comment in `__init__.py`).
- Trial tenants whose model is the one-line `anthropic:claude-sonnet-5` get a cheaper Claude judge, not their main model.
- If the goal judge fails, Hermes keeps continuing up to 20 turns. Stop a goal with `/goal clear` or `/goal pause`; `/stop` only ends the current turn.
- A restart mid-goal leaves the goal active but idle until the owner writes (upstream behaviour).
- A parked goal can resume while an `uncertain` inbox row holds owner work for operator review (as before this PR).
- Group runtimes receive the hint sentence naming `squire_set_goal` but don't have the tool (harmless).

