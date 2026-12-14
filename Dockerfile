FROM dhi.io/python:3.14.11-debian13-dev@sha256:6c2af1353f6bd40ca3f1fb07edd7bf95ce2c2bdaa87ea4de5cff61a9cd4d6c23 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:7b6b37dbf9743ba0d27e4200e68d1e789ba4a42fb82a994f0e3009aed0192e7d /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:b1b0ac67beb776b470bbd163b2b686753f0ebeefe395f29aaed584fb1c270659 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
