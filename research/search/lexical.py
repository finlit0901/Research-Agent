"""Persistent BM25 index for whole-corpus search without rebuilding token counts per query."""

import hashlib
import sqlite3
from collections import defaultdict
from contextlib import closing

from filelock import FileLock

from research.config import artifact_path


class LexicalIndex:
    def __init__(self, data_dir):
        self.path = artifact_path(data_dir, "lexical.sqlite")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = self.path.with_suffix(".lock")

    def connect(self):
        connection = sqlite3.connect(self.path, timeout=60)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            'CREATE VIRTUAL TABLE IF NOT EXISTS lexical_chunks USING fts5(id UNINDEXED, report_id UNINDEXED, text, tokenize="unicode61")'
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS lexical_reports (id TEXT PRIMARY KEY, signature TEXT NOT NULL)"
        )
        return connection

    def missing(self, ids):
        if not ids:
            return []
        with closing(self.connect()) as connection:
            present = {r[0] for r in connection.execute("SELECT id FROM lexical_reports")}
        return sorted(set(ids) - present)

    def sync(self, rows):
        from research.search.retrieval import tokens

        groups = defaultdict(list)
        for row in rows:
            groups[row["report_id"]].append(row)
        changed = 0
        with FileLock(str(self.lock), timeout=180), closing(self.connect()) as connection, connection:
            known = dict(connection.execute("SELECT id,signature FROM lexical_reports"))
            for rid, chunks in groups.items():
                signature = hashlib.sha256(
                    ("lexical_v1:" + "|".join(sorted(c["id"] for c in chunks))).encode()
                ).hexdigest()
                if known.get(rid) == signature:
                    continue
                if rid in known:
                    connection.execute("DELETE FROM lexical_chunks WHERE report_id=?", (rid,))
                connection.executemany(
                    "INSERT INTO lexical_chunks(id,report_id,text) VALUES(?,?,?)",
                    [(c["id"], rid, " ".join(tokens(c["text"]))) for c in chunks],
                )
                connection.execute("INSERT OR REPLACE INTO lexical_reports VALUES(?,?)", (rid, signature))
                changed += 1
        return changed

    def search(self, query, report_ids, limit=60):
        from research.search.retrieval import tokens

        terms = list(dict.fromkeys(tokens(query)))[:100]
        if not terms or not report_ids:
            return []
        expression = " OR ".join('"' + term + '"' for term in terms)
        scope = ",".join("?" for _ in report_ids)
        with closing(self.connect()) as connection:
            return connection.execute(
                f"SELECT id, -bm25(lexical_chunks) FROM lexical_chunks WHERE lexical_chunks MATCH ? AND report_id IN ({scope}) ORDER BY bm25(lexical_chunks),id LIMIT ?",
                [expression, *report_ids, limit],
            ).fetchall()
