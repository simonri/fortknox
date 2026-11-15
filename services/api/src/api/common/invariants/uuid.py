"""UUID shape, as stored in every `id` column (port of lib/invariants/uuid.ts).

Anchored and case-insensitive; version/variant nibbles are NOT checked (Postgres accepts any hex layout, and fixtures
use non-RFC ids). Used as an injection guard before a server-resolved id goes into a query filter, or to validate a
route parameter before hitting the database.
"""

from typing import Any, TypeGuard

from api.common.js_regex import js_re

UUID_RE = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
UUID_PATTERN = js_re(UUID_RE, "i")
"""`UUID_RE` with the TS's `i` flag and JS semantics (`$` is the end of input, so a trailing newline does not pass)."""


def is_uuid(value: Any) -> TypeGuard[str]:
  return isinstance(value, str) and UUID_PATTERN.search(value) is not None
