"""Handle <-> UUID, the format itself; port of src/lib/handles/format.ts. Pure functions, no I/O."""

import re
from typing import Any, TypedDict, cast

from api.common.handles.registry import HandleType, handle_resource, resource_for_prefix
from api.common.invariants.uuid import is_uuid

# Anything shaped like a handle: lowercase letters, an underscore, 32 lowercase hex. Shape only: parse_handle also
# requires a known prefix.
_HANDLE_SHAPE = re.compile(r"([a-z]{1,8})_([0-9a-f]{32})")


class ParsedHandle(TypedDict):
  """A parsed handle: its type and the UUID it spells."""

  type: HandleType
  prefix: str
  uuid: str


def _uuid_to_hex(uuid: str) -> str:
  return uuid.replace("-", "").lower()


def _hex_to_uuid(hex_: str) -> str:
  return f"{hex_[0:8]}-{hex_[8:12]}-{hex_[12:16]}-{hex_[16:20]}-{hex_[20:]}"


def to_handle(type_: HandleType, uuid: Any) -> str | None:
  """The handle of a row: `<prefix>_<uuid as 32 lowercase hex>`. None when the value is not a UUID, so a caller can
  never stamp a handle on an id that is not one."""
  if not is_uuid(uuid):
    return None
  return f"{handle_resource(type_).prefix}_{_uuid_to_hex(uuid)}"


def parse_handle(value: Any) -> ParsedHandle | None:
  """The type and UUID a handle names, or None when the value is not a handle of a known prefix."""
  if not isinstance(value, str):
    return None
  match = _HANDLE_SHAPE.fullmatch(value)
  if not match:
    return None
  resource = resource_for_prefix(match[1])
  if resource is None:
    return None
  return {"type": cast(HandleType, resource.type), "prefix": resource.prefix, "uuid": _hex_to_uuid(match[2])}


def handle_pattern(type_: HandleType) -> str:
  """The JSON Schema pattern a type's handles match, for the published spec."""
  return f"^{handle_resource(type_).prefix}_[0-9a-f]{{32}}$"
