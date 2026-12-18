FROM --platform=$BUILDPLATFORM python:3.13.2-slim-bookworm@sha256:6b3223eb4d93718828223966ad316909c39813dee3ee9395204940500792b740

ARG TARGETARCH
ENV HOME=/tmp \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates curl=7.88.1-10+deb12u15 shellcheck=0.9.0-1 \
    && rm -rf /var/lib/apt/lists/*

RUN python -m pip install --no-cache-dir --only-binary=:all: \
      ruff==0.14.10 bandit==1.9.2 \
    && case "$TARGETARCH" in \
      amd64) gitleaks_arch=x64; gitleaks_sha=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb; zizmor_arch=x86_64; zizmor_sha=3e6a301c7a820a2501915f5a9de8c0486da82bdec7965f068477538a98743d43 ;; \
      arm64) gitleaks_arch=arm64; gitleaks_sha=e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080; zizmor_arch=aarch64; zizmor_sha=aa487c792a7cbbe86e4f8dccd3b66de33b3b51813c090aaa0842d7ea08a3fc35 ;; \
      *) echo "unsupported architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac \
    && curl --retry 3 --connect-timeout 10 --max-time 120 -fsSL "https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_${gitleaks_arch}.tar.gz" -o /tmp/gitleaks.tar.gz \
    && echo "$gitleaks_sha  /tmp/gitleaks.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/gitleaks.tar.gz -C /usr/local/bin gitleaks \
    && curl --retry 3 --connect-timeout 10 --max-time 120 -fsSL "https://github.com/zizmorcore/zizmor/releases/download/v1.33.1/zizmor-${zizmor_arch}-unknown-linux-gnu.tar.gz" -o /tmp/zizmor.tar.gz \
    && echo "$zizmor_sha  /tmp/zizmor.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/zizmor.tar.gz -C /usr/local/bin zizmor \
    && rm -f /tmp/gitleaks.tar.gz /tmp/zizmor.tar.gz

USER 65532:65532
WORKDIR /work
