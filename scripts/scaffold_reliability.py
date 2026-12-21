"""Per-model executable reliability on the scaffold eval split (n>=10).

WHY: p6 scaffold quality read 0.611 at n=3, blamed on "gpt-oss nondeterministic
coding flakiness" (well-structured code that doesn't parse). n=3 can't tell a
flaky coder from a systematic one. This generates N fresh samples per
(scaffold task, model) at the SAME budget the real eval used and classifies
every failure, so the "flakiness, not routing" claim is tested, not assumed.

Pins models directly (no routing): the question is per-model reliability. Only
the two models `current` actually routes scaffold to — gpt-oss, kimi.

FAITHFUL to the p6 eval generate path (policy_eval as of 2026-10-11, before
990121c raised it to 32768 tokens / 600s): same model
(RUNG_BY_NAME[tier].primary), temperature=0, max_tokens=8192,
allow_reasoning_fallback=False, 240s timeout, Semaphore(3). Raise both to the
current policy_eval values before using this against a post-990121c eval. Graded by the SAME
gatoway.bank_corpus.score (executable code_tests via Docker). NOT _real_provider
(that caps scaffold at 512 tokens and would manufacture truncation failures).

Failure buckets (classified with the grader's OWN extract_code, so they match
what was graded):
  pass        score == 1.0
  logic_fail  code parses, score < 1.0  (real behavioural miss)
  syntax      extract_code returns code that ast.parse rejects (the p6 story)
  no_code     extract_code returns None (no usable fenced block)
  truncated   finish_reason == length
  missing     provider/infra error or timeout (NEVER a 0 score)

DECISION RULE (fixed before seeing data):
  * Missing cells are unknown, not failures. The verdict must survive the
    worst case for separation (every missing gpt-oss cell a pass, every
    missing kimi cell a fail, over all scheduled cells); if only the completed
    cells separate, the result is INCONCLUSIVE.
  * gpt-oss is UNRELIABLE for scaffolding if its pooled full-pass Wilson-95%
    upper bound is below kimi's pooled lower bound.
  * The p6 "syntax flakiness" note HOLDS only if `syntax` outnumbers every
    other gpt-oss failure bucket combined; otherwise it is WRONG.

Resumable: checkpoints every cell to <out>/outcomes.json, skips scored cells.
The file records the experiment config (models, budget, prompt and grader
hashes); a resume with a different config refuses to run.
Writes only under artifacts/scaffold_reliability_*; touches no eval artifact.

Usage: .venv/bin/python scripts/scaffold_reliability.py [--runs 10] [--out DIR]
"""
import argparse
import ast
import asyncio
import hashlib
import json
import math
import time
from collections import defaultdict
from pathlib import Path

from gatoway.bank_corpus import score
from gatoway.bootstrap_bank import save_state
from gatoway.code_grader import CodeInfrastructureError, extract_code
from gatoway.eval import benchmark_tasks
from gatoway.providers import call_provider, RUNG_BY_NAME

MODELS = ["gpt-oss", "kimi"]  # the scaffold routing targets under `current`
MAX_TOKENS, TIMEOUT = 8192, 240  # the p6 budget
GRADER_SOURCES = ("gatoway/bank_corpus.py", "gatoway/code_grader.py")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def experiment_config(tasks) -> dict:
    return {
        "models": {tier: RUNG_BY_NAME[tier].primary for tier in MODELS},
        "max_tokens": MAX_TOKENS, "temperature": 0, "timeout": TIMEOUT,
        "prompts": {tid: sha(t.prompt.encode()) for tid, t in sorted(tasks.items())},
        "grader": sha(b"".join(Path(f).read_bytes() for f in GRADER_SOURCES)),
    }


def wilson(k: int, n: int) -> tuple[float, float]:
    """Wilson 95% CI for a binomial full-pass rate."""
    if n == 0:
        return (0.0, 0.0)
    z = 1.959963984540054
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - h) / d, (c + h) / d)


