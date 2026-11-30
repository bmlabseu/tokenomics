"""Container-backed end-to-end tests for the coding-agent CLIs (dsh, Reasonix).

These build and run the real published CLIs in Docker against a fake OpenAI-
compatible LLM and a fake Tokenomics backend, then replay whatever the agent
actually sent through the real receiver and writer code. See the module
docstring on `conftest.py` for why this module is marked `agent_container`
and skipped by default.
"""

from __future__ import annotations
