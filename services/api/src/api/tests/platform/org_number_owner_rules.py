"""The owner rules lib/invariants/org-number.ts reads, for the org-number tests while an owner is a stub.

Each stand-in is the TS definition and steps aside as soon as the owner's real function answers, so the cases then
run against it unchanged: Luhn (purchasing, lib/bankgiro/luhn.ts), the entity-type rule (tenancy,
lib/company/entity-type.ts) and the personnummer century (parties, lib/invariants/personal-number-shape.ts).
"""

from collections.abc import Callable
from datetime import datetime

import pytest
from api.common.dates import today_iso_stockholm
from api.common.js_regex import js_re
from api.common.port_stub import PortStub
from api.companies import service as companies_service
from api.customers import personal_number_shape
from api.payment_files import service as payment_files_service

_NON_DIGIT = js_re(r"\D")


def luhn_validate(number: str) -> bool:
  """lib/bankgiro/luhn.ts luhnValidate: the last digit is the mod-10 check digit of the rest."""
  if len(number) < 2:
    return False
  return luhn_check_digit(number[:-1]) == int(number[-1])


def luhn_check_digit(digits: str) -> int:
  """lib/bankgiro/luhn.ts luhnCheckDigit: the mod-10 check digit of `digits`."""
  total = 0
  for i, ch in enumerate(reversed(digits)):
    digit = int(ch) * (2 if i % 2 == 0 else 1)
    total += digit - 9 if digit > 9 else digit
  return (10 - total % 10) % 10


def expand_personnummer_to_12(value: str, now: datetime | None = None) -> str | None:
  """lib/invariants/personal-number-shape.ts expandPersonnummerTo12 at f55bc8614."""
  trimmed = value.strip()
  digits = _NON_DIGIT.sub("", trimmed)
  if len(digits) == 12:
    return digits
  if len(digits) != 10:
    return None
  yy = int(digits[0:2])
  month = int(digits[2:4])
  day = int(digits[4:6])
  birth_day = day - 60 if day > 60 else day
  today = int(today_iso_stockholm(now).replace("-", ""))
  year = (today // 1_000_000) * 100 + yy
  if year * 10000 + month * 100 + birth_day > today:
    year -= 100
  if "+" in trimmed:
    year -= 100
  return f"{year}{digits[2:]}"


def _answers(fn: Callable[[], object]) -> bool:
  try:
    fn()
  except PortStub:
    return False
  return True


def install_owner_rules(monkeypatch: pytest.MonkeyPatch, now: datetime | None = None) -> None:
  """Stand in for the owners that are still stubs. With `now`, the personnummer century is read on that day (the
  TS tests' fake timers), the owner's function or the stand-in alike."""
  if not _answers(lambda: payment_files_service.luhn_validate("18")):
    monkeypatch.setattr(payment_files_service, "luhn_validate", luhn_validate)
  if not _answers(lambda: companies_service.uses_personnummer_as_org_number("aktiebolag")):
    monkeypatch.setattr(companies_service, "uses_personnummer_as_org_number", lambda entity_type: entity_type == "enskild_firma")
  expand = personal_number_shape.expand_personnummer_to_12
  if not _answers(lambda: expand("8001011231")):
    expand = expand_personnummer_to_12
  if now is not None:
    real = expand
    monkeypatch.setattr(personal_number_shape, "expand_personnummer_to_12", lambda value, at=None: real(value, at or now))
  else:
    monkeypatch.setattr(personal_number_shape, "expand_personnummer_to_12", expand)
