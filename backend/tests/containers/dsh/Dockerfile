# syntax=docker/dockerfile:1
# Test image: the published DeepSeek Harness CLI plus the two things the Tokenomics
# hook needs on a developer machine (python3, git). Built by the agent_container
# tests; never shipped. The version is pinned because dsh is pre-1.0 and its
# plugin/telemetry surface can move between releases.
FROM node:24-slim

ARG DSH_VERSION=0.1.1-rc.2

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 git ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g "@deepseek-ai/dsh@${DSH_VERSION}" \
 && npm cache clean --force \
 && useradd --create-home --uid 10001 agent

USER agent
ENV DSH_HOME=/home/agent/.dsh \
    HOME=/home/agent
WORKDIR /work
