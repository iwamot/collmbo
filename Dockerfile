FROM dhi.io/python:3.14.11-debian13-dev@sha256:2d7d46645faf564051fb39c5cdff3b190157895c284e49b6f3ebe9af031d36eb AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:09e628a94fdb4c287b4e3cb0f4a61ceff2de348a1dfa37ecca2baa03bca6188c /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:793e51433859329ca0777a8f68596f7ba1b8994468cd907250a750f0d097b1ba AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
