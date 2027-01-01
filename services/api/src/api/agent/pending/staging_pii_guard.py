"""No staged operation carries a plaintext personnummer (src/lib/pending-operations/staging-pii-guard.ts, mcp.api.05; ported ahead with its
body by agent.api.11, whose insert_staged_operation runs it).

pending_operations.params and .preview_data are stored verbatim and rendered in approval UIs. The tools that legitimately receive a
personnummer encrypt it at staging and store only the derived forms (personnummer_encrypted, personal_number_masked, ...), so a tool that
forgets to fails loudly here. Detection is by key, not value: for enskild firma the org number is the owner's personnummer.
"""

from collections.abc import Mapping
from typing import Any, Final, Literal

_FORBIDDEN_KEYS: Final = frozenset({"personnummer", "pnr", "social_security_number", "ssn", "personal_number"})

# Staged payloads are shallow JSON. One too deep to scan could hide a forbidden key, so it is refused.
_MAX_DEPTH: Final = 6


class _TooDeep(Exception):
  pass


def _forbidden_key(value: Any, depth: int) -> str | None:
  if not isinstance(value, Mapping | list | tuple):
    return None
  if depth > _MAX_DEPTH:
    raise _TooDeep
  for key, nested in value.items() if isinstance(value, Mapping) else ((None, item) for item in value):
    if key in _FORBIDDEN_KEYS:
      return str(key)
    hit = _forbidden_key(nested, depth + 1)
    if hit is not None:
      return hit
  return None


def assert_no_plaintext_personnummer(payload: Mapping[str, Any], label: Literal["params", "preview_data"]) -> None:
  """assertNoPlaintextPersonnummer: raise when `payload` carries such a key at any level, or nests too deep to scan."""
  try:
    hit = _forbidden_key(payload, 0)
  except _TooDeep:
    raise ValueError(
      f"Staging blocked: {label} nests deeper than {_MAX_DEPTH} levels and cannot be scanned for plaintext PII. "
      + "Flatten the payload; staged payloads are shallow JSON by design."
    ) from None
  if hit is not None:
    raise ValueError(
      f'Staging blocked: {label} contains plaintext PII key "{hit}". pending_operations must never persist a plaintext personnummer; '
      + "encrypt at staging time (see gnubok_create_employee: personnummer_encrypted + personnummer_last4)."
    )
