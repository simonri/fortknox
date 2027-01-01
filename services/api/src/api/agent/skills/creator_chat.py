"""The short fields an own flow is built from (port of src/lib/agent-skills/creator-chat.ts): a name, one line on what it does,
steps and rules, and what the user said about it. The AI that saves a flow over MCP (gnubok_create_skill) writes these fields;
the body is built from them, so it always passes the Markdown validator."""

from typing import Literal, TypedDict

from api.common.js_regex import js_re
from api.common.zod import js_trim

_REJECTED = js_re(r"[{}<>`]", "g")
_WHITESPACE = js_re(r"\s+", "g")


class CreatorTurn(TypedDict):
  question: str
  answer: str


class CreatorSummary(TypedDict):
  kind: Literal["summary"]
  name: str
  # One sentence: what the AI does and how often.
  lede: str
  steps: list[str]
  rules: list[str]
  # Two or three short chips: how often, what it covers, who approves.
  facts: list[str]


def clean_text(text: str, max_length: int) -> str:
  """Without what the Markdown validator rejects, on one line, cut at `max_length` UTF-16 units (a character cut in half is
  left out)."""
  flat = js_trim(_WHITESPACE.sub(" ", _REJECTED.sub("", text)))
  return js_trim(flat.encode("utf-16-le", "surrogatepass")[: max_length * 2].decode("utf-16-le", "ignore"))
