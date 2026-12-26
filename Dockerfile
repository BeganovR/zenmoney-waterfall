FROM node:26-bookworm-slim AS frontend
WORKDIR /frontend
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ .
RUN npm run build

FROM python:3.12-slim AS runtime
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:${PATH}" UV_PYTHON_DOWNLOADS=never
COPY --from=ghcr.io/astral-sh/uv:0.12.23 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
COPY app app
RUN uv sync --locked --no-dev --no-editable --no-cache
COPY alembic.ini .
COPY migrations migrations
COPY --from=frontend /frontend/dist/ frontend/dist/
RUN useradd --create-home app && install -d -o app -g app -m 700 /var/lib/waterfall/auth
USER app
CMD ["uvicorn", "app.interfaces.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

FROM runtime AS demo
USER root
RUN sed -i '/src="https:\/\/telegram.org\//d; s|<title>Водопад</title>|<title>Водопад · Демо</title>|' frontend/dist/index.html
COPY demo/main.py demo.py
USER app
CMD ["python", "demo.py"]

FROM runtime AS production
