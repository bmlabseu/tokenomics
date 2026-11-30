# syntax=docker/dockerfile:1
# Test image: the real, published Gemini CLI plus python3 and git for the Tokenomics
# hook. Built by the agent_container tests; never shipped. Pinned because the
# OTLP-HTTP exporter's endpoint handling and the hooks settings shape both
# moved between minor releases we tested against (an older release posted
# every signal to the bare endpoint instead of `/v1/{signal}` -- see
# tests/agent_e2e/test_gemini_cli_container.py's module docstring).
FROM node:24-slim

ARG GEMINI_CLI_VERSION=0.57.0

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 git ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g "@google/gemini-cli@${GEMINI_CLI_VERSION}" \
 && npm cache clean --force \
 && useradd --create-home --uid 10001 agent

USER agent
ENV HOME=/home/agent
WORKDIR /work
