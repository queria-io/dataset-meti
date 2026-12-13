"""行政事業レビューのシートが「関係する計画・通知等」に挙げる、経済産業省のサイトの PDF をページごとの本文にする。

経済産業省のサイトは通常の HTTP クライアントからの取得を受け付けないので、統計の Excel と同じ
fetch.py の取得関数で PDF を取得する。URL の収集と Parquet 化は shared/review_plans.py。

公開中のバージョン（FDL_WORKING）の plans.documents にある URL は取り直さず、その行と plans.pages の
ページを使う。GitHub Actions には前回取った PDF と index.json が残らず、このサイトはほぼ全 URL で
WAF の challenge を返して 1 URL の取得に 5〜6 分かかるため、毎回すべて取り直すと実行時間の上限を超える。

リンク切れ（4xx）の URL も同じ理由で毎回は試さない。plans.unreachable_urls に最後に試した日時を残し、
RECHECK_AFTER が過ぎるまでは取得せずに取得できなかったものとして扱う。

出典: 行政事業レビュー見える化サイト https://rssystem.go.jp 、経済産業省ウェブサイトの各資料
"""

import json
import logging
import os
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb

import fetch
from shared import review_plans
from shared.fetch import write_atomic

sys.path.append(str(Path(__file__).parent / "shared" / "scripts"))
import fdl_read

logger = logging.getLogger("pipelines")

USER_AGENT = "queria-dataset-meti (+https://queria.io/)"
HOSTS = {"www.meti.go.jp"}
PDF_DIR = Path("data/plans")
PARQUET_DIR = Path("data/parquet")
# リンク切れの URL を試し直すまでの間隔。シートの URL が直されたときに拾えるよう、月 1 回の定期実行で 1 回は試す
RECHECK_AFTER = timedelta(days=25)


def published() -> tuple[dict[str, dict], list[tuple], dict[str, datetime]]:
    """公開中のバージョンの plans.documents（シートの URL → 行）と、その文書の plans.pages の行と、
    plans.unreachable_urls（取得した URL → 最後に試した日時）。

    FDL_WORKING が無い（build-fdl.sh を通さないビルド）か、表がまだ無ければ空。
    """
    working = os.environ.get("FDL_WORKING")
    if not working:
        return {}, [], {}
    con = duckdb.connect(
        config={"custom_user_agent": os.environ.get("QUERIA_USER_AGENT", "")}
    )
    try:
        con.execute(
            "INSTALL ducklake; LOAD ducklake; INSTALL sqlite; LOAD sqlite; INSTALL httpfs; LOAD httpfs;"
        )
        fdl_read.refresh(con)
        con.execute(
            f"ATTACH 'ducklake:{working.replace(chr(39), chr(39) * 2)}' AS previous (READ_ONLY, META_TYPE 'sqlite')"
        )
        columns = {
            name
            for (name,) in con.execute(
                "SELECT column_name FROM duckdb_columns()"
                " WHERE database_name = 'previous' AND schema_name = 'plans' AND table_name = 'documents'"
            ).fetchall()
        }
        if not columns:
            logger.info("plans: 公開中の版に plans.documents が無い")
            return {}, [], {}
        # 列を source_url・retrieved_at に改名する前に公開した版は url・fetched_at。
        # 改名後の初回の公開の後に、この分岐は消す
        url, retrieved_at = (
            ("source_url", "retrieved_at")
            if "source_url" in columns
            else ("url", "fetched_at")
        )
        fields = ("sha256", "title", "bytes", "page_count", "fetched_url", "fetched_at")
        documents = {
            row[0]: dict(zip(fields, row[1:]))
            for row in con.execute(
                f"SELECT {url}, sha256, title, bytes, page_count, fetched_url, {retrieved_at}"
                " FROM previous.plans.documents"
            ).fetchall()
        }
        pages = con.execute(
            "SELECT sha256, page, page_label, text, cid_repaired_chars FROM previous.plans.pages"
            " WHERE sha256 IN (SELECT sha256 FROM previous.plans.documents)"
        ).fetchall()
        # plans.unreachable_urls を足す前に公開した版には無い
        has_unreachable = con.execute(
            "SELECT count(*) FROM duckdb_tables()"
            " WHERE database_name = 'previous' AND schema_name = 'plans' AND table_name = 'unreachable_urls'"
        ).fetchone()[0]
        unreachable = (
            dict(
                con.execute(
                    "SELECT fetched_url, checked_at FROM previous.plans.unreachable_urls"
                ).fetchall()
            )
            if has_unreachable
            else {}
        )
        return documents, pages, unreachable
    finally:
        con.close()


