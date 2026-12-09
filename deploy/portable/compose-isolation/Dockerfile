# Disposable contract image only. Runtime service integration is deliberately separate.
FROM python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159
COPY build_runtime.py /opt/build_runtime.py
RUN python3 -ISB /opt/build_runtime.py && mkdir -m 0700 /pool
COPY backend.py prove.py /opt/
COPY --chmod=0444 worker.py /opt/ear-python-root/worker.py
USER 0:0
ENTRYPOINT ["/usr/local/bin/python3.12", "-IBS", "/opt/prove.py"]
