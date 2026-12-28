"""The SKV574008 file of a periodisk sammanställning (port of src/lib/reports/periodisk-sammanstallning-csv.ts):

  SKV574008;
  {orgnr};{period};{kontaktnamn};{telefon};{email}
  {landskod+vatnr};{tjänster};{varor};{trepartshandel};

ISO 8859-1 with CRLF line ends, whole signed kronor, an empty bucket as a blank field. Refused while the report has an
error-level warning."""

import re
from collections.abc import Mapping
from typing import Any, Literal, NamedTuple

type PsCsvReason = Literal["BLOCKING_WARNINGS", "MISSING_FILER_INFO", "INVALID_PERIOD_CODE"]

_CONTACT = ("contact_name", "contact_phone", "contact_email")
_BUCKETS = ("services", "goods", "triangulation")


class PsCsvBuildError(Exception):
  def __init__(self, reason: PsCsvReason, message: str) -> None:
    super().__init__(message)
    self.reason = reason


class PsCsvFile(NamedTuple):
  filename: str
  content: bytes
  mime_type: str


def format_period_code(period_type: str, year: int, period: int) -> str:
  """formatPeriodCode: YYMM for a month ("2505"), YY-Q for a quarter ("25-2")."""
  short_year = f"{year % 100:02d}"
  if period_type == "monthly":
    if not 1 <= period <= 12:
      raise PsCsvBuildError("INVALID_PERIOD_CODE", f"Ogiltig månad: {period}")
    return f"{short_year}{period:02d}"
  if not 1 <= period <= 4:
    raise PsCsvBuildError("INVALID_PERIOD_CODE", f"Ogiltigt kvartal: {period}")
  return f"{short_year}-{period}"


def _field(value: str) -> str:
  """Skatteverket documents no quoting, so a separator inside a value becomes a space."""
  return re.sub(r"[;\r\n]", " ", value).strip()


def build_periodisk_sammanstallning_csv(report: Mapping[str, Any], filer: Mapping[str, str | None]) -> PsCsvFile:
  """buildPeriodiskSammanstallningCsv; `filer` is {organization_number, contact_name, contact_phone, contact_email}."""
  org_number = re.sub(r"[^0-9]", "", filer["organization_number"] or "")
  contact = [filer[key] or "" for key in _CONTACT]
  if not org_number or not all(value.strip() for value in contact):
    raise PsCsvBuildError(
      "MISSING_FILER_INFO",
      "Kontaktuppgifter för skatterapportering saknas. Fyll i namn, telefon och e-post under "
      + "Inställningar → Bokföring → Moms och skatt → Kontaktperson för skatteärenden.",
    )
  blocking = sum(warning["level"] == "error" for warning in report["warnings"])
  if blocking:
    raise PsCsvBuildError("BLOCKING_WARNINGS", f"{blocking} blockerande fel måste åtgärdas innan CSV kan laddas ner.")
  period = report["period"]
  code = format_period_code(period["type"], period["year"], period["period"])

  lines = ["SKV574008;", ";".join(_field(value) for value in (org_number, code, *contact))]
  for row in report["rows"]:
    amounts = [str(int(row[bucket])) if row[bucket] else "" for bucket in _BUCKETS]
    if any(amounts):
      lines.append(";".join([_field(f"{row['country']}{row['vatNumber']}"), *amounts, ""]))
  return PsCsvFile(
    filename=f"Periodisk_sammanstallning_{org_number}_{code.replace('-', 'Q')}.csv",
    content=_latin1("".join(f"{line}\r\n" for line in lines)),
    mime_type="text/csv; charset=iso-8859-1",
  )


def _latin1(content: str) -> bytes:
  """Buffer.from(text, 'latin1'): the low byte of each UTF-16 unit, whatever the character."""
  return content.encode("utf-16-le", "surrogatepass")[::2]
