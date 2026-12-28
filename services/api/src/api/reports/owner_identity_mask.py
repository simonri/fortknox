"""The owner's personnummer masked in report JSON served over the machine doors (port of src/lib/reports/owner-identity-mask.ts).

An enskild firma's organisation number is the owner's personnummer, and the NE-bilaga, behandlingshistorik and
bokslutsbilagor carry it. The v1 JSON and MCP get the masked form (GDPR art. 5(1)(c)); the files Skatteverket takes are built
from the unmasked declaration and stay exact. Masking looks for the one known number, in the spellings a Swedish number
takes, never for a pattern."""

import re
from collections.abc import Mapping
from typing import Any, cast


def _digits(value: str) -> str:
  return re.sub(r"[^0-9]", "", value)


def mask_owner_personnummer(value: str | None) -> str | None:
  """maskOwnerPersonnummer: the last four digits as X: 19800101-1234 -> 19800101-XXXX."""
  return None if value is None else _mask(value)


def _mask(value: str) -> str:
  chars = list(value)
  for index in [i for i, char in enumerate(chars) if char in "0123456789"][-4:]:
    chars[index] = "X"
  return "".join(chars)


def _spellings(personnummer: str) -> list[str]:
  """With or without the hyphen and the century, longest first: a 12-digit spelling goes before its 10-digit tail."""
  digits = _digits(personnummer)
  short = digits[2:] if len(digits) == 12 else digits
  forms = [personnummer, digits, short]
  if len(short) == 10:
    forms += [f"{short[:6]}-{short[6:]}", f"{short[:6]}+{short[6:]}"]
  if len(digits) == 12:
    forms.append(f"{digits[:8]}-{digits[8:]}")
  return sorted((form for form in dict.fromkeys(forms) if len(_digits(form)) >= 10), key=len, reverse=True)


def redact_personnummer[T](value: T, personnummer: str | None) -> T:
  """redactPersonnummer: a copy of plain report data with every spelling of `personnummer` in any string masked; the value
  itself when the number is missing or too short to identify anyone."""
  if not personnummer or len(_digits(personnummer)) < 10:
    return value
  masked = [(form, _mask(form)) for form in _spellings(personnummer)]

  def walk(node: Any) -> Any:
    if isinstance(node, str):
      for form, replacement in masked:
        node = node.replace(form, replacement)
      return node
    if isinstance(node, list | tuple):
      return [walk(item) for item in node]
    if isinstance(node, Mapping):
      return {key: walk(item) for key, item in node.items()}
    return node

  return cast(T, walk(value))
