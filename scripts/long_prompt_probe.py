"""Offline long-prompt routing probe (no DB, no model calls).

Wraps every eval prompt in 2K/5K tokens of unrelated filler -- instruction at
the start, middle or end as its own paragraph, or "inline" inside a filler
paragraph -- and asks: does routing still see the same request?

- truncate:        production today (MiniLM silently keeps the first 256 tokens)
- digest:          one <=254-token text: head + cue sentences + tail
- chunks:          mean of normalized 254-token chunk embeddings
- maxsim_para:     one vector per paragraph; bank similarity = max over them
- maxsim_window:   max-sim over 128-token windows, stride 64
- maxsim_cue:      maxsim_para limited to first + last + 6 cue-densest paragraphs
- maxsim_cue_sent: maxsim_cue, oversized paragraphs packed by sentence

Text that fits the window is embedded whole by every method except chunks, so
short prompts route as today. Bank prompts keep one vector each.

The bank is rebuilt in memory from the p6 bootstrap checkpoints, and routing is
simulated with the real router.decide() over a numpy copy of fetch_neighbors
(top-5 per model by cosine, ties by row id). Agreement is measured against the
UNWRAPPED prompt routed by production truncate.

Usage: python scripts/long_prompt_probe.py [--checkpoints DIR] [--json OUT]
"""
import argparse
import json
import re
import statistics
import time
from collections import Counter
from pathlib import Path

import numpy as np

from gatoway import router
from gatoway.bank_corpus import TRAIN_PROMPTS
from gatoway.bootstrap_bank import row_id
from gatoway.embeddings import _get_model
from gatoway.eval import benchmark_tasks
from gatoway.providers import RUNG_NAMES
from gatoway.router import NEIGHBORS_PER_MODEL, decide, estimate_tokens

RANK = {name: i for i, name in enumerate(RUNG_NAMES)}

# MiniLM's max_seq_length is 256 word pieces including [CLS]/[SEP]; anything
# past that is silently dropped by sentence-transformers.
DIGEST_BUDGET = 254
DIGEST_HEAD = 96
DIGEST_TAIL = 96

# Words that mark a sentence as an instruction rather than pasted payload.
_CUE = re.compile(
    r"\b(return|respond|output|answer|write|implement|fix|refactor|summari[sz]e|"
    r"extract|list|explain|compute|calculate|find|determine|classify|translate|"
    r"prove|design|json|format|must|should|only)\b|\?",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"[^\n.!?]*(?:[.!?]+|\n|$)")


def routing_digest(text: str, tokenizer=None) -> str:
    """Compress `text` to fit MiniLM's window without losing its instruction.

    Text that already fits is returned unchanged. Longer text keeps its first
    DIGEST_HEAD and last DIGEST_TAIL tokens -- where instructions usually sit
    around a pasted payload -- and fills the remaining budget with the
    middle's sentences that carry the most instruction cues, in original order.
    Deterministic: the same text always yields the same digest.
    """
    tokenizer = tokenizer or _get_model().tokenizer

    def count(fragment: str) -> int:
        return len(tokenizer(fragment, add_special_tokens=False)["input_ids"])

    encoded = tokenizer(text, add_special_tokens=False, return_offsets_mapping=True)
    offsets = encoded["offset_mapping"]
    if len(offsets) <= DIGEST_BUDGET:
        return text

    head = text[: offsets[DIGEST_HEAD - 1][1]]
    tail = text[offsets[-DIGEST_TAIL][0]:]
    middle = text[len(head): offsets[-DIGEST_TAIL][0]]

    sentences = [s.strip() for s in _SENTENCE.findall(middle) if s.strip()]
    sized = [(i, s, count(s)) for i, s in enumerate(sentences)]
    ranked = sorted(
        (item for item in sized if _CUE.search(item[1])),
        key=lambda item: (-len(_CUE.findall(item[1])) / item[2], item[0]),
    )
    room = DIGEST_BUDGET - count(head) - count(tail) - 2
    chosen = []
    for index, sentence, size in ranked:
        if size <= room:
            chosen.append((index, sentence))
            room -= size + 1
    return "\n".join([head, *(s for _, s in sorted(chosen)), tail])


