FROM dhi.io/python:3.14.11-debian13-dev@sha256:d57d6bd538df965b1ccf7869a248d11916db1ba55faa2f113d7263f84169835f AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:95896c1ca03d224465f5ebbabf582b3f426e9cc070dead4b4a11f04399356f5e /uv /usr/local/bin/uv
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
