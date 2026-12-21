# syntax=docker/dockerfile:1
# CodeRabbit CLI runner. Install-time tools and credentials stay outside the final image.
# The base is pinned to the multi-architecture index digest of debian:bookworm-slim; Dependabot proposes updates.
FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c AS runtime

ARG TARGETARCH
RUN --mount=type=cache,id=fluffle-apt-lists-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
    apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git bash util-linux python3 \
 && useradd --create-home --uid 10001 --shell /usr/sbin/nologin coderabbit

FROM runtime AS installer

RUN --mount=type=cache,id=fluffle-apt-lists-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
    apt-get update \
 && apt-get install -y --no-install-recommends curl unzip

# The installer for the pinned release must match its recorded SHA-256 before it runs; any other script
# fails the build. The installer then verifies the release's signed checksums before extracting.
# Bumping CODERABBIT_VERSION means recording the new release installer's SHA-256 too (docs/CODERABBIT.md).
ARG CODERABBIT_VERSION=0.9.7
ARG CODERABBIT_INSTALL_SHA256=748d55d713d0f17685bd68204a451f318b8bab814ac548d7a054740eb4c3a46f
ARG CODERABBIT_INSTALL_URL=https://cli.coderabbit.ai/releases/${CODERABBIT_VERSION}/install.sh
USER coderabbit
RUN curl -fsSL -o /tmp/coderabbit-install.sh "$CODERABBIT_INSTALL_URL" \
 && echo "$CODERABBIT_INSTALL_SHA256  /tmp/coderabbit-install.sh" | sha256sum -c - \
 && CODERABBIT_VERSION="$CODERABBIT_VERSION" sh /tmp/coderabbit-install.sh

FROM runtime
COPY --from=installer --chown=coderabbit:coderabbit /home/coderabbit/.local/bin/ /home/coderabbit/.local/bin/
ENV PATH="/home/coderabbit/.local/bin:/usr/local/bin:${PATH}"
COPY --chmod=0555 entrypoint.sh /usr/local/bin/entrypoint.sh

USER coderabbit
WORKDIR /repo
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
