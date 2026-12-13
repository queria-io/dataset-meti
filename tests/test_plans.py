"""plans.py のテスト。公開中のバージョンにある文書を取り直さないことを、手元に作った DuckLake のカタログで確かめる。

実行: uv run python -m unittest discover -s tests（shared/ に dataset-shared を置いてから）
"""

import hashlib
import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import duckdb
import pymupdf

import plans
from shared import review_plans

KEPT = "https://www.meti.go.jp/a.pdf"
DROPPED = "https://www.meti.go.jp/b.pdf"
NEW = "https://www.meti.go.jp/c.pdf"
DEAD = "https://www.meti.go.jp/dead.pdf"
FETCHED_AT = datetime(2026, 11, 24, 3, 0, tzinfo=UTC)


def publish(
    catalog: Path, renamed: bool, unreachable: dict[str, datetime] | None = None
) -> None:
    """公開中の版の plans.documents と plans.pages を作る。renamed が偽なら改名前の列名にする。"""
    url, retrieved_at = (
        ("source_url", "retrieved_at") if renamed else ("url", "fetched_at")
    )
    con = duckdb.connect()
    con.execute("INSTALL ducklake; LOAD ducklake; INSTALL sqlite; LOAD sqlite;")
    con.execute(
        f"ATTACH 'ducklake:{catalog}' AS lake (DATA_PATH '{catalog.parent / 'files'}/', META_TYPE 'sqlite')"
    )
    con.execute("CREATE SCHEMA lake.plans")
    con.execute(
        f"CREATE TABLE lake.plans.documents ({url} VARCHAR, sha256 VARCHAR, title VARCHAR, bytes BIGINT,"
        f" page_count INTEGER, fetched_url VARCHAR, {retrieved_at} TIMESTAMPTZ)"
    )
    con.execute(
        "INSERT INTO lake.plans.documents VALUES (?, 'aaa', '古い名前', 10, 2, ?, ?), (?, 'bbb', 'B', 20, 1, ?, ?)",
        [KEPT, KEPT, FETCHED_AT, DROPPED, DROPPED, FETCHED_AT],
    )
    con.execute(
        "CREATE TABLE lake.plans.pages (sha256 VARCHAR, page INTEGER, page_label VARCHAR, text VARCHAR,"
        " cid_repaired_chars INTEGER)"
    )
    con.execute(
        "INSERT INTO lake.plans.pages VALUES ('aaa', 1, '1', 'A の 1 ページ', 0), ('aaa', 2, '2', 'A の 2 ページ', 0),"
        " ('bbb', 1, '1', 'B の 1 ページ', 0)"
    )
    if unreachable is not None:
        con.execute(
            "CREATE TABLE lake.plans.unreachable_urls (fetched_url VARCHAR, checked_at TIMESTAMPTZ)"
        )
        for url, checked in unreachable.items():
            con.execute(
                "INSERT INTO lake.plans.unreachable_urls VALUES (?, ?)", [url, checked]
            )
    con.close()


def pdf(text: str) -> bytes:
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), text)
    return doc.tobytes()


def fake_fetch(fetched: list[str]):
    def fetch_pdf(url: str, dest: Path) -> dict | None:
        fetched.append(url)
        if url == DEAD:
            return None
        content = pdf("C")
        dest.write_bytes(content)
        return {
            "url": url,
            "sha256": hashlib.sha256(content).hexdigest(),
            "bytes": len(content),
            "media_type": "application/pdf",
            "retrieved_at": "2026-12-10T00:00:00+00:00",
            "etag": None,
            "last_modified": None,
        }

    return fetch_pdf


