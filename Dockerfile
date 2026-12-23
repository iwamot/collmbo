FROM dhi.io/python:3.14.11-debian13-dev@sha256:d57d6bd538df965b1ccf7869a248d11916db1ba55faa2f113d7263f84169835f AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:885c342aab1551a05ea16e734783ae429bca0ccb8febe95017c2aef15aa292b8 /uv /usr/local/bin/uv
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
