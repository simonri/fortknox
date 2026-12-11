"""Typed handles (`je_<32 hex>`): the public id format that names the kind of record an id belongs to. Port of
src/lib/handles/index.ts.

registry.py holds the contract (prefixes are permanent), format.py the handle <-> UUID conversion, fields.py and
path.py the request normalisation the v1 wrapper and the MCP dispatcher run.
"""

from api.common.handles.fields import (
  FieldTypeOverrides,
  HandleMismatch,
  NormalizeResult,
  mismatch_for,
  normalize_handle_fields,
  normalize_query_value,
  resolve_id_value,
  type_for_field,
)
from api.common.handles.format import ParsedHandle, handle_pattern, parse_handle, to_handle
from api.common.handles.path import normalize_handle_path, path_param_types
from api.common.handles.registry import (
  HANDLE_RESOURCES,
  HandleResource,
  HandleType,
  handle_resource,
  is_handle_type,
  resource_for_prefix,
  type_for_path_segment,
)

__all__ = [
  "HANDLE_RESOURCES",
  "FieldTypeOverrides",
  "HandleMismatch",
  "HandleResource",
  "HandleType",
  "NormalizeResult",
  "ParsedHandle",
  "handle_pattern",
  "handle_resource",
  "is_handle_type",
  "mismatch_for",
  "normalize_handle_fields",
  "normalize_handle_path",
  "normalize_query_value",
  "parse_handle",
  "path_param_types",
  "resolve_id_value",
  "resource_for_prefix",
  "to_handle",
  "type_for_field",
  "type_for_path_segment",
]
