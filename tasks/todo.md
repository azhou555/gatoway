# Plan: adopt the validated strict routing rule in router.py

## Goal

Make production routing match the only quality-safe candidate from the policy
screening (`strict_evidence` / `paired_price`): raise the confident-downgrade
bar and send low-evidence requests to the frontier model instead of a cheap
rung. Expected live effect: ~90% of requests route to Kimi, a small set of
well-evidenced tasks downgrade. This trades ~9% more cost than today's router
for ending the measured −14-point quality loss.

## The rule being ported (from `routing_policies.select`, strict path)

- Similarity floor `0.4` (was `0.3`).
- At least `3` primary-model neighbors per rung (was `2`).
- Every qualifying neighbor scores `>= 0.95` (new gate; today only the mean is checked).
- Mean still `>= bar` (threshold-adjusted, unchanged).
- Evidence is **primary-only**: a rung is judged by observations of `rung.primary`,
  not by fallback models folded in via `MODEL_RUNG_NAMES`.
- Insufficient evidence / below floor -> fall back to **Kimi**, not gpt-oss.

## Changes — `gatoway/router.py`

- [ ] `CONFIDENCE_FLOOR = 0.3 -> 0.4`
- [ ] `MIN_OBSERVATIONS = 2 -> 3`
- [ ] Add `MIN_NEIGHBOR_EFFECTIVENESS = 0.95`
- [ ] Add `LOW_EVIDENCE_FALLBACK_RUNG = "kimi"` (keep `FALLBACK_RUNG = "gpt-oss"`
      as the generic default used by circuit_breaker/app — do NOT repoint it).
- [ ] `fallback_rung_for_tokens`: use `LOW_EVIDENCE_FALLBACK_RUNG`; when it does
      not fit the context, return the most-capable capable rung (`capable[-1]`)
      instead of the cheapest (`capable[0]`), so the oversized edge stays a
      frontier choice. `# ponytail: >131k inputs fall to the largest-window rung; revisit only if huge requests become common`
- [ ] `decide()` rung loop:
      - group evidence primary-only (`observation.model_id == rung.primary`),
        replacing the `MODEL_RUNG_NAMES` pooling for the promotion decision;
      - add per-neighbor gate `all(e >= MIN_NEIGHBOR_EFFECTIVENESS ...)` alongside
        the existing mean check;
      - both low-evidence return sites already call `fallback_rung_for_tokens`,
        so they inherit the Kimi fallback — no extra change.

## Changes — coupled modules

- [ ] `gatoway/routing_policies.py:27`: replace `CONFIDENCE_FLOOR` with literal
      `0.3` for the non-strict floor, so the frozen screening re-runs unchanged.
- [ ] `gatoway/bank_density.py`: no code change — it re-exports the bumped
      constants, so coverage now measures against the real routing bar. Confirm
      its tests still pass with the new thresholds.

## Tests — `tests/test_router.py`

- [ ] Rewrite `test_shared_gemma_fallback_evidence_counts_for_qwen3_small_rung`
      to assert the **opposite**: fallback-model observations do NOT promote a
      rung (primary-only).
- [ ] Update the three fallback-tier assertions (lines ~108, ~134, ~143) from
      `FALLBACK_RUNG` to the Kimi low-evidence fallback.
- [ ] Fix fixtures that assumed 2 neighbors promote (line ~51) to use 3.
- [ ] Add: a neighbor below 0.95 blocks promotion even when the mean clears the bar.
- [ ] Add: oversized-beyond-Kimi input falls to the most-capable capable rung.

## Verification

- [ ] `.venv/bin/python -m pytest tests/test_router.py tests/test_routing_policies.py
      tests/test_bank_density.py tests/test_app.py` green.
- [ ] Full suite (`395 passed, 28 skipped` baseline) stays green.
- [ ] Spot-check `circuit_breaker.py` default rung is still `gpt-oss` (unchanged).

## Open decision for the user — ship live, or gate?

The screening report explicitly promotes **no** policy and asks for fresh-task
validation of the proposed downgrades first. This change flips live routing to
near-always-Kimi. Two options:
  1. Merge as the new production default now (simplest; accepts the report's
     caveat that only 16 fresh structured/reasoning tasks backed it).
  2. Land the code but keep it behind validation: re-run `bank_density` + a fresh
     coding/open-ended eval before flipping, per the report's "next validation".
Recommend (2). Decide before implementation.

## Review (implemented — land-and-gate, reversible)

