import csv
import os
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

import kuzu


UNCATEGORIZED = "Uncategorized"
EXPORT_COLUMNS = (
    "url", "title", "content", "category", "keyword", "category_explanation",
    "keyword_explanation", "raw_category", "suggested_category", "cleaned_content",
)

SCHEMA = (
    """
    CREATE NODE TABLE IF NOT EXISTS Link (
        url STRING, title STRING, raw_category STRING, suggested_category STRING,
        raw_content STRING, cleaned_content STRING, keywords STRING,
        category_explanation STRING, keyword_explanation STRING, PRIMARY KEY (url)
    )
    """,
    "CREATE NODE TABLE IF NOT EXISTS Category (name STRING, PRIMARY KEY (name))",
    "CREATE NODE TABLE IF NOT EXISTS Keyword (name STRING, PRIMARY KEY (name))",
    "CREATE REL TABLE IF NOT EXISTS BELONGS_TO (FROM Link TO Category)",
    "CREATE REL TABLE IF NOT EXISTS HAS_KEYWORD (FROM Link TO Keyword)",
)

LINKS_QUERY = """
    MATCH (l:Link) OPTIONAL MATCH (l)-[:BELONGS_TO]->(c:Category)
    RETURN l.url, l.title, l.raw_content, coalesce(c.name, $fallback), l.keywords,
           l.category_explanation, l.keyword_explanation, l.raw_category,
           l.suggested_category, l.cleaned_content
    ORDER BY l.url
"""


def split_keywords(value):
    if isinstance(value, str):
        value = value.split(",")
    return list(dict.fromkeys(
        word.strip() for word in value
        if isinstance(word, str) and word.strip() and word.strip().casefold() != "none"
    ))


def metadata_record(row, url):
    category = (row.get("category") or "").strip() or UNCATEGORIZED
    content = (row.get("content") or "").strip()
    return {
        "url": url,
        "title": (row.get("title") or "").strip() or url,
        "content": content,
        "category": category,
        "keyword": ", ".join(split_keywords(row.get("keyword") or "")) or "none",
        "category_explanation": (row.get("category_explanation") or "").strip(),
        "keyword_explanation": (row.get("keyword_explanation") or "").strip(),
        "raw_category": (row.get("raw_category") or "").strip() or category,
        "suggested_category": (row.get("suggested_category") or "").strip() or category,
        "cleaned_content": (row.get("cleaned_content") or "").strip() or content[:500],
    }


