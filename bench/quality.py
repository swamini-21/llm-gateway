"""Quality test with REAL models: are the backup's answers as good as Claude's?

Opt-in. It never runs as part of pytest. It asks the locked 24-question test set of the
compliance RAG project three times through the main route and three times through the fallback
route: 144 answers, graded by Claude Sonnet. It costs money and needs the RAG project next to
this one, the gateway running, and both API keys. Run it with the RAG project's Python, which
has its search models:

    python -m bench.quality --rag PATH                 # shows what it would do, sends nothing
    python -m bench.quality --rag PATH --rehearse      # 2 dev questions, to check the setup
    python -m bench.quality --rag PATH --run-locked-test

Rules: the test set is only for measuring. Never change a prompt, model or setting because of
these results. Finished parts are saved and never asked again, so a run that was interrupted
continues where it stopped, and nobody can repeat it until the numbers look better.
"""
import argparse
import csv
import hashlib
import json
import os
import re
import sys
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROUTES = {"primary": "claude-only", "fallback": "openai-only"}  # the two models of the "hosted" route
RUNS = 3
EXPECTED = {"lookup": 14, "trap": 5, "no_answer": 5}
JUDGE = "claude-sonnet-5-5"  # the judge of the RAG project's published results
IDK = "I don't know based on the provided documents."
GUARD = "WARNING: This answer cites a source that is no longer in effect:"  # added by the RAG's code, not the model
ID_RE = re.compile(r"\b[A-Z]{2,3}-\d{2,4}-\d{4}\b")
OUT = Path("bench/results/quality")

# The same words as in the RAG project's scripts/score_answers.py, so results can be compared.
ANSWER_PROMPT = """You are grading a banking compliance assistant's answer against a verified reference answer.
Question: {q}
Reference answer: {ref}
Assistant answer: {ans}

Judge only agreement on the key facts: numbers, deadlines, conditions, and the document's status
(withdrawn, vacated, nullified, superseded) if the reference mentions it. Ignore style and extra correct detail.
Reply with one line starting with VERDICT: correct, VERDICT: partial, or VERDICT: incorrect,
followed by one short sentence explaining why."""

CITATION_PROMPT = """You are checking the citations of a banking compliance assistant.
Below are the full texts of the sources it cited, then its answer. Source ids are in square brackets.

{sources}

Assistant answer: {ans}

Judge only whether the cited sources support the claims they are attached to. A source's status line
counts as part of its text. Do not judge whether the answer is complete or answers the question well,
and do not use outside knowledge.
- supported: every claim with a citation is backed by a source it cites, and no important claim lacks a citation
- partial: some claims are backed, but at least one is not, or an important claim has no citation
- unsupported: the cited sources do not back the main claim
Reply with one line starting with VERDICT: supported, VERDICT: partial, or VERDICT: unsupported,
followed by one short sentence explaining why."""


def load_questions(rag: Path, split: str) -> list[dict]:
    """The questions of a split. Stops if the locked set is missing or not the one that was locked."""
    try:
        wanted = set(json.loads((rag / "data/eval/split.json").read_text(encoding="utf-8"))[split])
        with open(rag / "data/eval/questions.csv", encoding="utf-8-sig", newline="") as f:
            rows = [r for r in csv.DictReader(f) if r["qid"] in wanted]
    except (OSError, KeyError) as e:
        sys.exit(f"The question set is not available ({e!r}). The quality benchmark was NOT run.")
    if split == "test":
        found = Counter("lookup" if r["category"].startswith("lookup") else r["category"] for r in rows)
        if found != EXPECTED:
            sys.exit(f"Expected the locked set {EXPECTED}, found {dict(found)}. The quality benchmark was NOT run.")
    return rows


def fingerprint(rows: list[dict]) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


class Judge:
    def __init__(self):
        from anthropic import Anthropic
        self.client, self.tokens_in, self.tokens_out = Anthropic(), 0, 0

    def __call__(self, prompt: str, verdicts: str) -> tuple[str, str]:
        text = ""
        for _ in range(2):
            r = self.client.messages.create(model=JUDGE, max_tokens=1024, output_config={"effort": "low"},
                                            messages=[{"role": "user", "content": prompt}])
            self.tokens_in += r.usage.input_tokens
            self.tokens_out += r.usage.output_tokens
            text = "".join(b.text for b in r.content if b.type == "text").strip()
            m = re.search(rf"VERDICT:\s*({verdicts})\b", text, re.I)
            if m:
                return m.group(1).lower(), text
        return "no verdict", text


