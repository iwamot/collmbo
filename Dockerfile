FROM dhi.io/python:3.14.11-debian13-dev@sha256:a01cac474f8cdba56e133a214029c56f764311d920bf8b8770b8d550e1010c8a AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:05d3c44c62da4758e33dfdc343bc9868fe8ac5fa2962f80f09f33256d4348ac7 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:877b2438053ee1d050c4422c332761c80d46c596986a8d5bf73d4a433c9d7740 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
