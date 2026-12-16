import csv
import io
import json
import os
import re
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup
from flask import Blueprint, Flask, current_app, flash, jsonify, redirect, render_template, request, url_for
from ollama import Client

from graph_store import GraphStore, UNCATEGORIZED, metadata_record, split_keywords


APP_DIR = Path(__file__).resolve().parent
DEFAULT_MODEL = "mistral:7b-instruct-v0.3-q4_0"
CATEGORY_NAMES = (
    "general tools", "graph technologies", "healthcare data", "ai and legal systems",
    "federated search", "organized crime analysis", "beneficial ownership",
    "financial crime technology", "corporate governance", "power and utilities",
    "environmental sustainability", "legal systems", "Social Media", "Community Platform",
    "Database", "News", "Blog", "E-commerce", "International Economics/Policy",
    "Data Analysis", "Machine Learning / AI",
)
CATEGORIES = {category.casefold(): category for category in CATEGORY_NAMES}
METADATA_COLUMNS = {"title", "content", "category", "keyword", "category_explanation", "keyword_explanation"}

web = Blueprint("web", __name__)


def create_app(config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("GRAPH_SECRET_KEY") or os.urandom(32),
        DATA_DIR=os.environ.get("GRAPH_DATA_DIR", APP_DIR / "data"),
        SEED_CSV=APP_DIR / "links_with_metadata.csv",
        DB_BUFFER_POOL_SIZE=0,
        OLLAMA_HOST=os.environ.get("OLLAMA_HOST", "http://localhost:11434"),
        OLLAMA_MODEL=os.environ.get("OLLAMA_MODEL", DEFAULT_MODEL),
    )
    if config:
        app.config.update(config)
    store = GraphStore(app.config["DATA_DIR"], app.config["SEED_CSV"], app.config["DB_BUFFER_POOL_SIZE"])
    app.extensions["graph_store"] = store
    try:
        store.write_snapshot()
    except OSError:
        app.logger.exception("Could not write the initial CSV snapshot")
    app.register_blueprint(web)
    return app


def normalize_url(value):
    value = (value or "").strip()
    if value.startswith("//"):
        value = "https:" + value
    elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", value):
        value = "https://" + value
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError as error:
        raise ValueError("Enter a valid HTTP or HTTPS URL.") from error
    if (
        parts.scheme not in ("http", "https")
        or not host
        or parts.username is not None
        or any(char.isspace() for char in parts.netloc)
    ):
        raise ValueError("Enter a valid HTTP or HTTPS URL.")
    if ":" in host:
        host = f"[{host}]"
    authority = f"{host}:{port}" if port is not None else host
    path = "" if parts.path == "/" else quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
    query = quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
    return urlunsplit((parts.scheme, authority, path, query, ""))


def fetch_page(url):
    response = requests.get(url, headers={"User-Agent": "WebpagesGraphDatabase/1.0"}, timeout=10)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    content = " ".join(
        element.get_text(" ", strip=True)
        for element in soup.find_all(["p", "h1", "h2", "h3", "h4", "h5", "h6"])
    )
    return title or url, content[:5000]


def analyze_page(url):
    try:
        title, content = fetch_page(url)
    except requests.RequestException:
        current_app.logger.warning("Webpage fetch failed", exc_info=True)
        return metadata_record({}, url), "The page could not be fetched. Its URL was saved for reference."

    record = metadata_record({"title": title, "content": content}, url)
    try:
        client = Client(host=current_app.config["OLLAMA_HOST"], timeout=20)
        model = current_app.config["OLLAMA_MODEL"]
        if len(content) >= 100:
            response = client.chat(model=model, messages=[{
                "role": "user",
                "content": "Extract the main content of this webpage in 500 characters or fewer:\n" + content[:2000],
            }])
            cleaned = response["message"]["content"].strip()[:500]
            record["cleaned_content"] = cleaned or record["cleaned_content"]

        response = client.chat(model=model, format="json", messages=[{
            "role": "user",
            "content": (
                "Return a JSON object with a category string and a keywords array of up to three short strings. "
                f"Choose the category from: {', '.join(CATEGORY_NAMES)}.\n"
                f"Webpage title: {title}\nContent: {record['cleaned_content']}"
            ),
        }])
        metadata = json.loads(response["message"]["content"])
        if not isinstance(metadata, dict):
            raise ValueError("Ollama metadata was not a JSON object")
        category = metadata.get("category")
        keywords = metadata.get("keywords")
        if not isinstance(category, str) or not isinstance(keywords, (str, list)):
            raise ValueError("Ollama metadata did not contain a category and keywords")
        suggested = category.strip() or UNCATEGORIZED
        record.update(
            category=CATEGORIES.get(suggested.casefold(), UNCATEGORIZED),
            raw_category=suggested,
            suggested_category=suggested,
            keyword=", ".join(split_keywords(keywords)[:3]) or "none",
            category_explanation="Generated by Ollama",
            keyword_explanation="Generated by Ollama",
        )
        return record, None
    except Exception:
        current_app.logger.warning("Ollama analysis failed", exc_info=True)
        return record, "Ollama could not analyze the page. It was saved as Uncategorized."


def save_snapshot(store):
    try:
        store.write_snapshot()
    except OSError:
        current_app.logger.exception("Could not write the CSV snapshot")
        flash("The database was updated, but the CSV snapshot could not be written.")


def store_link(store, url, row=None):
    with store.transaction() as connection:
        if store.link_exists(connection, url):
            return False, None
    record, warning = analyze_page(url) if row is None else (metadata_record(row, url), None)
    with store.transaction(write=True) as connection:
        inserted = store.insert(connection, record)
    return inserted, warning if inserted else None


