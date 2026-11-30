# syntax=docker/dockerfile:1
# Test image: the real, published Kimi CLI (a pure-Python pip package) plus
# git for the Tokenomics hook and sidecar. Built by the agent_container tests; never
# shipped. Pinned because kimi-cli ships frequently (the project itself is
# being wound down in favour of Kimi Code, per its own README) and its hook
# schema is documented as Beta.
FROM python:3.13-slim

ARG KIMI_CLI_VERSION=1.49.0

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir "kimi-cli==${KIMI_CLI_VERSION}" \
 && useradd --create-home --uid 10001 agent

USER agent
ENV HOME=/home/agent
WORKDIR /work
