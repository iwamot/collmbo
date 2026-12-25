FROM dhi.io/python:3.14.11-debian13-dev@sha256:2d7d46645faf564051fb39c5cdff3b190157895c284e49b6f3ebe9af031d36eb AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:5dd28b9c7df34d137b8bca1a05e825631e3e13d4cde923d3a2723fa5a0740057 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:bf4416bd7ce36caca8adbcca7d0f1266e908da7d12f9418dd5048b2af7162833 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
