# Eval-Hub Server Setup Guide

## Prerequisites

- **macOS** (tested on Darwin 24.6.0, ARM64)
- **Homebrew** (for installing Go)
- **Make** (pre-installed on macOS)
- **Git** (for cloning the repository)

## Step 1: Clone the Repository

```bash
git clone https://github.com/eval-hub/eval-hub.git
cd eval-hub
```

## Step 2: Install Go

Go 1.25+ is required. Install via Homebrew:

```bash
brew install go
```

Verify the installation:

```bash
go version
# Expected output: go version go1.26.1 darwin/arm64 (or similar)
```

## Step 3: Install Dependencies

Download and tidy all Go module dependencies:

```bash
make install-deps
```

## Step 4: Build the Binaries

Build the service and supporting binaries into the `bin/` directory:

```bash
make build
```

This produces three binaries:

| Binary | Purpose |
|---|---|
| `bin/eval-hub` | Main API service |
| `bin/eval-runtime-init` | Init container for Kubernetes job pods |
| `bin/eval-runtime-sidecar` | Sidecar for job pods (proxy, readiness, termination log) |

## Step 5: Disable Authentication (Local Development)

By default, authentication is enabled and requires Kubernetes-based authorization with `X-Tenant` headers. For local development, disable it by editing `config/config.yaml`:

```yaml
# Change this line:
disable_auth: false
# To:
disable_auth: true
```

Without this, all API endpoints (except `/api/v1/health`) will return `401 Unauthorized`.

## Step 6: Start the Server

The server has two runtime modes:

| Mode | Flag | What it does |
|---|---|---|
| **Kubernetes** (default) | none | Creates K8s Jobs with adapter + sidecar containers |
| **Local** | `-local` | Spawns subprocesses to run adapters — no cluster needed |

For local development, start in local mode:

```bash
./bin/eval-hub -local
```

The server starts on `http://localhost:8080` by default.

To use a custom port:

```bash
PORT=3000 ./bin/eval-hub -local
```

To stop the server:

```bash
pkill -f './bin/eval-hub'
# or
make stop-service
```

## Step 7: Verify the Server is Running

```bash
curl http://localhost:8080/api/v1/health
```

Expected response:

```json
{
  "status": "healthy",
  "timestamp": "2026-03-31T15:01:45.291029Z",
  "build": "0.3.0",
  "build_date": "2026-03-31T15:58:11+0100"
}
```

## Step 8: Query Available Providers

```bash
curl http://localhost:8080/api/v1/evaluations/providers
```

Six providers are loaded:

| Provider | Description |
|---|---|
| `lm_evaluation_harness` | Comprehensive evaluation framework for language models with 167 benchmarks |
| `lighteval` | Lightweight evaluation framework for language models (Hugging Face) |
| `guidellm` | Performance benchmarking framework for LLM inference |
| `garak` | LLM vulnerability scanner for security and safety evaluation (NVIDIA) |
| `ragas` | RAG pipeline evaluation framework (faithfulness, relevancy, context quality) |
| `mteb` | Massive Text Embedding Benchmark across 8 task types |

The first 3 come with the repo by default. The last 3 (`garak`, `ragas`, `mteb`) were added by creating YAML config files in `config/providers/`.

> **Note:** The `garak`, `ragas`, and `mteb` provider configs were manually created based on each framework's official documentation and the existing provider YAML format. The container images referenced (`quay.io/evalhub/community-garak`, `community-ragas`, `community-mteb`) are placeholders following the naming convention of the existing `community-guidellm` image — they may not exist on quay.io yet. These providers will appear in the API and list their benchmarks/metrics correctly, but actual evaluation jobs will not run until real container images are built and published for each framework.

## Step 9: Install the EvalHub Client SDK

The client SDK lets you interact with the EvalHub server from Python — submit jobs, list providers, poll results.

```bash
pip install eval-hub-sdk[client]
```

Verify the installation:

```python
python3 -c "from evalhub import SyncEvalHubClient; print('SDK installed')"
```

### Quick test — list providers from Python

```python
from evalhub import SyncEvalHubClient

with SyncEvalHubClient(base_url="http://localhost:8080") as client:
    providers = client.providers.list()
    for p in providers.items:
        print(f"  {p.resource.id}: {p.name}")
```

## Server Configuration (Defaults)

| Setting | Default Value |
|---|---|
| Host | `127.0.0.1` |
| Port | `8080` |
| Database | SQLite in-memory |
| Authentication | Enabled by default (disable for local dev) |
| Prometheus Metrics | Enabled at `/metrics` |
| API Docs | Available at `/docs` |
| MLflow | Disabled (no tracking URI set) |

