# Lessons

## Background tasks: never `nohup … &` inside a `run_in_background` call
Doing so makes the wrapper exit immediately ("launched PID N") and the completion
notification fires for the *wrapper*, not the real work — which keeps running detached and
untracked, so you poll blindly. The user noticing ("has the entire thing stopped?") is the
signal you broke the signal. **Rule:** either background via the tool's `run_in_background`
alone (no trailing `&`, no `nohup`), or run foreground. One mechanism, never both.

## Comparing two eval runs: match the subset, the scorer, and the per-policy baseline
Before presenting any A/B quality table, three traps (all caught by advisor on the
densification re-screen, all were wrong in my first draft):
1. **Same scorer, recomputed.** Stored per-outcome scores may come from different scorer
   versions (json_exact went strict→fence-tolerant mid-project). Re-score BOTH runs' stored
   `response.content` with one function; don't trust `summary.json` deltas across a scorer change.
2. **Each policy's OWN baseline tier.** Don't use kimi's quality as "baseline strict" unless
   strict actually routed to kimi there. Compute every policy's selected-tier quality from its
   own manifest+outcomes. (I mislabeled coding 0.982→0.965 as 0.944→0.965.)
3. **Matched (run,task) pairs only.** A provider outage drops jobs non-randomly (the hard,
   top-rung-routed ones). Include a pair only if BOTH runs scored their selected tier, so
   missingness cancels instead of biasing the incomplete run upward.
Validate no scorer artifact with a control: `always_kimi` (same tier both runs) must be ~flat.

## Easy train evidence pulls routing BELOW a rung's competence
A densified neighborhood where the cheapest rung scores ~1.0 everywhere teaches the router
"cheap is fine" and downgrades harder in-family instances the cheap rung actually fails
(reasoning: discount_tax, holdout_probability, holdout_inclusion → gemma-small 0.0). To teach
a competence boundary, the train set must include in-family prompts the cheap rungs GET WRONG.
Do NOT patch this by adding the failing eval/holdout task to train — that's steering on the
test. Add independently-authored harder prompts instead. (Phase 4 did this and VALIDATED:
10 probe-verified prompts — gemma fails/stop, gpt-oss passes — restored cross-run reasoning
parity vs the sparse baseline and eliminated the vs-kimi gap on strict_evidence, zero new
regression. It is NOT free: the fix is bought with target-suite cost — current runs ~3.5% dearer
cross-run for +3.8 quality pts. Don't headline an `all`-group cost drop that an unrelated suite
caused; report the suites you changed.)

## Validate a bank change with two cheap gates before paying for a full re-screen
A re-screen is 675 provider calls with flaky top rungs. Two offline/near-offline gates answer
the question first (both advisor-prompted):
1. **prepare-only tier diff.** `policy_eval --prepare-only` builds the selected tier per
   (policy,task) from neighbors with NO inference. Diff tiers old→new and classify each change by
   the OLD run's deterministic (temp=0) per-(task,model) scores: quality-down = new regression,
   up-tier same-score = cost leak, target 0.0→1.0 = fix. Only (task,tier) cells with no prior
   observation need generation.
2. **Seed, don't re-run.** To fill just those gap cells, copy the prior run's `outcomes.json`
   into the new output dir; `policy_eval.one()` skips any key already carrying a `score`, so only
   the gaps regenerate — then `summarize()` still emits the full CI-bearing report.
Also: dropping a rung from a bootstrap is `rungs=[r for r in MODEL_LADDER if r.name!=X]` passed to
`bootstrap()` directly — the CLI only does all-rungs or a single `--rung`. Stored
`calculated_difficulty` is metadata (routing selects on similarity+effectiveness, router.py), so
`difficulty=None` on partial-rung rows is harmless.

## Screen a new bank prompt on ALL rungs for truncation, not just the two you care about
A new json prompt is bootstrapped at `max_tokens=512` (bootstrap_bank.max_tokens). Reasoning models
(gpt-oss, deepseek-v4-flash, qwen3, glm-5, kimi) can burn the whole budget on chain-of-thought and
hit `finish_reason=length` with truncated/degenerate output (seen: a literal `"A+B? no\n"×N` loop),
which scores 0. That 0 is a POISONED row: it teaches the router a competence ceiling the rung does
not have, and it shows up downstream as spurious up-/down-tier moves on OTHER tasks (Phase 5: two
prompts scored gpt-oss=0, flipping capacity_planning/holdout_selection to gpt-oss→qwen3 under
price_order/paired_price). A gemma=0/qwen3-small=1 split screen is NOT enough — screen every rung,
assert `finish_reason=='stop'` AND score==1 on every rung above the one you want to fail, and pick
instances where the reasoning models answer concisely. Verify the stored `calculated_effectiveness`
per `row_id(pid, model)` in the DB after bootstrap, not just the pre-screen. (advisor-caught.)