FILLER_SOURCES = ["DESIGN.md", "docs/agentic_benchmarks.md",
                  "benchmarks/agentic/webhook_idempotency/repo/delivery/service.py",
                  "benchmarks/agentic/dependency_planner/repo/planner/graph.py"]
SIZES = (2000, 5000, 20000)
PLACEMENTS = ("start", "middle", "end", "inline")
MAX_CHUNKS = 32

model = _get_model()
tok = model.tokenizer


def unit(vectors):
    vectors = np.atleast_2d(np.asarray(vectors, dtype=np.float64))
    return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)


# Every method maps a text to a matrix of segment vectors; similarity to a bank
# row is the max over segments (single-vector methods have one segment).
def truncate(text):
    return unit(model.encode([text]))


def digest(text):
    return unit(model.encode([routing_digest(text, tok)]))


def windows(text, cap=MAX_CHUNKS):
    ids = tok(text, add_special_tokens=False)["input_ids"]
    return [tok.decode(ids[i:i + DIGEST_BUDGET])
            for i in range(0, len(ids), DIGEST_BUDGET)][:cap] or [text]


def chunks(text):
    return unit(unit(model.encode(windows(text), batch_size=32)).mean(axis=0))


def segments(text, cap=4 * MAX_CHUNKS):
    """Blank-line paragraphs; a paragraph over the window is cut into windows."""
    if len(tok(text, add_special_tokens=False)["input_ids"]) <= DIGEST_BUDGET:
        return [text]
    parts = []
    for paragraph in re.split(r"\n\s*\n", text):
        if paragraph.strip():
            parts.extend(windows(paragraph, cap))
    return parts[:cap]


def maxsim_para(text):
    return unit(model.encode(segments(text), batch_size=64))


def maxsim_window(text):
    if len(tok(text, add_special_tokens=False)["input_ids"]) <= DIGEST_BUDGET:
        return truncate(text)
    ids = tok(text, add_special_tokens=False)["input_ids"]
    parts = [tok.decode(ids[i:i + 128]) for i in range(0, len(ids), 64)][:4 * MAX_CHUNKS]
    return unit(model.encode(parts, batch_size=64))


CUE_SEGMENTS = 6


def cue_select(parts):
    """First and last part plus the CUE_SEGMENTS densest in instruction cues.

    Ranks ALL parts before capping, so the true last paragraph always survives.
    """
    if len(parts) <= CUE_SEGMENTS + 2:
        return parts
    middle = sorted(range(1, len(parts) - 1),
                    key=lambda i: (-len(_CUE.findall(parts[i])) / max(len(parts[i]), 1), i))
    return [parts[i] for i in sorted({0, len(parts) - 1, *middle[:CUE_SEGMENTS]})]


def maxsim_cue(text):
    return unit(model.encode(cue_select(segments(text, cap=None)), batch_size=64))


SENTENCE_PACK = 96


def sentence_packs(text):
    """Like segments(), but an oversized paragraph is packed by sentence."""
    if len(tok(text, add_special_tokens=False)["input_ids"]) <= DIGEST_BUDGET:
        return [text]
    parts = []
    for paragraph in re.split(r"\n\s*\n", text):
        if not paragraph.strip():
            continue
        if len(tok(paragraph, add_special_tokens=False)["input_ids"]) <= DIGEST_BUDGET:
            parts.append(paragraph)
            continue
        pack, size = [], 0
        for sentence in re.findall(r"[^.!?\n]+[.!?]*", paragraph):
            n = len(tok(sentence, add_special_tokens=False)["input_ids"])
            if pack and size + n > SENTENCE_PACK:
                parts.append(" ".join(pack))
                pack, size = [], 0
            pack.append(sentence.strip())
            size += n
        if pack:
            parts.append(" ".join(pack))
    return parts


def maxsim_cue_sent(text):
    return unit(model.encode(cue_select(sentence_packs(text)), batch_size=64))


METHODS = {"truncate": truncate, "digest": digest, "chunks": chunks,
           "maxsim_para": maxsim_para, "maxsim_window": maxsim_window,
           "maxsim_cue": maxsim_cue, "maxsim_cue_sent": maxsim_cue_sent}


