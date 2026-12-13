FROM ghcr.io/astral-sh/uv:0.13.15-python3.14-trixie-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_PYTHON_DOWNLOADS=never
WORKDIR /app
RUN groupadd --gid 10001 poputka && useradd --uid 10001 --gid 10001 --no-create-home poputka \
    && mkdir /data && chown poputka:poputka /data
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
COPY migrations ./migrations
COPY alembic.ini ./
RUN uv sync --locked --no-dev
USER 10001:10001
CMD ["/app/.venv/bin/poputka"]
