FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY oasis oasis
ENV DB_PATH=/data/oasis.db PYTHONUNBUFFERED=1
# No access log: the MCP address contains its secret.
CMD ["sh", "-c", "exec uvicorn oasis.app:app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log"]
