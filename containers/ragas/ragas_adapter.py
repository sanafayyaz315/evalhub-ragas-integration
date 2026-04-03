"""RAGAS adapter for EvalHub.

This adapter integrates the RAGAS (Retrieval Augmented Generation Assessment)
framework with EvalHub, enabling both RAG pipeline evaluations and agentic
workflow evaluations through the standard EvalHub job orchestration flow.

How it works (local mode):
  1. EvalHub server writes a job.json file and sets EVALHUB_JOB_SPEC_PATH
  2. This script reads that file to get the benchmark, model, and parameters
  3. Runs the requested RAGAS evaluation
  4. Reports results back to EvalHub via HTTP POST to the callback URL

Supported evaluation types:
  - RAG metrics: faithfulness, answer_relevancy, context_precision, etc.
  - Agent metrics: tool_call_accuracy, tool_call_f1, agent_goal_accuracy, topic_adherence
"""

import json
import os
import time
import asyncio
import logging
from typing import Any

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Job spec loading and status reporting
# ---------------------------------------------------------------------------
# In local mode, the EvalHub server:
#   - Writes job.json to /tmp/evalhub-jobs/<job_id>/<index>/<provider>/<benchmark>/meta/job.json
#   - Sets EVALHUB_JOB_SPEC_PATH env var pointing to that file
#   - Sets SERVICE_URL env var for the callback URL (if configured)
# The adapter reads the spec, runs the evaluation, and POSTs results back.

def load_job_spec() -> dict[str, Any]:
    """Load the job spec JSON written by EvalHub.

    The path comes from the EVALHUB_JOB_SPEC_PATH environment variable,
    which the EvalHub local runtime sets automatically when spawning
    the adapter subprocess.
    """
    spec_path = os.environ.get("EVALHUB_JOB_SPEC_PATH", "/meta/job.json")
    logger.info("Loading job spec from %s", spec_path)
    with open(spec_path) as f:
        return json.load(f)


def report_status(
    callback_url: str | None,
    job_id: str,
    benchmark_id: str,
    provider_id: str,
    benchmark_index: int,
    status: str,
    metrics: dict[str, Any] | None = None,
    error_message: str | None = None,
) -> None:
    """Report a status event back to EvalHub.

    In K8s mode, this goes through the sidecar container.
    In local mode, this goes directly to the EvalHub server
    (callback_url = SERVICE_URL = http://localhost:8080).

    The event format matches what EvalHub expects at:
      POST /api/v1/evaluations/jobs/{job_id}/events

    IMPORTANT: The "id" field in the event must be the benchmark ID
    (e.g. "tool_call_accuracy"), NOT the job UUID. EvalHub validates
    this against the job's benchmark list.
    """
    if not callback_url:
        logger.info("No callback URL; status=%s metrics=%s", status, metrics)
        return

    event = {
        "benchmark_status_event": {
            "provider_id": provider_id,
            "id": benchmark_id,
            "benchmark_index": benchmark_index,
            "status": status,
        }
    }
    if metrics:
        event["benchmark_status_event"]["metrics"] = metrics
    if error_message:
        event["benchmark_status_event"]["error_message"] = {"message": error_message}

    url = f"{callback_url}/api/v1/evaluations/jobs/{job_id}/events"
    try:
        resp = requests.post(url, json=event, timeout=30)
        resp.raise_for_status()
        logger.info("Reported status=%s to %s", status, url)
    except requests.RequestException as e:
        logger.warning("Failed to report status: %s", e)


# ---------------------------------------------------------------------------
# Lazy-loaded metric registries
# ---------------------------------------------------------------------------
# RAGAS imports are deferred so the adapter can parse job specs and report
# errors even if a particular metric family is unavailable.

_RAG_METRICS = None
_AGENT_METRICS = None


