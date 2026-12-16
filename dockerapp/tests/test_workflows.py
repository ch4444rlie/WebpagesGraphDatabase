import csv
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from bs4 import BeautifulSoup

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from main import create_app, normalize_url


class WebpageGraphTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = {
            "TESTING": True,
            "DATA_DIR": self.temp.name,
            "SEED_CSV": None,
            "DB_BUFFER_POOL_SIZE": 128 * 1024 * 1024,
        }
        self.start_app()
        self.addCleanup(lambda: self.store.database.close())

    def start_app(self):
        self.app = create_app(self.config)
        self.store = self.app.extensions["graph_store"]
        self.client = self.app.test_client()

    def restart(self):
        self.store.database.close()
        self.start_app()

    def graph(self):
        response = self.client.get("/graph_data")
        self.assertEqual(response.status_code, 200)
        graph = response.get_json()
        nodes = {node["id"] for node in graph["nodes"]}
        self.assertEqual(len(nodes), len(graph["nodes"]))
        for edge in graph["edges"]:
            self.assertIn(edge["from"], nodes)
            self.assertIn(edge["to"], nodes)
        return nodes, {(edge["from"], edge["to"]) for edge in graph["edges"]}

    def upload(self, body, **fields):
        return self.client.post(
            "/upload_csv",
            data={"file": (io.BytesIO(body.encode("utf-8")), "links.CSV"), **fields},
            follow_redirects=True,
        )

    def test_new_dataset_loads_all_links_and_routes_render(self):
        self.store.database.close()
        self.config.update(
            DATA_DIR=Path(self.temp.name) / "seeded",
            SEED_CSV=APP_DIR / "links_with_metadata.csv",
        )
        self.start_app()
        nodes, edges = self.graph()
        self.assertEqual((len(nodes), len(edges)), (212, 211))
        self.assertIn("Link:https://papers.ssrn.com/sol3/papers.cfm?abstract_id=5120765", nodes)
        for path in ("/", "/index", "/instructions"):
            self.assertEqual(self.client.get(path).status_code, 200)

    def test_single_add_preserves_query_and_creates_keyword_edges(self):
        entry = "https://example.org/item?id=7&topic=a%2Bb"
        body = Mock(text="<html><title>Research <em>notes</em></title><p>" + "Content " * 30 + "</p></html>")
        with patch("main.requests.get", return_value=body) as fetch, patch("main.Client") as ollama:
            ollama.return_value.chat.side_effect = [
                {"message": {"content": "The cleaned excerpt."}},
                {"message": {"content": '{"category":"Database","keywords":["shared term","another term"]}'}},
            ]
            response = self.client.post("/add_link", data={"url": entry + "#section"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(fetch.call_args.args[0], entry)
        nodes, edges = self.graph()
        self.assertIn("Link:" + entry, nodes)
        self.assertEqual(
            {target for source, target in edges if source == "Link:" + entry},
            {"Category:Database", "Keyword:shared term", "Keyword:another term"},
        )
        self.assertEqual(
            normalize_url("example.org/%40author?redirect=https://example.net/"),
            "https://example.org/%40author?redirect=https://example.net/",
        )

    def test_failed_fetch_still_saves_url_without_keyword_placeholders(self):
        with patch("main.requests.get", side_effect=requests.ConnectionError), patch("main.Client") as ollama:
            with self.assertLogs("main", level="WARNING"):
                result = self.client.post("/add_link", data={"url": "https://example.org/failed"}, follow_redirects=True)
        ollama.assert_not_called()
        self.assertIn(b"The page could not be fetched", result.data)
        nodes, edges = self.graph()
        self.assertNotIn("Keyword:none", nodes)
        self.assertIn(("Link:https://example.org/failed", "Category:Uncategorized"), edges)

    def test_metadata_csv_imports_all_rows_and_deduplicates_interconnections(self):
        rows = [
            f"https://example.org/item?id={number},Page {number},"
            + ("legal systems,one shared term" if number == 0 else
               "A custom category,one shared term" if number == 1 else f"Other category,tag {number}")
            for number in range(7)
        ]
        with patch("main.requests.get") as fetch, patch("main.Client") as ollama:
            result = self.upload("\ufeffurl,title,category,keyword\n" + "\n".join(rows))
        fetch.assert_not_called()
        ollama.assert_not_called()
        self.assertEqual(result.status_code, 200)
        self.assertIn(b"Imported 7 links", result.data)
        nodes, _ = self.graph()
        self.assertEqual(sum(node.startswith("Link:") for node in nodes), 7)
        markup = BeautifulSoup(result.data, "html.parser")
        self.assertEqual(len(markup.select("#interconnections table tr")), 2)
        with self.store.snapshot_path.open(encoding="utf-8", newline="") as file:
            saved = list(csv.DictReader(file))
        self.assertEqual(len(saved), 7)
        self.assertEqual(saved[0]["category"], "legal systems")
        self.assertIn("A custom category", {row["category"] for row in saved})

    def test_invalid_csv_and_explicit_limits_are_reported(self):
        self.assertIn(b"must include a url column", self.upload("").data)
        body = "url,category\nhttps://example.org/a,Category\nhttps://example.org/b,Category\n"
        response = self.upload(body, batch_size="1")
        self.assertIn(b"The import limit left 1 rows unprocessed", response.data)
        self.assertIn(b"Imported 1 links", response.data)
        self.assertIn(b"positive whole number", self.upload(body, batch_size="0").data)
        response = self.upload(body)
        self.assertIn(b"Imported 1 links. Skipped 1", response.data)
        self.assertEqual(sum(node.startswith("Link:") for node in self.graph()[0]), 2)

    def test_failed_relationship_write_rolls_back_the_entire_link(self):
        with patch.object(self.store, "connect_keyword", side_effect=RuntimeError("write failed")):
            with self.assertLogs("main", level="ERROR"):
                result = self.upload("url,category,keyword\nhttps://example.org/a,A,term\n")
        self.assertIn(b"Imported 0 links", result.data)
        self.assertEqual(self.graph(), (set(), set()))

    def test_legacy_keywords_are_relinked_and_deleted_pages_stay_deleted(self):
        url = "https://example.org/legacy"
        with self.store.transaction(write=True) as connection:
            connection.execute(
                "CREATE (:Link {url: $url, keywords: 'existing keyword', suggested_category: 'Old category'})",
                {"url": url},
            )
            connection.execute("CREATE (:Keyword {name: 'unattached keyword'})")
        self.restart()
        nodes, edges = self.graph()
        self.assertNotIn("Keyword:unattached keyword", nodes)
        self.assertIn(("Link:" + url, "Keyword:existing keyword"), edges)
        self.assertIn(("Link:" + url, "Category:Old category"), edges)

        deleted = self.client.post("/delete_link", data={"url": url}, follow_redirects=True)
        self.assertIn(b"Link deleted", deleted.data)
        self.config["SEED_CSV"] = APP_DIR / "links_with_metadata.csv"
        self.restart()
        self.assertEqual(self.graph(), (set(), set()))
        with self.store.snapshot_path.open(encoding="utf-8", newline="") as file:
            self.assertEqual(list(csv.DictReader(file)), [])


if __name__ == "__main__":
    unittest.main()
