FROM dhi.io/python:3.14.11-debian13-dev@sha256:d57d6bd538df965b1ccf7869a248d11916db1ba55faa2f113d7263f84169835f AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:2cf93c15d82d4995ef5afadf1c25fdb321d23f9bafdf023c8cb7a21717e51dc8 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:d08a9ce2be10e6896abb6bbb3b08e9acd37e84a5a96b3c7a08fd3f78f07d6b09 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
