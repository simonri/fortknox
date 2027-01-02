"""The agent's context window, read off the briefing itself (port of src/lib/agent-context/context-window.ts). `describe_context_window` is a stub
(PLAN 4.10) until agent.api.15 part 3, which ports the file."""

from collections.abc import Mapping
from typing import Any

from api.common.js_json import to_js_value
from api.common.port_stub import PortStub
from api.reports.archive_folder import js_stringify_pretty


def briefing_text(briefing: Mapping[str, Any]) -> str:
  """The text the agent reads for a tool result: JSON with two-space indentation (the MCP text block)."""
  return js_stringify_pretty(to_js_value(briefing))


def describe_context_window(briefing: Mapping[str, Any], memory_budget: int) -> dict[str, Any]:
  """The ContextWindow: the briefing (the tool's output, as returned) as the parts of the agent's window, `{scope, total_chars, memory_budget,
  sections}`."""
  raise PortStub("src/lib/agent-context/context-window.ts:describeContextWindow")
