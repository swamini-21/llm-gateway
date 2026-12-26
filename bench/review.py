"""Puts the saved answers and grades of the quality test in one CSV, so a person can check the AI judge.

    python -m bench.review --rag PATH      # writes bench/results/quality/review.csv, sends nothing

One row per answer: 24 questions x 3 runs x 2 routes = 144 rows. Run 1 comes first and is marked
"yes" in review_first: 48 rows, every question once per route. The other rows repeat the same
questions. Grade before looking at the judge's columns, which are to the right on purpose.

human_review and human_notes are always written empty. Only a person fills them in, with correct,
partial or incorrect. A file that has something in them is never overwritten.
"""
import argparse
import csv
import json
import sys
from pathlib import Path

from .quality import OUT, ROUTES, RUNS, fingerprint, load_questions

MODELS = {"primary": "claude-haiku-5-5", "fallback": "gpt-6-luna"}
COLUMNS = ["review_first", "question_id", "route", "model", "run", "category", "question", "reference_answer", "answer",
           "citations", "human_review", "human_notes", "judge_result", "judge_rationale", "citation_result",
           "citation_rationale", "warned", "said_i_dont_know"]


def build(questions: list[dict], folder: Path) -> list[dict]:
    rows = []
    for run in range(1, RUNS + 1):
        saved = {}
        for route in ROUTES:
            lines = (folder / f"answers_{route}_r{run}.jsonl").read_text(encoding="utf-8").splitlines()
            scores = json.loads((folder / f"scores_{route}_r{run}.json").read_text(encoding="utf-8"))
            saved[route] = {a["qid"]: a for a in map(json.loads, lines)}, {s["qid"]: s for s in scores}
        for q in sorted(questions, key=lambda q: q["qid"]):
            for route, (answers, scores) in saved.items():
                s = scores[q["qid"]]
                rows.append({
                    "review_first": "yes" if run == 1 else "", "question_id": q["qid"], "route": route,
                    "model": MODELS[route], "run": run, "category": q["category"], "question": q["question"],
                    "reference_answer": q["expected_answer"], "answer": answers[q["qid"]]["answer"],
                    "citations": " ".join(s["cited"]), "human_review": "", "human_notes": "",
                    "judge_result": s["answer"], "judge_rationale": s["answer_reason"],
                    "citation_result": s["citation"] or "nothing to cite", "citation_rationale": s["citation_reason"],
                    "warned": "yes" if s["warned"] else "no", "said_i_dont_know": "yes" if s["abstained"] else "no"})
    return rows


def main(argv=None, folder: Path = OUT):
    parser = argparse.ArgumentParser(prog="python -m bench.review")
    parser.add_argument("--rag", type=Path, required=True, help="folder of the compliance-rag project")
    questions = load_questions(parser.parse_args(argv).rag, "test")
    if fingerprint(questions) != json.loads((folder / "quality.json").read_text(encoding="utf-8"))["set_sha256"]:
        sys.exit("The questions changed since the quality test, so they don't belong to these answers. Nothing was written.")
    path = folder / "review.csv"
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as f:
            if any(r["human_review"] or r["human_notes"] for r in csv.DictReader(f)):
                sys.exit(f"{path} already has human grades. Nothing was written.")
    rows = build(questions, folder)
    with path.open("w", encoding="utf-8-sig", newline="") as f:  # with the mark Excel needs to read UTF-8
        writer = csv.DictWriter(f, COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} answers saved to {path}. Start with the {sum(r['review_first'] == 'yes' for r in rows)} marked review_first.")


if __name__ == "__main__":
    main()
