"""超长条二级切分与会话存储（SQLite 事务）的离线测试。"""

import json
import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from core import config
from ingestion.legal_chunker import build_chunks_from_article_units, split_long_article
from memory import history_store as hs


class TestSplitLongArticle(unittest.TestCase):
    def test_short_article_is_single_piece(self):
        pieces = split_long_article("第一条 很短。", 600)
        self.assertEqual(pieces, [("第一条 很短。", 1, 1)])

    def test_splits_on_item_markers_and_keeps_header_in_first_piece(self):
        text = "第五十八条\n（一）" + "A" * 120 + "\n（二）" + "B" * 120 + "\n（三）" + "C" * 120
        pieces = split_long_article(text, 150)
        self.assertGreater(len(pieces), 1)
        for position, (content, index, total) in enumerate(pieces):
            self.assertLessEqual(len(content), 150)
            self.assertEqual(index, position + 1)
        self.assertEqual(pieces[-1][2], len(pieces))
        self.assertTrue(pieces[0][0].startswith("第五十八条"))

    def test_falls_back_to_sentence_split_without_markers(self):
        text = "句子。" * 100
        pieces = split_long_article(text, 100)
        self.assertGreater(len(pieces), 1)
        self.assertTrue(all(len(content) <= 100 for content, _, _ in pieces))

    def test_hard_cut_when_no_markers_and_no_periods(self):
        text = "X" * 250
        pieces = split_long_article(text, 100)
        self.assertEqual([len(content) for content, _, _ in pieces], [100, 100, 50])
        self.assertTrue(all(index == i + 1 for i, (_, index, _) in enumerate(pieces)))

    def test_metadata_carries_piece_fields(self):
        unit = {
            "part": "第一编",
            "chapter": "第一章",
            "section": "",
            "article_no": "第九十九条",
            "text": "第九十九条\n（一）" + "A" * 200 + "\n（二）" + "B" * 200,
        }
        chunks, metas = build_chunks_from_article_units([unit], max_chars=150)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(meta["article_no"] == "第九十九条" for meta in metas))
        self.assertEqual([meta["article_piece"] for meta in metas], list(range(1, len(metas) + 1)))
        self.assertTrue(all(meta["article_piece_total"] == len(metas) for meta in metas))
        self.assertTrue(all(len(chunk) <= 150 for chunk in chunks))