@web.get("/")
@web.get("/index")
def index():
    store = current_app.extensions["graph_store"]
    with store.transaction() as connection:
        links = [
            {**record, "raw_content": record["content"] or "No content available", "keywords": record["keyword"] or "none"}
            for record in store.links(connection)
        ]
        pairs = connection.execute("""
            MATCH (l1:Link)-[:HAS_KEYWORD]->(k:Keyword)<-[:HAS_KEYWORD]-(l2:Link),
                  (l1)-[:BELONGS_TO]->(c1:Category), (l2)-[:BELONGS_TO]->(c2:Category)
            WHERE l1.url < l2.url AND c1.name <> c2.name
            RETURN l1.url, l2.url, k.name, c1.name, c2.name
            ORDER BY k.name, l1.url, l2.url
        """)
        interconnections = [
            dict(zip(("link1", "link2", "keyword", "category1", "category2"), row))
            for row in pairs
        ]
    return render_template("index.html", links=links, interconnections=interconnections)


@web.post("/add_link")
def add_link():
    store = current_app.extensions["graph_store"]
    try:
        url = normalize_url(request.form.get("url"))
        added, warning = store_link(store, url)
    except ValueError as error:
        flash(str(error))
    except RuntimeError:
        current_app.logger.exception("Failed to add a link")
        flash("The link could not be added to the database.")
    else:
        if added:
            save_snapshot(store)
            flash(warning or "Link added.")
        else:
            flash("This link is already in the graph.")
    return redirect(url_for("web.index"))


@web.post("/upload_csv")
def upload_csv():
    file = request.files.get("file")
    if file is None or not (file.filename or "").lower().endswith(".csv"):
        flash("Choose a CSV file to upload.")
        return redirect(url_for("web.index"))

    try:
        raw_limit = request.form.get("batch_size", "").strip()
        limit = int(raw_limit) if raw_limit else None
        if limit is not None and limit < 1:
            raise ValueError("The import limit must be a positive whole number.")
    except ValueError:
        flash("The import limit must be a positive whole number.")
        return redirect(url_for("web.index"))

    try:
        stream = io.StringIO(file.read().decode("utf-8-sig"), newline="")
        reader = csv.DictReader(stream, strict=True)
        if not reader.fieldnames or "url" not in reader.fieldnames:
            flash("The CSV must include a url column.")
            return redirect(url_for("web.index"))
        use_metadata = bool(METADATA_COLUMNS.intersection(reader.fieldnames))
        rows = list(reader)
    except (UnicodeDecodeError, csv.Error):
        flash("The file could not be read as a UTF-8 CSV.")
        return redirect(url_for("web.index"))

    store = current_app.extensions["graph_store"]
    added = skipped = with_warnings = remaining = 0
    for index, row in enumerate(rows):
        if limit is not None and added >= limit:
            remaining = len(rows) - index
            break
        try:
            url = normalize_url(row.get("url"))
        except ValueError:
            skipped += 1
            continue
        try:
            inserted, warning = store_link(store, url, row if use_metadata else None)
        except RuntimeError:
            current_app.logger.exception("Failed to import a CSV row")
            skipped += 1
            continue
        added += int(inserted)
        skipped += int(not inserted)
        with_warnings += int(bool(warning))

    if added:
        save_snapshot(store)
    flash(f"Imported {added} links. Skipped {skipped} duplicate, invalid, or failed rows.")
    if remaining:
        flash(f"The import limit left {remaining} rows unprocessed. Remove the limit to import the rest.")
    if with_warnings:
        flash(f"{with_warnings} saved links could not be fetched or analyzed completely.")
    return redirect(url_for("web.index"))


@web.get("/graph_data")
def graph_data():
    store = current_app.extensions["graph_store"]
    try:
        with store.transaction() as connection:
            nodes = []
            for group, query in (
                ("Link", "MATCH (l:Link) RETURN l.url, coalesce(l.title, l.url)"),
                ("Category", "MATCH (c:Category) RETURN c.name AS key, c.name AS label"),
                ("Keyword", "MATCH (k:Keyword) RETURN k.name AS key, k.name AS label"),
            ):
                nodes.extend(
                    {"id": f"{group}:{key}", "label": label or key, "group": group}
                    for key, label in connection.execute(query)
                )
            edges = []
            for group, query in (
                ("Category", "MATCH (l:Link)-[:BELONGS_TO]->(c:Category) RETURN l.url, c.name"),
                ("Keyword", "MATCH (l:Link)-[:HAS_KEYWORD]->(k:Keyword) RETURN l.url, k.name"),
            ):
                edges.extend(
                    {"from": f"Link:{url}", "to": f"{group}:{name}"}
                    for url, name in connection.execute(query)
                )
        return jsonify(nodes=nodes, edges=edges)
    except RuntimeError:
        current_app.logger.exception("Could not read the graph")
        return jsonify(error="The graph could not be loaded."), 500


@web.post("/delete_link")
def delete_link():
    store = current_app.extensions["graph_store"]
    url = request.form.get("url", "")
    try:
        with store.transaction(write=True) as connection:
            if not store.link_exists(connection, url):
                flash("This link is no longer in the graph.")
                return redirect(url_for("web.index"))
            connection.execute("MATCH (l:Link {url: $url}) DETACH DELETE l", {"url": url})
            store.remove_orphans(connection)
    except RuntimeError:
        current_app.logger.exception("Failed to delete a link")
        flash("The link could not be deleted from the database.")
    else:
        save_snapshot(store)
        flash("Link deleted.")
    return redirect(url_for("web.index"))


@web.get("/instructions")
def instructions():
    return render_template("instructions.html")


if __name__ == "__main__":
    create_app().run(host=os.environ.get("GRAPH_HOST", "127.0.0.1"), port=5000)
