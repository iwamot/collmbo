FROM dhi.io/python:3.15.3-debian13-dev@sha256:255ca2822ef35c0d06719b5ea18e6c9d18801eb540a6630886c58eccd5ebb42f AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:9bb04cfde49e3bd09b85f7b4b937f2f4bebb0af94821e2979420f27eeb926d7d /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:b4f7d664c50bffe12d36d597ad8e8ac4e61c51926236b2cfa3a8a6d8e4bdf789 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
