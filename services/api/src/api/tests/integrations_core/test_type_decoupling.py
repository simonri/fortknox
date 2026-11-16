"""Port of src/lib/extensions/__tests__/type-decoupling.test.ts (1 case).

The TS asserted that the core types (src/types/index.ts) never import extension code. Their port is
api.common.shared_types; the extension code is the integration contract (api.integrations) and each former
extension's entry point (api.integrations.loader.FIRST_PARTY_ENTRY_POINTS).
"""

import re
from pathlib import Path

import api.common.shared_types as shared_types
from api.integrations.loader import FIRST_PARTY_ENTRY_POINTS


def test_shared_types_must_not_import_integration_code() -> None:
  content = Path(shared_types.__file__).read_text(encoding="utf-8")
  extension_modules = ["api.integrations", *(entry.split(":", 1)[0] for entry in FIRST_PARTY_ENTRY_POINTS.values())]

  extension_imports = [
    line
    for line in content.split("\n")
    if (match := re.match(r"\s*(?:from|import)\s+([\w.]+)", line))
    and any(match.group(1) == module or match.group(1).startswith(module + ".") for module in extension_modules)
  ]

  assert extension_imports == []
