"""SRU file generator for the NE-bilaga (enskild näringsidkare). Port of src/lib/reports/ne-bilaga/sru-generator.ts.

A Skatteverket-compliant SRU submission of two files:
- INFO.SRU: submitter metadata (who is filing).
- BLANKETTER.SRU: a single NE blankett block with the balansräkning (B1-B16), the räkenskapsschema (R1-R11) and R12-R14.

The NE-bilaga is an appendix to Inkomstdeklaration 1 (INK1) filed by a physical person, so the identifier is the owner's
PERSONNUMMER (12-digit YYYYMMDDNNNN, to_redovisare12): NOT a juridisk-person org number with the "16" century prefix used by
INK2. A number that is not a person's has no such identity: refused.

The envelope (line endings, sanitising, blankett type, INFO.SRU) is shared with INK2: api.tax.sru.envelope. Encoding: ISO
8859-1, applied by the API route (encode_iso_8859_1). Amounts: integers in hela kronor (öre truncated per SFL 22:1).

Field codes (fältkod -> rad NE) come from BAS-kontogruppen's official coupling table "NE - Inkomst av näringsverksamhet,
Enskilda näringsidkare" (bas.se/kontoplaner/sru/, NE_EJ_K1) and Skatteverket's field-name table (2025P4 and 2026P4 alike).
"""

import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, TypedDict

from api.common.invariants.org_number import FilingIdentityError, swedish_number_kind, to_redovisare12
from api.tax.ne_bilaga.types import NEBalansRuta
from api.tax.sru.envelope import build_info_sru, sru_blankett_type, sru_file, sru_income_year, sru_text
from api.tax.sru.format import sru_amount, sru_date, sru_time

# Räkenskapsårets start-/slutdatum (standard period date fields, shared across blanketter).
_FISCAL_START_CODE = "7011"
_FISCAL_END_CODE = "7012"

NE_BALANS_FIELD_CODES: dict[NEBalansRuta, str] = {
  "B1": "7200",
  "B2": "7210",
  "B3": "7211",
  "B4": "7212",
  "B5": "7213",
  "B6": "7240",
  "B7": "7250",
  "B8": "7260",
  "B9": "7280",
  "B10": "7300",
  "B11": "7320",
  "B12": "7330",
  "B13": "7380",
  "B14": "7381",
  "B15": "7382",
  "B16": "7383",
}

NE_SRU_FIELD_CODES: dict[str, str] = {
  "R1": "7400",
  "R2": "7401",
  "R3": "7402",
  "R4": "7403",
  "R5": "7500",
  "R6": "7501",
  "R7": "7502",
  "R8": "7503",
  "R9": "7504",
  "R10": "7505",
  "R11": "7440",
}

# R12, sida 2: the booked result carried over from R11.
R12_FIELD_CODE = "7600"
# R13 and R14, sida 2: both filed as positive amounts; the form adds R13 and subtracts R14.
R13_FIELD_CODE = "7601"
R14_FIELD_CODE = "7700"


class NESRUSubmission(TypedDict):
  """INFO.SRU and BLANKETTER.SRU, ISO 8859-1 encoded by the route."""

  infoSru: str
  blanketterSru: str
  generatedAt: str


class NESruBlockedError(Exception):
  """The declaration has sruBlockers: the books must be corrected before a file can exist, so both doors answer it as a 422,
  not a generation failure."""

  name = "NESruBlockedError"

  def __init__(self, blockers: list[str]) -> None:
    super().__init__(" ".join(blockers))
    self.blockers = blockers


def _uppgifter(values: Iterable[tuple[str, int]]) -> list[str]:
  """The non-zero fields: zero ones must be omitted."""
  return [f"#UPPGIFT {code} {sru_amount(value)}" for code, value in values if value != 0]


def _blanketter_sru(declaration: Mapping[str, Any], now: datetime, identity12: str) -> str:
  year, balans, rutor, sida2 = declaration["fiscalYear"], declaration["balans"], declaration["rutor"], declaration["sida2"]
  return sru_file(
    [
      f"#BLANKETT {sru_blankett_type('NE', year['end'])}",
      f"#IDENTITET {identity12} {sru_date(now)} {sru_time(now)}",
      f"#NAMN {sru_text(declaration['companyInfo']['companyName'])}",
      f"#UPPGIFT {_FISCAL_START_CODE} {year['start'].replace('-', '')}",
      f"#UPPGIFT {_FISCAL_END_CODE} {year['end'].replace('-', '')}",
      # B1-B16, then R1-R11 and R12, in the field table's order. Sida 2 from R15 on is completed in Skatteverket's e-tjänst
      # after the import.
      *_uppgifter((code, balans[ruta]) for ruta, code in NE_BALANS_FIELD_CODES.items()),
      *_uppgifter((code, rutor[ruta]) for ruta, code in NE_SRU_FIELD_CODES.items()),
      *_uppgifter([(R12_FIELD_CODE, rutor["R11"]), (R13_FIELD_CODE, max(sida2["R13"], 0)), (R14_FIELD_CODE, max(sida2["R14"], 0))]),
      "#BLANKETTSLUT",
      "#FIL_SLUT",
    ]
  )


def generate_ne_sru_submission(declaration: Mapping[str, Any], *, now: datetime | None = None) -> NESRUSubmission:
  """The complete SRU submission (INFO.SRU + BLANKETTER.SRU)."""
  # An account outside every ruta, or an R11 that differs from the booked result, would file a näringsverksamhet that is not
  # the one in the books. Both SRU downloads (dashboard and v1) build here, so this refuses both.
  if declaration["sruBlockers"]:
    raise NESruBlockedError(declaration["sruBlockers"])
  at = now or datetime.now(UTC)
  info = declaration["companyInfo"]

  # Refuse rather than ship a well-formed file with a placeholder #IDENTITET that Skatteverket would reject at upload.
  # to_redovisare12 passes a legal person's number, and an NE has no such filer, so this door asks for a person itself.
  if not info["orgNumber"] or swedish_number_kind(info["orgNumber"]) != "person":
    raise FilingIdentityError
  identity12 = to_redovisare12(info["orgNumber"], info["entityType"])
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
  """The ZIP's name, with the income year (the räkenskapsår's END) so it matches the blankett type for a broken year."""
  org_number = re.sub(r"[^0-9]", "", declaration["companyInfo"]["orgNumber"] or "") or "unknown"
  return f"NE_SRU_{org_number}_{sru_income_year(declaration['fiscalYear']['end'])}.zip"