class BuildPlansTest(unittest.TestCase):
    def build(
        self,
        renamed: bool,
        sheet: dict[str, str] | None = None,
        unreachable: dict[str, datetime] | None = None,
    ) -> tuple[list[str], duckdb.DuckDBPyConnection, list[str]]:
        tmp = Path(tempfile.mkdtemp())
        catalog = tmp / "work.sqlite"
        publish(catalog, renamed, unreachable)
        fetched: list[str] = []
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("FDL_REMOTE", "QUERIA_USER_AGENT")
        }
        with (
            mock.patch.dict(
                os.environ, env | {"FDL_WORKING": str(catalog)}, clear=True
            ),
            mock.patch.object(plans, "PDF_DIR", tmp / "plans"),
            mock.patch.object(plans, "PARQUET_DIR", tmp / "parquet"),
            mock.patch.object(plans.fetch, "fetch_pdf", fake_fetch(fetched)),
            mock.patch.object(
                review_plans,
                "plan_urls",
                lambda *args, **kwargs: sheet or {KEPT: "新しい名前", NEW: "C"},
            ),
            mock.patch.object(review_plans, "load_cid_map", lambda user_agent: {}),
            mock.patch.object(review_plans, "INTERVAL", 0),
            self.assertLogs("pipelines", "INFO") as logs,
        ):
            plans.build_plans()
        con = duckdb.connect()
        for table in ("documents", "pages", "unreachable_urls"):
            con.execute(
                f"CREATE VIEW {table} AS SELECT * FROM '{tmp / 'parquet' / f'plans_{table}.parquet'}'"
            )
        return fetched, con, logs.output

    def check(self, renamed: bool) -> None:
        fetched, con, logs = self.build(renamed)
        self.assertEqual(fetched, [NEW])
        documents = con.execute(
            "SELECT url, sha256, title, page_count, fetched_at FROM documents ORDER BY url"
        ).fetchall()
        self.assertEqual([d[0] for d in documents], [KEPT, NEW])
        # 公開中の文書はファイルと取得日時をそのまま使い、名前だけシートの今の名前にする
        self.assertEqual(documents[0], (KEPT, "aaa", "新しい名前", 2, FETCHED_AT))
        self.assertEqual(documents[1][2:4], ("C", 1))
        pages = con.execute(
            "SELECT sha256, page FROM pages ORDER BY sha256, page"
        ).fetchall()
        self.assertEqual(
            sorted(pages), sorted([("aaa", 1), ("aaa", 2), (documents[1][1], 1)])
        )
        self.assertTrue(
            any(
                "取り直しを省いた 1 件（公開中の版 1 件・手元の PDF 0 件）、取得を試みた 1 件（うち PDF 1 件）"
                in line
                for line in logs
            ),
            logs,
        )

    def test_reuses_documents_of_published_version(self):
        self.check(renamed=True)

    def test_reads_names_before_rename(self):
        self.check(renamed=False)

    def test_all_documents_published(self):
        # 手元に PDF が 1 つも無く、build_plans_parquet を呼ばない
        fetched, con, _ = self.build(renamed=True, sheet={KEPT: "新しい名前"})
        self.assertEqual(fetched, [])
        self.assertEqual(
            con.execute("SELECT url, title FROM documents").fetchall(),
            [(KEPT, "新しい名前")],
        )
        self.assertEqual(con.execute("SELECT count(*) FROM pages").fetchone(), (2,))

    def test_without_working_catalog_fetches_everything(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(plans.published(), ({}, [], {}))

    def test_records_dead_links(self):
        fetched, con, _ = self.build(
            renamed=True, sheet={KEPT: "新しい名前", DEAD: "D"}
        )
        self.assertEqual(fetched, [DEAD])
        rows = con.execute("SELECT fetched_url FROM unreachable_urls").fetchall()
        self.assertEqual(rows, [(DEAD,)])

    def test_skips_recent_dead_links(self):
        recent = datetime.now(UTC) - plans.RECHECK_AFTER / 2
        fetched, con, logs = self.build(
            renamed=True,
            sheet={KEPT: "新しい名前", DEAD: "D"},
            unreachable={DEAD: recent},
        )
        self.assertEqual(fetched, [])
        # 試さなかった URL は前に試した日時のまま残す
        self.assertEqual(
            con.execute(
                "SELECT fetched_url, checked_at FROM unreachable_urls"
            ).fetchall(),
            [(DEAD, recent)],
        )
        self.assertTrue(
            any("リンク切れ 1 件（試し直しを省いた 1 件）" in line for line in logs),
            logs,
        )

    def test_rechecks_old_dead_links(self):
        old = datetime.now(UTC) - plans.RECHECK_AFTER * 2
        fetched, con, _ = self.build(
            renamed=True, sheet={KEPT: "新しい名前", DEAD: "D"}, unreachable={DEAD: old}
        )
        self.assertEqual(fetched, [DEAD])
        (checked,) = con.execute("SELECT checked_at FROM unreachable_urls").fetchone()
        self.assertGreater(checked, old)


if __name__ == "__main__":
    unittest.main()
