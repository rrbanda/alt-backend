FROM python:3.12-slim

WORKDIR /app

# C12: copy application source before the editable install.
# The reference scaffold in intelligence api/Dockerfile has the wrong order.
COPY pyproject.toml .
COPY app/ app/
COPY migrations/ migrations/
COPY alembic.ini .

RUN pip install --no-cache-dir -e .

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