def _get_rag_metrics() -> dict[str, list]:
    """Lazy-load RAG evaluation metrics."""
    global _RAG_METRICS
    if _RAG_METRICS is not None:
        return _RAG_METRICS

    from ragas.metrics import (
        faithfulness,
        answer_relevancy,
        context_precision,
        context_recall,
        context_entity_recall,
        noise_sensitivity,
    )
    from ragas.metrics._factual_correctness import FactualCorrectness
    from ragas.metrics._answer_similarity import SemanticSimilarity

    _RAG_METRICS = {
        "faithfulness": [faithfulness],
        "answer_relevancy": [answer_relevancy],
        "context_precision": [context_precision],
        "context_recall": [context_recall],
        # RAGAS import uses singular "entity", but we expose plural for clarity
        "context_entities_recall": [context_entity_recall],
        "noise_sensitivity": [noise_sensitivity],
        "factual_correctness": [FactualCorrectness()],
        "semantic_similarity": [SemanticSimilarity()],
        # Composite suites
        "rag_pipeline_evaluation": [faithfulness, answer_relevancy, context_precision, context_recall],
        "retrieval_evaluation": [context_precision, context_recall, context_entity_recall],
        "generation_evaluation": [faithfulness, answer_relevancy, FactualCorrectness(), SemanticSimilarity()],
    }
    return _RAG_METRICS


def _get_agent_metrics() -> dict[str, dict[str, Any]]:
    """Lazy-load agent evaluation metrics.

    Each entry maps a benchmark_id to a dict with:
      - "class": the metric class to instantiate
      - "kwargs": extra keyword args for the constructor
      - "needs_llm": whether the metric requires an evaluator LLM
      - "needs_reference": whether the metric requires a reference field
      - "needs_reference_tool_calls": whether the metric requires reference_tool_calls
    """
    global _AGENT_METRICS
    if _AGENT_METRICS is not None:
        return _AGENT_METRICS

    from ragas.metrics.collections import (
        ToolCallAccuracy,
        ToolCallF1,
        AgentGoalAccuracyWithReference,
        AgentGoalAccuracyWithoutReference,
        TopicAdherence,
    )

    _AGENT_METRICS = {
        "tool_call_accuracy": {
            "class": ToolCallAccuracy,
            "kwargs": {},
            "needs_llm": False,
            "needs_reference": False,
            "needs_reference_tool_calls": True,
        },
        "tool_call_accuracy_flexible": {
            "class": ToolCallAccuracy,
            "kwargs": {"strict_order": False},
            "needs_llm": False,
            "needs_reference": False,
            "needs_reference_tool_calls": True,
        },
        "tool_call_f1": {
            "class": ToolCallF1,
            "kwargs": {},
            "needs_llm": False,
            "needs_reference": False,
            "needs_reference_tool_calls": True,
        },
        "agent_goal_accuracy_with_reference": {
            "class": AgentGoalAccuracyWithReference,
            "kwargs": {},
            "needs_llm": True,
            "needs_reference": True,
            "needs_reference_tool_calls": False,
        },
        "agent_goal_accuracy_without_reference": {
            "class": AgentGoalAccuracyWithoutReference,
            "kwargs": {},
            "needs_llm": True,
            "needs_reference": False,
            "needs_reference_tool_calls": False,
        },
        "topic_adherence": {
            "class": TopicAdherence,
            "kwargs": {"mode": "precision"},
            "needs_llm": True,
            "needs_reference": False,
            "needs_reference_tool_calls": False,
        },
        "topic_adherence_recall": {
            "class": TopicAdherence,
            "kwargs": {"mode": "recall"},
            "needs_llm": True,
            "needs_reference": False,
            "needs_reference_tool_calls": False,
        },
        "topic_adherence_f1": {
            "class": TopicAdherence,
            "kwargs": {"mode": "f1"},
            "needs_llm": True,
            "needs_reference": False,
            "needs_reference_tool_calls": False,
        },
    }
    return _AGENT_METRICS


# ---------------------------------------------------------------------------
# Dataset builders
# ---------------------------------------------------------------------------

