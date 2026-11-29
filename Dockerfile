FROM dhi.io/python:3.14.10-debian13-dev@sha256:7bf1aa8dfe7e482756010c0eb3c343b51fb0d88492c73019d08ee314ed316f0e AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.10-debian13-dev@sha256:694b8d99f88aa36295d9b2152483b9384861f0ffa1c3af78bbb19bbc0df5b563 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.10-debian13@sha256:814e5be216d2488f8df21303580f18d05273068841f0de5e1676e215c074ac5d AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