def score(a: dict, q: dict, sources: dict[str, str], judge) -> dict:
    """Grades one saved answer. sources: chunk id -> the text the model was shown."""
    text, category = a["answer"], q["category"]
    idk = text.startswith(IDK)
    cited = sorted(set(ID_RE.findall(text)))
    s = {"qid": a["qid"], "category": category, "abstained": idk, "cited": cited,
         "warned": text.lstrip("* ").upper().startswith("WARNING"), "warned_by_code": text.startswith(GUARD)}

    if category == "no_answer":
        s["answer"], s["answer_reason"] = ("correct" if idk else "incorrect"), "rule: should abstain"
    elif idk:
        s["answer"], s["answer_reason"] = "incorrect", "rule: abstained on an answerable question"
    else:
        s["answer"], s["answer_reason"] = judge(
            ANSWER_PROMPT.format(q=q["question"], ref=q["expected_answer"], ans=text), "correct|partial|incorrect")

    unknown = [c for c in cited if c not in a["retrieved"]]
    if idk:
        s["citation"], s["citation_reason"] = None, "nothing to cite"
    elif not cited:
        s["citation"], s["citation_reason"] = "unsupported", "rule: no citation"
    elif unknown:
        s["citation"], s["citation_reason"] = "unsupported", f"rule: cites {', '.join(unknown)}, which it was not shown"
    else:
        s["citation"], s["citation_reason"] = judge(
            CITATION_PROMPT.format(sources="\n\n---\n\n".join(sources[c] for c in cited), ans=text),
            "supported|partial|unsupported")
    # Stricter and free, reported next to the judged result: did it cite a page we expected?
    expected = set(ID_RE.findall(q.get("expected_chunk_ids") or ""))
    s["cites_expected"] = bool(expected & set(cited)) if expected and not idk else None
    return s


def summarize(scores: list[dict]) -> dict:
    """Counts as [number, out of]."""
    def count(items, ok):
        return [sum(1 for s in items if ok(s)), len(items)]

    answerable = [s for s in scores if s["category"] != "no_answer"]
    lookups = [s for s in scores if s["category"].startswith("lookup")]
    cited = [s for s in scores if s["citation"] is not None]
    traps = [s for s in scores if s["category"] == "trap"]
    return {
        "answers_correct": count(answerable, lambda s: s["answer"] == "correct"),
        "answers_correct_or_partial": count(answerable, lambda s: s["answer"] in ("correct", "partial")),
        "citations_correct": count(cited, lambda s: s["citation"] == "supported"),
        "cites_expected_page": count([s for s in scores if s["cites_expected"] is not None], lambda s: s["cites_expected"]),
        "outdated_rule_warned": count(traps, lambda s: s["warned"]),
        "of_which_added_by_code": count(traps, lambda s: s["warned_by_code"]),
        "false_warnings": count(lookups, lambda s: s["warned"]),
        "abstained_correctly": count([s for s in scores if s["category"] == "no_answer"], lambda s: s["abstained"]),
        "abstained_wrongly": count(answerable, lambda s: s["abstained"]),
        "no_verdict": count(scores, lambda s: "no verdict" in (s["answer"], s["citation"])),
    }


ROWS = {
    "answers_correct": "Answers fully correct",
    "answers_correct_or_partial": "Answers correct or partly correct",
    "citations_correct": "Citations correct (cited text supports the claims)",
    "cites_expected_page": "Cites an expected page (strict, by rule)",
    "outdated_rule_warned": "Warned about outdated rules",
    "of_which_added_by_code": "... of which added by the RAG's code check",
    "false_warnings": "False warnings (lower is better)",
    "abstained_correctly": 'Said "I don\'t know" when it should',
    "abstained_wrongly": 'Said "I don\'t know" when it should not (lower is better)',
    "no_verdict": "Not graded (judge gave no verdict)",
}


DENOMINATORS = [  # what is measured, where its count is, out of what, how many different questions
    ("Answers correct, or partly correct", "answers_correct", "answers to questions that have an answer in the documents", "19 (14 normal, 5 about outdated rules)"),
    ('Said "I don\'t know" when it should not', "abstained_wrongly", "answers to those same questions", "19"),
    ("Citations correct", "citations_correct", 'answers that were not "I don\'t know"', "at most 19"),
    ("Warned about outdated rules", "outdated_rule_warned", "answers to questions about outdated rules", "5"),
    ("False warnings", "false_warnings", "answers to normal questions", "14"),
    ('Said "I don\'t know" when it should', "abstained_correctly", "answers to questions the documents can't answer", "5"),
]


def markdown(report: dict) -> str:
    def cell(runs, name):
        good, total = (sum(r[name][i] for r in runs) for i in (0, 1))
        if not total:
            return "-"
        each = [100 * r[name][0] / r[name][1] for r in runs if r[name][1]]
        return f"{100 * good / total:.1f}% ({good}/{total}, runs {min(each):.0f}-{max(each):.0f}%)"

    routes = report["routes"]
    lines = ["# Quality of the main and the fallback route", "",
             f"Real models, {report['questions']} questions of the compliance RAG project's {report['split']} set, "
             f"{report['runs']} runs per route. Run {report['run_at']}.",
             f"Graded by {JUDGE}." + (" The set was not used for tuning." if report["split"] == "test" else " A rehearsal, not a result."), "",
             "| | " + " | ".join(f"{name} (`{ROUTES[name]}`)" for name in routes) + " |",
             "|---|" + "---|" * len(routes)]
    lines += [f"| {label} | " + " | ".join(cell(routes[r]["runs"], key) for r in routes) + " |" for key, label in ROWS.items()]
    lines += ["| Estimated cost of the answers | " + " | ".join(f"${routes[r]['cost_usd']:.4f}" for r in routes) + " |", "",
              "Percentages are the total over all runs, followed by the lowest and highest single run. "
              "With this few questions, one answer moves a result by several points."]
    if report["split"] == "test":
        lines += ["", "## What each percentage is out of", "",
                  f"There are {report['questions']} different questions. The {report['runs']} runs repeat the same questions, so they show how much "
                  "the answers vary. They don't make the test bigger.", "",
                  "| Result | Counted per route | Different questions |", "|---|---|---|"]
        lines += [f"| {what} | {' and '.join(sorted({str(sum(r[key][1] for r in routes[x]['runs'])) for x in routes}))} {of} | {n} |"
                  for what, key, of, n in DENOMINATORS]
    return "\n".join(lines) + "\n"


