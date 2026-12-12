"""单机索引清单。Chroma 中版本不可变，只有清单提交后读者才看得到新版本。"""

from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


class Catalog:
    def __init__(self, directory: str, collection: str):
        Path(directory).mkdir(parents=True, exist_ok=True)
        self.path = Path(directory) / "catalog.sqlite"
        self.collection = collection
        with closing(self._connect()) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS active (
                    collection TEXT, source TEXT, version TEXT, model TEXT, chunks INTEGER,
                    PRIMARY KEY (collection, source)
                )
            """)

    def _connect(self):
        return sqlite3.connect(self.path, timeout=60)

    def versions(self) -> tuple[tuple[str, str], ...]:
        with closing(self._connect()) as conn:
            return tuple(
                conn.execute(
                    "SELECT source, version FROM active WHERE collection=? ORDER BY source",
                    (self.collection,),
                )
            )

    @contextmanager
    def writer(self):
        # 串行化上传，读请求仍能查询上一个已提交版本。
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def publish(self, conn, source, version, model, count):
        conn.execute(
            "INSERT OR REPLACE INTO active VALUES (?, ?, ?, ?, ?)",
            (self.collection, source, version, model, count),
        )
