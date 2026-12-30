ARG PYTHON_BASE=python:3.11-slim
FROM ${PYTHON_BASE}

# Prevent Python from writing .pyc files and enable unbuffered output
# so container logs appear immediately.
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Install dependencies first (this layer is cached unless
# requirements.txt changes, making rebuilds fast).
COPY api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code.
COPY api/*.py ./api/
# The API and offline replay share the exact same feature and decision code.
COPY ml/hybrid_diagnosis.py ml/train_selective_diagnosis.py ml/train_diversity_model.py \
     ml/evaluate_search_lab.py ml/evaluate_diversity_lab.py ml/evaluate_request_lab.py \
     ml/request_lab_report.py ./ml/

# Run the ASGI server.  --host 0.0.0.0 makes it reachable from
# outside the container (Docker networking).
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
