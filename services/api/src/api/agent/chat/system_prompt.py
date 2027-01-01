"""The assistant's system prompt (port of src/lib/agent/chat/system-prompt.ts). So far only flattenMemoryContent, ported early by
agent.api.02 for the clarifications of an underlag; agent.api.04 ports the prompt itself."""

from api.common.js_regex import js_re
from api.common.zod import js_trim

_WHITESPACE = js_re(r"\s+", "g")
_MARKER_RUN = js_re(r"[#>`*_|-]{2,}", "g")
# Leading markers only, and only real ones. A Markdown bullet is a dash, star or plus FOLLOWED BY whitespace, so "-50 kr" is not
# one: stripping it would flip the sign of a stored money fact.
_LEADING_MARKERS = js_re(r"^(?:[#>|`]+\s*|[-*+]\s+)+")


def flatten_memory_content(content: str) -> str:
  """flattenMemoryContent: human-typed text on one line, without the Markdown structure that could read as a new prompt section."""
  flat = _WHITESPACE.sub(" ", content)
  flat = _MARKER_RUN.sub(lambda run: run.group()[0], flat)
  return js_trim(_LEADING_MARKERS.sub("", flat, count=1))
