FROM dhi.io/python:3.15.3-debian13-dev@sha256:ce53f8fe77aff375d3ca8559a83d6adbba4ff29b5f9d9e7835a2cb52ab49816d AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:c5dffe47b5ace188654d66a6e1e0e74b6347bc621f2d5c10acc279d2307926db /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:50f649ec1daf691d8e6d4717fa99fc73424fa2ded099817f1de431b364108832 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