def build_rag_dataset(parameters: dict[str, Any]):
    """Build a RAGAS evaluation dataset for RAG benchmarks.

    Accepted parameter shapes:
      1. {"dataset_path": "/path/to/dataset.json"}
      2. {"dataset": {"question": [...], "answer": [...], "contexts": [[...]], "ground_truth": [...]}}
      3. {"hf_dataset": "explodinggradients/amnesty_qa"}
      4. Fallback demo dataset for smoke-testing
    """
    from datasets import Dataset

    if "dataset_path" in parameters:
        with open(parameters["dataset_path"]) as f:
            data = json.load(f)
        return Dataset.from_dict(data)

    if "dataset" in parameters:
        return Dataset.from_dict(parameters["dataset"])

    if "hf_dataset" in parameters:
        from datasets import load_dataset
        return load_dataset(parameters["hf_dataset"], split=parameters.get("hf_split", "eval"))

    logger.warning("No dataset provided; using built-in demo dataset")
    return Dataset.from_dict({
        "question": [
            "What is MLflow?",
            "What is RAGAS used for?",
        ],
        "answer": [
            "MLflow is an open-source platform for managing the ML lifecycle.",
            "RAGAS is used for evaluating RAG pipelines.",
        ],
        "contexts": [
            ["MLflow is an open-source platform for managing the end-to-end machine learning lifecycle."],
            ["RAGAS is a framework for reference-free evaluation of Retrieval Augmented Generation pipelines."],
        ],
        "ground_truth": [
            "MLflow is an open-source platform for managing the ML lifecycle.",
            "RAGAS is a framework for evaluating RAG pipelines without reference data.",
        ],
    })


def build_agent_samples(parameters: dict[str, Any]) -> list[dict[str, Any]]:
    """Build agent evaluation samples from job parameters.

    Each sample represents one multi-turn agent interaction to evaluate.

    Accepted parameter shapes:
      1. {"agent_samples_path": "/path/to/samples.json"} -- JSON file with list of samples
      2. {"agent_samples": [...]} -- inline list of sample dicts
      3. Fallback demo sample for smoke-testing

    Each sample dict should have:
      - "user_input": list of message dicts with "type" (human/ai/tool), "content",
        and optionally "tool_calls" for AI messages
      - "reference" (optional): expected outcome string (for goal accuracy with reference)
      - "reference_tool_calls" (optional): list of expected tool call dicts
      - "reference_topics" (optional): list of topic strings (for topic adherence)
    """
    if "agent_samples_path" in parameters:
        with open(parameters["agent_samples_path"]) as f:
            return json.load(f)

    if "agent_samples" in parameters:
        return parameters["agent_samples"]

    logger.warning("No agent samples provided; using built-in demo sample")
    return [
        {
            "user_input": [
                {"type": "human", "content": "What's the weather in New York?"},
                {"type": "ai", "content": "Let me check that for you.",
                 "tool_calls": [{"name": "weather_check", "args": {"location": "New York"}}]},
                {"type": "tool", "content": "72°F, partly cloudy"},
                {"type": "ai", "content": "It's 72°F and partly cloudy in New York."},
            ],
            "reference": "Provide current weather information for New York",
            "reference_tool_calls": [
                {"name": "weather_check", "args": {"location": "New York"}},
            ],
            "reference_topics": ["weather"],
        }
    ]


def _parse_messages(raw_messages: list[dict]) -> list:
    """Convert raw message dicts into RAGAS message objects."""
    from ragas.messages import HumanMessage, AIMessage, ToolMessage, ToolCall

    messages = []
    for msg in raw_messages:
        msg_type = msg["type"]
        content = msg.get("content", "")

        if msg_type == "human":
            messages.append(HumanMessage(content=content))
        elif msg_type == "ai":
            tool_calls = []
            for tc in msg.get("tool_calls", []):
                tool_calls.append(ToolCall(name=tc["name"], args=tc.get("args", {})))
            messages.append(AIMessage(content=content, tool_calls=tool_calls or None))
        elif msg_type == "tool":
            messages.append(ToolMessage(content=content))
    return messages


