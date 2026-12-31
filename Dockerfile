FROM dhi.io/python:3.15.3-debian13-dev@sha256:ce53f8fe77aff375d3ca8559a83d6adbba4ff29b5f9d9e7835a2cb52ab49816d AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:2e2539d9ec8439ba70d1b294131c6a89e847b740b3949afa39b8d1d67c36126b /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:6e6160e495d92b185d5c5b5ec0a1816cce38a056d5cf2ca451ccc31f0b8ffa36 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
