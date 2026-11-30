# syntax=docker/dockerfile:1
# Test image: the real, published Claude Code CLI plus python3 and git for the
# Tokenomics hook. Built by the agent_container tests; never shipped. Pinned to a
# specific release the way dsh and Reasonix are: Claude Code ships frequently
# and its Messages-API request shape (tool schema, beta headers) is worth
# re-verifying deliberately rather than drifting under it.
FROM node:24-slim

ARG CLAUDE_CODE_VERSION=2.1.247

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 git ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
 && npm cache clean --force \
 && useradd --create-home --uid 10001 agent

USER agent
ENV HOME=/home/agent \
    DISABLE_AUTOUPDATER=1 \
    DISABLE_ERROR_REPORTING=1
WORKDIR /work
