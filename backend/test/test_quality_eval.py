"""仅开发题经过检索。保留题只检查文件完整性与标注集合隔离。"""

import json
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import quality_eval as quality
from evaluate_retrieval import DEVELOPMENT, stress
from langchain_core.documents import Document


class TestQualityProtocol(unittest.TestCase):
    def test_split_integrity(self):
        dev = quality.load_cases("dev")
        holdout = quality.load_cases("holdout")
        self.assertEqual((len(dev), len(holdout)), (150, 50))
        cases = dev + holdout
        self.assertEqual(len({c.id for c in cases}), 200)
        self.assertEqual(len({c.question for c in cases}), 200)
        counts = Counter(c.id[0] for c in cases)
        self.assertEqual(counts, dict(zip("ABCDEFG", (30, 40, 30, 30, 25, 25, 20))))
        old_targets = {(law, n) for _, law, n in DEVELOPMENT}
        old_questions = {q for q, _, _ in DEVELOPMENT}
        reserved = {t for c in holdout for t in c.targets}
        self.assertTrue(reserved.isdisjoint(old_targets | {t for c in dev for t in c.targets}))
        self.assertTrue(old_questions.isdisjoint(c.question for c in holdout))
        for c in cases:
            self.assertEqual(len(c.history), 2 if c.id.startswith("E") else 0)
            self.assertEqual(bool(c.targets), not c.id.startswith("G"))
            for law, n in c.targets:
                self.assertTrue(1 <= n <= {"教育法": 86, "劳动法": 107, "刑法": 452}[law])

    def test_offline_smoke(self):
        rows = {c.id: c for c in quality.load_cases("dev")}
        results = quality.evaluate([rows[key] for key in ("A01", "E01", "F01", "G01")])
        self.assertEqual(results["in_scope"]["questions"], 3)
        self.assertEqual(results["in_scope"]["target_articles"], 7)
        self.assertEqual(results["in_scope"]["evidence_hits"], 7)
        self.assertEqual(results["in_scope"]["fully_covered"], 3)
        self.assertEqual(results["groups"][rows["G01"].group]["no_evidence_returned"], 1)
        self.assertEqual(results["incomplete_or_unexpected"], [])

    def test_corpus_change_requires_label_check(self):
        with patch.object(quality, "load_corpus", return_value=([], [], {})):
            with self.assertRaisesRegex(ValueError, "快照"):
                quality.evaluate([])

    def test_all_article_windows_and_followups_are_complete(self):
        results = stress()
        for route, count in {"followup": 645, "range_5": 633, "range_10": 618}.items():
            self.assertEqual(results[route]["queries"], count)
            self.assertEqual(results[route]["fully_covered"], count)
            self.assertEqual(results[route]["unexpected_articles"], 0)

    def test_partial_or_duplicate_long_article_does_not_count(self):
        meta = {"law_name": "劳动法", "article_no": "第一条", "article_piece_total": 2}
        pieces = [
            Document(page_content="片段", metadata={**meta, "article_piece": i}) for i in [1, 2]
        ]
        self.assertEqual(quality.complete_articles([pieces[0]] * 2), set())
        self.assertEqual(quality.complete_articles(pieces), {("劳动法", 1)})


class TestAnswerReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "answers.jsonl"
        self.cases = [c for c in quality.load_cases("dev") if c.id in ("A01", "E01", "G01")]

    def review(self, *rows):
        self.path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
        return quality.review(self.cases, self.path)

    def test_untouched_answers_not_graded(self):
        with patch.object(sys, "argv", ["quality_eval", "--export", str(self.path)]):
            with redirect_stdout(StringIO()):
                quality.main()
            original = self.path.read_bytes()
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                quality.main()
            self.assertEqual(self.path.read_bytes(), original)
        dev = quality.load_cases("dev")
        report = quality.review(dev, self.path)
        self.assertEqual(report["unanswered"], len(dev))
        self.assertEqual(report["human_review"], {})
        self.assertNotIn("targets", json.loads(original.splitlines()[0]))

    def test_manual_verdict_separate_from_article_match(self):
        positive, _, negative = self.cases
        response = positive.task()
        response.update(
            answer="[1]《劳动法》第一条 不存在的解释。", review={"factually_correct": False}
        )
        refusal = negative.task()
        refusal.update(answer="未找到这份法律。", review={"appropriate_abstention": True})
        report = self.review(response, refusal)
        self.assertEqual(report["answered"], 2)
        self.assertEqual(report["unanswered"], 1)
        self.assertEqual(report["positive_answers"], 1)
        self.assertEqual(report["explicit_targets_complete"], 1)
        self.assertEqual(report["human_review"]["factually_correct"], {"reviewed": 1, "passed": 0})
        self.assertEqual(report["human_review"]["appropriate_abstention"]["passed"], 1)

    def test_wrong_law_or_subarticle_is_not_a_hit(self):
        for text in ("《劳动法》第一条之一", "《教育法》第一条", "第一条", "劳动合同法第一条"):
            report = self.review({**self.cases[0].task(), "answer": text})
            self.assertEqual(report["explicit_targets_complete"], 0)

    def test_reject_invalid_answer_rows(self):
        row = self.cases[0].task()
        malformed = (
            [row, row],
            [{**row, "id": "Z99"}],
            [{**row, "history": ["被修改"]}],
            [{**row, "review": {"factually_correct": True}}],
            [{**row, "answer": "回答", "review": {"factually_correct": 1}}],
            [{**row, "answer": "回答", "review": {"appropriate_abstention": True}}],
        )
        for rows in malformed:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.review(*rows)
