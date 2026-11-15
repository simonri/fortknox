"""TS-behavior fakes for owner-module stubs the tenancy.api.03 cases need (DECISIONS.md tenancy.api.01: faked only
while the stub still raises PortStub, via fake_while_stubbed, so the cases run the real ports once the owners land).

Each fake is the TS function it stands in for, translated line for line.
"""

import calendar
import re

import pytest
from api.bookkeeping import service as bookkeeping_service
from api.parties import service as parties_service
from api.payment_files import service as payment_files_service
from api.tests.tenancy.conftest import fake_while_stubbed
from api.vat import service as vat_service


# src/lib/bankgiro/luhn.ts
def luhn_check_digit(digits: str) -> int:
  total = 0
  for i in range(len(digits) - 1, -1, -1):
    weight = 2 if (len(digits) - 1 - i) % 2 == 0 else 1
    product = int(digits[i]) * weight
    if product > 9:
      product -= 9
    total += product
  return (10 - total % 10) % 10


def luhn_validate(number: str) -> bool:
  if len(number) < 2:
    return False
  return luhn_check_digit(number[:-1]) == int(number[-1])


def validate_bankgiro_number(value: str) -> bool:
  digits = re.sub(r"[-\s]", "", value)
  if not re.fullmatch(r"[0-9]+", digits) or len(digits) not in (7, 8):
    return False
  return luhn_validate(digits)


# src/lib/bookkeeping/validate-period-duration.ts
def parse_date_parts(date_str: str) -> tuple[int, int, int]:
  year, month, day = (int(p) for p in date_str.split("-"))
  return year, month, day


def validate_period_duration(start: str, end: str, *, is_first_period: bool = False) -> str | None:
  sy, sm, sd = parse_date_parts(start)
  ey, em, ed = parse_date_parts(end)
  if end <= start:
    return "Period end must be after period start"
  if sd != 1 and not is_first_period:
    return "Period start must be the 1st of a month: only the company's first fiscal year may start mid-month (BFL 3 kap. 1 and 3 §§)"
  if ed != calendar.monthrange(ey, em)[1]:
    return "Period end must be the last day of a month"
  months = (ey - sy) * 12 + (em - sm) + 1
  if months > 18:
    return f"Period duration {months} months exceeds maximum 18 months (BFL 3 kap.)"
  return None


# src/lib/vat/vat-number.ts
def normalize_vat_number(raw: str) -> str:
  return re.sub(r"[\s-]", "", raw).upper()


def is_valid_swedish_vat_number(value: str) -> bool:
  return re.fullmatch(r"SE[0-9]{12}", value) is not None


def derive_swedish_vat_number(org_number: str | None) -> str | None:
  from api.common.invariants.org_number import normalize_org_number

  canonical = normalize_org_number(org_number)
  return f"SE{canonical}01" if canonical else None


# src/lib/parties/scb/org-number.ts
def is_legal_person_org_number(org_number: str | None) -> bool:
  digits = re.sub(r"[^0-9]", "", org_number or "")
  return len(digits) == 10 and int(digits[2:4]) >= 20


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  """Install every fake whose stub still raises."""
  fake_while_stubbed(monkeypatch, payment_files_service, "luhn_validate", luhn_validate, "18")
  fake_while_stubbed(monkeypatch, payment_files_service, "validate_bankgiro_number", validate_bankgiro_number, "54029681")
  fake_while_stubbed(monkeypatch, bookkeeping_service, "parse_date_parts", parse_date_parts, "2026-01-01")
  fake_while_stubbed(monkeypatch, bookkeeping_service, "validate_period_duration", validate_period_duration, "2026-01-01", "2026-12-31")
  fake_while_stubbed(monkeypatch, vat_service, "normalize_vat_number", normalize_vat_number, "SE1")
  fake_while_stubbed(monkeypatch, vat_service, "is_valid_swedish_vat_number", is_valid_swedish_vat_number, "SE1")
  fake_while_stubbed(monkeypatch, vat_service, "derive_swedish_vat_number", derive_swedish_vat_number, None)
  fake_while_stubbed(monkeypatch, parties_service, "is_legal_person_org_number", is_legal_person_org_number, None)


@pytest.fixture
def owner_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  install(monkeypatch)