def _parse_tool_calls(raw_tool_calls: list[dict]) -> list:
    """Convert raw tool call dicts into RAGAS ToolCall objects."""
    from ragas.messages import ToolCall
    return [ToolCall(name=tc["name"], args=tc.get("args", {})) for tc in raw_tool_calls]


# ---------------------------------------------------------------------------
# Benchmark routing
# ---------------------------------------------------------------------------

AGENT_BENCHMARKS = {
    "tool_call_accuracy", "tool_call_accuracy_flexible",
    "tool_call_f1",
    "agent_goal_accuracy_with_reference", "agent_goal_accuracy_without_reference",
    "topic_adherence", "topic_adherence_recall", "topic_adherence_f1",
}


def is_agent_benchmark(benchmark_id: str) -> bool:
    """Check if a benchmark ID belongs to the agent evaluation category."""
    return benchmark_id in AGENT_BENCHMARKS


# ---------------------------------------------------------------------------
# Evaluation runners
# ---------------------------------------------------------------------------

def run_rag_evaluation(spec: dict[str, Any], callback_url: str | None) -> dict[str, float]:
    """Run a RAG evaluation based on the job spec and return metrics."""
    from ragas import evaluate
    from langchain_openai import ChatOpenAI, OpenAIEmbeddings

    benchmark_id = spec["benchmark_id"]
    model_config = spec["model"]
    parameters = spec.get("parameters", {})

    rag_metrics = _get_rag_metrics()
    metrics = rag_metrics.get(benchmark_id)
    if metrics is None:
        raise ValueError(
            f"Unknown RAG benchmark '{benchmark_id}'. "
            f"Available: {list(rag_metrics.keys())}"
        )

    model_url = model_config["url"]
    model_name = model_config["name"]

    llm = ChatOpenAI(
        model=model_name,
        openai_api_base=model_url,
        openai_api_key=os.environ.get("OPENAI_API_KEY", "no-key"),
        temperature=0,
        max_tokens=parameters.get("max_tokens", 512),
    )

    embeddings = OpenAIEmbeddings(
        model=parameters.get("embedding_model", "text-embedding-ada-002"),
        openai_api_base=parameters.get("embedding_url", model_url),
        openai_api_key=os.environ.get("OPENAI_API_KEY", "no-key"),
    )

    dataset = build_rag_dataset(parameters)

    num_examples = spec.get("num_examples")
    if num_examples and num_examples < len(dataset):
        dataset = dataset.select(range(num_examples))

    logger.info(
        "Running RAG benchmark=%s model=%s examples=%d metrics=%s",
        benchmark_id, model_name, len(dataset),
        [m.name if hasattr(m, "name") else type(m).__name__ for m in metrics],
    )

    result = evaluate(dataset=dataset, metrics=metrics, llm=llm, embeddings=embeddings)

    scores: dict[str, float] = {}
    for key, value in result.items():
        if isinstance(value, (int, float)):
            scores[key] = round(float(value), 4)

    logger.info("RAG evaluation complete: %s", scores)
    return scores