class GraphStore:
    def __init__(self, data_dir, seed_file, buffer_pool_size=0):
        data_dir = Path(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        self.snapshot_path = data_dir / "links_with_metadata.csv"
        self.database = kuzu.Database(str(data_dir / "kuzu.db"), buffer_pool_size=buffer_pool_size)
        self.writer_lock = Lock()
        self.initialize(seed_file)

    @contextmanager
    def transaction(self, *, write=False):
        lock = self.writer_lock if write else nullcontext()
        with lock, kuzu.Connection(self.database) as connection:
            connection.execute("BEGIN TRANSACTION" if write else "BEGIN TRANSACTION READ ONLY")
            try:
                yield connection
            except BaseException:
                # Kùzu may already have rolled back a failed statement.
                try:
                    connection.execute("ROLLBACK")
                except RuntimeError:
                    pass
                raise
            else:
                connection.execute("COMMIT")

    def initialize(self, seed_file):
        with self.transaction(write=True) as connection:
            tables = {row[0] for row in connection.execute("CALL show_tables() RETURN name")}
            for statement in SCHEMA:
                connection.execute(statement)
            if "Link" not in tables:
                if seed_file:
                    with Path(seed_file).open(encoding="utf-8-sig", newline="") as stream:
                        for row in csv.DictReader(stream):
                            url = (row.get("url") or "").strip()
                            if (url and len((row.get("content") or "").strip()) >= 100
                                    and (row.get("category") or "").strip().casefold() != "uncategorized"
                                    and split_keywords(row.get("keyword") or "")):
                                self.insert(connection, metadata_record(row, url))
            else:
                self.repair_existing_links(connection)
            self.remove_orphans(connection)

    @staticmethod
    def link_exists(connection, url):
        return connection.execute("MATCH (l:Link {url: $url}) RETURN l.url", {"url": url}).has_next()

    @staticmethod
    def connect_category(connection, url, category):
        connection.execute(
            "MATCH (l:Link {url: $url}) MERGE (c:Category {name: $category}) MERGE (l)-[:BELONGS_TO]->(c)",
            {"url": url, "category": category},
        )

    @staticmethod
    def connect_keyword(connection, url, keyword):
        connection.execute(
            "MATCH (l:Link {url: $url}) MERGE (k:Keyword {name: $keyword}) MERGE (l)-[:HAS_KEYWORD]->(k)",
            {"url": url, "keyword": keyword},
        )

    def insert(self, connection, record):
        if self.link_exists(connection, record["url"]):
            return False
        connection.execute(
            """
            CREATE (:Link {
                url: $url, title: $title, raw_content: $content, keywords: $keyword,
                raw_category: $raw_category, suggested_category: $suggested_category,
                cleaned_content: $cleaned_content, category_explanation: $category_explanation,
                keyword_explanation: $keyword_explanation
            })
            """,
            {key: value for key, value in record.items() if key != "category"},
        )
        self.connect_category(connection, record["url"], record["category"])
        for keyword in split_keywords(record["keyword"]):
            self.connect_keyword(connection, record["url"], keyword)
        return True

    def repair_existing_links(self, connection):
        # Single-link ingestion used to create keyword relationships before the link existed.
        missing_categories = connection.execute(
            """
            MATCH (l:Link) WHERE NOT EXISTS { MATCH (l)-[:BELONGS_TO]->(:Category) }
            RETURN l.url, l.suggested_category
            """
        ).get_all()
        for url, category in missing_categories:
            self.connect_category(connection, url, (category or "").strip() or UNCATEGORIZED)
        keyword_rows = connection.execute(
            """
            MATCH (l:Link) OPTIONAL MATCH (l)-[:HAS_KEYWORD]->(k:Keyword)
            RETURN l.url, l.keywords, collect(k.name)
            """
        ).get_all()
        for url, words, connected in keyword_rows:
            attached = set(connected or [])
            for keyword in split_keywords(words or ""):
                if keyword not in attached:
                    self.connect_keyword(connection, url, keyword)

    @staticmethod
    def remove_orphans(connection):
        connection.execute(
            "MATCH (k:Keyword) WHERE NOT EXISTS { MATCH (:Link)-[:HAS_KEYWORD]->(k) } DELETE k"
        )
        connection.execute(
            "MATCH (c:Category) WHERE NOT EXISTS { MATCH (:Link)-[:BELONGS_TO]->(c) } DELETE c"
        )

    @staticmethod
    def links(connection):
        rows = connection.execute(LINKS_QUERY, {"fallback": UNCATEGORIZED})
        return [
            dict(zip(EXPORT_COLUMNS, (value or "" for value in row)))
            for row in rows
        ]

    def write_snapshot(self):
        # Serialize exports with mutations so an older snapshot cannot overwrite a newer one.
        with self.writer_lock:
            with self.transaction() as connection:
                records = self.links(connection)
            path = None
            try:
                with NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="", suffix=".csv",
                    dir=self.snapshot_path.parent, delete=False,
                ) as stream:
                    path = Path(stream.name)
                    writer = csv.DictWriter(stream, fieldnames=EXPORT_COLUMNS)
                    writer.writeheader()
                    writer.writerows(records)
                os.replace(path, self.snapshot_path)
            finally:
                if path is not None:
                    path.unlink(missing_ok=True)
