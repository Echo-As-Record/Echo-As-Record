# Build-time downloads only. No Docker socket, host Python, host database or runtime installer.
FROM ghcr.io/astral-sh/uv:0.12.20@sha256:100047e74f30778ab704942321a09750d6158739573ff58bf3924085cc6cd2d8 AS uv
FROM python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159 AS base
FROM base AS components
RUN apt-get update && apt-get install -y --no-install-recommends bison build-essential ca-certificates flex perl pkg-config
ADD --checksum=sha256:9cf136a703d8ee2f83465c43be4e9e8e7930c82b0bfba13be7e2537be769ac55 https://ftp.postgresql.org/pub/source/v17.12/postgresql-17.12.tar.bz2 /build/pg.tar.bz2
ADD --checksum=sha256:7035d70262d1ce85d0f58df6530be3eab16c7ebe0eaa4d48868460c796e87cb4 https://github.com/nats-io/nats-server/releases/download/v2.11.15/nats-server-v2.11.15-linux-amd64.tar.gz /build/nats.tar.gz
WORKDIR /build
COPY deploy/portable/native/build_postgres.py deploy/portable/native/build_nats.py ./
RUN --network=none mkdir /bundle && python -B -c 'from pathlib import Path as P; from build_nats import install_nats; from build_postgres import build_postgres; install_nats(P("nats.tar.gz"), P("/bundle")); build_postgres(P("pg.tar.bz2"), P.cwd(), P("/bundle"))'

FROM base AS wheels
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY modules modules
ARG EAR_MODULES=stock
# Share only uv's download/build cache. Locked hashes and the workspace snapshot
# still determine the install; neither the cache nor build tools enter the image.
RUN --mount=type=cache,target=/root/.cache/uv,sharing=locked \
    set -eu; case "$EAR_MODULES" in \
      stock|recording) set -- --extra "$EAR_MODULES" ;; \
      recording-devices) set -- --extra recording --package ear-device-exchange ;; \
      core) set -- ;; *) exit 2 ;; esac; \
    UV_HTTP_TIMEOUT=180 UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=0 \
    uv sync --locked --package ear-api "$@" --no-dev --no-editable
RUN --network=none if [ "${EAR_MODULES%%-*}" = recording ]; then \
    .venv/bin/python -IB modules/core/stock_web/install.py recording_upload; fi
FROM wheels AS installation
COPY deploy/account-runtime/*.py deploy/account-runtime/
COPY deploy/portable/*.py deploy/portable/
COPY deploy/portable/isolation/*.py deploy/portable/isolation/
COPY deploy/portable/native/build_bwrap.py ./
RUN --network=none .venv/bin/python -B -c 'from pathlib import Path as P; from build_bwrap import install_control; install_control(P("deploy"),P("/bundle"))'

FROM base AS jail
COPY deploy/portable/compose-isolation/build_runtime.py /opt/
RUN --network=none python -IBS /opt/build_runtime.py && mkdir -m 0700 /pool && mkdir -m 0755 /link
COPY --from=wheels /app/.venv/lib/python3.12/site-packages /opt/ear-python-root/usr/local/lib/python3.12/site-packages
RUN --network=none python -IBS -c 'from pathlib import Path; p=Path("/opt/ear-python-root/usr/local/lib/python3.12/site-packages"); (p/"_virtualenv.pth").unlink(missing_ok=True); assert not list(p.glob("*.pth"))'
COPY --chmod=0444 deploy/account-runtime/account_model_policy.py /opt/ear-python-root/usr/local/lib/python3.12/site-packages/
COPY --chmod=0444 deploy/portable/service.py /opt/ear-python-root/
# Wheel dependencies in addition to the stock interpreter's ABI closure.
RUN --network=none set -eu; for so in libgcc_s.so.1 libdl.so.2 libpthread.so.0 librt.so.1 libresolv.so.2; do \
    cp -L "/lib/x86_64-linux-gnu/$so" /opt/ear-python-root/lib/x86_64-linux-gnu/; done; \
    chroot --userspec=20000:20000 /opt/ear-python-root /usr/local/bin/python3.12 -IBc 'import runpy; runpy.run_path("/service.py", run_name="probe")'
COPY --chmod=0444 deploy/portable/compose-isolation/backend.py deploy/portable/compose-isolation/ledger.py deploy/portable/compose-isolation/daemon.py /opt/
ENTRYPOINT ["/usr/local/bin/python3.12", "-IBS", "/opt/daemon.py"]

FROM components AS recording-assets
COPY --from=uv /uv /usr/local/bin/uv
COPY modules/preprocessing/recording/runtime /build/recording
COPY deploy/portable/stock_grants.py /build/stock_grants.py
ARG EAR_MODULES=stock
ARG EAR_RECORDING_RUNTIME=none
RUN set -eu; mkdir /assets; case "$EAR_RECORDING_RUNTIME" in \
    none) exit 0 ;; cpu) set -- ;; cuda) set -- --cuda ;; *) exit 2 ;; esac; \
    test "$EAR_MODULES" != core; python -IB /build/recording/build_runtime.py --bundle /assets "$@"; \
    if [ "$EAR_MODULES" = stock ]; then python -IB /build/stock_grants.py /assets; fi

FROM base AS core
COPY --from=recording-assets /assets/ /bundle/
ENV PATH=/app/.venv/bin:$PATH
COPY --from=wheels /app/.venv /app/.venv
COPY --from=components /bundle /bundle
COPY --from=installation /bundle/control /bundle/control
COPY --chmod=0444 deploy/portable/native/cluster.py deploy/portable/compose_server.py /bundle/
RUN --network=none useradd --uid 10001 --user-group --no-create-home ear && mkdir -m 0700 /state && chown 10001:10001 /state
USER 10001:10001
ENTRYPOINT ["/app/.venv/bin/python", "-IB", "/bundle/compose_server.py"]