def classify(cell: dict, language: str) -> str:
    if "score" not in cell:
        return "missing"
    resp = cell["response"]
    if cell["score"] == 1.0:
        return "pass"
    if resp.get("finish_reason") == "length":
        return "truncated"
    code = extract_code(resp["content"], language)
    if code is None:
        return "no_code"
    try:
        ast.parse(code)
    except SyntaxError:
        return "syntax"
    return "logic_fail"


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    out = Path(args.out) if args.out else Path(
        f"artifacts/scaffold_reliability_{time.strftime('%Y%m%d')}")
    out.mkdir(parents=True, exist_ok=True)
    path = out / "outcomes.json"
    state = json.loads(path.read_text()) if path.exists() else {}
    lock = asyncio.Lock()
    sem = asyncio.Semaphore(3)
    tasks = {t.task_id: t for t in benchmark_tasks("scaffold")}
    config = experiment_config(tasks)
    if state.setdefault("_config", config) != config:
        raise SystemExit(f"{path} was produced under a different config; use a new --out")
    cells = [(run, tid, tier) for run in range(1, args.runs + 1)
             for tid in tasks for tier in MODELS]

    async def one(run: int, task, tier: str):
        key = f"{run}/{task.task_id}/{tier}"
        async with sem:
            if "score" in state.get(key, {}):
                return
            record = state.setdefault(key, {})
            try:
                if "response" not in record:
                    started = time.monotonic()
                    resp = await asyncio.wait_for(call_provider(
                        RUNG_BY_NAME[tier].primary,
                        [{"role": "user", "content": task.prompt}],
                        temperature=0, max_tokens=MAX_TOKENS,
                        allow_reasoning_fallback=False), timeout=TIMEOUT)
                    if resp.model_id != RUNG_BY_NAME[tier].primary:
                        raise RuntimeError(f"wrong model {resp.model_id}")
                    record["seconds"] = time.monotonic() - started
                    record["response"] = {k: v for k, v in vars(resp).items()
                                          if k not in ("raw", "cost_cents")}
                    async with lock:
                        save_state(path, state)
                r = record["response"]
                record["score"] = await score(task, r["content"], r["model_id"])
                record.pop("error", None)
                print(key, record["score"], r["finish_reason"], flush=True)
            except CodeInfrastructureError:
                raise
            except Exception as exc:
                record["error"] = type(exc).__name__ + ": " + str(exc)[:300]
                record.pop("score", None)
                print(key, "ERROR", record["error"], flush=True)
            finally:
                async with lock:
                    save_state(path, state)

    await asyncio.gather(*[one(run, tasks[tid], tier) for run, tid, tier in cells])

    # ---- report ----
    buckets = ["pass", "logic_fail", "syntax", "no_code", "truncated", "missing"]
    per = defaultdict(lambda: {b: 0 for b in buckets})
    pooled = defaultdict(lambda: {b: 0 for b in buckets})
    for run, task_id, tier in cells:
        cell = state.get(f"{run}/{task_id}/{tier}", {})
        b = classify(cell, tasks[task_id].language)
        per[(task_id, tier)][b] += 1
        pooled[tier][b] += 1

    def line(label, c):
        n = sum(c.values())
        scored = n - c["missing"]
        k = c["pass"]
        lo, hi = wilson(k, scored) if scored else (0.0, 0.0)
        return (f"  {label:22s} n={n:2d} pass={k:2d}/{scored:<2d} "
                f"({k/scored*100 if scored else 0:5.1f}%) "
                f"CI[{lo*100:4.1f},{hi*100:5.1f}]  "
                f"logic={c['logic_fail']} syntax={c['syntax']} "
                f"no_code={c['no_code']} trunc={c['truncated']} miss={c['missing']}")

    report = [f"SCAFFOLD RELIABILITY  (temp=0, max_tokens={MAX_TOKENS}, graded executably)",
              f"runs={args.runs}  models={MODELS}", "", "per (task, model):"]
    for (task_id, tier) in sorted(per):
        report.append(line(f"{task_id}/{tier}", per[(task_id, tier)]))
    report += ["", "pooled per model (headline):"]
    for tier in MODELS:
        report.append(line(tier, pooled[tier]))
    # decision
    g, k = pooled["gpt-oss"], pooled["kimi"]
    gn, kn = sum(g.values()) - g["missing"], sum(k.values()) - k["missing"]
    g_hi = wilson(g["pass"], gn)[1] if gn else 0.0
    k_lo = wilson(k["pass"], kn)[0] if kn else 0.0
    report += ["", "DECISION:"]
    report.append(f"  gpt-oss pass CI upper={g_hi*100:.1f}%  kimi pass CI lower={k_lo*100:.1f}%")
    scheduled = args.runs * len(tasks)
    worst_g_hi = wilson(g["pass"] + g["missing"], scheduled)[1]
    worst_k_lo = wilson(k["pass"], scheduled)[0]
    report.append(f"  scored coverage: gpt-oss {gn}/{scheduled}  kimi {kn}/{scheduled}")
    report.append(f"  worst case for missing cells: gpt-oss upper={worst_g_hi*100:.1f}%  "
                  f"kimi lower={worst_k_lo*100:.1f}%")
    if worst_g_hi < worst_k_lo:
        report.append("  -> gpt-oss UNRELIABLE vs kimi (holds whatever the missing cells score)")
    elif g_hi < k_lo:
        report.append("  -> INCONCLUSIVE (completed cells separate; missing cells could erase it)")
    else:
        report.append("  -> NOT separable at this n (gpt-oss CI overlaps kimi)")
    gfail = g["logic_fail"] + g["syntax"] + g["no_code"] + g["truncated"]
    if gfail:
        other = gfail - g["syntax"]
        report.append(f"  gpt-oss failure mix: syntax={g['syntax']} vs other={other} "
                      f"-> p6 'syntax flakiness' story "
                      f"{'HOLDS' if g['syntax'] > other else 'WRONG (syntax is not the main failure)'}")
    text = "\n".join(report)
    print("\n" + text)
    (out / "report.txt").write_text(text + "\n")
    print(f"\nwrote {out}/report.txt and {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
