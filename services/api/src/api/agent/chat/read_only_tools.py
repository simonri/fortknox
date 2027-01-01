"""Which tools an assistant turn for a read-only member may get (port of src/lib/agent/chat/read-only-tools.ts)."""

from typing import Final

from api.api_keys.scope_catalog import TOOL_SCOPE_MAP, UNSCOPED_TOOLS, scope_kind

# The two bridges carry the scope of the tool they name, which is not known here. Withdrawing a proposal is unscoped because
# ownership is its gate, and a write all the same.
_NEVER: Final = frozenset({"gnubok_call_tool", "gnubok_stage_tool", "gnubok_withdraw_pending_operation"})


def is_read_only_tool(name: str) -> bool:
  """isReadOnlyTool: a read tool by its scope. A tool no catalog knows fails closed."""
  if name in _NEVER:
    return False
  if name in UNSCOPED_TOOLS:
    return True
  scope = TOOL_SCOPE_MAP.get(name)
  return scope is not None and scope_kind(scope) == "read"
