FROM dhi.io/python:3.14.10-debian13-dev@sha256:97a0c68e08541611017c9b9ffcb523026bd7af6ea38d7613cb664f11a3de630c AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:4ea762ec6c5909229f99620cd0115f986090b6195e1dc86c39096bd8c4ad986f /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.10-debian13@sha256:75a3b02152589b901de2ac17af87e0518eed436d27c0211ab86876a31d8c4661 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
