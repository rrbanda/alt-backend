FROM python:3.12-slim

WORKDIR /app

# C12: copy application source before the editable install.
# The reference scaffold in intelligence api/Dockerfile has the wrong order.
COPY pyproject.toml .
COPY app/ app/
COPY scripts/ scripts/
COPY migrations/ migrations/
COPY alembic.ini .

RUN pip install --no-cache-dir -e .

EXPOSE 8000

ENV API_HOST=0.0.0.0
CMD ["python", "-m", "app"]
