"""Fora's monthly file (port of src/lib/salary/fora/file.ts): uppmärkning and pay for one company and one payment month,
as Fora's "Filspecifikation för uppmärkning av anställda och månatlig lönerapportering" v1.37 (section 4) and its
appendix v2.0 lay it out. The employer uploads it on Fora's Mina sidor.

Pure: the caller (monthly_report) reads the books and decrypts the personnummer; this decides who is in the month and
shapes the JSON.

Re-sending is safe, which is why nothing remembers what was sent. A payroll row replaces what Fora holds for that
payMonth, and a markup with a start date replaces Fora's markups from that date on (appendix 2.4, 3.3), so the file
always carries the employee's current code and the month's full pay, and a correction is the regenerated file.

Who is in the month: every employee with a code whose code applies by the month's last day and who was either employed
during the month or paid in it (a final salary after the last day, appendix 3.7). An employee with an active code and no
payout is reported with payAmount 0: Fora asks for every marked-up worker every month (appendix 3.1).
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from api.common.invariants.org_number import org_number_key
from api.common.js_error import js_slice, js_trim
from api.money import Number, round_to_whole_kronor
from api.salary.deviation_period import month_window

# Fora's `source` (max 40): the system the file comes from. Kept as Accounted sends it (docs/port/FOLLOWUPS.md).
FORA_FILE_SOURCE = "Accounted"

_NAME_MAX = 40
_STREET_MAX = 60
_CITY_MAX = 40

_WHITESPACE = re.compile(r"[\s\ufeff]")
_POSTAL_CODE = re.compile(r"[0-9]{5}")


@dataclass(frozen=True, slots=True, kw_only=True)
class ForaEmployeeInput:
  """One employee with a Fora code, as the month sees them. Dates are YYYY-MM-DD."""

  # employees.id: names the employee in warnings and the summary.
  id: str
  # 12 digits, decrypted.
  personnummer: str
  first_name: str
  last_name: str
  address_line1: str | None
  postal_code: str | None
  city: str | None
  fok_id: str
  fok_start_date: str
  employment_start: str
  employment_end: str | None
  # Fora pay paid out in the month, SEK with öre; None when nothing was paid.
  pay: Number | None


def _compact_date(iso: str) -> str:
  return iso[:10].replace("-", "")


def is_samordningsnummer(personnummer: str) -> bool:
  """Samordningsnummer carry the birth day plus 60 (61-91)."""
  day = personnummer[6:8]
  return day.isdecimal() and 61 <= int(day) <= 91


def _clip(value: str, max_: int) -> str:
  return js_slice(js_trim(value), max_)


def build_fora_file(*, org_number: str, year: int, month: int, employees: Sequence[ForaEmployeeInput], name_key: Callable[[str], Any]) -> dict[str, Any]:
  """`{"ok": True, "file", "payrolls", "warnings"}`: Fora's JSON, what the month reports per employee for the summary the
  user checks, and what they should know before uploading (`{code, message}` plus the fields that let a client word it in
  its own language). `{"ok": False, "issues"}` when something blocks the file.

  `name_key` orders names as localeCompare(..., 'sv') does (api.parties.collation.sv_key)."""
  issues: list[dict[str, Any]] = []
  warnings: list[dict[str, Any]] = []
  organization_number = org_number_key(org_number)
  if not organization_number:
    issues.append(
      {
        "code": "FORA_ORG_NUMBER_MISSING",
        "message": "Företaget saknar organisationsnummer. Lägg in det under Inställningar → Företaget → Företagsuppgifter.",
      }
    )

  window = month_window(year, month)
  pay_month = f"{year}{month:02d}"
  employments: list[dict[str, Any]] = []
  payrolls: list[dict[str, Any]] = []
  summary: list[dict[str, Any]] = []

  for e in sorted(employees, key=lambda e: (name_key(e.last_name), name_key(e.first_name))):
    name = js_trim(f"{e.first_name} {e.last_name}")
    who = {"employee_id": e.id, "employee_name": name}
    paid = e.pay is not None

    if e.fok_start_date > window.end:
      if paid:
        warnings.append(
          {
            "code": "FORA_PAID_BEFORE_CODE_START",
            **who,
            "fok_start_date": e.fok_start_date,
            "message": f"{name} fick lön i månaden, men Fora-koden gäller först från {e.fok_start_date}. Lönen är inte med i filen.",
          }
        )
      continue
    employed_in_month = e.employment_start <= window.end and (e.employment_end is None or e.employment_end >= window.start)
    if not employed_in_month and not paid:
      continue

    address: dict[str, str] | None = None
    # Fora needs an address only for samordningsnummer (spec 4.1, footnote 3).
    if is_samordningsnummer(e.personnummer):
      street = js_trim(e.address_line1 or "")
      postal_code = _WHITESPACE.sub("", e.postal_code or "")
      city = js_trim(e.city or "")
      if not street or not _POSTAL_CODE.fullmatch(postal_code) or not city:
        issues.append(
          {
            "code": "FORA_ADDRESS_REQUIRED",
            **who,
            "message": f"{name} har samordningsnummer, och då kräver Fora en adress. "
            + "Fyll i gatuadress, postnummer (fem siffror) och ort på den anställda.",
          }
        )
        continue
      address = {"streetAddress": _clip(street, _STREET_MAX), "postalCode": postal_code, "city": _clip(city, _CITY_MAX), "countryCode": "SE"}

    pay_amount = int(round_to_whole_kronor(e.pay if e.pay is not None else 0))
    if pay_amount < 0:
      warnings.append(
        {
          "code": "FORA_NEGATIVE_PAY",
          **who,
          "pay_amount": pay_amount,
          "message": f"{name} har negativ bruttolön i månaden ({pay_amount} kr), troligen en rättelse. Filen anger 0 kr: "
          + "rätta i stället den månad som var fel, på Foras Mina sidor eller med en ny fil för den månaden.",
        }
      )
      pay_amount = 0

    person = {"employeeId": e.personnummer, "firstName": _clip(e.first_name, _NAME_MAX), "lastName": _clip(e.last_name, _NAME_MAX)}
    employments.append(
      {
        **person,
        **({"address": address} if address else {}),
        "employmentEndDate": _compact_date(e.employment_end) if e.employment_end else None,
        "markups": [{"fokId": e.fok_id, "startDate": _compact_date(e.fok_start_date)}],
      }
    )
    payrolls.append({**person, "payMonth": pay_month, "payAmount": pay_amount})
    summary.append({**who, "fok_id": e.fok_id, "pay_amount": pay_amount, "employment_end": e.employment_end})

  if not issues and not payrolls:
    issues.append(
      {"code": "FORA_NOTHING_IN_MONTH", "message": "Ingen anställd med Fora-kod var anställd eller fick lön den här månaden."}
      if employees
      else {
        "code": "FORA_NO_CODED_EMPLOYEES",
        "message": "Ingen anställd har en Fora-kod. Lägg in koden (FOK följt av sex siffror, finns på Foras Mina sidor) på de anställda som ska "
        + "rapporteras till Fora.",
      }
    )
  if issues:
    return {"ok": False, "issues": issues}

  report = {"refId": pay_month, "organizationNumber": organization_number, "employments": employments, "payrolls": payrolls}
  return {"ok": True, "file": {"source": FORA_FILE_SOURCE, "reports": [report]}, "payrolls": summary, "warnings": warnings}
