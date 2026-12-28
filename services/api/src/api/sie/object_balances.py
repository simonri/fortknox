"""An SIE file's balances per object (port of src/lib/import/sie-object-balances.ts; the rest of it lands with
import_export.api.11)."""

import re

_REFUSED = re.compile(r'["{}]')


def is_valid_registry_code(code: str) -> bool:
  """isValidRegistryCode: the dimension_values.code CHECK, 1-40 characters (UTF-16 units, as `.length`) and none of `"{}`."""
  return 1 <= len(code.encode("utf-16-le", "surrogatepass")) // 2 <= 40 and not _REFUSED.search(code)
