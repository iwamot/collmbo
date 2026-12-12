FROM dhi.io/python:3.14.11-debian13-dev@sha256:f9742bb6cbf0f3c0cbdf322c87edcfaef99d8f7d5119bb9661c881d8f1df8350 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:7b6b37dbf9743ba0d27e4200e68d1e789ba4a42fb82a994f0e3009aed0192e7d /uv /usr/local/bin/uv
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
