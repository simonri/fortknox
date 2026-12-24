"""The SRU file envelope shared by the INK2 and NE-bilaga generators: line endings, text sanitising, the blankett type's
income year and period suffix, and INFO.SRU. Port of src/lib/reports/sru/envelope.ts, ported early by tax.api.01.

Per Skatteverket's "Teknisk information om filöverföring" as summarised in .claude/skills/swedish-sru-filing
(references/file-format.md §1 INFO.SRU, §2 blankett type and period suffix). ISO 8859-1 encoding is applied by the routes when
they write the files.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import NotRequired, TypedDict

from api.common.js_error import js_slice
from api.companies.branding_config import get_branding
from api.tax.sru.format import sru_date, sru_time

SRU_CRLF = "\r\n"
_PROGRAM_VERSION = "1.0"


def sru_file(lines: Sequence[str]) -> str:
  """A file's lines, CRLF-terminated."""
  return SRU_CRLF.join(lines) + SRU_CRLF


def sru_text(value: str) -> str:
  """Text for an SRU post: '#' is reserved, line breaks become spaces, at most 250 characters (STR_250)."""
  return js_slice(value.replace("#", "").replace("\r", " ").replace("\n", " "), 250)


def sru_income_year(fiscal_year_end: str) -> str:
  """The income year (inkomstår): the calendar year the räkenskapsår ends in."""
  return fiscal_year_end[:4]


def sru_period_suffix(fiscal_year_end: str) -> str:
  """The blankett type's period suffix, from the month the räkenskapsår ENDS in (file-format.md §2, "Period suffix rules"):
  P1 January-April, P2 May-June, P3 July-August, P4 September-December."""
  end_month = int(fiscal_year_end[5:7])
  if 1 <= end_month <= 4:
    return "P1"
  if 5 <= end_month <= 6:
    return "P2"
  return "P3" if 7 <= end_month <= 8 else "P4"


def sru_blankett_type(form: str, fiscal_year_end: str) -> str:
  """The blankett type, e.g. `INK2R-2025P4` for a räkenskapsår ending 2025-12-31."""
  return f"{form}-{sru_income_year(fiscal_year_end)}{sru_period_suffix(fiscal_year_end)}"


class SruSubmitter(TypedDict):
  """Who files: the #MEDIELEV posts of INFO.SRU."""

  # 12 digits: org number with the 16 prefix, or a personnummer.
  identity12: str
  name: str
  addressLine1: NotRequired[str | None]
  postalCode: NotRequired[str | None]
  city: NotRequired[str | None]
  email: NotRequired[str | None]


def build_info_sru(submitter: SruSubmitter, now: datetime) -> str:
  """INFO.SRU, posts in the prescribed order (file-format.md §1). Mandatory posts: #PRODUKT, #FILNAMN, #ORGNR, #NAMN,
  #POSTNR, #POSTORT. #POSTNR is the 5-digit postal code, so a "111 22" written with a space loses it."""
  address = submitter.get("addressLine1")
  email = submitter.get("email")
  return sru_file(
    [
      "#DATABESKRIVNING_START",
      "#PRODUKT SRU",
      f"#SKAPAD {sru_date(now)} {sru_time(now)}",
      f"#PROGRAM {sru_text(get_branding().app_name.lower())} {_PROGRAM_VERSION}",
      "#FILNAMN BLANKETTER.SRU",
      "#DATABESKRIVNING_SLUT",
      "#MEDIELEV_START",
      f"#ORGNR {submitter['identity12']}",
      f"#NAMN {sru_text(submitter['name'])}",
      *([f"#ADRESS {sru_text(address)}"] if address else []),
      f"#POSTNR {''.join((submitter.get('postalCode') or '00000').split())}",
      f"#POSTORT {sru_text(submitter.get('city') or 'Okänd')}",
      *([f"#EMAIL {sru_text(email)}"] if email else []),
      "#MEDIELEV_SLUT",
    ]
  )
