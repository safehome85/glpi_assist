# GLPI AI Assistant v2 — ядро ассистента
FROM python:3.11-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY data ./data
COPY eval ./eval

RUN pip install --no-cache-dir '.'

EXPOSE 8777

# .env и data/ монтируются томом/секретами при запуске
CMD ["python", "-m", "uvicorn", "assist.main:app", "--host", "0.0.0.0", "--port", "8777"]
