FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY controlled_target.py run_availability_scenario.py run_metric_scenario.py run_log_scenario.py ./

CMD ["python", "controlled_target.py"]
