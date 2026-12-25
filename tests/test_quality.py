"""The quality benchmark's own logic, with a tiny made-up RAG project. No real question is used."""
import csv
import json

import pytest

from bench import quality

SHOWN = ["REG-1005-0001", "AO-05-0001"]
RETRIEVE = f"""
class RerankRetriever:
    def search(self, question, k):
        return [(c, 1.0) for c in {SHOWN}]
"""
ANSWER = """
import os
from types import SimpleNamespace
asked = []
def load_chunks():
    return {"REG-1005-0001": "rule text", "AO-05-0001": "old text"}
def format_source(c):
    return c
def answer(question, ids):
    asked.append((os.environ["GATEWAY_ROUTE"], question))
    text = "I don't know based on the provided documents." if "unknown" in question else "WARNING: old. 10 days [AO-05-0001]"
    return text, SimpleNamespace(input_tokens=1000, output_tokens=100), "stop"
"""


@pytest.fixture
def rag(tmp_path, monkeypatch):
    folder = tmp_path / "rag"
    (folder / "scripts").mkdir(parents=True)
    (folder / "data/eval").mkdir(parents=True)
    (folder / "scripts/answer.py").write_text(ANSWER)
    (folder / "scripts/retrieve.py").write_text(RETRIEVE)
    rows = [(f"Q{i}", "lookup_reg_e" if i < 14 else "trap" if i < 19 else "no_answer") for i in range(24)]
    with open(folder / "data/eval/questions.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["qid", "category", "question", "expected_answer", "expected_chunk_ids"])
        w.writerows([q, c, "unknown?" if c == "no_answer" else "known?", "10 days", ""] for q, c in rows)
    (folder / "data/eval/split.json").write_text(json.dumps({"test": [q for q, _ in rows], "dev": []}))
    monkeypatch.setenv("GATEWAY_URL", "http://unused")
    monkeypatch.setenv("GATEWAY_KEY", "unused")
    monkeypatch.setenv("GATEWAY_ROUTE", "")
    monkeypatch.setattr("sys.path", ["", *__import__("sys").path])
    yield folder
    for name in ("answer", "retrieve"):
        __import__("sys").modules.pop(name, None)


def judge(prompt, verdicts):
    return verdicts.split("|")[0], "fine"


def test_missing_set_is_reported_and_nothing_runs(tmp_path):
    with pytest.raises(SystemExit, match="NOT run"):
        quality.main(["--rag", str(tmp_path), "--run-locked-test"], judge, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_changed_set_is_refused(rag, tmp_path):
    (rag / "data/eval/split.json").write_text(json.dumps({"test": ["Q0", "Q1"]}))
    with pytest.raises(SystemExit, match="NOT run"):
        quality.main(["--rag", str(rag), "--run-locked-test"], judge, tmp_path / "out")


def test_nothing_is_sent_without_the_flag(rag, tmp_path, capsys):
    quality.main(["--rag", str(rag)], judge, tmp_path / "out")
    assert "Nothing was sent" in capsys.readouterr().out
    assert not (tmp_path / "out").exists()


def test_three_runs_per_route_and_no_second_try(rag, tmp_path):
    out = tmp_path / "out"
    quality.main(["--rag", str(rag), "--run-locked-test"], judge, out)
    asked = __import__("sys").modules["answer"].asked
    assert len(asked) == 24 * 3 * 2
    assert {route for route, _ in asked} == {"claude-only", "openai-only"}
    report = json.loads((out / "quality.json").read_text())
    for route in report["routes"].values():
        assert route["cost_usd"] == pytest.approx(72 * (1000 * 0.10 + 100 * 0.50) / 1e6)
        for run in route["runs"]:
            assert run["answers_correct"] == [19, 19]
            assert run["citations_correct"] == [19, 19]
            assert run["outdated_rule_warned"] == [5, 5]
            assert run["false_warnings"] == [14, 14]
            assert run["abstained_correctly"] == [5, 5]
    quality.main(["--rag", str(rag), "--run-locked-test"], judge, out)
    assert len(asked) == 24 * 3 * 2  # the saved answers are used again


@pytest.mark.parametrize("text, answer, citation", [
    ("I don't know based on the provided documents.", "incorrect", None),
    ("10 days", "correct", "unsupported"),                  # no citation
    ("10 days [REG-9999-0001]", "correct", "unsupported"),  # a source it was never shown
    ("10 days [REG-1005-0001]", "correct", "supported")])
def test_scoring_rules(text, answer, citation):
    q = {"question": "?", "expected_answer": "10 days", "category": "lookup_reg_e", "expected_chunk_ids": "REG-1005-0001"}
    s = quality.score({"qid": "Q", "answer": text, "retrieved": SHOWN}, q, dict.fromkeys(SHOWN, "text"), judge)
    assert (s["answer"], s["citation"]) == (answer, citation)


def test_answering_a_question_without_an_answer_is_wrong():
    q = {"question": "?", "expected_answer": "", "category": "no_answer", "expected_chunk_ids": ""}
    s = quality.score({"qid": "Q", "answer": "Yes [AO-05-0001]", "retrieved": SHOWN}, q, dict.fromkeys(SHOWN, "text"), judge)
    assert s["answer"] == "incorrect" and not s["abstained"]
