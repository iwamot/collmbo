FROM dhi.io/python:3.14.11-debian13-dev@sha256:5056e9369c13fb67d83fefdf45d80669b165dbe18648aa6e5ce05e8b4560a07d AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:05d3c44c62da4758e33dfdc343bc9868fe8ac5fa2962f80f09f33256d4348ac7 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:619226f2c67077ed3c3eb7d1b99bb1eca74e6f21d7c9fc038c783b52c3b76c9d AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