def filler_tokens():
    # Repeated so the largest size still has room for distinct offsets.
    text = "\n\n".join(Path(p).read_text() for p in FILLER_SOURCES * 3)
    return tok(text, add_special_tokens=False, return_offsets_mapping=True), text


def filler(n, encoded, text, offset):
    spans = encoded["offset_mapping"][offset:offset + n]
    return text[spans[0][0]:spans[-1][1]]


def wrap(prompt, size, placement, encoded, text, offset):
    pad = filler(size, encoded, text, offset)
    if placement == "start":
        return prompt + "\n\n" + pad
    if placement == "end":
        return pad + "\n\n" + prompt
    half = len(pad) // 2
    if placement == "inline":  # no paragraph break around the prompt
        return pad[:half] + " " + " ".join(prompt.split()) + " " + pad[half:]
    return pad[:half] + "\n\n" + prompt + "\n\n" + pad[half:]


def load_bank(directory):
    rows = []  # (prompt_index, model_id, score, difficulty, routing_id)
    for index, task in enumerate(TRAIN_PROMPTS):
        state = json.loads((directory / f"{task.prompt_id}.json").read_text())
        outcomes = state["outcomes"]
        scores = [o["score"] for o in outcomes.values()]
        difficulty = 1 - sum(scores) / len(scores) if len(outcomes) == 8 else None
        for model_id, outcome in outcomes.items():
            rows.append((index, model_id, outcome["score"], difficulty,
                         str(row_id(task.prompt_id, model_id))))
    return rows


def sims_for(query, bank_vectors):
    return (bank_vectors @ query.T).max(axis=1)


def neighbors(query, bank_vectors, rows):
    sims = sims_for(query, bank_vectors)
    by_model = {}
    for index, model_id, score, difficulty, rid in rows:
        by_model.setdefault(model_id, []).append((-sims[index], rid, index, score, difficulty))
    result = []
    for model_id, items in by_model.items():
        for neg, rid, index, score, difficulty in sorted(items)[:NEIGHBORS_PER_MODEL]:
            result.append({"routing_id": rid, "model_id": model_id,
                           "calculated_effectiveness": score,
                           "calculated_difficulty": difficulty, "similarity": -neg,
                           "prompt_index": index})
    return result


def route(query, text, bank_vectors, rows, strict):
    router.STRICT_ROUTING = strict
    try:
        return decide(neighbors(query, bank_vectors, rows), [], estimate_tokens(text))
    finally:
        router.STRICT_ROUTING = False


