FROM dhi.io/python:3.14.11-debian13-dev@sha256:3fc7669d54c2e072fac8ae26907fb29373bd754136185a324dc202b863aead15 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:5c968ed9f6f4b58fc5798ef98cbf3af444b6d48aaa2c09d074a787fd301138cc /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:e9cefe3f0cdc9d5991b69ae96442ea023dd38988865bdf56dcc9bb658ca22a39 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
