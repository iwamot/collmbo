FROM dhi.io/python:3.14.11-debian13-dev@sha256:09f6e5caa33cbe3f56085362fe1bc3dd4ecef63c1919d5603a23074d05f9cb70 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:635f030ccdc5f27ee46511b086d3dc56557d063d1a91615957c16e937777de20 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:814c601ff0877164c0445426671083a73a0c3d72b3d711e502d70bd4db011325 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
