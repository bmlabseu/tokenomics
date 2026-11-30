# syntax=docker/dockerfile:1
# Test image: the real, published OpenAI Codex CLI plus python3 and git for the
# Tokenomics hook (Codex's hook engine is literally called ClaudeHooksEngine, so it
# speaks the same protocol unchanged). Built by the agent_container tests;
# never shipped. Pinned hard: Codex is pre-1.0 (a "research preview") and its
# tool surface has moved between releases we tested against -- the `shell`
# tool became `exec_command` and `OPENAI_BASE_URL` stopped being honoured for
# the built-in provider between 0.57.0 and this pin (see
# tests/agent_e2e/test_codex_container.py's module docstring).
FROM node:24-slim

ARG CODEX_VERSION=0.150.1

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 git ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g "@openai/codex@${CODEX_VERSION}" \
 && npm cache clean --force \
 && useradd --create-home --uid 10001 agent

USER agent
ENV HOME=/home/agent \
    CODEX_HOME=/home/agent/.codex
WORKDIR /work
