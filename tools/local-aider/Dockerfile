FROM --platform=$BUILDPLATFORM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

ENV HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# llama-cpp-python builds its native server extension against this pinned base image.
RUN apt-get update \
    && apt-get install --no-install-recommends -y build-essential cmake git \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install aider-chat==0.86.2 \
    && python -m venv /opt/llama \
    && CMAKE_BUILD_PARALLEL_LEVEL=1 CMAKE_ARGS="-DGGML_NATIVE=OFF -DGGML_OPENMP=OFF" /opt/llama/bin/python -m pip install --no-cache-dir \
      llama-cpp-python[server]==0.3.16

COPY review /opt/fluffle/review
RUN chmod 0555 /opt/fluffle/review \
    && mkdir -p /scan /model \
    && chmod 0555 /scan /model

USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["/opt/fluffle/review"]
