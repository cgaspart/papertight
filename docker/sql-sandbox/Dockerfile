# sql-sandbox: runs the SQL that MCP clients send over a DuckDB copy of one team's data, kept in RAM. No database
# login, no provider key, no app code: only DuckDB, Starlette and uvicorn. Compose gives it a read-only root, a tmpfs
# /cache and /tmp, and a network that reaches only the app.
FROM python:3.15-slim

RUN pip install --no-cache-dir duckdb==2.0.1 starlette==1.10.0 uvicorn==0.55.0
COPY sandbox.py /app/sandbox.py
RUN useradd --system --uid 10001 --no-create-home sandbox
USER 10001

CMD ["uvicorn", "sandbox:app", "--app-dir", "/app", "--host", "0.0.0.0", "--port", "8001"]
