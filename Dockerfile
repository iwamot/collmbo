FROM dhi.io/python:3.14.11-debian13-dev@sha256:968bc60c7379ce511272f77117fcdfe218da54614f5567ad1be9ab4cd35c52e1 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:1f791f62c3a5db7414f91b7589292578e3765fa6028ad04534dce2d2f429a6e6 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.14.11-debian13@sha256:cbf9a2f46b8e97cb1fba89e5efe0adb79bfc61d97b8ed6b86afecacc2ebbd374 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY config/ /app/config/
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]
