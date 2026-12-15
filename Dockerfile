FROM dhi.io/python:3.14.11-debian13-dev@sha256:feea593b5be065bd1293ecfde99624e6ea5dc135c9f41f249240422efcf2ec5c AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:613c4779f375fd0c143ca67beb559737c250543ba77869f36ce5a882e315e1bc /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:e9cefe3f0cdc9d5991b69ae96442ea023dd38988865bdf56dcc9bb658ca22a39 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
