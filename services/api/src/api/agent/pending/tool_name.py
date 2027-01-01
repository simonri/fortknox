"""The one translation between pending_operations.operation_type ('categorize_transaction') and the name the MCP tools and the live chat stream
carry ('gnubok_categorize_transaction'; port of src/lib/pending-operations/tool-name.ts). The prefix is a wire identifier and keeps its name."""

_TOOL_NAME_PREFIX = "gnubok_"


def operation_type_from_tool_name(tool_name: str) -> str:
  """A name without the prefix is an operation type already, or a tool outside this namespace, and passes through."""
  return tool_name.removeprefix(_TOOL_NAME_PREFIX)


def tool_name_for_operation_type(operation_type: str) -> str:
  """Never prefixes a name twice."""
  return operation_type if operation_type.startswith(_TOOL_NAME_PREFIX) else f"{_TOOL_NAME_PREFIX}{operation_type}"
