FROM dhi.io/python:3.14.11-debian13-dev@sha256:09f6e5caa33cbe3f56085362fe1bc3dd4ecef63c1919d5603a23074d05f9cb70 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:9296eeef1efc263cacff2aa14dee691901d089c3deb4914f91464ebaa384b773 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:ae5650b3446e4af6b9e812cf3dd87d057c3c9a58b496a789a6faf452d60ba5a9 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
