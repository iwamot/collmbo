FROM dhi.io/python:3.14.11-debian13-dev@sha256:3fc7669d54c2e072fac8ae26907fb29373bd754136185a324dc202b863aead15 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:a4002f6ec03e0290c2b00285a5b67a7825042acd31d7d70625032d7acedcabe3 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:cbf9a2f46b8e97cb1fba89e5efe0adb79bfc61d97b8ed6b86afecacc2ebbd374 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
