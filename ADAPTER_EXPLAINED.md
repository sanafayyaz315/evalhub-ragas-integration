# What ragas_adapter.py Does and Why It Exists

This document explains the adapter script in plain terms — what it is, why it's needed, what it does line by line, and how the current approach compares to using the EvalHub SDK's `FrameworkAdapter`.

---

## What is ragas_adapter.py?

It's a Python script that sits between EvalHub (the server) and RAGAS (the evaluation library). It's located at:

```
containers/ragas/ragas_adapter.py
```

## Why is it needed?

EvalHub is a Go server. RAGAS is a Python library. They can't talk to each other directly. The adapter script is the translator:

- It reads a JSON file that EvalHub wrote (the job spec)
- It calls RAGAS Python functions to run the evaluation
- It sends the results back to EvalHub via an HTTP POST

Without the adapter, EvalHub would have no way to run RAGAS evaluations. EvalHub knows how to manage jobs and store results, but it doesn't know how to score tool calls or measure faithfulness — that's RAGAS's job. The adapter bridges the gap.

## What does it actually do?

The script has five main responsibilities:

### 1. Load the job spec

When EvalHub spawns the adapter, it sets an environment variable `EVALHUB_JOB_SPEC_PATH` pointing to a JSON file. The adapter reads it:

```python
def load_job_spec():
    spec_path = os.environ.get("EVALHUB_JOB_SPEC_PATH")
    with open(spec_path) as f:
        return json.load(f)
```

The JSON contains:
- `benchmark_id` — which metric to run (e.g., `"tool_call_accuracy"`)
- `parameters.agent_samples` — the conversation traces to evaluate
- `callback_url` — where to send results back (e.g., `"http://localhost:8080"`)
- `model` — the model config (used for RAG evals that need an LLM)

### 2. Route to the right evaluation type

The adapter checks if the benchmark is an agent metric or a RAG metric:

```python
AGENT_BENCHMARKS = {
    "tool_call_accuracy", "tool_call_accuracy_flexible", "tool_call_f1",
    "agent_goal_accuracy_with_reference", "agent_goal_accuracy_without_reference",
    "topic_adherence", "topic_adherence_recall", "topic_adherence_f1",
}

if benchmark_id in AGENT_BENCHMARKS:
    metrics = run_agent_evaluation(spec)    # agent metrics path
else:
    metrics = run_rag_evaluation(spec)      # RAG metrics path
```

### 3. Translate JSON into RAGAS objects

RAGAS doesn't understand raw JSON dicts. It has its own message types. The adapter converts:

```python
# What comes in from the job spec (plain JSON):
{"type": "human", "content": "What is LangGraph?"}
{"type": "ai", "content": "Let me search.", "tool_calls": [{"name": "search_kb", "args": {"query": "LangGraph"}}]}
{"type": "tool", "content": "LangGraph is a framework..."}

# What RAGAS needs (Python objects):
HumanMessage(content="What is LangGraph?")
AIMessage(content="Let me search.", tool_calls=[ToolCall(name="search_kb", args={"query": "LangGraph"})])
ToolMessage(content="LangGraph is a framework...")
```

This conversion happens in `_parse_messages()` and `_parse_tool_calls()`.

### 4. Run the RAGAS metric

The adapter looks up the right metric class, creates an instance, and scores each sample:

```python
# Look up the metric
from ragas.metrics.collections import ToolCallAccuracy
metric = ToolCallAccuracy()

# Score each conversation sample
for sample in samples:
    messages = _parse_messages(sample["user_input"])
    expected = _parse_tool_calls(sample["reference_tool_calls"])
    score = await metric.ascore(user_input=messages, reference_tool_calls=expected)
    # score = 1.0 (perfect) or 0.0 (wrong tool) etc.

# Average all scores
overall_score = sum(scores) / len(scores)
```

This is where RAGAS actually runs. Everything before this is just setup, and everything after is just reporting.

### 5. Report results back to EvalHub

The adapter POSTs the scores back to the server:

```python
event = {
    "benchmark_status_event": {
        "provider_id": "ragas",
        "id": "tool_call_accuracy",       # benchmark ID, NOT the job UUID
        "benchmark_index": 0,
        "status": "completed",
        "metrics": {
            "tool_call_accuracy": 0.6,
            "num_samples": 5,
            "sample_0": 1.0,
            "sample_1": 0.0,
            ...
        }
    }
}
requests.post(f"{callback_url}/api/v1/evaluations/jobs/{job_id}/events", json=event)
```

The server receives this, stores the metrics, and updates the job status to `"completed"`. The adapter process then exits.

---

## How the code is organized

```
ragas_adapter.py
│
├── load_job_spec()              — reads the JSON file EvalHub wrote
├── report_status()              — POSTs status/results back to EvalHub
│
├── _get_rag_metrics()           — lazy-loads RAG metric instances
├── _get_agent_metrics()         — lazy-loads agent metric configs
│
├── build_rag_dataset()          — builds a HuggingFace Dataset for RAG evals
├── build_agent_samples()        — loads agent conversation samples
├── _parse_messages()            — converts JSON messages → RAGAS message objects
├── _parse_tool_calls()          — converts JSON tool calls → RAGAS ToolCall objects
│
├── is_agent_benchmark()         — checks if benchmark ID is an agent metric
│
├── run_rag_evaluation()         — runs RAG metrics (faithfulness, etc.)
├── run_agent_evaluation()       — runs agent metrics (tool call accuracy, etc.)
│
└── main()                       — entrypoint: load spec → route → run → report
```

### Lazy loading

The metric registries (`_get_rag_metrics()` and `_get_agent_metrics()`) use lazy loading — they only import RAGAS classes when first called. This means:

- The script starts fast (no heavy imports at startup)
- If a metric family isn't available (e.g., missing dependency), the adapter still works for other metrics and can report a clear error

### Error handling

If anything fails during evaluation, the adapter reports a `"failed"` status with the error message, so EvalHub knows the job didn't complete:

```python
except Exception as e:
    report_status(callback_url, ..., status="failed", error_message=str(e))
    raise  # also exits with non-zero code
```

---

## Current Approach vs. FrameworkAdapter

### What is FrameworkAdapter?

The EvalHub SDK (`evalhub-sdk[adapter]` package) provides an official base class called `FrameworkAdapter` for building adapters. It's meant to be the "proper" way to connect an evaluation framework to EvalHub.

It gives you:
- **Typed job spec loading** — `JobSpec.from_file()` returns a Python object with attributes like `config.benchmark_id`, `config.model.name`, etc.
- **Callback management** — `DefaultCallbacks` handles all the HTTP POSTing for you
- **Structured results** — `JobResults` and `EvaluationResult` are typed return objects
- **Progress reporting** — you can report phases like `INITIALIZING` → `RUNNING_EVALUATION` with progress percentages (0-100%)
- **Error handling** — the base class catches exceptions and reports failures automatically

### What we use instead

Our adapter is a standalone script that does the same thing manually with `json` and `requests`. No SDK dependency.

### Side-by-side comparison

Here's the same logic written both ways:

#### Loading the job spec

```python
# FrameworkAdapter way:
from evalhub.adapter import AdapterSettings, JobSpec

settings = AdapterSettings.from_env()
config = JobSpec.from_file(settings.resolved_job_spec_path)
benchmark_id = config.benchmark_id    # typed attribute access
model_name = config.model.name

# Our way:
spec_path = os.environ["EVALHUB_JOB_SPEC_PATH"]
with open(spec_path) as f:
    spec = json.load(f)
benchmark_id = spec["benchmark_id"]   # dict key access
model_name = spec["model"]["name"]
```

#### Reporting status

```python
# FrameworkAdapter way:
from evalhub.adapter import JobStatusUpdate, JobStatus, JobPhase

callbacks.report_status(JobStatusUpdate(
    status=JobStatus.RUNNING,
    phase=JobPhase.RUNNING_EVALUATION,
    progress=0.5,
    message="Sample 3/6 scored: 0.85",
))

# Our way:
requests.post(f"{callback_url}/api/v1/evaluations/jobs/{job_id}/events", json={
    "benchmark_status_event": {
        "provider_id": provider_id,
        "id": benchmark_id,
        "benchmark_index": benchmark_index,
        "status": "running",
    }
})
```

