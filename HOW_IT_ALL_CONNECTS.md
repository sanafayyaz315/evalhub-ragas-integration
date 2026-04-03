# How EvalHub, RAGAS, and the Adapter Connect

This document explains how the three pieces — EvalHub server, RAGAS library, and the adapter script — work together. No jargon, no assumptions.

---

## The Three Pieces

### Piece 1: EvalHub Server (Go)

This is a **job manager**. It runs on `http://localhost:8080` and exposes a REST API. Its job is:

- Accept evaluation job requests
- Track job status (pending → running → completed/failed)
- Store results

It knows **nothing** about RAGAS, or any evaluation framework. It doesn't know how to score tool calls, measure faithfulness, or evaluate agents. It just manages jobs.

Think of it like a restaurant manager — it takes orders from customers and passes them to the kitchen, but it doesn't cook anything itself.

### Piece 2: RAGAS (Python library)

This is the **evaluation engine**. It's a Python library (`pip install ragas`) that provides metrics for scoring AI agents and RAG pipelines. For example:

```python
from ragas.metrics.collections import ToolCallAccuracy

metric = ToolCallAccuracy()
score = await metric.ascore(
    user_input=conversation_messages,
    reference_tool_calls=expected_tool_calls,
)
# score = 1.0 (agent called the right tools)
```

RAGAS knows **nothing** about EvalHub. It doesn't know about job IDs, REST APIs, or callback URLs. It's just a library you call from Python code. You could use it in a plain Python script, a Jupyter notebook, or anywhere else — it doesn't care.

### Piece 3: The Adapter Script (`ragas_adapter.py`)

This is the **glue**. It's a Python script that connects the other two pieces. It's the only component that knows about both EvalHub and RAGAS.

Its job:
1. Read the job details that EvalHub wrote to a file
2. Translate those details into RAGAS function calls
3. Run the RAGAS evaluation
4. Send the results back to EvalHub via HTTP

Without this script, EvalHub and RAGAS would have no way to communicate. They speak different languages — EvalHub speaks REST API and JSON files, RAGAS speaks Python objects and async function calls. The adapter translates between them.

### How they relate

```
EvalHub Server          ragas_adapter.py           RAGAS library
(Go, REST API)          (Python script)            (Python library)
                                
Manages jobs     ←→     Translates between    ←→   Scores conversations
Tracks status           the two sides              Computes metrics
Stores results          Reads JSON, POSTs HTTP     Returns numbers
```

EvalHub and RAGAS **never talk to each other directly**. Every interaction goes through the adapter.

---

## The Full Request Flow

Here's exactly what happens when you run a cell in the notebook, from start to finish.

### Step 1: You submit a job from the notebook

```python
job = client.jobs.submit(JobSubmissionRequest(
    name="my-eval",
    model=ModelConfig(url="https://api.openai.com/v1", name="gpt-4o-mini"),
    benchmarks=[BenchmarkConfig(
        id="tool_call_accuracy",
        provider_id="ragas",
        parameters={"agent_samples": [...]},
    )],
))
```

The SDK sends an HTTP request to the server:

```
POST http://localhost:8080/api/v1/evaluations/jobs
Content-Type: application/json

{
  "name": "my-eval",
  "model": {"url": "https://api.openai.com/v1", "name": "gpt-4o-mini"},
  "benchmarks": [{
    "id": "tool_call_accuracy",
    "provider_id": "ragas",
    "parameters": {"agent_samples": [...]}
  }]
}
```

That's all the SDK does — sends an HTTP POST. Nothing more.

### Step 2: The server receives the request

