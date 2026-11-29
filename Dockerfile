FROM dhi.io/python:3.14.10-debian13-dev@sha256:4da8a545683aa049dcdf29c373e9eae24448efccee92eac78a8ced38487e2c32 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.10-debian13-dev@sha256:2086e09c885c7dafb1f7dd98df25383b46dbd9cdda90a8b32ecd9cf0410e1056 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.10-debian13@sha256:12b99f729cdcf34f78402e3f61b2fe3df63f4099416e8e5212e411631e288151 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
