# syntax=docker/dockerfile:1
# Test image: the real, published Goose CLI (a Rust binary, not an npm/pip
# package -- pulled straight from the GitHub release's Linux tarball) plus
# python3 and git for the Tokenomics hook. Built by the agent_container tests;
# never shipped. Pinned because Goose ships frequently and its OTLP/hooks
# surface (crates/goose/src/otel/otlp.rs, the Open Plugins hooks spec) is
# exactly the kind of thing that has moved between releases for every other
# agent in this directory.
FROM debian:bookworm-slim

ARG GOOSE_VERSION=1.48.0
# Supplied by buildx; mapped below to Goose's own release-asset naming
# (`goose-<rust-target>.tar.gz`), which is not the same spelling Docker uses.
ARG TARGETARCH

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates tar python3 git \
 && rm -rf /var/lib/apt/lists/* \
 && case "${TARGETARCH}" in \
      amd64) GOOSE_TARGET=x86_64-unknown-linux-gnu ;; \
      arm64) GOOSE_TARGET=aarch64-unknown-linux-gnu ;; \
      *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
 && curl -fsSL -o /tmp/goose.tar.gz \
      "https://github.com/block/goose/releases/download/v${GOOSE_VERSION}/goose-${GOOSE_TARGET}.tar.gz" \
 && mkdir -p /tmp/goose-extract \
 && tar -xzf /tmp/goose.tar.gz -C /tmp/goose-extract \
 && mv /tmp/goose-extract/goose /usr/local/bin/goose \
 && chmod +x /usr/local/bin/goose \
 && rm -rf /tmp/goose.tar.gz /tmp/goose-extract \
 && useradd --create-home --uid 10001 agent

USER agent
ENV HOME=/home/agent
WORKDIR /work
