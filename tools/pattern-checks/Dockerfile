FROM python:3.13.2-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3

ARG TARGETARCH

ENV HOME=/tmp \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

RUN python -m pip install --no-cache-dir --only-binary=:all: semgrep==1.190.0

RUN case "$TARGETARCH" in \
      amd64) opengrep_arch=x86; opengrep_sha=c5c4eaa125fb86348107e90faedee4fb8dfcd69b02eede3d035a7dd798e73a74 ;; \
      arm64) opengrep_arch=aarch64; opengrep_sha=135a399a546e555f386dec49fd66ccd4a569245d0e304b0109974c98d97470ca ;; \
      *) echo "unsupported architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac \
    && curl -fsSL "https://github.com/opengrep/opengrep/releases/download/v2.2.0/opengrep_linux_${opengrep_arch}" \
      -o /usr/local/bin/opengrep \
    && echo "$opengrep_sha  /usr/local/bin/opengrep" | sha256sum -c - \
    && chmod 0555 /usr/local/bin/opengrep

COPY rules/opengrep/ /opt/fluffle/rules/opengrep/
COPY rules/semgrep/ /opt/fluffle/rules/semgrep/

USER 65532:65532
WORKDIR /work
