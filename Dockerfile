FROM dhi.io/python:3.14.11-debian13-dev@sha256:9acd777fa1284741006f7dabed2150c2938861ce3b4e675d6d9ef581269a4ba8 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:d1a8c2fa6283dc9e40a4b0e820a9aac4e99948997dac7ea0077f16ec67a468e7 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:753c5a4bd29e9f810a62ece999660d09c1a92c8b2854a13eb646bfb89f8b58a0 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
