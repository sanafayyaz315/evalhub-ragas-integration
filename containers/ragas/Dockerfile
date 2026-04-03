FROM registry.redhat.io/ubi9/python-312:latest

# Set working directory
WORKDIR /app

# Upgrade pip
RUN pip install --no-cache-dir --upgrade pip

# Install Python dependencies
# ragas: core evaluation framework (RAG + agent metrics)
# langchain-openai: LLM/embeddings integration for RAG evaluations
# openai: async client for agent metric evaluations
# datasets: HuggingFace datasets for RAG evaluation data
# requests: HTTP client for reporting status to EvalHub sidecar
RUN pip install --no-cache-dir \
    evalhub-sdk>=0.1.0 \
    ragas>=0.2.0 \
    langchain-openai>=0.1.0 \
    openai>=1.0.0 \
    datasets>=2.14.0 \
    requests>=2.31.0

# Copy adapter script
COPY ragas_adapter.py /app/main.py

# Set entrypoint
ENTRYPOINT ["python", "/app/main.py"]
