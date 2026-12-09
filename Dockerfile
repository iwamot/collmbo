FROM dhi.io/python:3.14.10-debian13-dev@sha256:97a0c68e08541611017c9b9ffcb523026bd7af6ea38d7613cb664f11a3de630c AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:56d4279c89ae9f1a99e78de402bb760a39026a62b07386fca4c9743c71247077 /uv /usr/local/bin/uv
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
