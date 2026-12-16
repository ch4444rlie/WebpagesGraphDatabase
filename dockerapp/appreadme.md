# Run the Flask app

The Flask app stores webpage metadata and relationships in Kùzu. It renders the interactive graph with vis-network. The notebook uses yFiles.

## Docker

From the repository root, build and run the app:

```sh
docker build -t webpage-graph ./dockerapp
docker run --rm -p 127.0.0.1:5000:5000 -v webpage-graph-data:/app/db webpage-graph
```

Open [the local app](http://127.0.0.1:5000/). The named volume keeps `kuzu.db` and the `links_with_metadata.csv` snapshot across container restarts.

## Python

With Python 3.12, install the app dependencies and start Flask from the repository root:

```sh
python -m pip install -r dockerapp/requirements.txt
python dockerapp/app/main.py
```

The default data directory for a local run is `dockerapp/app/data/`. Set `GRAPH_DATA_DIR` to use a different directory or an existing Kùzu database directory. A new database loads the bundled webpage dataset. The app retains existing records when restarting.

## Page analysis and CSV import

To analyze new pages, run Ollama and pull the configured model:

```sh
ollama pull mistral:7b-instruct-v0.3-q4_0
```

Set `OLLAMA_HOST` or `OLLAMA_MODEL` to use a different endpoint or model. The local app defaults to `http://localhost:11434` and the Docker image defaults to `http://host.docker.internal:11434`. With the default Docker Desktop setup, Ollama runs on the host.

A CSV with only a `url` column fetches and analyzes pages. A CSV with metadata columns imports the supplied metadata directly. The app saves a URL as Uncategorized if it cannot fetch or analyze the page. An empty import limit processes the whole file.

## Tests

```sh
python -m unittest discover -s dockerapp/tests
```