## A change to `fetch_neighbors` ordering IS a routing change — re-measure before reporting
Adding `routing_id` as the `fetch_neighbors` ORDER BY tiebreaker felt like harmless hygiene; it is not.
`router.py` is inside `policy_eval`'s `source_hash`, so every stored manifest is stale, and the tiebreaker
deterministically PINS previously-flipping ties — which can lock in the more expensive branch. Here it pinned
two scaffold tasks (`event_log`, `task_tracker`) to kimi under `current`, swinging the `all`-group savings
from the +17.0% I had already reported to **−2.2%** (holdout stayed 1.000/38.7%; the swing was 100% those two
scaffold up-tiers). Quality was safe (scaffold 0.889→1.000) but the cost headline reversed sign. Rule: treat
any `fetch_neighbors`/`decide` edit like a bank change — `policy_eval --prepare-only` → decision diff →
seeded summary → report the NEW numbers, and never re-pick the tiebreaker to make the eval cheaper (that is
tuning on results, which the manifest design forbids). The pre-existing +17% was itself a lucky draw of the
old unstable ordering, not a real baseline. (advisor-caught; reconcile call.)

## Equal-distance neighbor ties are often STRUCTURAL (identical embeddings), not just unordered rows
When two neighbor rows tie to many decimals, check `a.input_embedding <=> b.input_embedding` — here it was
**0.0**. Two different scaffold prompts (`booking_by_room`/`booking_slots`) share a long "# Bookings REST API"
preamble, and MiniLM's 256-token cap truncates before the distinguishing text, so they embed identically and
the router cannot tell them apart. A `routing_id` tiebreaker makes the choice STABLE but does not make it
CORRECT — the real fix is front-loading the distinguishing spec, raising `max_seq_length`, or deduping. Don't
write off repeated tie churn as "pure nondeterminism" until you've ruled out an embedding collision.

## Diff eval runs against a SAME-CODE baseline, and separate genuine moves from tie-break noise
A stored `policy_eval` manifest carries a `source_hash` over all of `gatoway/`+`benchmarks/`; if it
differs from your new run, the tier diff conflates your change with code drift. Rebuild the baseline
by running `--prepare-only` on the OLD bank DB under CURRENT code (confirm stored-vs-rebuilt = 0
decision diffs). Even then, not every tier change is caused by your edit: `fetch_neighbors` orders by
`input_embedding <=> $1` with no tiebreaker, so equal-distance rows reorder when the bank gains rows,
swapping boundary neighbors in/out of the top-5-per-model and flipping a few unrelated tasks
(Phase 4+5: contact_book/event_log). Confirm causation with a neighbor-set diff matched by
`row_id(pid,model)`: a GENUINE move has your new prompts actually in the task's gemma top-5; NOISE has
zero new rows present yet the mean still shifts. Report only the genuine ones as the fix's cost.

## Before concluding "my change caused a regression": complete the run, compare the right baseline, inspect the artifact
Phase 6: I reported scaffold quality "cratered 1.0→0.562, caused by a missing PUT exemplar" — wrong on three
counts, all self-inflicted:
1. **Incomplete run.** `policy_eval` writes `summary.json` BEFORE the unresolved-job check, so a run with
   timed-out jobs still produces a summary. My q=0.5625 was exactly 4.5/8 (one scaffold cell still pending).
   ALWAYS confirm `Unresolved: 0` (check outcomes.json for missing scores) before trusting any number.
2. **Wrong baseline.** I diffed against phase5_tiebreak (where f31c573 pinned the tasks to kimi). The fair
   baseline is pre-tiebreak phase5, where the SAME tasks already routed to gpt-oss. "The fix moved them off
   kimi" was false — only the arbitrary tiebreaker pin had.
3. **Didn't open the artifact.** The failing gpt-oss outputs were literal SYNTAX ERRORS (unterminated
   f-string), finish_reason=stop — nondeterministic code-gen flakiness, not a routing/neighbor effect and not
   truncation. n=3 on a flaky coder is noise, not signal. Read finish_reason + the actual response before
   attributing a score drop to your change.
The advisor caught all three. Lesson: a surprising regression number is a prompt to verify completeness,
baseline, and the raw artifact — not to invent a mechanism.

## Don't edit a hashed harness file to resume a run
`policy_eval.source_hash()` hashes every file under gatoway/+benchmarks/. Bumping the per-call `timeout`
to clear a slow job invalidates the output dir ("Source/config changed"), forcing a full re-run. If one
provider call genuinely can't finish in the budget (kimi on lru_ttl >240s even solo), backfill that single
cell from a prior run on the IDENTICAL (unchanged) prompt instead of editing the harness.
