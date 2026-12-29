# GLPI AI Assistant (`glpi-assist`)

**Production-ready AI copilot for 1st-line IT support teams using GLPI 11.**

`glpi-assist` runs as an isolated FastAPI backend paired with a lightweight, one-time GLPI 11 bridge plugin (`skillassist`). It delivers read-only, human-in-the-loop category classification, knowledge-base–grounded solution drafts, triage prioritization, and burst/stale-ticket monitoring—without granting write access to GLPI or requiring plugin reinstalls when business logic changes.

![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.110%2B-009688?logo=fastapi&logoColor=white)
![GLPI](https://img.shields.io/badge/GLPI-11-2D3748)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![Tests](https://img.shields.io/badge/Tests-40%20pytest%20modules-4CAF50)
![Safety](https://img.shields.io/badge/GLPI%20Access-Read--Only%20(GET)-success)

---

## Key Features

- **Human-in-the-loop category hints** — Classifies incoming tickets against your live GLPI taxonomy using hybrid retrieval (`PoolIndex`), few-shot examples from verified corrections, optional ensemble voting, and an uncertainty/choice mode (top-*N* candidates instead of low-confidence guesses).
- **Grounded solution drafting & KB search** — Combines GLPI knowledge base entries, an optional local KB index, semantic embeddings (e.g., `bge-m3` via Ollama), and solved-ticket RAG with entity extraction, ticket completeness checks, KB gap tracking, and a hallucination guard.
- **Triage & anomaly detection** — Evaluates ticket priority/routing with deterministic mass-outage burst detection (comparing spikes against a 4-week rolling baseline), a P1 guardrail, stale-ticket reports, and premature-closure violation checks.
- **Thin GLPI 11 bridge plugin** — Install `glpi-plugin/skillassist` once on GLPI; the UI and assistant logic are served dynamically from this backend (`/bridge.js`, `/bridge-manifest.json`), so updates deploy via container rebuild alone.
- **Multimodal support** — Optional Vision processing for ticket attachments with automatic image compression and caching.
- **Operational resilience** — Background polling with exponential backoff, per-ticket retry caps, interactive LLM timeouts, gateway-error circuit breaking, SQLite-backed state, and separate dev/prod isolation.

---

## Architecture

```mermaid
flowchart LR
    Agent["Support Specialist<br/>GLPI 11 UI"] --> Plugin["skillassist Plugin<br/>PHP proxy and boot loader"]
    Plugin -->|"GET / POST + Token"| API["glpi-assist Backend<br/>FastAPI :8777 / :8778"]
    API -->|"GET only, read-only"| GLPI["GLPI 11 REST API"]
    API --> Store["SQLite State<br/>cache, corrections, events"]
    API --> LLM["OpenAI-compatible<br/>LLM Gateway"]
    API -.->|"Optional"| Embed["Embedding Server<br/>e.g. Ollama bge-m3"]
    API -.->|"Optional"| RAG["External RAG /<br/>Local KB Index"]
```

### Core Design Principles

1. **Strictly read-only GLPI client** — `src/assist/glpi_client.py` performs `GET` requests only; it contains no write methods.
2. **Human-in-the-loop by default** — Clicking **Apply** fills the category selector in the browser only; a human specialist always reviews and saves the ticket.
3. **Closed feedback loop** — Specialist selections, overrides, and final resolved categories feed back into the verified corrections pool and reconciliation metrics (`top-1` / `top-3` accuracy and *high-confidence error rate*).
4. **Evidence-driven changes** — Model, prompt, and retrieval updates are evaluated via offline replay/eval scripts (`eval/`) rather than intuition.

---

## Repository Structure

```text
.
├── src/assist/
│   ├── main.py                      # FastAPI app factory, health endpoint, background workers
│   ├── settings.py                  # Environment-based configuration
│   ├── glpi_client.py               # Read-only GLPI 11 REST client
│   ├── llm_client.py                # OpenAI-compatible LLM client (timeouts, retries, Vision)
│   ├── storage.py                   # SQLite schema and persistence layer
│   ├── security.py                  # Bearer token & trusted-IP verification
│   ├── bridge/                      # Dynamic bridge JS & manifest endpoints
│   └── features/
│       ├── categories/              # Taxonomy, few-shot PoolIndex, ensemble, KB/RAG, guard
│       └── triage/                  # Priority/routing triage, burst detection, stale/violations
├── glpi-plugin/skillassist/         # Native GLPI 11 PHP bridge plugin (one-time install)
├── deploy/                          # Dockerfile, docker-compose.yml, packaging & env helpers
├── eval/                            # Offline evaluation, calibration, and replay scripts
├── scripts/                         # Utility & operational scripts
├── tests/                           # 40 pytest modules + JS bridge verification script
├── ARCHITECTURE.md                  # Detailed design rationale
└── pyproject.toml                   # Package metadata and dependencies
```

---

## Quick Start

### Local Development (Python)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'

# Optional: install pinned production dependencies
# pip install -r requirements-lock.txt && pip install -e '.[dev]'

# Configure required environment variables (see Configuration below)
uvicorn assist.main:app --host 0.0.0.0 --port 8777
```

Verify the service:

```bash
curl -s http://127.0.0.1:8777/health
```

### Docker Compose Deployment

The stack is designed to run isolated dev and production containers from `deploy/docker-compose.yml` (source code is baked into the image):

```bash
cd deploy
docker compose up -d --build assist       # dev / staging (port 8777)
# docker compose up -d --build assist-prod # production (port 8778)
```

Each environment maintains its own SQLite database, corrections pool, taxonomy cache, and log directory while sharing canonical rules and LLM gateway access.

---

## Configuration

All configuration is supplied via environment variables (`.env` / `.env-prod`, excluded from Git).

| Variable | Description |
| --- | --- |
| `GLPI_URL` | Base URL of the GLPI 11 instance (e.g., `https://glpi.example.com`) |
| `GLPI_APP_TOKEN` | GLPI REST API application token |
| `GLPI_USER_TOKEN` | GLPI API user token (or use `GLPI_LOGIN` / `GLPI_PASSWORD`) |
| `ASSISTANT_TOKEN` | Shared token protecting API endpoints called by the bridge plugin |
| `ASSIST_TRUSTED_IPS` | Optional allowlist of trusted client/proxy IP addresses |
| `ASSIST_HOST` | Bind host for the backend service |
| `ASSISTANT_GROUP_FILTER` | Optional GLPI group filter for ticket polling |
| `CATEGORY_LLM_BASE_URL` | OpenAI-compatible LLM gateway base URL |
| `CATEGORY_LLM_API_KEY` | API key for the LLM gateway (falls back to `DEEPSEEK_API_KEY`) |
| `CATEGORY_LLM_MODEL` | Primary model identifier |
| `CATEGORY_ENSEMBLE_MODEL` | Optional secondary model for ensemble mode |
| `CATEGORY_ENSEMBLE_RULE` | Ensemble aggregation rule |
| `ASSIST_LOCAL_KB_PATH` | Optional path to local knowledge base index JSON |
| `ASSIST_LOCAL_KB_MODE` | Local KB mode (`off`, shadow, or active) |
| `ASSIST_LOCAL_KB_EMBED_CACHE` | Optional cache path for local KB embeddings |
| `ASSIST_EMBED_URL` | Optional Ollama/embedding endpoint URL |
| `ASSIST_EMBED_MODEL` | Embedding model name (default: `bge-m3:latest`) |
| `SETRETAIL_RAG_URL` | Optional external RAG service URL |
| `TRIAGE_HOLIDAYS` | Optional holiday calendar configuration for triage/stale windows |

---

## API Overview

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Service health check |
| `GET` | `/bridge.js` | Dynamic frontend bridge script loaded by GLPI |
| `GET` | `/bridge-manifest.json` | Bridge asset metadata and version manifest |
| `POST` | `/categories/suggest` | Predict category (or top-*N* choices) for a ticket |
| `GET` | `/categories/cached/{ticket_id}` | Fetch cached category prediction |
| `POST` | `/categories/predict-text` | Run stateless category prediction on raw text |
| `POST` | `/categories/solve` | Generate grounded solution draft for a ticket |
| `GET` | `/categories/solve-cached/{ticket_id}` | Fetch cached solution draft |
| `GET` | `/categories/kb-search` | Search local/indexed knowledge base |
| `GET` | `/categories/completeness/{ticket_id}` | Assess ticket completeness and missing details |
| `POST` | `/categories/solved-rag/refresh` | Refresh solved-ticket RAG index |
| `GET` | `/categories/kb-gaps` | Retrieve detected knowledge-base coverage gaps |
| `GET` | `/categories/queue` | List uncategorized / review queue tickets |
| `GET` | `/categories/queue_page` | Paginated queue view |
| `POST` | `/feedback` | Record specialist feedback and corrections |
| `POST` | `/events` | Ingest UI telemetry events (`shown`, `choice`, etc.) |
| `GET` | `/stats` | Accuracy, coverage, and operational metrics |
| `GET` | `/triage/{ticket_id}` | Get triage assessment for a ticket |
| `GET` | `/triage/batch` | Batch triage retrieval |
| `POST` | `/triage/feedback` | Record triage feedback |
| `POST` | `/triage/stale-report` | Generate stale-ticket summary |
| `GET` | `/admin/status` | Runtime status and diagnostics |
| `POST` | `/admin/digest` | Generate periodic performance digest |
| `POST` | `/admin/kb-proposals` | Generate KB curation proposals |
| `GET` | `/admin/plugin-info` | Bridge plugin metadata |
| `GET` | `/admin/plugin-download` | Download packaged GLPI plugin archive |

---

## Testing

Run the full Python test suite (40 modules under `tests/`) and the bridge JS verification script:

```bash
# Python tests (local venv)
pytest tests -q

# Or inside Docker without installing dev deps on the host
docker run --rm -v "$PWD:/w:ro" deploy-assist-prod sh -c \
  'pip install -q pytest httpx pillow >/dev/null 2>&1 && cp -r /w /tmp/w && cd /tmp/w && \
   PYTHONPATH=src python -m pytest tests -q -p no:cacheprovider'

# JS bridge test suite
node tests/js/bridge-match-test.js
```

---

## Security

- **Secrets management** — Never commit `.env`, `.env-*`, `auth.ini`, certificates, private keys, or runtime SQLite databases. These patterns are excluded via `.gitignore`.
- **Least privilege** — The GLPI integration is read-only (`GET` only) and never modifies tickets, categories, or statuses.
- **Public-repo hygiene** — All domains, IP addresses, paths, and identifiers in this repository use sanitized placeholders (RFC 2606 / RFC 5737).

---

## Documentation

- [ARCHITECTURE.md](ARCHITECTURE.md) — System design, data flows, and trade-offs
- [glpi-plugin/skillassist/README.md](glpi-plugin/skillassist/README.md) — Plugin overview
- [glpi-plugin/skillassist/INSTALL.md](glpi-plugin/skillassist/INSTALL.md) — GLPI 11 installation guide

> **Note:** Several historical planning and evaluation documents in `docs/` are preserved in their original language (Russian) as project engineering records.

---

## License

The bundled GLPI bridge plugin includes its license in [glpi-plugin/skillassist/LICENSE](glpi-plugin/skillassist/LICENSE).
