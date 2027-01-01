FROM dhi.io/python:3.15.3-debian13-dev@sha256:c44d69644f39ce4fe808d613df618da2d763e7b990b8f472a14bd14ffe088874 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:9bb04cfde49e3bd09b85f7b4b937f2f4bebb0af94821e2979420f27eeb926d7d /uv /usr/local/bin/uv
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
