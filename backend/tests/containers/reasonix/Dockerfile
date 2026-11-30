# syntax=docker/dockerfile:1
# Test image: the published Reasonix CLI (npm ships a prebuilt platform binary)
# plus python3 and git for the Tokenomics hook and sidecar. Built by the
# agent_container tests; never shipped.
FROM node:24-slim

ARG REASONIX_VERSION=1.31.4

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 git ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g "reasonix@${REASONIX_VERSION}" \
 && npm cache clean --force \
 && useradd --create-home --uid 10001 agent

USER agent
# Reasonix's own crash-counter telemetry honours DO_NOT_TRACK; nothing to do
# with Tokenomics, but a test image has no business phoning home.
ENV REASONIX_HOME=/home/agent/.reasonix \
    REASONIX_STATE_HOME=/home/agent/.reasonix-state \
    HOME=/home/agent \
    DO_NOT_TRACK=1
WORKDIR /work
