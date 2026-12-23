FROM dhi.io/python:3.14.11-debian13-dev@sha256:a01cac474f8cdba56e133a214029c56f764311d920bf8b8770b8d550e1010c8a AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:885c342aab1551a05ea16e734783ae429bca0ccb8febe95017c2aef15aa292b8 /uv /usr/local/bin/uv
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