Approach changed per "land and gate, don't make a change we can't revert":
the strict rule ships behind env flag `GATOWAY_STRICT_ROUTING`, default OFF.
With the flag unset the router is byte-for-byte unchanged, so this is NOT a
production behavior change yet — it is dormant code. Revert = unset the flag
(or `git revert`), no data migration.

Because `CONFIDENCE_FLOOR`/`MIN_OBSERVATIONS` are no longer mutated, the
coupled edits dropped out entirely:
- `routing_policies.py` — NOT touched (its non-strict floor stays 0.3).
- `bank_density.py` — NOT touched (still measures current coverage).
- existing `test_router.py` tests — NOT touched (they prove flag-off == today).

Changes made, all in `gatoway/router.py`:
- `STRICT_ROUTING` flag + `_env_flag()` reader; strict constants
  `STRICT_CONFIDENCE_FLOOR=0.4`, `STRICT_MIN_OBSERVATIONS=3`,
  `MIN_NEIGHBOR_EFFECTIVENESS=0.95`, `LOW_EVIDENCE_FALLBACK_RUNG="kimi"`.
- `PRIMARY_RUNG_NAMES` (primary-only evidence map).
- `fallback_rung_for_tokens`: frontier fallback + most-capable (`capable[-1]`)
  oversized substitute under strict; unchanged otherwise.
- `decide()`: floor/min-obs/rung-map/per-neighbor-0.95 gate all switch on the
  flag; default path identical to before.
- Added 6 tests in `tests/test_router.py` (14 -> 20): 5 strict-path behaviors +
  1 `_env_flag` parser test.
- Added `tests/conftest.py` autouse fixture pinning `STRICT_ROUTING=False`, so
  an ambient `GATOWAY_STRICT_ROUTING` (providers calls `load_dotenv()`) can't
  flip routing mid-suite.

Port fidelity: `policy_eval.py:65` fetches via the same `router.fetch_neighbors`
(`NEIGHBORS_PER_MODEL=5`), so production strict sees the same evidence the
screened `strict_evidence` policy saw.

Verification: `404 passed, 28 skipped` (was 395+28; +6 of the +9 are this
change, +3 pre-date it). Suite still 404 with `GATOWAY_STRICT_ROUTING=true`
exported, proving the fixture holds. Env switch confirmed live: unset ->
floor 0.3; `=true` -> low-evidence routes to Kimi.

Landed as PR #2 (`f67a014`).

## Gate — how to flip after validation

Still gated per the report's "no policy promoted". To promote:
1. Re-run `bank_density` + a fresh coding/open-ended eval (not the 16 holdout tasks).
2. If quality-safe, set `GATOWAY_STRICT_ROUTING=true` in the deploy env.
3. Watch routing mix (~90% Kimi expected) and cost (~9% over current).
Once settled, flip the default in code and delete the old branch — don't let
the two-rule fork linger.

Reverting the flag does NOT revert the data. `app.py` scores live decisions
into `decision_history`, the bank `decide()` reads from:
- A strict window leaves ~90% Kimi rows behind; after unsetting the flag the
  default router will see more Kimi evidence than before and promote to Kimi
  more often. Record the strict window's time range so those rows can be
  excluded on revert.
- Strict routing barely calls cheap models, so the bank won't accumulate the
  evidence needed to downgrade — densification must come from the offline
  pipeline, not live traffic.
- Classifier-failure path: `app.py` calls `fallback_rung_for_tokens`, so strict
  routing sends it to Kimi too. Pinned by
  `test_classifier_failure_under_strict_routing_falls_back_to_kimi` (2026-11-26).
---

# Plan: routing digest for long prompts (prototype, 2026-10-19)

MiniLM truncates at 256 tokens, so long prompts route on their opening only.
Prototype a deterministic <=254-token digest: head + cue-word instruction
sentences from the middle + tail. Prompts that already fit are unchanged.
Production `embed()` is NOT rewired in this prototype.

- [x] `routing_digest()` prototyped (lost; moved into the probe, production
      `embeddings.py` unchanged)
- [x] `scripts/long_prompt_probe.py`: wrap eval prompts in 2K/5K-token filler
      (instruction at start/middle/end); compare truncate vs digest vs chunk-mean
      on top-5 neighbor overlap and simulated `decide()` agreement, offline
      against the p6 checkpoints (no DB, no model calls)
- [x] Collision check of train prompts under every method (none)
- [x] Record results + recommendation in a Review section