## Loaded Providers

The server loads the following evaluation providers from `config/`:

- `guidellm`
- `lighteval`
- `lm_evaluation_harness`

## Loaded Collections

- `leaderboard-v2`

## API Endpoints

### General

| Endpoint | Description |
|---|---|
| `GET /api/v1/health` | Health check |
| `GET /docs` | Interactive API documentation (Swagger UI) |
| `GET /openapi.yaml` | OpenAPI specification |
| `GET /metrics` | Prometheus metrics |

### Providers

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/v1/evaluations/providers` | List all providers |
| `POST` | `/api/v1/evaluations/providers` | Register a new provider |
| `GET` | `/api/v1/evaluations/providers/{id}` | Get a specific provider |
| `PUT` | `/api/v1/evaluations/providers/{id}` | Update a provider |
| `PATCH` | `/api/v1/evaluations/providers/{id}` | Patch a provider |
| `DELETE` | `/api/v1/evaluations/providers/{id}` | Delete a provider |

### Evaluation Jobs

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/v1/evaluations/jobs` | List evaluation jobs |
| `POST` | `/api/v1/evaluations/jobs` | Create an evaluation job |
| `GET` | `/api/v1/evaluations/jobs/{job_id}` | Get a specific job |
| `POST` | `/api/v1/evaluations/jobs/{job_id}/events` | Post job events |

### Collections

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/v1/evaluations/collections` | List collections |
| `GET` | `/api/v1/evaluations/collections/{collection_id}` | Get a specific collection |

## Optional: PostgreSQL Setup

For persistent storage instead of in-memory SQLite, set up PostgreSQL:

```bash
cd tests/postgres
make install-postgres
make start-postgres
make create-database
make create-user
make grant-permissions
```

Then set the `DB_URL` environment variable:

```bash
DB_URL="postgres://eval_hub:password@localhost:5432/eval_hub" ./bin/eval-hub
```

## Agent Evaluation with RAGAS via EvalHub SDK

An end-to-end evaluation script exists at:

```
agentic-starter-kits-v2/agents/demo/langgraph_demo/src/react_agent/evaluate_agent_with_ragas.py
```

### How it works

1. Builds the LangGraph ReAct agent (uses `search_knowledge_base`, `calculator`, `search_price`, `search_reviews`, `current_time` tools)
2. Runs the agent against predefined test scenarios and captures full conversation traces
3. Converts traces into RAGAS evaluation samples (with expected tool calls, goals, and topics)
4. Submits evaluation jobs to EvalHub via the `evalhub.client` SDK
5. Waits for results and prints scores

### Running it

```bash
# 1. Make sure EvalHub server is running with RAGAS provider loaded
cd eval-hub && ./bin/eval-hub

# 2. Set environment variables
export BASE_URL="http://localhost:11434/v1"
export MODEL_ID="qwen2.5:1.5b"
export API_KEY="not-needed"
export EVALHUB_URL="http://localhost:8080"

# 3. Run the evaluation
cd agentic-starter-kits-v2/agents/demo/langgraph_demo
python -m react_agent.evaluate_agent_with_ragas
```

### RAGAS agent metrics evaluated

| Metric | What it measures |
|---|---|
| `tool_call_accuracy` | Did the agent call the right tools with the right arguments? |
| `agent_goal_accuracy_with_reference` | Did the agent achieve the user's goal? |
| `topic_adherence` | Did the agent stay within its expected domain? |

## Known Issues & Fixes

### Swagger UI fails to load API spec (`/docs`)

**Symptom:** Opening `http://localhost:8080/docs` shows "Failed to load API definition — Fetch error: Not Found /docs/openapi.yaml"

**Root cause:** In `internal/eval_hub/handlers/openapi.go`, the `HandleDocs` function used `r.URI()` (which returns `/docs`) as the base URL for the spec path, producing `/docs/openapi.yaml` instead of `/openapi.yaml`.

**Fix:** Hardcode the spec URL to `/openapi.yaml` in the Swagger UI template:

```go
// Before (broken):
url: "` + baseURL + `/openapi.yaml",

// After (fixed):
url: "/openapi.yaml",
```

Also removed the unused `baseURL` variable. Requires `make build` and server restart to take effect.

## References

- [Eval-Hub GitHub Repository](https://github.com/eval-hub/eval-hub)
- [Eval-Hub Installation Docs](https://eval-hub.github.io/getting-started/installation/)
- [Eval-Hub SDK](https://github.com/eval-hub/eval-hub-sdk)
- [RAGAS Agent Metrics](https://docs.ragas.io/en/stable/concepts/metrics/available_metrics/agents/)
