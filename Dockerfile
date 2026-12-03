FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEVFLOW_TRANSPORT=stdio \
    DEVFLOW_HTTP_HOST=0.0.0.0 \
    DEVFLOW_HTTP_PORT=8000

WORKDIR /app

# Create a non-root user for read-only container execution.
RUN useradd --create-home --shell /bin/bash appuser

COPY pyproject.toml ./
COPY src ./src

RUN pip install --no-cache-dir . && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

ENTRYPOINT ["devflow-mcp"]
