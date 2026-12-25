"""SRU file generator for INK2. Port of src/lib/reports/ink2/sru-generator.ts, ported early by tax.api.01.

A Skatteverket-compliant SRU submission consists of INFO.SRU (submitter metadata) and BLANKETTER.SRU (three blankett blocks:
INK2, INK2R, INK2S). The envelope (line endings, sanitising, blankett type, INFO.SRU) is shared with the NE-bilaga:
api.tax.sru.envelope.

- Encoding: ISO 8859-1 (handled by the API route when writing the response).
- Amounts: integers in hela kronor, no decimals, no thousands separators.
- Org number: 12 digits with century prefix 16 for juridisk person (to_redovisare12, the one conversion every filing shares).
"""

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from api.common.invariants.org_number import to_redovisare12
from api.tax.ink2.types import INK2R_ASSET_CODES, INK2R_EQUITY_LIABILITY_CODES, INK2R_INCOME_CODES, SRUSubmission
from api.tax.sru.envelope import build_info_sru, sru_blankett_type, sru_file, sru_text
from api.tax.sru.format import sru_amount, sru_date, sru_time

_INK2_FIELDS = ("7104", "7114", "7132", "7133")
_INK2S_FIELDS = ("7650", "7750", "7651", "7652", "7653", "7753", "7754", "7654", "7673", "7666", "7765", "7763", "7670", "7770")


class Ink2SruBlockedError(Exception):
  """The declaration has sruBlockers: the books or the mapping must be corrected before a file can exist, so every door
  answers it as a 422, not a generation failure (the NE-bilaga's NESruBlockedError, the same rule)."""

  name = "Ink2SruBlockedError"

  def __init__(self, blockers: list[str]) -> None:
    super().__init__(" ".join(blockers))
    self.blockers = blockers


def _fields(section: Mapping[str, Any], codes: Iterable[str]) -> list[str]:
  """The non-zero fields, in Skatteverket's order."""
  return [f"#UPPGIFT {code} {sru_amount(section[code])}" for code in codes if section.get(code)]


def _blanketter_sru(declaration: Mapping[str, Any], now: datetime, identity12: str) -> str:
  name = sru_text(declaration["companyInfo"]["companyName"])
  end = declaration["fiscalYear"]["end"]
  ink2, ink2s = declaration["ink2"], declaration["ink2s"]
  blocks: list[tuple[str, Mapping[str, Any], list[str]]] = [
    ("INK2", ink2, _fields(ink2, [code for code in _INK2_FIELDS if ink2[code] > 0])),
    ("INK2R", ink2, _fields(declaration["ink2r"], (*INK2R_ASSET_CODES, *INK2R_EQUITY_LIABILITY_CODES, *INK2R_INCOME_CODES))),
    ("INK2S", ink2s, _fields(ink2s, _INK2S_FIELDS)),
  ]
  lines: list[str] = []
  for index, (form, dates, fields) in enumerate(blocks):
    lines += [
      f"#BLANKETT {sru_blankett_type(form, end)}",
      # Each blankett gets a unique timestamp.
      f"#IDENTITET {identity12} {sru_date(now)} {sru_time(now + timedelta(seconds=index))}",
      f"#NAMN {name}",
      f"#UPPGIFT 7011 {dates['7011']}",
      f"#UPPGIFT 7012 {dates['7012']}",
      *fields,
      "#BLANKETTSLUT",
    ]
  return sru_file([*lines, "#FIL_SLUT"])


def generate_sru_submission(declaration: Mapping[str, Any], *, now: datetime | None = None) -> SRUSubmission:
  """The complete SRU submission (INFO.SRU + BLANKETTER.SRU)."""
  # A form that does not tie to the books would file figures that are not the company's. Every SRU door builds here, so this
  # refuses them all.
  if declaration["sruBlockers"]:
    raise Ink2SruBlockedError(declaration["sruBlockers"])
  at = now or datetime.now(UTC)
  info = declaration["companyInfo"]
  identity12 = to_redovisare12(info["orgNumber"] or "", info["entityType"])
  return {
    "infoSru": build_info_sru(
      {
        "identity12": identity12,
        "name": info["companyName"],
        "addressLine1": info["addressLine1"],
        "postalCode": info["postalCode"],
        "city": info["city"],
        "email": info["email"],
      },
      at,
    ),
    "blanketterSru": _blanketter_sru(declaration, at, identity12),
    "generatedAt": at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
  }


def get_zip_filename(declaration: Mapping[str, Any]) -> str:
  org_number = (declaration["companyInfo"]["orgNumber"] or "").replace("-", "") or "unknown"
  return f"INK2_SRU_{org_number}_{declaration['fiscalYear']['start'][:4]}.zip"
