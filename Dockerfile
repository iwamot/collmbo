FROM dhi.io/python:3.14.11-debian13-dev@sha256:5056e9369c13fb67d83fefdf45d80669b165dbe18648aa6e5ce05e8b4560a07d AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:95896c1ca03d224465f5ebbabf582b3f426e9cc070dead4b4a11f04399356f5e /uv /usr/local/bin/uv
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
