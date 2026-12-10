# Maintainer toolchain only. Build on the same glibc baseline used for offline acceptance.
FROM ghcr.io/astral-sh/uv:0.12.20@sha256:100047e74f30778ab704942321a09750d6158739573ff58bf3924085cc6cd2d8 AS uv
FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
RUN apt-get update && apt-get install -y --no-install-recommends \
    bison build-essential ca-certificates flex perl pkg-config \
    meson ninja-build libcap-dev libseccomp2 zlib1g
COPY --from=uv /uv /usr/local/bin/uv
# Build as the release operator, with a verified standalone interpreter mounted at /interpreter.
WORKDIR /src
ENTRYPOINT ["/interpreter/bin/python3.12", "-B", "deploy/portable/native/build.py"]