## Review (2026-10-19)

**Verdict: neither approach is safe to ship. Production is unchanged.**

Probe: 35 eval prompts wrapped in 2K/5K/20K tokens of filler; p6 bank simulated
offline with the real `decide()`. "route" = same rung as the unwrapped prompt
under production. Raw output: `artifacts/long_prompt_probe/results.{txt,json}`.

| 5K filler, instruction in middle | top-5 overlap | same rung | cheaper | pricier | ms |
|---|---:|---:|---:|---:|---:|
| truncate (today) | 0.08 | 0.14 | 0.06 | 0.80 | 8 |
| single digest | 0.08 | 0.17 | 0.09 | 0.74 | 23 |
| maxsim_cue | 0.71 | 0.80 | 0.09 | 0.11 | 25 |

| Pure filler (no request) | routed on evidence, default | strict |
|---|---:|---:|
| truncate, 2K / 5K / 20K | 0.11 / 0.14 / 0.20 | 0.00 / 0.00 / 0.00 |
| maxsim_cue, 2K / 5K / 20K | 0.91 / 0.89 / 0.97 | 0.11 / 0.17 / 0.91 |

- Single <=254-token digest: safe (no invented evidence) but barely helps;
  filler fills its budget and mean pooling dilutes the instruction.
- Max-sim recovers the instruction (80% same rung) but invents evidence:
  the max over many filler paragraphs clears the 0.3/0.4 floors for almost any
  text, and at 20K it pushes strict routing cheaper (31-46% of cases).
- No floor separates them: pure-filler best match 0.41-0.48; real wrapped
  prompts p10/p50 0.43/0.54; even unwrapped prompts have p10 0.44.
- "Inline" placement (instruction inside a filler paragraph) is the realistic
  floor for max-sim: 40-54% same rung.
- Fixed in-run: cue ranking now runs over ALL segments before capping (earlier
  cap could drop the true last paragraph).
- Limits: filler is this repo's own docs, which mention bank task families,
  so it is a harsh null; bank has no long prompts; metric is agreement, not
  answer quality.

Options not yet tried: route per segment and require agreement; a long-context
embedding model; bootstrapping long prompts into the bank.

**Closed 2026-11-26.** Escalate-only (max-sim may only move pricier than
truncate) is ruled out by arithmetic on `results.json`. Its same-rung rate can't
exceed 1 - truncate's pricier rate, which is 0.20 whenever the instruction isn't
at the start (0.57 at the start). Under strict, truncate already falls to Kimi,
so escalate-only equals truncate. Parked because there's no evidence the
problem occurs. The `gatoway` DB holds 106 rows, the newest from 2026-09-06,
with no prompt text stored, so live prompt length can't be measured. Revisit
only if real traffic shows >256-token prompts (store a token count per request
first).

---

# Plan: clean the canonical bank (2026-11-26)

`gatoway_eval_measured_20261008_p6` (still the `policy_eval` default) predates
`990121c`, so about 40 of its rows score truncated reasoning fragments. The p7
re-bootstrap into `gatoway_eval_measured_20261015_p7` stopped at 10/102 on
2026-10-15 because NRP was slow. Full notes are in stash@{0}, `tasks/todo.md`.

- [x] Fingerprints of the 11 p7 checkpoints still match current code (no
      fingerprinted file changed since 990121c), so resume is valid
- [x] NRP probe: qwen3/glm-5/gemma-small ~3-6s; **kimi ServiceUnavailable
      (upstream connect error, 3/3)**
- [~] Resume launched 2026-11-26 under caffeinate; log
      `artifacts/bootstrap_p7_resume_20261126.log`. Kimi cells fail fast and stay
      unscored; a later resume refills only those. **Stopped at 17/102**
      (`shared_database_split`, the first rubric prompt) with
      `JudgeInfrastructureError`: Kimi is the judge and still down. No 0 rows
      were written. p7 has 16 prompts: 8 rungs on 1-11, 7 rungs (no kimi) on 12-16
