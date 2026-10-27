"""超长条二级切分与会话存储（原子写 + 锁文件）的离线测试。"""

import json
import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from langchain_core.messages import HumanMessage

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

    def test_write_leaves_no_temp_files_and_is_readable(self):
        path = os.path.join(self._tmp.name, "chat_writer")
        hs._atomic_write(path, json.dumps([{"type": "human", "data": {"content": "x"}}]))
        self.assertTrue(os.path.exists(path))
        leftovers = [n for n in os.listdir(self._tmp.name) if ".tmp" in n]
        self.assertEqual(leftovers, [])
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)[0]["type"], "human")

    def test_lock_files_do_not_appear_as_sessions(self):
        history = hs.FileChatMessageHistory("chat_lockdemo", self._tmp.name)
        history.add_messages([HumanMessage(content="第一条消息")])
        sessions = hs.list_session_ids()
        self.assertEqual(sessions, ["chat_lockdemo"])
        self.assertTrue(os.path.exists(os.path.join(self._tmp.name, "chat_lockdemo.lock")))

    def test_repeated_adds_keep_single_valid_json_document(self):
        history = hs.FileChatMessageHistory("chat_twice", self._tmp.name)
        history.add_messages([HumanMessage(content="甲")])
        history.add_messages([HumanMessage(content="乙")])
        with open(os.path.join(self._tmp.name, "chat_twice"), encoding="utf-8") as f:
            payload = json.load(f)
        self.assertIsInstance(payload, list)
        self.assertGreaterEqual(len(payload), 2)

    def test_delete_removes_history_and_lock(self):
        history = hs.FileChatMessageHistory("chat_gone", self._tmp.name)
        history.add_messages([HumanMessage(content="删我")])
        hs.delete_history("chat_gone")
        directory = self._tmp.name
        self.assertFalse(os.path.exists(os.path.join(directory, "chat_gone")))
        self.assertFalse(os.path.exists(os.path.join(directory, "chat_gone.lock")))
        self.assertNotIn("chat_gone", hs.list_session_ids())


if __name__ == "__main__":
    unittest.main()