def download_plans(
    previous: dict[str, dict], unreachable: dict[str, datetime] | None = None
) -> tuple[dict[str, dict], dict[str, datetime]]:
    """シートの URL のうち、previous（公開中の文書）にも手元の PDF にも無いものだけを取得する。

    取り直さなかった公開中の文書の行を、シートの今の名前に直して返す。返した文書は index.json に残さない
    （PDF が手元に無いので、review_plans.build_plans_parquet が読めない）。

    unreachable（取得できなかった URL → 最後に試した日時）にあって RECHECK_AFTER が過ぎていない URL は
    取得しない。今回も取得できなかった URL と最後に試した日時を、2 つめの値で返す。
    """
    unreachable = unreachable or {}
    now = datetime.now(UTC)
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    local = {
        url: entry
        for url, entry in review_plans.read_index(PDF_DIR).items()
        if (PDF_DIR / f"{entry['sha256']}.pdf").exists()
    }
    # review_plans.download_plans は index.json にある URL を取り直さない
    seeded = local | {
        url: {
            "sha256": doc["sha256"],
            "title": doc["title"],
            "fetched_url": doc["fetched_url"],
        }
        for url, doc in previous.items()
        if url not in local
    }
    write_atomic(
        PDF_DIR / "index.json",
        json.dumps(seeded, ensure_ascii=False, indent=1).encode(),
    )

    attempts = 0
    dead: dict[str, datetime] = {}

    def fetch_counted(url: str, dest: Path) -> dict | None:
        nonlocal attempts
        checked = unreachable.get(url)
        if checked is not None and now - checked < RECHECK_AFTER:
            dead[url] = checked
            return None
        attempts += 1
        source = fetch.fetch_pdf(url, dest)
        if source is None:
            dead[url] = now
        return source

    review_plans.download_plans(
        HOSTS, user_agent=USER_AGENT, pdf_dir=PDF_DIR, fetch=fetch_counted
    )
    index = review_plans.read_index(PDF_DIR)
    # シートから消えた URL は review_plans.download_plans が index.json から外している
    reused = {
        url: previous[url] | {"title": entry["title"]}
        for url, entry in index.items()
        if url in previous and url not in local
    }
    kept = {url: entry for url, entry in index.items() if url not in reused}
    write_atomic(
        PDF_DIR / "index.json", json.dumps(kept, ensure_ascii=False, indent=1).encode()
    )
    cached = sum(url in local for url in index)
    logger.info(
        "plans: 取り直しを省いた %d 件（公開中の版 %d 件・手元の PDF %d 件）、取得を試みた %d 件（うち PDF %d 件）",
        len(reused) + cached,
        len(reused),
        cached,
        attempts,
        len(kept) - cached,
    )
    logger.info(
        "plans: リンク切れ %d 件（試し直しを省いた %d 件）",
        len(dead),
        sum(dead[url] != now for url in dead),
    )
    return reused, dead


# shared/review_plans.py の build_plans_parquet が書く Parquet の列
COLUMNS = {
    "documents": "url VARCHAR, sha256 VARCHAR, title VARCHAR, bytes BIGINT, page_count INTEGER,"
    " fetched_url VARCHAR, fetched_at TIMESTAMPTZ",
    "pages": "sha256 VARCHAR, page INTEGER, page_label VARCHAR, text VARCHAR, cid_repaired_chars INTEGER",
    "source_file": "url VARCHAR, page_url VARCHAR, sha256 VARCHAR, bytes BIGINT, media_type VARCHAR,"
    " retrieved_at TIMESTAMPTZ, etag VARCHAR, last_modified VARCHAR",
}


