FROM python:3.12-slim

WORKDIR /app

ENV GRAPH_DATA_DIR=/app/db \
    GRAPH_HOST=0.0.0.0 \
    OLLAMA_HOST=http://host.docker.internal:11434

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/main.py app/graph_store.py app/links_with_metadata.csv ./
COPY app/templates/ ./templates/
COPY app/static/ ./static/

EXPOSE 5000
CMD ["python", "main.py"]
