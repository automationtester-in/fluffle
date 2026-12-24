# Build only in the dedicated directory. The fetch steps receive synthetic dependencies.
FROM aquasec/trivy:0.69.3@sha256:bcc376de8d77cfe086a917230e818dc9f8528e3c852f7b1aff648949b6258d1c AS trivy-db
RUN trivy image --cache-dir /opt/trivy --download-db-only --no-progress --disable-telemetry
FROM trivy-db AS trivy
ENV TRIVY_CACHE_DIR=/opt/trivy
USER 65532:65532
WORKDIR /scan
ENTRYPOINT []

FROM ghcr.io/google/osv-scanner:v2.7.1@sha256:a70ffffc2bfd33482953e5d6b64c6fcdb30239717a07b0f0d3ab2859ce3e4cde AS osv
ENV OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY=/opt/osv XDG_CACHE_HOME=/opt/cache
RUN mkdir -p /opt/osv /opt/cache /fixture && cp /osv-scanner /usr/local/bin/osv-scanner \
    && echo "requests==2.34.2" > /fixture/requirements.txt \
    && echo '{"name":"x","version":"1.0.0","lockfileVersion":3,"packages":{"":{"name":"x","version":"1.0.0"},"node_modules/lodash":{"version":"4.17.21"}}}' > /fixture/package-lock.json \
    && ( /osv-scanner scan source --download-offline-databases --offline-vulnerabilities --format json /fixture >/dev/null || test "$?" -eq 1 ) && test -s /opt/osv/osv-scalibr/PyPI/all.zip && test -s /opt/osv/osv-scalibr/npm/all.zip \
    && rm -rf /fixture && chmod -R a+rX /opt/osv /opt/cache
USER 65532:65532
WORKDIR /scan
ENTRYPOINT []
