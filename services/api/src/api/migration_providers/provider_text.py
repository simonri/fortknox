"""Control characters out of every provider payload (port of src/lib/providers/provider-text.ts, ported early by
import_export.api.03).

Every provider client hands its parsed JSON body through clean_provider_payload before anything else reads it: Postgres
`text` rejects U+0000 outright, so one NUL inside an invoice number made the insert fail and the invoice silently absent
from the import, and the other C0 controls are invisible and never mean anything in a name or a number. Tab, line feed
and carriage return are kept: they are legitimate in free text.
"""

import re
from typing import Any

_UNSAFE_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_provider_text(value: str) -> str:
  return _UNSAFE_CONTROL_CHARACTERS.sub("", value)


def clean_provider_payload(value: Any) -> Any:
  """Every string value of a parsed JSON body, cleaned at any depth in a copy. Object keys are left alone: they come from
  the provider's schema, not from user input."""
  if isinstance(value, str):
    return clean_provider_text(value)
  if isinstance(value, list):
    return [clean_provider_payload(item) for item in value]
  if isinstance(value, dict):
    return {key: clean_provider_payload(item) for key, item in value.items()}
  return value
