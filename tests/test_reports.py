"""The saved benchmark results and the reports made from them. Nothing is measured or sent here."""
import csv
import json
from pathlib import Path

import pytest

from bench import hanging_calls, quality, review, run_bench
from gateway.breaker import CircuitBreaker, State

RESULTS = Path("bench/results")


def test_simulated_results_match_the_matrix_in_the_readme():
    report = json.loads((RESULTS / "simulated.json").read_text(encoding="utf-8"))
    full, comparison = report["full_gateway"], report["comparison"]
    assert [(r["scenario"], r["concurrency"]) for r in full] == [(s, c) for s in run_bench.SCENARIOS for c in run_bench.LEVELS]
    assert {(r["setup"], r["scenario"], r["concurrency"]) for r in comparison} == {
        (setup, s, 10) for setup in run_bench.SETUPS if setup != run_bench.FULL for s in run_bench.SCENARIOS}
    assert len(full) == len(comparison) == 18
    assert all(r["requests"] == len(r["latencies_ms"]) == 500 for r in full + comparison)
    assert sum(r["completed"] for r in full) == 9000


def test_first_design_is_the_same_as_five_failures_in_a_row():
    rule = hanging_calls.SETUPS["5 failures in a row (first design)"]
    breaker = CircuitBreaker(cooldown_s=30, **rule)
    for result in "1111011110":
        permit = breaker.acquire()
        breaker.failure(permit) if result == "1" else breaker.success(permit)
    assert breaker.state is State.CLOSED
    for _ in range(5):
        assert breaker.state is State.CLOSED
        breaker.failure(breaker.acquire())
    assert breaker.state is State.OPEN


def run(setup, backup, p99, opened):
    return {"setup": setup, "requests": 500, "completed": 500, "answered_by_main": 500 - backup, "answered_by_backup": backup,
            "p50_ms": 100, "p95_ms": 200, "p99_ms": p99, "throughput_rps": 90.0, "claude_calls": 120, "provider_calls": 520,
            "timed_out_calls": 30, "detection_s": 2.0 if opened else None}


def test_hanging_calls_report_uses_medians_and_the_range():
    runs = [run(s, b, p, o) for s in hanging_calls.SETUPS for b, p, o in ((400, 900, True), (50, 300, False), (420, 500, True))]
    summary = hanging_calls.summarize(runs)
    first = summary[0]
    assert (first["answered_by_main"], first["answered_by_backup"], first["p99_ms"]) == (100, 400, 500)
    assert first["answered_by_backup_range"] == [50, 420]
    assert (first["completed"], first["requests"], first["circuit_opened_in_runs"]) == (1500, 1500, 2)
    text = hanging_calls.markdown({"run_at": "now", "summary": summary, "conditions": {
        "machine": "m", "requests_per_run": 500, "concurrency": 25, "runs_per_setup": 3, "provider_timeout_s": 2.0, "cooldown_s": 5.0}})
    assert "simulated providers" in text and "| 1500/1500 | 100 | 400 (50-420) |" in text and "in 2 of 3 runs" in text


def test_saved_hanging_calls_summary_matches_its_runs():
    report = json.loads((RESULTS / "hanging_calls.json").read_text(encoding="utf-8"))
    assert report["summary"] == hanging_calls.summarize(report["runs"])
    assert (RESULTS / "hanging_calls.md").read_text(encoding="utf-8") == hanging_calls.markdown(report)


def test_quality_table_matches_its_numbers():
    report = json.loads((RESULTS / "quality/quality.json").read_text(encoding="utf-8"))
    text = (RESULTS / "quality/quality.md").read_text(encoding="utf-8")
    assert text == quality.markdown(report)
    for denominator in ("| 57 answers", "| 52 answers", "| 42 answers", "| 15 answers"):
        assert denominator in text


@pytest.fixture
def saved(tmp_path, monkeypatch):
    """Two made-up questions with saved answers and grades."""
    questions = [{"qid": "Q2", "category": "no_answer", "question": "unknown?", "expected_answer": ""},
                 {"qid": "Q1", "category": "trap", "question": 'old "rule", still valid?', "expected_answer": "No.\nIt was withdrawn."}]
    monkeypatch.setattr(review, "load_questions", lambda rag, split: questions)
    for route in quality.ROUTES:
        for n in range(1, 4):
            answers = [{"qid": "Q1", "answer": f"WARNING: § 1005 {route} {n} [AO-05-0001]"}, {"qid": "Q2", "answer": quality.IDK}]
            (tmp_path / f"answers_{route}_r{n}.jsonl").write_text("\n".join(map(json.dumps, answers)) + "\n")
            grades = [{"qid": "Q1", "cited": ["AO-05-0001"], "answer": "partial", "answer_reason": "why", "citation": "supported",
                       "citation_reason": "because", "warned": True, "abstained": False},
                      {"qid": "Q2", "cited": [], "answer": "correct", "answer_reason": "rule", "citation": None,
                       "citation_reason": "nothing to cite", "warned": False, "abstained": True}]
            (tmp_path / f"scores_{route}_r{n}.json").write_text(json.dumps(grades))
    (tmp_path / "quality.json").write_text(json.dumps({"set_sha256": quality.fingerprint(questions)}))
    return tmp_path


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def test_review_file(saved):
    review.main(["--rag", "unused"], saved)
    rows = read(saved / "review.csv")
    assert len(rows) == 2 * 3 * 2
    assert [(r["question_id"], r["route"]) for r in rows if r["review_first"] == "yes"] == [
        ("Q1", "primary"), ("Q1", "fallback"), ("Q2", "primary"), ("Q2", "fallback")]
    first = rows[0]
    assert first["question"] == 'old "rule", still valid?' and first["reference_answer"] == "No.\nIt was withdrawn."
    assert first["answer"] == "WARNING: § 1005 primary 1 [AO-05-0001]" and first["citations"] == "AO-05-0001"
    assert (first["judge_result"], first["judge_rationale"], first["citation_result"]) == ("partial", "why", "supported")
    assert not any(r["human_review"] or r["human_notes"] for r in rows)


def test_human_grades_are_never_overwritten(saved):
    review.main(["--rag", "unused"], saved)
    path = saved / "review.csv"
    rows = read(path)
    rows[0]["human_review"] = "correct"
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, review.COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises(SystemExit, match="human grades"):
        review.main(["--rag", "unused"], saved)
    assert read(path)[0]["human_review"] == "correct"


def test_review_refuses_changed_questions(saved):
    (saved / "quality.json").write_text(json.dumps({"set_sha256": "other"}))
    with pytest.raises(SystemExit, match="Nothing was written"):
        review.main(["--rag", "unused"], saved)
    assert not (saved / "review.csv").exists()


def test_saved_review_file_belongs_to_the_saved_answers():
    rows = read(RESULTS / "quality/review.csv")
    assert len(rows) == 144 and sum(r["review_first"] == "yes" for r in rows) == 48
    assert len({r["question_id"] for r in rows}) == 24
    report = json.loads((RESULTS / "quality/quality.json").read_text(encoding="utf-8"))
    for route in quality.ROUTES:
        correct = sum(r["route"] == route and r["category"] != "no_answer" and r["judge_result"] == "correct" for r in rows)
        assert correct == sum(x["answers_correct"][0] for x in report["routes"][route]["runs"])