def combine(
    built: Path,
    reused: dict[str, dict],
    pages: list[tuple],
    parquet_dir: Path,
    dead: dict[str, datetime] | None = None,
) -> None:
    """build_plans_parquet が built に書いた Parquet に、取り直さなかった文書の行とページを足して parquet_dir に書く。

    手元に PDF が 1 つも無いときは build_plans_parquet を呼ばないので、built に Parquet が無い。
    """
    con = duckdb.connect()
    for table, columns in COLUMNS.items():
        con.execute(f"CREATE TABLE built_{table} ({columns})")
        path = built / f"plans_{table}.parquet"
        if path.exists():
            con.execute(
                f"INSERT INTO built_{table} BY NAME SELECT * FROM read_parquet('{path}')"
            )
    con.execute(f"CREATE TABLE reused_documents ({COLUMNS['documents']})")
    con.execute(f"CREATE TABLE reused_pages ({COLUMNS['pages']})")
    digests = {d["sha256"] for d in reused.values()}
    rows = {
        "documents": [
            (
                url,
                d["sha256"],
                d["title"],
                d["bytes"],
                d["page_count"],
                d["fetched_url"],
                d["fetched_at"],
            )
            for url, d in reused.items()
        ],
        "pages": [p for p in pages if p[0] in digests],
    }
    for table, values in rows.items():
        # executemany は空のリストを受け付けない
        if values:
            marks = ", ".join("?" * len(values[0]))
            con.executemany(f"INSERT INTO reused_{table} VALUES ({marks})", values)

    queries = {
        "documents": "SELECT * FROM built_documents UNION ALL BY NAME SELECT * FROM reused_documents",
        # 取得した文書と同じファイル（sha256）のページは、取得した側にある
        "pages": """
            SELECT * FROM built_pages
            UNION ALL BY NAME
            SELECT * FROM reused_pages WHERE sha256 NOT IN (SELECT sha256 FROM built_pages)
        """,
        # 公開中の表に無いメディアタイプ・ETag・Last-Modified は NULL にする
        "source_file": """
            SELECT DISTINCT * FROM (
                SELECT * FROM built_source_file
                UNION ALL BY NAME
                SELECT fetched_url AS url, NULL AS page_url, sha256, bytes, NULL AS media_type,
                    fetched_at AS retrieved_at, NULL AS etag, NULL AS last_modified
                FROM reused_documents
            )
            ORDER BY url, sha256
        """,
    }
    con.execute(
        "CREATE TABLE dead_urls (fetched_url VARCHAR, checked_at TIMESTAMPTZ)"
    )
    if dead:
        con.executemany(
            "INSERT INTO dead_urls VALUES (?, ?)", sorted(dead.items())
        )
    queries["unreachable_urls"] = "SELECT * FROM dead_urls ORDER BY fetched_url"
    parquet_dir.mkdir(parents=True, exist_ok=True)
    for table, query in queries.items():
        con.execute(f"CREATE TABLE {table} AS {query}")
        con.execute(
            f"COPY {table} TO '{parquet_dir / f'plans_{table}.parquet'}' (FORMAT parquet, COMPRESSION zstd)"
        )
    logger.info(
        "plans: %d 文書 %d ページ（公開中の版の %d 文書を含む）",
        con.execute("SELECT count(*) FROM documents").fetchone()[0],
        con.execute("SELECT count(*) FROM pages").fetchone()[0],
        len(reused),
    )


def build_plans() -> None:
    documents, pages, unreachable = published()
    reused, dead = download_plans(documents, unreachable)
    with tempfile.TemporaryDirectory() as built:
        if review_plans.read_index(PDF_DIR):
            review_plans.build_plans_parquet(
                user_agent=USER_AGENT, pdf_dir=PDF_DIR, parquet_dir=Path(built)
            )
        combine(Path(built), reused, pages, PARQUET_DIR, dead)
