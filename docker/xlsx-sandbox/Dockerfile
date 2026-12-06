FROM python:3.12-slim
RUN pip install --no-cache-dir duckdb==2.0.1 xlsxwriter==3.3.5
COPY runner.py /app/runner.py
# Root gives each job its own uid and cleans up afterwards, with only the five capabilities in Compose.
CMD ["python", "-I", "/app/runner.py", "/jobs"]