class TestAtomicHistoryStorage(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._backup = config.chat_history_directory
        config.chat_history_directory = self._tmp.name

    def tearDown(self):
        config.chat_history_directory = self._backup
        self._tmp.cleanup()

    def test_legacy_import_once_with_metadata(self):
        base = Path(self._tmp.name)
        path = base / "chat_legacy"
        path.write_text(json.dumps([{"type": "human", "data": {"content": "旧问题"}}]))
        (base / "chat_legacy.lock").touch()
        (base / "chat_legacy.tmp").touch()
        (base / ".session_meta.json").write_text(
            json.dumps({"chat_legacy": {"pinned": True, "title": "旧标题"}})
        )
        self.assertEqual(len(hs.list_sessions()), 1)
        session = hs.get_session(path.name)
        self.assertTrue(session["pinned"])
        self.assertEqual(session["title"], "旧标题")
        self.assertEqual(session["messages"][0]["content"], "旧问题")
        self.assertTrue(hs.delete_history(path.name))
        self.assertEqual(hs.list_sessions(), [])
        self.assertTrue(path.exists())

    def test_invalid_id_and_symlinks_are_ignored(self):
        base = Path(self._tmp.name)
        (base / "hidden").write_text("invalid")
        (base / "chat_link").symlink_to(base / "hidden")
        self.assertEqual(hs.list_sessions(), [])
        for sid in ["bad", "chat_bad.lock", "chat_a/b"]:
            with self.assertRaises(ValueError):
                hs.delete_history(sid)
        self.assertTrue((base / "hidden").exists())

    def test_list_500_sessions_reads_one_page_without_messages(self):
        with hs._connection(write=True) as db:
            db.executemany(
                """INSERT INTO sessions(owner,session_id,title,updated_at,revision)
                   VALUES ('local',?,?,?,1)""",
                ((f"chat_{i}", f"会话 {i}", i) for i in range(500)),
            )
            for i in range(500):
                hs._insert(db, "local", f"chat_{i}", "user", "原始问题")
                hs._insert(db, "local", f"chat_{i}", "assistant", "完整回答")
        queries = []
        connect = hs.sqlite3.connect

        def traced(*args, **kwargs):
            connection = connect(*args, **kwargs)
            connection.set_trace_callback(queries.append)
            return connection

        with patch.object(hs.sqlite3, "connect", side_effect=traced):
            page = hs.list_sessions(offset=30)
        self.assertEqual(len(page), 30)
        self.assertEqual(page[0]["session_id"], "chat_469")
        self.assertNotIn("messages", page[0])
        selects = [q for q in queries if q.strip().upper().startswith("SELECT")]
        self.assertEqual(len(selects), 1)
        self.assertNotIn("messages", selects[0].lower())

    def test_concurrent_append_one_conflict_then_retry(self):
        def add(i):
            try:
                hs.commit_turn("chat_one", f"Q{i}", f"A{i}", {}, expected_revision=0)
                return None
            except hs.Conflict:
                return i

        with ThreadPoolExecutor(2) as pool:
            conflicts = [x for x in pool.map(add, [1, 2]) if x]
        self.assertEqual(len(conflicts), 1)
        i = conflicts[0]
        hs.commit_turn("chat_one", f"Q{i}", f"A{i}", {}, expected_revision=1)
        self.assertEqual(len(hs.get_session("chat_one")["messages"]), 4)
        with ThreadPoolExecutor(2) as pool:
            updates = [
                pool.submit(hs.update_session, "chat_one", title="title"),
                pool.submit(hs.update_session, "chat_one", pinned=True),
            ]
            self.assertTrue(all(x.result() for x in updates))
        self.assertTrue(hs.get_session("chat_one")["pinned"])
        self.assertEqual(hs.get_session("chat_one")["title"], "title")

    def test_delete_wins_over_late_commit(self):
        hs.commit_turn("chat_one", "Q", "A", {}, expected_revision=0)
        hs.delete_history("chat_one")
        with self.assertRaises(hs.Conflict):
            hs.commit_turn("chat_one", "Q", "late", {}, expected_revision=1)
        self.assertIsNone(hs.get_session("chat_one"))

    def test_commit_rolls_back_both_messages_on_error(self):
        with self.assertRaises(TypeError):
            hs.commit_turn("chat_bad", "Q", "A", {"bad": object()}, expected_revision=0)
        self.assertIsNone(hs.get_session("chat_bad"))

    def test_incremental_summary_and_regen_invalidation(self):
        with patch.object(hs, "_summarize_messages", return_value="摘要") as summarize:
            for i in range(8):
                hs.commit_turn("chat_long", f"Q{i}", f"A{i}", {}, expected_revision=i)
                context, revision = hs.load_context("chat_long")
                self.assertEqual(revision, i + 1)
                self.assertEqual(len(hs.get_session("chat_long")["messages"]), 2 * (i + 1))
                if i == 3:
                    self.assertEqual(len(context), 8)
                    summarize.assert_not_called()
                if i == 4:
                    self.assertTrue(hs._is_summary_message(context[0]))
                    self.assertEqual(len(context), 7)
            self.assertEqual(summarize.call_count, 2)
            self.assertEqual(
                [[m.content for m in call.args[0]] for call in summarize.call_args_list],
                [["Q0", "A0", "Q1", "A1"], ["Q2", "A2", "Q3", "A3"]],
            )
            hs.load_context("chat_long")
            self.assertEqual(summarize.call_count, 2)
            target = hs.get_session("chat_long")["messages"][1]["id"]
            context, _ = hs.load_context("chat_long", replace_id=target, question="Q0")
            self.assertEqual(context, [])
            hs.commit_turn("chat_long", "Q0", "updated", {}, replace_id=target, expected_revision=8)
            hs.load_context("chat_long")
            self.assertEqual(summarize.call_args.args[0][1].content, "updated")


if __name__ == "__main__":
    unittest.main()