def generate(path: Path, route: str, rows, chunks_for, answer):
    """Asks every question once and saves each answer right away. Skips the ones already saved."""
    done = {json.loads(line)["qid"] for line in path.open(encoding="utf-8")} if path.exists() else set()
    os.environ["GATEWAY_ROUTE"] = route
    for row in rows:
        if row["qid"] in done:
            continue
        text, usage, stop = answer(row["question"], chunks_for[row["qid"]])
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"qid": row["qid"], "retrieved": chunks_for[row["qid"]], "answer": text, "stop_reason": stop,
                                "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens}) + "\n")
        print(f"  {path.stem} {row['qid']} {text[:70]!r}", flush=True)


def main(argv=None, judge=None, out: Path = OUT):
    parser = argparse.ArgumentParser(prog="python -m bench.quality")
    parser.add_argument("--rag", type=Path, required=True, help="folder of the compliance-rag project")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rehearse", action="store_true", help="2 dev questions, 1 run per route")
    mode.add_argument("--run-locked-test", action="store_true", help="the real measurement")
    args = parser.parse_args(argv)

    split, runs = ("dev", 1) if args.rehearse else ("test", RUNS)
    rows = load_questions(args.rag, split)
    if args.rehearse:
        rows = [next(r for r in rows if r["category"] == c) for c in ("trap", "no_answer")]
        out = Path(tempfile.mkdtemp(prefix="quality-rehearsal-"))
    if not (args.rehearse or args.run_locked_test):
        print(f"Found the locked set: {len(rows)} questions, fingerprint {fingerprint(rows)[:12]}.")
        print(f"--run-locked-test would ask {len(rows) * runs * len(ROUTES)} questions and grade them. Nothing was sent.")
        return
    if not (os.getenv("GATEWAY_URL") and os.getenv("GATEWAY_KEY")):
        sys.exit("Set GATEWAY_URL and GATEWAY_KEY first. The quality benchmark was NOT run.")

    out = out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    home = Path.cwd()
    os.chdir(args.rag)  # the RAG project's code reads its files from its own folder
    sys.path.insert(0, str(Path("scripts").resolve()))
    try:
        from answer import answer, format_source, load_chunks  # also loads the RAG's .env
        from retrieve import RerankRetriever
        print("Loading the RAG's search models...", flush=True)
        retriever = RerankRetriever()
        chunks_for = {r["qid"]: [cid for cid, _ in retriever.search(r["question"], k=5)] for r in rows}
        for run in range(1, runs + 1):
            for name, route in ROUTES.items():
                generate(out / f"answers_{name}_r{run}.jsonl", route, rows, chunks_for, answer)

        chunks, judge = load_chunks(), judge or Judge()
        questions = {r["qid"]: r for r in rows}
        report = {"run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "split": split,
                  "questions": len(rows), "set_sha256": fingerprint(rows), "runs": runs, "judge": JUDGE, "routes": {}}
        for name, route in ROUTES.items():
            summaries, cost = [], 0.0
            for run in range(1, runs + 1):
                answers = [json.loads(line) for line in (out / f"answers_{name}_r{run}.jsonl").open(encoding="utf-8")]
                # Both models cost $0.10 / $0.50 per million tokens (checked 2026-12-24).
                cost += sum(a["input_tokens"] * 0.10 + a["output_tokens"] * 0.50 for a in answers) / 1e6
                scored = out / f"scores_{name}_r{run}.json"
                if not scored.exists():
                    print(f"Grading {name} run {run}...", flush=True)
                    scores = [score(a, questions[a["qid"]], {c: format_source(chunks[c]) for c in a["retrieved"]}, judge)
                              for a in answers]
                    scored.write_text(json.dumps(scores, indent=1), encoding="utf-8")
                summaries.append(summarize(json.loads(scored.read_text(encoding="utf-8"))))
            report["routes"][name] = {"route": route, "cost_usd": round(cost, 6), "runs": summaries}
    finally:
        os.chdir(home)
    if isinstance(judge, Judge) and judge.tokens_in:
        report["judge_tokens"] = [judge.tokens_in, judge.tokens_out]
    (out / "quality.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (out / "quality.md").write_text(markdown(report), encoding="utf-8")
    print("\n" + markdown(report))
    print(f"Saved to {out}")


if __name__ == "__main__":
    main()