- [ ] **Resume from tag `p7-bootstrap-base` (commit 03584a3; the annotated
      tag object itself is cfe6504), never from main.**
      `fingerprint()` hashes the raw bytes of `providers.py`, and the
      tool-call change (PR #3) edited it, so current code mismatches all 17
      checkpoints (checked 2026-12-21: base 17/17 match, branch 0/17). The
      edit is a no-op for bootstrap (no `tools` sent), but don't re-stamp or
      delete checkpoints. Pin the code instead. `PYTHONPATH` is required,
      because the venv's editable install otherwise imports the main checkout.
      Once: `git worktree add ../gatoway-p7 p7-bootstrap-base`. Each resume:
      `cd ../gatoway-p7 && test "$(git rev-parse HEAD)" = "$(git rev-parse
      'p7-bootstrap-base^{commit}')" &&
      set -a && . ../gatoway/.env && set +a && PYTHONPATH=$PWD caffeinate -i
      ../gatoway/.venv/bin/python -m gatoway.bootstrap_bank --database
      gatoway_eval_measured_20261015_p7 --checkpoint
      ../gatoway/artifacts/gatoway_eval_measured_20261015_p7`. The explicit
      `--checkpoint` matters: its default is `artifacts/<db>` under the cwd,
      which in the worktree is empty, so the run would start from scratch.
- [ ] Resume again once kimi is back, until 816 rows and no provider failures.
      A resume refills only cells with no cached response (provider errors,
      timeouts). A `TruncatedResponse` cell keeps its cached `responses` entry
      and is skipped again on every resume. List those from the checkpoints and
      decide per cell (drop the cached response to retry it, or accept the gap)
- [ ] Verify: no stored row came from a `finish_reason=length` response;
      diff p6 vs p7 per `row_id`, list the moved rows (expect ~40)
- [ ] Re-screen: `policy_eval --database gatoway_eval_measured_20261015_p7
      --output artifacts/policy_eval_p7`; confirm Unresolved 0; compare to p6
      with matched pairs + same scorer (lessons.md). **Also re-screen p6 with
      current code** (`policy_eval --database gatoway_eval_measured_20261008_p6
      --output artifacts/policy_eval_p6_rerun`). `policy_eval_p6` ran at 8192
      tokens / 240s, current code runs 32768 / 600s, and the cap alone moved
      coding −14.2 → about −1.7. Compare p7 against the rerun, not the old p6
      artifact, so the delta measures the bank and not the budget. Share
      outcomes so run-to-run provider/grader noise cancels: run the p6 rerun
      first, then copy its `outcomes.json` into `artifacts/policy_eval_p7/`
      before the p7 run. Outcomes are keyed `run/task/tier`, independent of the
      bank (the manifest is per directory), so every cell both banks select is
      scored once and reused. Run both on the same commit (`source_hash`)
- [ ] Bump `policy_eval --database` and `long_prompt_probe --checkpoints`
      defaults to p7; update memory pointer

Then, in order:
1. Strict-gate flip decision. The p7 re-screen alone is not enough: it reuses
   the existing expanded/scaffold/holdout/probe tasks. Per "Gate — how to flip
   after validation", first run `bank_density` on p7 plus an independently
   authored, fresh coding/open-ended eval, and flip only if strict is
   quality-safe there. Flipping `GATOWAY_STRICT_ROUTING` is a deploy, so the
   user decides.
2. Dead-rung analysis (bank-densification plan, Step 6) on p7 under **default**
   routing only. Rungs unused under strict say nothing. Pruning is a production
   change.
3. Sibling truncation caps not yet fixed: `agentic_eval.PROVIDER_MAX_TOKENS=2400`,
   `eval.py` coding 2048.

Environment: 10 `tests/test_coding_tasks.py` tests fail on host node v26 (it
rejects `--experimental-transform-types`). They pass on node 22. The Docker
grader is unaffected.

---

# Plan: tool-call pass-through with per-turn routing (2026-12-21)

Idea from Fireworks Nexus: route once per user turn, and let that model serve
the turn's tool calls. gatoway can't take agentic traffic today. `ChatMessage`
requires `content: str` (an assistant tool-call message has `null`), `tools`
is never forwarded, and `tool_calls` are dropped from the response. If tool
messages did get through, each step would bump `turn_count` (inflating the
threshold), re-route mid-turn, and write a near-duplicate `decision_history`
row per step. (Those rows are unscored, so the router skips them; the cost is
duplicate history, embedding work, and `batch_job` picking a mid-chain step
as the session's representative decision.)

Turn boundary: last message role `user` starts a turn; role `tool` continues it.

- [x] Request: `content` optional; accept `tool_calls`, `tool_call_id`, `name`;
      request-level `tools`, `tool_choice` forwarded to the provider call
- [x] `ProviderResponse.tool_calls`; skip the reasoning-content fallback when
      the model returned tool calls; response body returns them
- [x] `tool_call_routes (session_id, tool_call_id) -> tier`: every response
      that issues tool calls records them with the tier that served it.
      Insert-only, so concurrent or repeated turns can't overwrite each
      other (a per-session "current tier" slot could, and a turn key of
      index + text collided on repeated prompts — both tried, both replaced)
- [x] New turn: classify as today
- [x] Continuation answering a call this session issued: reuse that call's
      tier, no `process_turn`, no classify, no `decision_history` row
- [x] Any other continuation (no session, unknown session, unissued call):
      classify statelessly; writes no session row, route, or bank row
- [x] Content required except on assistant tool-call messages; empty
      `messages` is a 422
- [x] Provider 400/422 -> gateway 400, not counted toward tier cooldown, even
      when the other provider timed out (either order)
- [x] Tests replaying a tool chain through the HTTP layer

Blocked: live check. NRP returns 403 for the `.env` token (chat endpoint,
empty body; `/models` is public). Once refreshed, rerun the per-rung tool
probe; any rung that can't emit valid tool calls needs a capability gate when
`tools` is present. Until then tool pass-through is unverified against real
providers.

## Review (2026-12-21)

Built and tested offline. Not yet verified against real NRP models.

- `tests/test_tool_turns.py` replays tool chains through the HTTP layer with
  an in-memory sessions table: one classify per user turn, tool steps keep the
  turn's tier, `turn_count` stays put, one `decision_history` row per turn,
  `tools`/tool messages reach the provider, `tool_calls` come back with
  `content: null`. All 4 fail on the pre-change code.
- `test_providers.py`: a real `litellm.ModelResponse` with tool calls returns
  them and does not promote `reasoning_content` to the answer.
- Real SQL checked against a throwaway Postgres DB: `migrate` twice
  (idempotent), `resume_turn` None before a tier, tier round-trips after
  `record_tool_calls` (conflicts ignored). Dev `gatoway` DB migrated
  2026-12-21 (the superseded empty `sessions.current_tier/current_turn_key`
  columns dropped). Any other DB the gateway runs against must be migrated
  first, or the first tool-calling response 500s. Eval DBs are unaffected
  (eval.py never uses `SessionTracker`).
- A turn's bank row carries the first step's response embedding (often
  tool-call JSON). Nothing scores from it: `batch_job` copies it forward,
  the router reads only `input_embedding` + effectiveness.
- Suite: 458 passed, 29 skipped (`test_coding_tasks.py` excluded, node v26).

Open:
- Live check once the NRP token works, gating rollout: a full round trip
  THROUGH THE GATEWAY (tool call out, tool result replayed, final answer) for
  every model that can serve tool traffic, primaries AND breaker fallbacks.
  Assert the call schema, that the continuation stays on the turn's tier, and
  that it completes; include a fallback replay of a tool result WITHOUT
  `tools`. Gate failing models for any request that declares tools or carries
  tool-call history or tool results, not only when `tools` is present. A
  direct one-shot litellm probe per primary is only a first filter.
- **Tool calling is gated off** (`GATOWAY_TOOL_ROUTING`, default off, 2026-12-21):
  with it off, any request that declares tools or carries tool history is a
  400 before any DB write or provider call. Enable only after the migration on
  that DB, the live round trip below, and the call-ID fix below.
- **Fix before enabling the gate: upstream call-ID reuse.** `tool_call_routes`
  is insert-only on `(session_id, tool_call_id)`. A provider that emits
  deterministic IDs (Kimi K2's parser emits `functions.<name>:<idx>`; others
  emit `call_0`) reuses IDs across turns, so a later turn's result routes to
  the first turn's tier. Fix with gateway-owned unique IDs in the response
  (history is replayed by the client, so no reverse map is needed if the
  provider accepts arbitrary IDs; check that in the live round trip, Kimi's
  template parses the ID). Test: two turns, different tiers, same upstream ID.
- Next gaps for real agent harnesses: `stream: true` is silently ignored
  (client gets JSON, not SSE) and array-form `content` is a 422.
- Stickiness is per tier, not per model: the breaker can fail over to the
  tier's second provider mid-turn.
- A long tool chain can outgrow the stored tier's context window, and the
  breaker's estimate counts only message `content` (not `tools` schemas or
  tool-call arguments), so an oversized turn may reach the provider and fail
  there rather than get a clean 400. No mid-turn escalation.
- Bank evidence is all tool-free prompts, so routing tool-heavy turns to cheap
  rungs is unmeasured.
