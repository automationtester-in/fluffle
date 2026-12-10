# syntax=docker/dockerfile:1
# CodeRabbit CLI runner. Install-time tools and credentials stay outside the final image.
FROM debian:bookworm-slim AS runtime

ARG TARGETARCH
RUN --mount=type=cache,id=fluffle-apt-lists-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
    apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git bash util-linux python3 \
 && useradd --create-home --uid 10001 --shell /usr/sbin/nologin coderabbit

FROM runtime AS installer

RUN --mount=type=cache,id=fluffle-apt-lists-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
    apt-get update \
 && apt-get install -y --no-install-recommends curl unzip

# The upstream installer verifies the release's signed checksums before extracting.
ARG CODERABBIT_INSTALL_URL=https://cli.coderabbit.ai/install.sh
ARG CODERABBIT_VERSION=0.9.7
USER coderabbit
RUN curl -fsSL -o /tmp/coderabbit-install.sh "$CODERABBIT_INSTALL_URL" \
 && CODERABBIT_VERSION="$CODERABBIT_VERSION" sh /tmp/coderabbit-install.sh

FROM runtime
COPY --from=installer --chown=coderabbit:coderabbit /home/coderabbit/.local/bin/ /home/coderabbit/.local/bin/
ENV PATH="/home/coderabbit/.local/bin:/usr/local/bin:${PATH}"
COPY --chmod=0555 entrypoint.sh /usr/local/bin/entrypoint.sh

USER coderabbit
WORKDIR /repo
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