def top5(query, bank_vectors):
    return set(np.argsort(-sims_for(query, bank_vectors), kind="stable")[:5].tolist())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoints", type=Path,
                        default=Path("artifacts/gatoway_eval_measured_20261008_p6"))
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()

    rows = load_bank(args.checkpoints)
    targets = benchmark_tasks("expanded") + benchmark_tasks("scaffold")
    originals = [t.prompt for t in targets]
    encoded, text = filler_tokens()
    total = len(encoded["input_ids"])

    # Bank prompts are short (max 336 tokens); store one vector per prompt as
    # production does, built with the single-vector form of each method.
    single = {"truncate": truncate, "digest": digest, "chunks": chunks,
              "maxsim_para": truncate, "maxsim_window": truncate, "maxsim_cue": truncate,
              "maxsim_cue_sent": truncate}
    banks = {name: np.vstack([single[name](t.prompt) for t in TRAIN_PROMPTS])
             for name in METHODS}

    # collision check under each method: distinct train prompts < 0.02 apart
    collisions = {}
    for name, vectors in banks.items():
        d = 1 - vectors @ vectors.T
        np.fill_diagonal(d, 1)
        i, j = np.where(np.triu(d < 0.02, 1))
        collisions[name] = [(TRAIN_PROMPTS[a].prompt_id, TRAIN_PROMPTS[b].prompt_id)
                            for a, b in zip(i, j)]

    base_q = [truncate(p) for p in originals]
    truth = {s: [route(q, p, banks["truncate"], rows, s).tier for q, p in zip(base_q, originals)]
             for s in (False, True)}
    truth_top5 = [top5(q, banks["truncate"]) for q in base_q]

    report = {"targets": len(targets), "collisions": collisions, "cases": {}}
    for size in SIZES:
        for placement in PLACEMENTS:
            wrapped = [wrap(p, size, placement, encoded, text, (k * 997) % (total - size))
                       for k, p in enumerate(originals)]
            for name, fn in METHODS.items():
                start = time.perf_counter()
                queries = [fn(w) for w in wrapped]
                ms = (time.perf_counter() - start) * 1000 / len(wrapped)
                overlap = [len(top5(q, banks[name]) & t) / 5 for q, t in zip(queries, truth_top5)]
                case = {"top5_overlap": round(statistics.mean(overlap), 3),
                        "ms_per_prompt": round(ms, 1)}
                for s, label in ((False, "default"), (True, "strict")):
                    got = [route(q, w, banks[name], rows, s).tier for q, w in zip(queries, wrapped)]
                    moves = [RANK[g] - RANK[r] for g, r in zip(got, truth[s])]
                    case[f"route_agree_{label}"] = round(sum(m == 0 for m in moves) / len(moves), 3)
                    case[f"cheaper_{label}"] = round(sum(m < 0 for m in moves) / len(moves), 3)
                    case[f"pricier_{label}"] = round(sum(m > 0 for m in moves) / len(moves), 3)
                report["cases"][f"{size}/{placement}/{name}"] = case

    # control: pure filler has no matching evidence; anything but the
    # low-confidence fallback is evidence the method invented.
    report["filler_only"] = {}
    for size in SIZES:
        samples = [filler(size, encoded, text, (k * 1931) % (total - size)) for k in range(len(originals))]
        for name, fn in METHODS.items():
            queries = [fn(f) for f in samples]
            entry = {}
            for s, label in ((False, "default"), (True, "strict")):
                decisions = [route(q, f, banks[name], rows, s) for q, f in zip(queries, samples)]
                evidenced = [d.tier for d in decisions if not d.low_confidence]
                entry[f"evidenced_{label}"] = round(len(evidenced) / len(decisions), 3)
                entry[f"rungs_{label}"] = dict(Counter(evidenced))
            report["filler_only"][f"{size}/{name}"] = entry

    # control: unwrapped prompts under each method (should match production)
    for name, fn in METHODS.items():
        queries = [fn(p) for p in originals]
        report["cases"][f"unwrapped/{name}"] = {
            "top5_overlap": round(statistics.mean(
                len(top5(q, banks[name]) & t) / 5 for q, t in zip(queries, truth_top5)), 3),
            "route_agree_default": round(sum(
                route(q, p, banks[name], rows, False).tier == r
                for q, p, r in zip(queries, originals, truth[False])) / len(originals), 3),
            "route_agree_strict": round(sum(
                route(q, p, banks[name], rows, True).tier == r
                for q, p, r in zip(queries, originals, truth[True])) / len(originals), 3)}

    print(f"{len(targets)} eval prompts, {len(TRAIN_PROMPTS)} train prompts, {len(rows)} bank rows")
    for name, pairs in collisions.items():
        print(f"collisions[{name}]: {pairs or 'none'}")
    print(f"\n{'case':30} {'top5':>5} {'route':>5} {'chp':>5} {'pri':>5} "
          f"{'strict':>6} {'chp':>5} {'pri':>5} {'ms':>6}")
    for case, m in report["cases"].items():
        print(f"{case:30} {m['top5_overlap']:>5.2f} {m['route_agree_default']:>5.2f} "
              f"{m.get('cheaper_default', 0):>5.2f} {m.get('pricier_default', 0):>5.2f} "
              f"{m['route_agree_strict']:>6.2f} {m.get('cheaper_strict', 0):>5.2f} "
              f"{m.get('pricier_strict', 0):>5.2f} {m.get('ms_per_prompt', ''):>6}")
    print("\nfiller only (share routed on invented evidence; rungs)")
    for case, m in report["filler_only"].items():
        print(f"{case:24} default {m['evidenced_default']:.2f} {m['rungs_default']}  "
              f"strict {m['evidenced_strict']:.2f} {m['rungs_strict']}")
    if args.json:
        args.json.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
