FROM dhi.io/python:3.14.10-debian13-dev@sha256:7bf1aa8dfe7e482756010c0eb3c343b51fb0d88492c73019d08ee314ed316f0e AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.12-debian13-dev@sha256:9e9406e72959c819221b60fe3ecec393bf32b70b1b722bf74aea9f97229e0260 /uv /usr/local/bin/uv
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
