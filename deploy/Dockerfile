FROM ghcr.io/astral-sh/uv:0.12.20 AS uv
FROM python:3.12-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=0
# All workspace manifests must be present even though only storage is installed.
COPY pyproject.toml uv.lock ./
COPY modules/core/framework/contracts/pyproject.toml modules/core/framework/contracts/pyproject.toml
COPY modules/core/framework/primitives/pyproject.toml modules/core/framework/primitives/pyproject.toml
COPY modules/preprocessing/location/contracts/pyproject.toml modules/preprocessing/location/contracts/pyproject.toml
COPY modules/preprocessing/recording/contracts/pyproject.toml modules/preprocessing/recording/contracts/pyproject.toml
COPY modules/preprocessing/librechat/contracts/pyproject.toml modules/preprocessing/librechat/contracts/pyproject.toml
COPY modules/core/storage/client/pyproject.toml modules/core/storage/client/pyproject.toml
COPY modules/core/framework/sdk/pyproject.toml modules/core/framework/sdk/pyproject.toml
COPY modules/core/storage/pyproject.toml modules/core/storage/pyproject.toml
COPY modules/collection/legacy_ear/pyproject.toml modules/collection/legacy_ear/pyproject.toml
COPY modules/collection/librechat/pyproject.toml modules/collection/librechat/pyproject.toml
COPY modules/core/materials/pyproject.toml modules/core/materials/pyproject.toml
COPY modules/core/ingest/pyproject.toml modules/core/ingest/pyproject.toml
COPY modules/preprocessing/recording/pyproject.toml modules/preprocessing/recording/pyproject.toml
COPY modules/preprocessing/location/pyproject.toml modules/preprocessing/location/pyproject.toml
COPY modules/preprocessing/librechat/pyproject.toml modules/preprocessing/librechat/pyproject.toml
COPY modules/preprocessing/recording/interface/pyproject.toml modules/preprocessing/recording/interface/pyproject.toml
COPY modules/applications/habit/pyproject.toml modules/applications/habit/pyproject.toml
COPY modules/applications/sequential_records/pyproject.toml modules/applications/sequential_records/pyproject.toml
COPY modules/core/dependency/pyproject.toml modules/core/dependency/pyproject.toml
COPY modules/core/device_exchange/pyproject.toml modules/core/device_exchange/pyproject.toml
COPY modules/extraction/activity/pyproject.toml modules/extraction/activity/pyproject.toml
COPY modules/core/stock_web/pyproject.toml modules/core/stock_web/pyproject.toml
COPY modules/core/api/pyproject.toml modules/core/api/pyproject.toml
COPY modules/core/llm_gateway/pyproject.toml modules/core/llm_gateway/pyproject.toml
COPY modules/core/framework/contracts/src modules/core/framework/contracts/src
COPY modules/core/framework/primitives/src modules/core/framework/primitives/src
COPY modules/preprocessing/location/contracts/src modules/preprocessing/location/contracts/src
COPY modules/preprocessing/recording/contracts/src modules/preprocessing/recording/contracts/src
COPY modules/preprocessing/librechat/contracts/src modules/preprocessing/librechat/contracts/src
COPY modules/core/storage/client/src modules/core/storage/client/src
COPY modules/core/storage/src modules/core/storage/src
RUN uv sync --locked --package ear-storage --no-dev --no-editable --no-cache

FROM python:3.12-slim AS runtime
WORKDIR /app
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=build /app/.venv /app/.venv
# Non-secret code must remain readable under a private build-context umask.
COPY --chmod=0444 deploy/runtime.py /app/runtime.py
RUN mkdir -p /run/secrets/ear && chown 10001:10001 /run/secrets/ear
USER 10001:10001
EXPOSE 8000
ENTRYPOINT ["python", "/app/runtime.py"]
CMD ["serve", "--host", "0.0.0.0"]
