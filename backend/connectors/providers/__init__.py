"""Concrete providers.

Importing this package registers every provider, so `connectors.base.available()`
returns them without callers importing each module. Registration happens in
`BaseProvider.__init_subclass__`, so an import is all it takes.
"""

from connectors.providers import (  # noqa: F401
    anthropic_claude_code,
    bedrock,
    deepseek,
    mistral,
    vertex,
)
