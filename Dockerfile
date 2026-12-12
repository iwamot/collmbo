FROM dhi.io/python:3.14.11-debian13-dev@sha256:9acd777fa1284741006f7dabed2150c2938861ce3b4e675d6d9ef581269a4ba8 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:86afcca4b09f18e9b051cf8e6cfb3bc7719b818f7b45faefedd6b0b1df5859aa /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:394ab0d0ba95cb1205b0107faddf553c939a613e8aa656eae010af4544cefb69 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