def run_agent_evaluation(spec: dict[str, Any], callback_url: str | None) -> dict[str, float]:
    """Run an agent evaluation based on the job spec and return metrics.

    Agent evaluations use RAGAS's multi-turn metrics (ToolCallAccuracy,
    ToolCallF1, AgentGoalAccuracy, TopicAdherence) which operate on
    conversation traces rather than RAG datasets.
    """
    benchmark_id = spec["benchmark_id"]
    model_config = spec["model"]
    parameters = spec.get("parameters", {})

    agent_metrics = _get_agent_metrics()
    metric_info = agent_metrics.get(benchmark_id)
    if metric_info is None:
        raise ValueError(
            f"Unknown agent benchmark '{benchmark_id}'. "
            f"Available: {list(agent_metrics.keys())}"
        )

    # Build the metric instance
    metric_kwargs = dict(metric_info["kwargs"])
    if metric_info["needs_llm"]:
        from openai import AsyncOpenAI
        from ragas.llms.base import llm_factory

        evaluator_model = parameters.get("evaluator_model", "gpt-4o-mini")
        client = AsyncOpenAI(
            api_key=os.environ.get("OPENAI_API_KEY", "no-key"),
            base_url=parameters.get("evaluator_url", model_config["url"]),
        )
        llm = llm_factory(evaluator_model, client=client)
        metric_kwargs["llm"] = llm

    metric = metric_info["class"](**metric_kwargs)

    # Load agent samples
    samples = build_agent_samples(parameters)

    logger.info(
        "Running agent benchmark=%s samples=%d metric=%s",
        benchmark_id, len(samples), type(metric).__name__,
    )

    # Score each sample and aggregate
    async def _score_all():
        sample_scores = []
        for i, sample_data in enumerate(samples):
            user_input = _parse_messages(sample_data["user_input"])

            score_kwargs: dict[str, Any] = {"user_input": user_input}

            if metric_info["needs_reference"] and "reference" in sample_data:
                score_kwargs["reference"] = sample_data["reference"]

            if metric_info["needs_reference_tool_calls"] and "reference_tool_calls" in sample_data:
                score_kwargs["reference_tool_calls"] = _parse_tool_calls(
                    sample_data["reference_tool_calls"]
                )

            if "reference_topics" in sample_data:
                score_kwargs["reference_topics"] = sample_data["reference_topics"]

            result = await metric.ascore(**score_kwargs)
            score = result.value if hasattr(result, "value") else float(result)
            sample_scores.append(score)
            logger.info("Sample %d/%d score=%.4f", i + 1, len(samples), score)

        return sample_scores

    sample_scores = asyncio.run(_score_all())

    avg_score = round(sum(sample_scores) / len(sample_scores), 4) if sample_scores else 0.0

    scores = {
        benchmark_id: avg_score,
        "num_samples": len(sample_scores),
    }

    # Include per-sample scores for detailed analysis
    for i, s in enumerate(sample_scores):
        scores[f"sample_{i}"] = round(s, 4)

    logger.info("Agent evaluation complete: %s", scores)
    return scores


# ---------------------------------------------------------------------------
# Main entrypoint
# ---------------------------------------------------------------------------

def main() -> None:
    """Adapter entrypoint.

    This is what EvalHub's local runtime calls when it spawns the adapter
    subprocess. The flow is:
      1. Read job.json from EVALHUB_JOB_SPEC_PATH
      2. Route to RAG or agent evaluation based on benchmark_id
      3. Report results back to EvalHub via callback URL
    """
    spec = load_job_spec()

    job_id = spec["id"]
    provider_id = spec["provider_id"]
    benchmark_index = spec.get("benchmark_index", 0)
    benchmark_id = spec["benchmark_id"]

    # callback_url comes from the job spec (set by EvalHub when SERVICE_URL is configured)
    callback_url = spec.get("callback_url")

    # Report that we're starting
    report_status(callback_url, job_id, benchmark_id, provider_id, benchmark_index, "running")

    start = time.time()
    try:
        if is_agent_benchmark(benchmark_id):
            metrics = run_agent_evaluation(spec, callback_url)
        else:
            metrics = run_rag_evaluation(spec, callback_url)

        elapsed = round(time.time() - start, 2)
        metrics["duration_seconds"] = elapsed

        # Report completion with metrics
        report_status(
            callback_url, job_id, benchmark_id, provider_id, benchmark_index,
            "completed", metrics=metrics,
        )
    except Exception as e:
        logger.exception("Evaluation failed")
        report_status(
            callback_url, job_id, benchmark_id, provider_id, benchmark_index,
            "failed", error_message=str(e),
        )
        raise


if __name__ == "__main__":
    main()
