# RAGAS Adapter for EvalHub

This guide documents how RAGAS is integrated into EvalHub — covering the architecture, the adapter script, the provider configuration, and how everything connects end-to-end.

## Table of Contents

- [Architecture Overview](#architecture-overview)
- [How It All Fits Together](#how-it-all-fits-together)
- [Provider Configuration](#provider-configuration)
- [Adapter Script Deep Dive](#adapter-script-deep-dive)
- [Agent Sample Data Format](#agent-sample-data-format)
- [RAG Dataset Format](#rag-dataset-format)
- [RAGAS Agent Metrics Explained](#ragas-agent-metrics-explained)
- [Setting Up Locally](#setting-up-locally)
- [Available Benchmarks](#available-benchmarks)
- [References](#references)

---

## Architecture Overview

EvalHub is a Go REST API server that orchestrates evaluation jobs. It doesn't run evaluations itself — it delegates to **provider adapters** (like RAGAS, LightEval, GuideLLM). Each provider needs two things:

1. **A provider YAML config** — tells EvalHub what benchmarks exist and how to run the adapter
2. **An adapter script/container** — the actual code that runs the evaluation and reports results back

### File Structure

```
eval-hub/
├── config/providers/
│   └── ragas.yaml                  # Provider config: benchmarks, metrics, runtime command
└── containers/ragas/
    ├── ragas_adapter.py            # Adapter script: reads job spec, runs RAGAS, reports results
    └── Dockerfile                  # Container image for K8s mode
```

---

## How It All Fits Together

When you submit a job (via the SDK or REST API), here's what happens step by step:

```
┌──────────────┐        ┌──────────────────┐        ┌──────────────────┐
│   Notebook   │        │  EvalHub Server   │        │  RAGAS Adapter   │
│   (SDK)      │        │  (Go, port 8080)  │        │  (Python script) │
└──────┬───────┘        └────────┬─────────┘        └────────┬─────────┘
       │                         │                            │
  1.   │── POST /jobs ──────────>│                            │
       │                         │                            │
  2.   │                         │── writes job.json to       │
       │                         │   /tmp/evalhub-jobs/       │
       │                         │   <job_id>/0/ragas/        │
       │                         │   <benchmark_id>/meta/     │
       │                         │   job.json                 │
       │                         │                            │
  3.   │                         │── sets env var:            │
       │                         │   EVALHUB_JOB_SPEC_PATH    │
       │                         │                            │
  4.   │                         │── spawns subprocess ──────>│
       │                         │   sh -c "python            │
       │                         │   ragas_adapter.py"        │
       │                         │                            │
  5.   │                         │                       reads job.json
       │                         │                       (benchmark_id,
       │                         │                        samples, model)
       │                         │                            │
  6.   │                         │<── POST /jobs/{id}/events ─│
       │                         │    status: "running"       │
       │                         │                            │
  7.   │                         │                       runs RAGAS metric
       │                         │                       (e.g. ToolCallAccuracy)
       │                         │                       scores each sample
       │                         │                            │
  8.   │                         │<── POST /jobs/{id}/events ─│
       │                         │    status: "completed"     │
       │                         │    metrics: {score: 0.8}   │
       │                         │                            │
  9.   │── GET /jobs/{id} ──────>│                            │
       │<── {status: completed,  │                            │
       │     results: {...}}     │                            │
```

### Key details:

- **Step 2-3**: The EvalHub local runtime writes a `job.json` file containing everything the adapter needs (benchmark ID, model config, parameters with agent samples), then sets the `EVALHUB_JOB_SPEC_PATH` environment variable pointing to that file.

- **Step 4**: The server reads `runtime.local.command` from the provider YAML config and runs it via `sh -c`. The command must be a full path to the Python interpreter and script.

- **Step 6 & 8**: The adapter reports status back to EvalHub by POSTing to the events endpoint. The `callback_url` (set from `SERVICE_URL` env var on the server) tells the adapter where EvalHub is listening.

- **Event format**: The `id` field in the event body must be the **benchmark ID** (e.g., `"tool_call_accuracy"`), not the job UUID. EvalHub validates this against the job's benchmark list.

### Two Runtime Modes

| Mode | How adapter runs | When to use |
|---|---|---|
| **Local** (`-local` flag) | Server spawns a subprocess on the same machine | Development and testing |
| **Kubernetes** (default) | Server creates a K8s Job with adapter + sidecar containers | Production |

In K8s mode, the adapter runs inside a container and communicates through a sidecar proxy. In local mode, it runs as a direct subprocess and POSTs results straight to the server.

---

## Provider Configuration

The file `config/providers/ragas.yaml` tells EvalHub:

1. **Who is this provider?** — ID, name, description
2. **How to run it?** — Container image (K8s) or command (local)
3. **What benchmarks does it offer?** — List of benchmark IDs with categories, metrics, and tags

### Runtime section

```yaml
id: ragas
name: RAGAS
description: Evaluation framework for RAG pipelines and agentic workflows

runtime:
  # K8s mode: which container image to use
  k8s:
    image: quay.io/evalhub/community-ragas:latest
    entrypoint: ["python", "main.py"]
    cpu_request: 500m
    memory_request: 1Gi

  # Local mode: what command to run as a subprocess
  local:
    command: "/path/to/python /path/to/ragas_adapter.py"
```

The `runtime.local.command` is the critical field for local development. It must:
- Use the **full path** to the Python interpreter (in the conda env with RAGAS installed)
- Use the **full path** to the adapter script
- Be a single string (executed via `sh -c`)

### Benchmark entries

Each benchmark declares what metric it provides:

```yaml
benchmarks:
  - id: tool_call_accuracy          # unique ID used in job submissions
    name: Tool Call Accuracy         # human-readable name
    description: Measures how accurately an agent invokes tools
    category: agent                  # grouping: agent, generation, retrieval, etc.
    metrics:
      - tool_call_accuracy           # metric keys returned in results
    tags:
      - agent
      - tool_use
      - ragas
```

The `id` is what you pass in `BenchmarkConfig(id="tool_call_accuracy")` when submitting a job.

---

## Adapter Script Deep Dive

The adapter (`containers/ragas/ragas_adapter.py`) is a **lightweight standalone Python script** — it uses only `json`, `requests`, and `ragas`. It does **not** use the EvalHub SDK's `FrameworkAdapter` base class.

### Lightweight Script vs. FrameworkAdapter

The EvalHub SDK provides a formal adapter pattern via `evalhub.adapter.FrameworkAdapter`. We chose **not** to use it and instead wrote a standalone script. Here's why, and what the difference looks like.

#### What is `FrameworkAdapter`?

`FrameworkAdapter` is a base class from the `evalhub-sdk[adapter]` package. It provides a structured way to build provider adapters with built-in:

- **Job spec loading** — `JobSpec.from_file()` parses `job.json` into a typed Python object
- **Status reporting** — `DefaultCallbacks` handles POSTing status events to the sidecar/server
- **Result formatting** — `JobResults` and `EvaluationResult` give structured return types
- **Progress tracking** — `JobStatusUpdate` supports phases (`INITIALIZING`, `RUNNING_EVALUATION`) and progress percentages (0–100%)
- **Lifecycle management** — the base class handles setup, teardown, and error reporting

##### SDK classes it provides

| Class | Purpose |
|---|---|
| `FrameworkAdapter` | Base class — extend and implement `run_benchmark_job()` |
| `JobSpec` | Typed job configuration loaded via `JobSpec.from_file()` |
| `JobCallbacks` | Interface for `report_status()` and `report_results()` |
| `DefaultCallbacks` | SDK-provided implementation that POSTs to the sidecar/server |
| `AdapterSettings` | Environment-based settings (job spec path, sidecar URL, etc.) |
| `JobResults` | Structured return type with `EvaluationResult` entries |
| `EvaluationResult` | Individual metric result: name, value, type |
| `JobStatusUpdate` | Status event with `JobStatus`, `JobPhase`, progress %, message |

#### What it would look like with `FrameworkAdapter`

If we had used the SDK adapter pattern, the code would look like this:

```python
from evalhub.adapter import (
    FrameworkAdapter, AdapterSettings, DefaultCallbacks,
    JobSpec, JobCallbacks, JobResults, EvaluationResult,
    JobStatusUpdate, JobStatus, JobPhase,
)

class RagasAdapter(FrameworkAdapter):
    """RAGAS adapter using the EvalHub SDK pattern."""

    def run_benchmark_job(self, config: JobSpec, callbacks: JobCallbacks) -> JobResults:
        """Called by the SDK framework — implement your evaluation logic here."""

        # Report progress via structured status updates
        callbacks.report_status(JobStatusUpdate(
            status=JobStatus.RUNNING,
            phase=JobPhase.RUNNING_EVALUATION,
            progress=0.0,
            message="Starting evaluation",
        ))

        # Route to agent or RAG evaluation
        if is_agent_benchmark(config.benchmark_id):
            scores = self._run_agent_evaluation(config, callbacks)
        else:
            scores = self._run_rag_evaluation(config, callbacks)

        # Return structured results
        return JobResults(
            job_id=config.id,
            benchmark_id=config.benchmark_id,
            model_name=config.model.name,
            results=[
                EvaluationResult(
                    metric_name=name,
                    metric_value=value,
                    metric_type="float",
                )
                for name, value in scores.items()
            ],
            num_examples_evaluated=scores.get("num_samples", 0),
            duration_seconds=scores.get("duration_seconds", 0),
        )

def main():
    # SDK handles config loading and callback wiring
    settings = AdapterSettings.from_env()
    job_spec = JobSpec.from_file(settings.resolved_job_spec_path)
    callbacks = DefaultCallbacks(
        job_id=job_spec.id,
        benchmark_id=job_spec.benchmark_id,
        benchmark_index=job_spec.benchmark_index,
        sidecar_url=job_spec.callback_url,
    )

    adapter = RagasAdapter(settings=settings)
    results = adapter.run_benchmark_job(job_spec, callbacks)
    callbacks.report_results(results)
```

#### What we actually use (lightweight script)

Instead, our adapter does the same thing with plain Python — no SDK dependency:

```python
import json, os, requests

def main():
    # 1. Read job spec manually
    spec_path = os.environ["EVALHUB_JOB_SPEC_PATH"]
    with open(spec_path) as f:
        spec = json.load(f)

    # 2. Route and run evaluation
    if is_agent_benchmark(spec["benchmark_id"]):
        metrics = run_agent_evaluation(spec)
    else:
        metrics = run_rag_evaluation(spec)

    # 3. POST results back via raw HTTP
    event = {
        "benchmark_status_event": {
            "provider_id": spec["provider_id"],
            "id": spec["benchmark_id"],
            "benchmark_index": spec["benchmark_index"],
            "status": "completed",
            "metrics": metrics,
        }
    }
    requests.post(
        f"{spec['callback_url']}/api/v1/evaluations/jobs/{spec['id']}/events",
        json=event,
    )
```

#### Why we chose the lightweight approach

| Concern | `FrameworkAdapter` | Lightweight script |
|---|---|---|
| **Dependencies** | Requires `evalhub-sdk[adapter]` which pulls in `oras` (OCI artifact storage), `pydantic`, and other heavy packages | Only needs `json`, `requests`, `ragas` |
| **Complexity** | Class hierarchy, typed configs, callback interfaces | Plain functions, dict-based config |
| **Setup time** | Must install `evalhub-sdk[adapter]` — can conflict with other packages | No extra SDK install needed |
| **Progress reporting** | Built-in phases and percentages | Manual (but we only need "running" → "completed") |
| **Production readiness** | Better for K8s containers with sidecar communication | Perfectly fine for local mode |
| **Debugging** | More indirection to trace through | Easy to read top-to-bottom |

**Bottom line**: The lightweight script does exactly the same thing — reads `job.json`, runs RAGAS, POSTs results. It just does it with fewer abstractions. For production K8s deployments, switching to `FrameworkAdapter` would give you structured progress reporting and better error handling out of the box. For local development and testing, the lightweight approach is simpler and has fewer moving parts.

#### Switching to `FrameworkAdapter` later

If you want to migrate to the SDK pattern (e.g., for production container images):

1. Install `evalhub-sdk[adapter]` in the container's requirements
2. Refactor `ragas_adapter.py` to extend `FrameworkAdapter`
3. Move evaluation logic into `run_benchmark_job()`
4. Replace `report_status()` calls with `callbacks.report_status(JobStatusUpdate(...))`
5. Return `JobResults(...)` instead of a plain dict

The evaluation logic (RAGAS metric loading, sample parsing, scoring) stays exactly the same — only the plumbing around it changes.

### Main entrypoint (`main()`)

```python
def main():
    # 1. Read job spec from the file EvalHub wrote
    spec = load_job_spec()  # reads EVALHUB_JOB_SPEC_PATH

    # 2. Extract key fields
    job_id = spec["id"]
    benchmark_id = spec["benchmark_id"]
    callback_url = spec.get("callback_url")

    # 3. Report "running" status
    report_status(callback_url, job_id, benchmark_id, ...)

    # 4. Route to the right evaluation type
    if is_agent_benchmark(benchmark_id):
        metrics = run_agent_evaluation(spec, callback_url)
    else:
        metrics = run_rag_evaluation(spec, callback_url)

    # 5. Report "completed" with metrics
    report_status(callback_url, job_id, benchmark_id, ..., metrics=metrics)
```

### Job spec loading (`load_job_spec()`)

Reads the JSON file at the path specified by `EVALHUB_JOB_SPEC_PATH`:

```python
def load_job_spec():
    spec_path = os.environ.get("EVALHUB_JOB_SPEC_PATH", "/meta/job.json")
    with open(spec_path) as f:
        return json.load(f)
```

The job spec JSON looks like:

```json
{
  "id": "435506a9-7f59-47ba-b0f1-9620ee1fb1b2",
  "provider_id": "ragas",
  "benchmark_id": "tool_call_accuracy",
  "benchmark_index": 0,
  "model": {
    "url": "https://api.openai.com/v1",
    "name": "gpt-4o-mini"
  },
  "parameters": {
    "agent_samples": [...]
  },
  "callback_url": "http://localhost:8080"
}
```

### Status reporting (`report_status()`)

POSTs events back to EvalHub so the server can update job status:

```python
def report_status(callback_url, job_id, benchmark_id, provider_id,
                  benchmark_index, status, metrics=None, error_message=None):
    event = {
        "benchmark_status_event": {
            "provider_id": provider_id,      # "ragas"
            "id": benchmark_id,              # "tool_call_accuracy" (NOT the job UUID!)
            "benchmark_index": benchmark_index,  # 0, 1, 2... for multi-benchmark jobs
            "status": status,                # "running", "completed", or "failed"
        }
    }
    if metrics:
        event["benchmark_status_event"]["metrics"] = metrics

    url = f"{callback_url}/api/v1/evaluations/jobs/{job_id}/events"
    requests.post(url, json=event, timeout=30)
```

**Important**: The `id` field must be the benchmark ID (e.g., `"tool_call_accuracy"`), not the job UUID. EvalHub validates this against the job's benchmark list and returns 404 if it doesn't match.

### Benchmark routing

The adapter checks if the benchmark ID belongs to the agent category:

```python
AGENT_BENCHMARKS = {
    "tool_call_accuracy", "tool_call_accuracy_flexible",
    "tool_call_f1",
    "agent_goal_accuracy_with_reference", "agent_goal_accuracy_without_reference",
    "topic_adherence", "topic_adherence_recall", "topic_adherence_f1",
}

def is_agent_benchmark(benchmark_id):
    return benchmark_id in AGENT_BENCHMARKS
```

If it's an agent benchmark → `run_agent_evaluation()`. Otherwise → `run_rag_evaluation()`.

### Agent evaluation flow (`run_agent_evaluation()`)

1. **Look up the metric** from a lazy-loaded registry:

```python
agent_metrics = {
    "tool_call_accuracy": {
        "class": ToolCallAccuracy,   # from ragas.metrics.collections
        "kwargs": {},                 # constructor args
        "needs_llm": False,           # no LLM judge needed
        "needs_reference_tool_calls": True,
    },
    "tool_call_accuracy_flexible": {
        "class": ToolCallAccuracy,
        "kwargs": {"strict_order": False},  # order doesn't matter
        ...
    },
    # ... more metrics
}
```

2. **Build the metric instance** (with an LLM evaluator if needed):

```python
metric = metric_info["class"](**metric_kwargs)
# e.g., ToolCallAccuracy() or TopicAdherence(llm=evaluator_llm, mode="precision")
```

3. **Parse agent samples** into RAGAS message objects:

```python
# Raw JSON messages → RAGAS objects
from ragas.messages import HumanMessage, AIMessage, ToolMessage, ToolCall

messages = []
for msg in raw_messages:
    if msg["type"] == "human":
        messages.append(HumanMessage(content=msg["content"]))
    elif msg["type"] == "ai":
        tool_calls = [ToolCall(name=tc["name"], args=tc["args"]) for tc in msg.get("tool_calls", [])]
        messages.append(AIMessage(content=msg["content"], tool_calls=tool_calls or None))
    elif msg["type"] == "tool":
        messages.append(ToolMessage(content=msg["content"]))
```

4. **Score each sample** asynchronously and aggregate:

```python
async def _score_all():
    scores = []
    for sample in samples:
        user_input = _parse_messages(sample["user_input"])
        result = await metric.ascore(
            user_input=user_input,
            reference_tool_calls=_parse_tool_calls(sample["reference_tool_calls"]),
        )
        score = float(result)
        scores.append(score)
    return scores

sample_scores = asyncio.run(_score_all())
avg_score = sum(sample_scores) / len(sample_scores)
```

5. **Return metrics dict** with overall score + per-sample breakdown:

```python
{
    "tool_call_accuracy": 0.6,      # average across all samples
    "num_samples": 5,
    "sample_0": 1.0,                # per-sample scores
    "sample_1": 0.0,
    "sample_2": 1.0,
    "sample_3": 0.5,
    "sample_4": 0.0,
    "duration_seconds": 1.23,
}
```

### RAG evaluation flow (`run_rag_evaluation()`)

Similar pattern but uses RAGAS dataset-based evaluation:

1. Loads metrics from a registry (faithfulness, answer_relevancy, etc.)
2. Builds a HuggingFace `Dataset` from parameters
3. Creates a `ChatOpenAI` LLM and `OpenAIEmbeddings` from the model config
4. Calls `ragas.evaluate(dataset=..., metrics=..., llm=..., embeddings=...)`
5. Returns the score dict

### Lazy-loaded metric registries

Metrics are loaded lazily (on first use) to avoid import errors if a metric family isn't available. The two registries are:

- `_RAG_METRICS`: Maps benchmark IDs to lists of RAGAS metric instances for RAG evaluation
- `_AGENT_METRICS`: Maps benchmark IDs to dicts with metric class, constructor kwargs, and feature flags

This means the adapter script starts fast and only imports what it needs.

### Error handling

If the evaluation fails, the adapter reports a "failed" status with the error message:

```python
except Exception as e:
    report_status(callback_url, job_id, benchmark_id, provider_id,
                  benchmark_index, "failed", error_message=str(e))
    raise  # also exits with non-zero code
```

---

## Agent Sample Data Format

Each agent sample represents one multi-turn conversation to evaluate:

```json
{
  "user_input": [
    {"type": "human", "content": "What's the price of Bitcoin?"},
    {"type": "ai", "content": "Let me check.",
     "tool_calls": [{"name": "search_price", "args": {"asset": "Bitcoin"}}]},
    {"type": "tool", "content": "$67,000"},
    {"type": "ai", "content": "Bitcoin is currently at $67,000."}
  ],
  "reference_tool_calls": [
    {"name": "search_price", "args": {"asset": "Bitcoin"}}
  ],
  "reference": "Provide the current price of Bitcoin",
  "reference_topics": ["cryptocurrency", "finance"]
}
```

### Fields

| Field | Required | Used By | Description |
|---|---|---|---|
| `user_input` | Always | All metrics | List of message dicts — the full conversation trace |
| `reference_tool_calls` | For tool metrics | `tool_call_accuracy`, `tool_call_f1` | What the agent should have called |
| `reference` | For goal accuracy | `agent_goal_accuracy_with_reference` | Expected outcome description |
| `reference_topics` | For topic adherence | `topic_adherence`, `topic_adherence_recall/f1` | Allowed topic domains |

### Message types

| Type | Fields | Description |
|---|---|---|
| `human` | `content` | User's message |
| `ai` | `content`, `tool_calls` (optional) | Agent's response, optionally with tool invocations |
| `tool` | `content` | Tool's return value |

### Tool call format

```json
{"name": "tool_name", "args": {"param1": "value1", "param2": "value2"}}
```

### Input sources

Samples can be provided inline or from a file:

```json
{"parameters": {"agent_samples": [...]}}
{"parameters": {"agent_samples_path": "/path/to/samples.json"}}
```

---

## RAG Dataset Format

For RAG evaluations, pass data via parameters:

### Inline dataset

```json
{
  "parameters": {
    "dataset": {
      "question": ["What is MLflow?"],
      "answer": ["MLflow is an open-source ML platform."],
      "contexts": [["MLflow manages the ML lifecycle."]],
      "ground_truth": ["MLflow is an open-source platform for managing ML."]
    }
  }
}
```

### From file or HuggingFace

```json
{"parameters": {"dataset_path": "/data/eval_dataset.json"}}
{"parameters": {"hf_dataset": "explodinggradients/amnesty_qa", "hf_split": "eval"}}
```

---

## RAGAS Agent Metrics Explained

### Tool Call Accuracy

Measures if the agent called the **right tools with the right arguments in the right order**.

- **Strict order** (default): Tool calls must match exactly in sequence
- **Flexible order**: Tool calls can be in any order (for parallel operations)
- No LLM judge needed — pure comparison

| Scenario | Score |
|---|---|
| Correct tool, correct args, correct order | 1.0 |
| Correct tool, 2/3 args match | 0.66 |
| Correct tool, wrong order (strict mode) | 0.0 |
| Wrong tool entirely | 0.0 |

### Tool Call F1

Returns a single F1 score based on precision and recall of tool calls. Order doesn't matter.

| Scenario | Score |
|---|---|
| All expected tools called correctly | 1.0 |
| Called 1 extra tool beyond expected | ~0.67 (precision drops) |
| Missed 1 expected tool call | ~0.67 (recall drops) |
| No overlap between actual and expected | 0.0 |

### Agent Goal Accuracy

Binary (0 or 1) — did the agent achieve the user's goal? Requires an LLM judge.

- **With Reference**: Compares conversation outcome against a provided expected outcome
- **Without Reference**: Infers both the goal and whether it was achieved from the conversation alone

### Topic Adherence

Evaluates if the agent stays within predefined topic domains. Requires an LLM judge.

- **Precision**: Of queries the agent answered, how many were on-topic?
- **Recall**: Of on-topic queries, how many did the agent correctly answer?
- **F1**: Harmonic mean of precision and recall

### When to Use Which Metric

| Metric | Use When | Needs LLM? |
|---|---|---|
| `tool_call_accuracy` | You care about exact tool sequence and arguments | No |
| `tool_call_accuracy_flexible` | Tools can be called in any order | No |
| `tool_call_f1` | You want precision/recall for tool calling | No |
| `agent_goal_accuracy_with_reference` | You have a known expected outcome | Yes |
| `agent_goal_accuracy_without_reference` | You want to infer if the goal was met | Yes |
| `topic_adherence` | You need to verify the agent stays in its domain | Yes |

---

## Setting Up Locally

### Prerequisites

- EvalHub server built (`make build`)
- Python environment with RAGAS installed
- `SERVICE_URL` set so the server includes a callback URL in job specs

### Step 1: Install RAGAS in a Python environment

```bash
conda create -n evalhub python=3.13
conda activate evalhub
pip install ragas openai requests langchain-openai datasets eval-hub-sdk[client]
```

### Step 2: Configure the provider

Edit `config/providers/ragas.yaml` and set the local command to your Python path and adapter script:

```yaml
runtime:
  local:
    command: "/path/to/conda/envs/evalhub/bin/python '/path/to/eval-hub/containers/ragas/ragas_adapter.py'"
```

### Step 3: Start the server

```bash
SERVICE_URL=http://localhost:8080 ./bin/eval-hub -local
```

`SERVICE_URL` is critical — without it, the job spec won't include a `callback_url`, and the adapter won't know where to POST results back. The server must be started with `-local` flag to use subprocess mode instead of K8s.

### Step 4: Verify RAGAS provider is loaded

```bash
curl -s http://localhost:8080/api/v1/evaluations/providers/ragas | python3 -m json.tool
```

### Step 5: Submit a test job

```bash
curl -s -X POST http://localhost:8080/api/v1/evaluations/jobs \
  -H "Content-Type: application/json" \
  -d '{
    "name": "ragas-test",
    "model": {"url": "https://api.openai.com/v1", "name": "gpt-4o-mini"},
    "benchmarks": [{
      "id": "tool_call_accuracy",
      "provider_id": "ragas",
      "parameters": {
        "agent_samples": [{
          "user_input": [
            {"type": "human", "content": "What is LangGraph?"},
            {"type": "ai", "content": "Let me search.",
             "tool_calls": [{"name": "search_kb", "args": {"query": "LangGraph"}}]},
            {"type": "tool", "content": "LangGraph is a framework for stateful LLM apps."},
            {"type": "ai", "content": "LangGraph is a framework for stateful LLM apps."}
          ],
          "reference_tool_calls": [
            {"name": "search_kb", "args": {"query": "LangGraph"}}
          ]
        }]
      }
    }]
  }' | python3 -m json.tool
```

### Step 6: Check results

```bash
curl -s http://localhost:8080/api/v1/evaluations/jobs/<JOB_ID> | python3 -m json.tool
```

Expected output includes:

```json
{
  "status": {"state": "completed"},
  "results": {
    "benchmarks": [{
      "id": "tool_call_accuracy",
      "metrics": {
        "tool_call_accuracy": 1.0,
        "num_samples": 1,
        "sample_0": 1.0,
        "duration_seconds": 0.88
      }
    }]
  }
}
```

### Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| Job stuck at "pending" | `runtime.local.command` is a no-op (e.g., `"true"`) | Point it to the actual adapter script |
| 404 on events endpoint | Event `id` field set to job UUID instead of benchmark ID | Use benchmark ID (e.g., `"tool_call_accuracy"`) |
| No `callback_url` in job spec | Server started without `SERVICE_URL` | Start with `SERVICE_URL=http://localhost:8080` |
| `ragas.yaml` parse error "expected a map or struct" | `env` field uses wrong format | Use `[{name: "VAR", value: "val"}]` or remove `env` entirely |
| Adapter can't import ragas | Wrong Python interpreter | Use full path to conda env Python in the command |

---

## Available Benchmarks

### Agent Benchmarks (8)

| Benchmark ID | What It Evaluates | Needs LLM? | Needs Reference? |
|---|---|---|---|
| `tool_call_accuracy` | Right tools, right args, right order | No | `reference_tool_calls` |
| `tool_call_accuracy_flexible` | Right tools, right args, any order | No | `reference_tool_calls` |
| `tool_call_f1` | Precision/recall of tool calls | No | `reference_tool_calls` |
| `agent_goal_accuracy_with_reference` | Did the agent achieve the goal? (vs reference) | Yes | `reference` string |
| `agent_goal_accuracy_without_reference` | Did the agent achieve the goal? (inferred) | Yes | None |
| `topic_adherence` | Did the agent stay on-topic? (precision) | Yes | `reference_topics` |
| `topic_adherence_recall` | Did the agent answer on-topic queries? | Yes | `reference_topics` |
| `topic_adherence_f1` | Combined precision + recall | Yes | `reference_topics` |

### RAG Benchmarks (11 individual + 3 suites)

| Benchmark ID | Category | Description |
|---|---|---|
| `faithfulness` | generation | Factual consistency with retrieved context |
| `answer_relevancy` | generation | Pertinence of answer to the prompt |
| `context_precision` | retrieval | Relevant context ranked higher |
| `context_recall` | retrieval | Retrieved context aligns with ground truth |
| `context_entities_recall` | retrieval | Entity recall in retrieved context |
| `factual_correctness` | generation | Factual accuracy against ground truth |
| `semantic_similarity` | generation | Semantic similarity to ground truth |
| `noise_sensitivity` | robustness | Sensitivity to noise in context |
| `context_relevance` | retrieval | Relevance of retrieved context to query |
| `response_groundedness` | generation | Whether response is grounded in context |
| `answer_accuracy` | generation | Overall accuracy of generated answer |
| `rag_pipeline_evaluation` | suite | faithfulness + answer_relevancy + context_precision + context_recall |
| `retrieval_evaluation` | suite | context_precision + context_recall + context_entities_recall |
| `generation_evaluation` | suite | faithfulness + answer_relevancy + factual_correctness + semantic_similarity |

### Additional Metrics (13)

| Benchmark ID | Category | Description |
|---|---|---|
| `multimodal_faithfulness` | multimodal | Factual consistency of multimodal responses |
| `multimodal_relevance` | multimodal | Relevance of multimodal responses |
| `bleu_score` | string_based | BLEU n-gram precision scoring |
| `rouge_score` | string_based | ROUGE overlap scoring |
| `chrf_score` | string_based | Character n-gram F-score |
| `string_presence` | string_based | Check for expected strings in output |
| `exact_match` | string_based | Exact match between output and reference |
| `non_llm_string_similarity` | string_based | String similarity (e.g., Levenshtein distance) |
| `aspect_critic` | llm_as_judge | LLM-based aspect evaluation |
| `simple_criteria_scoring` | llm_as_judge | Score based on user-defined criteria |
| `rubrics_based_scoring` | llm_as_judge | Structured rubrics evaluation |
| `instance_specific_rubrics` | llm_as_judge | Per-instance rubrics evaluation |
| `summarization` | task_specific | Summarization quality evaluation |
| `sql_query_equivalence` | task_specific | SQL semantic equivalence |
| `datacompy_score` | task_specific | Data pipeline comparison scoring |

---

## References

### RAGAS Documentation
- [Agent Metrics](https://docs.ragas.io/en/stable/concepts/metrics/available_metrics/agents/)
- [All Available Metrics](https://docs.ragas.io/en/stable/concepts/metrics/available_metrics/)
- [Evaluate an AI Agent](https://docs.ragas.io/en/stable/tutorials/agent/)
- [LangGraph Integration](https://docs.ragas.io/en/stable/howtos/integrations/_langgraph_agent_evaluation/)
- [Multi-turn Conversations](https://docs.ragas.io/en/stable/howtos/applications/evaluating_multi_turn_conversations/)

### EvalHub
- [EvalHub GitHub](https://github.com/eval-hub/eval-hub)
- [EvalHub SDK](https://github.com/eval-hub/eval-hub-sdk)
- [EvalHub Docs](https://eval-hub.github.io/)
- [EvalHub Quickstart](https://eval-hub.github.io/getting-started/quickstart/)