#### Reporting results

```python
# FrameworkAdapter way:
from evalhub.adapter import JobResults, EvaluationResult

return JobResults(
    job_id=config.id,
    benchmark_id=config.benchmark_id,
    model_name=config.model.name,
    results=[
        EvaluationResult(metric_name="tool_call_accuracy", metric_value=0.8, metric_type="float"),
    ],
    num_examples_evaluated=5,
    duration_seconds=1.23,
)

# Our way:
requests.post(f"{callback_url}/api/v1/evaluations/jobs/{job_id}/events", json={
    "benchmark_status_event": {
        "provider_id": "ragas",
        "id": "tool_call_accuracy",
        "benchmark_index": 0,
        "status": "completed",
        "metrics": {"tool_call_accuracy": 0.8, "num_samples": 5, "duration_seconds": 1.23},
    }
})
```

#### Full adapter structure

```python
# FrameworkAdapter way:
class RagasAdapter(FrameworkAdapter):
    def run_benchmark_job(self, config: JobSpec, callbacks: JobCallbacks) -> JobResults:
        # all your evaluation logic here
        # callbacks handles status reporting
        # return JobResults with structured data
        pass

def main():
    settings = AdapterSettings.from_env()
    config = JobSpec.from_file(settings.resolved_job_spec_path)
    callbacks = DefaultCallbacks(...)
    adapter = RagasAdapter(settings=settings)
    results = adapter.run_benchmark_job(config, callbacks)
    callbacks.report_results(results)


# Our way:
def main():
    spec = load_job_spec()                        # read JSON file
    report_status(..., status="running")          # tell EvalHub we started
    if is_agent_benchmark(spec["benchmark_id"]):
        metrics = run_agent_evaluation(spec)       # call RAGAS
    else:
        metrics = run_rag_evaluation(spec)
    report_status(..., status="completed", metrics=metrics)  # send results back
```

### Why we chose the lightweight approach

| | FrameworkAdapter | Our standalone script |
|---|---|---|
| **Extra dependencies** | `evalhub-sdk[adapter]` pulls in `oras` (OCI artifact storage), `pydantic`, and more | Just `json`, `requests`, `ragas` |
| **Install complexity** | `oras` can have build issues on some systems | No extra installs beyond RAGAS itself |
| **Code clarity** | Class hierarchy, typed objects, callback interfaces | Plain functions, dicts, HTTP calls |
| **Debugging** | Need to trace through SDK internals | Read the script top to bottom |
| **Progress reporting** | Built-in phases and percentages | We only report "running" and "completed" |
| **Type safety** | Typed attributes (`config.model.name`) | Dict access (`spec["model"]["name"]`) |
| **Production polish** | Better for K8s with sidecar communication | Works fine for local mode |

**For local development and learning**: the lightweight approach is better because you can see exactly what's happening — there's no magic behind SDK method calls.

**For production K8s deployment**: `FrameworkAdapter` would be better because it handles edge cases (retries, structured errors, progress phases) that you'd otherwise need to implement manually.

### The evaluation logic is the same either way

Regardless of which approach you use, the core evaluation code is identical:

```python
from ragas.metrics.collections import ToolCallAccuracy
from ragas.messages import HumanMessage, AIMessage, ToolMessage, ToolCall

metric = ToolCallAccuracy()
messages = [HumanMessage(content="..."), AIMessage(content="...", tool_calls=[...]), ...]
expected = [ToolCall(name="...", args={...})]
score = await metric.ascore(user_input=messages, reference_tool_calls=expected)
```

The only difference is the plumbing around it — how you load the job spec, and how you send results back. The RAGAS calls are exactly the same.

### Switching to FrameworkAdapter later

If you want to migrate:

1. `pip install evalhub-sdk[adapter]` in the container image
2. Create a class extending `FrameworkAdapter`
3. Move evaluation logic into `run_benchmark_job(self, config, callbacks)`
4. Replace `report_status()` with `callbacks.report_status(JobStatusUpdate(...))`
5. Return `JobResults(...)` instead of calling `report_status()` with metrics

The RAGAS metric code, sample parsing, and scoring logic all stay exactly the same.