The Go server:
1. Creates a job record in its database with status `"pending"`
2. Returns the job ID immediately to the SDK (so your notebook isn't blocked)
3. In the background, starts processing the job

### Step 3: The server looks up how to run RAGAS

The server checks its loaded provider configs. Earlier at startup, it read `config/providers/ragas.yaml` which contains:

```yaml
id: ragas
runtime:
  local:
    command: "/path/to/python /path/to/ragas_adapter.py"
```

Now it knows: "To run a RAGAS benchmark, I need to execute this command."

### Step 4: The server writes a job spec file

The server creates a JSON file at a known location:

```
/tmp/evalhub-jobs/<job_id>/0/ragas/tool_call_accuracy/meta/job.json
```

This file contains everything the adapter will need:

```json
{
  "id": "435506a9-7f59-47ba-...",
  "provider_id": "ragas",
  "benchmark_id": "tool_call_accuracy",
  "benchmark_index": 0,
  "model": {
    "url": "https://api.openai.com/v1",
    "name": "gpt-4o-mini"
  },
  "parameters": {
    "agent_samples": [
      {
        "user_input": [
          {"type": "human", "content": "What is LangGraph?"},
          {"type": "ai", "content": "Let me search.", "tool_calls": [...]},
          {"type": "tool", "content": "LangGraph is a framework..."},
          {"type": "ai", "content": "LangGraph is a framework..."}
        ],
        "reference_tool_calls": [
          {"name": "search_knowledge_base", "args": {"query": "LangGraph"}}
        ]
      }
    ]
  },
  "callback_url": "http://localhost:8080"
}
```

The `callback_url` tells the adapter where to send results back. It comes from the `SERVICE_URL` environment variable that the server was started with.

### Step 5: The server spawns the adapter as a subprocess

The server runs:

```bash
EVALHUB_JOB_SPEC_PATH="/tmp/evalhub-jobs/.../job.json" sh -c "/path/to/python ragas_adapter.py"
```

This starts the adapter script as a child process. The server set the `EVALHUB_JOB_SPEC_PATH` environment variable so the adapter knows where to find the job spec file.

At this point, the server's job is done for now — it just waits for the adapter to report back.

### Step 6: The adapter reads the job spec

The adapter script starts and does:

```python
spec_path = os.environ["EVALHUB_JOB_SPEC_PATH"]
with open(spec_path) as f:
    spec = json.load(f)

benchmark_id = spec["benchmark_id"]  # "tool_call_accuracy"
samples = spec["parameters"]["agent_samples"]
callback_url = spec["callback_url"]  # "http://localhost:8080"
```

Now it knows what benchmark to run, what data to evaluate, and where to report results.

### Step 7: The adapter tells EvalHub "I'm working on it"

Before running the evaluation, the adapter sends a status update:

```python
requests.post(
    "http://localhost:8080/api/v1/evaluations/jobs/<job_id>/events",
    json={
        "benchmark_status_event": {
            "provider_id": "ragas",
            "id": "tool_call_accuracy",
            "benchmark_index": 0,
            "status": "running",
        }
    }
)
```

The server receives this and updates the job status from `"pending"` to `"running"`.

### Step 8: The adapter calls RAGAS

This is where the actual evaluation happens. The adapter:

1. **Imports the right RAGAS metric**:
```python
from ragas.metrics.collections import ToolCallAccuracy
metric = ToolCallAccuracy()
```

2. **Converts the JSON samples into RAGAS objects**:
```python
from ragas.messages import HumanMessage, AIMessage, ToolMessage, ToolCall

# JSON: {"type": "human", "content": "What is LangGraph?"}
# becomes: HumanMessage(content="What is LangGraph?")

# JSON: {"type": "ai", "content": "...", "tool_calls": [{...}]}
# becomes: AIMessage(content="...", tool_calls=[ToolCall(name="...", args={...})])
```

3. **Scores each sample**:
```python
for sample in samples:
    messages = parse_messages(sample["user_input"])
    expected = parse_tool_calls(sample["reference_tool_calls"])
    
    score = await metric.ascore(
        user_input=messages,
        reference_tool_calls=expected,
    )
    # score = 1.0 (perfect match) or 0.0 (wrong tool) etc.
```

4. **Averages the scores**:
```python
avg_score = sum(all_scores) / len(all_scores)
# e.g., [1.0, 0.0, 1.0, 0.5, 0.0] → average = 0.5
```

RAGAS does all the heavy lifting here — comparing tool names, checking argument matches, computing F1 scores, etc. The adapter just calls it and collects the numbers.

### Step 9: The adapter sends results back to EvalHub

```python
requests.post(
    "http://localhost:8080/api/v1/evaluations/jobs/<job_id>/events",
    json={
        "benchmark_status_event": {
            "provider_id": "ragas",
            "id": "tool_call_accuracy",
            "benchmark_index": 0,
            "status": "completed",
            "metrics": {
                "tool_call_accuracy": 0.5,
                "num_samples": 5,
                "sample_0": 1.0,
                "sample_1": 0.0,
                "sample_2": 1.0,
                "sample_3": 0.5,
                "sample_4": 0.0,
                "duration_seconds": 1.23,
            }
        }
    }
)
```

The server receives this, updates the job status to `"completed"`, and stores the metrics in its database.

The adapter process then exits — its work is done.

### Step 10: You check results in the notebook

```python
result = client.jobs.get(job.id)
# SDK sends: GET http://localhost:8080/api/v1/evaluations/jobs/<job_id>
# Server returns the stored results
```

You now see:
```
Status: completed
Results: tool_call_accuracy = 0.5 (average across 5 samples)
```

---

## Why This Architecture?

**Why doesn't EvalHub just import RAGAS directly?**

Because EvalHub is written in Go, and RAGAS is a Python library. They can't share code. The job spec file and HTTP callbacks are the bridge between the two languages.

**Why doesn't the notebook just call RAGAS directly?**

You absolutely could! But EvalHub adds value:
- **Job tracking** — you can submit jobs and check results later
- **Multiple providers** — same API for RAGAS, LightEval, GuideLLM, etc.
- **K8s support** — in production, jobs run in containers on a cluster
- **History** — all evaluation results are stored in a database

**Why is the adapter a separate script and not part of EvalHub?**

Because each evaluation framework is different. RAGAS needs Python + specific packages. LightEval needs different packages. GuideLLM needs yet another set. By keeping adapters separate, each one can have its own dependencies without conflicts. EvalHub just needs to know "run this command" for each provider.

---

## Visual Summary

```
┌─────────────────────────────────────────────────────────────────┐
│                        YOUR NOTEBOOK                            │
│                                                                 │
│  client.jobs.submit(...)  ──→  HTTP POST  ──→  client.jobs.get()│
└─────────────────────┬──────────────────────────────┬────────────┘
                      │                              │
                      ▼                              │
┌─────────────────────────────────────┐              │
│         EVALHUB SERVER (Go)         │              │
│                                     │              │
│  1. Creates job record (pending)    │              │
│  2. Writes job.json to /tmp/        │              │
│  3. Spawns adapter subprocess       │◄─────────────┘
│  4. Waits for adapter to POST back  │  GET /jobs/{id} returns
│  5. Stores results                  │  the completed results
│                                     │
└──────────┬──────────────▲───────────┘
           │              │
    spawns │              │ POST /jobs/{id}/events
    subprocess            │ (status + metrics)
           │              │
           ▼              │
┌─────────────────────────────────────┐
│      RAGAS ADAPTER (Python)         │
│      ragas_adapter.py               │
│                                     │
│  1. Reads job.json                  │
│  2. Parses samples into RAGAS       │
│     message objects                 │
│  3. Calls RAGAS metrics  ──────────►├──┐
│  4. Collects scores                 │  │
│  5. POSTs results back to server ───┘  │
│                                        │
└────────────────────────────────────────┤
                                         │
                    calls metric.ascore() │
                                         │
                                         ▼
                          ┌──────────────────────────┐
                          │    RAGAS LIBRARY          │
                          │    (Python package)       │
                          │                          │
                          │  ToolCallAccuracy()      │
                          │  ToolCallF1()            │
                          │  AgentGoalAccuracy()     │
                          │  TopicAdherence()        │
                          │                          │
                          │  Compares actual vs      │
                          │  expected tool calls,    │
                          │  returns a score (0-1)   │
                          └──────────────────────────┘
```

### In one sentence

The notebook asks EvalHub to run a job, EvalHub spawns the adapter script, the adapter calls RAGAS to do the actual scoring, and then sends the scores back to EvalHub where you can retrieve them.
