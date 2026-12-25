"""The eSKDUpload (v6.0) momsdeklaration file for "Deklarera via fil" (port of src/lib/reports/vat-eskd-file.ts): the artifact the
user submits, unlike the PDF, which is a reading copy."""

import re
from collections.abc import Mapping
from typing import Any

from api.common.invariants.org_number import format_org_number_display, org_number_key
from api.reports.vat_manual_filing import build_filed_amounts

RUTA_TO_ESKD_TAG: dict[str, str] = {
  "ruta05": "ForsMomsEjAnnan",
  "ruta06": "UttagMoms",
  "ruta07": "UlagMargbesk",
  "ruta08": "HyrinkomstFriv",
  "ruta10": "MomsUtgHog",
  "ruta11": "MomsUtgMedel",
  "ruta12": "MomsUtgLag",
  "ruta20": "InkopVaruAnnatEg",
  "ruta21": "InkopTjanstAnnatEg",
  "ruta22": "InkopTjanstUtomEg",
  "ruta23": "InkopVaruSverige",
  "ruta24": "InkopTjanstSverige",
  "ruta30": "MomsInkopUtgHog",
  "ruta31": "MomsInkopUtgMedel",
  "ruta32": "MomsInkopUtgLag",
  "ruta35": "ForsVaruAnnatEg",
  "ruta36": "ForsVaruUtomEg",
  "ruta37": "InkopVaruMellan3p",
  "ruta38": "ForsVaruMellan3p",
  "ruta39": "ForsTjSkskAnnatEg",
  "ruta40": "ForsTjOvrUtomEg",
  "ruta41": "ForsKopareSkskSverige",
  "ruta42": "ForsOvrigt",
  "ruta50": "MomsUlagImport",
  "ruta60": "MomsImportUtgHog",
  "ruta61": "MomsImportUtgMedel",
  "ruta62": "MomsImportUtgLag",
  "ruta48": "MomsIngAvdr",
  "ruta49": "MomsBetala",
}
"""In the file specification's row order: the import block (rad 29-32) comes before ruta 48 (rad 33), and a file sorted by ruta number is
rejected."""


def _eskd_org_number(org_number: str) -> str:
  """xxxxxx-xxxx; a 12-digit number loses its century. Any other form is an "avvisande fel", so it raises."""
  key = org_number_key(org_number)
  if key is None:
    raise ValueError(f"Ogiltigt organisationsnummer för momsdeklaration (kräver 10 siffror): {org_number}")
  return format_org_number_display(key)


def _eskd_period(period_end: str) -> str:
  """YYYYMM of the period's last month, for a month, a quarter and a beskattningsår alike."""
  match = re.fullmatch(r"([0-9]{4})-([0-9]{2})-[0-9]{2}", period_end)
  if match is None:
    raise ValueError(f"Ogiltigt periodslutdatum för momsdeklaration: {period_end}")
  return match[1] + match[2]


def build_eskd_file(rutor: Mapping[str, Any], options: Mapping[str, str]) -> str:
  """buildESkdFile: the XML of a period ({orgNumber, periodEnd}), CRLF line endings, to be encoded as latin-1. Whole kronor; only the
  rutor with a value, but always MomsBetala, last, with a leading minus on a refund."""
  org_number, period = _eskd_org_number(options["orgNumber"]), _eskd_period(options["periodEnd"])
  amounts = build_filed_amounts(rutor)["amounts"]
  boxes = [f"<{tag}>{amounts[ruta]}</{tag}>" for ruta, tag in RUTA_TO_ESKD_TAG.items() if ruta == "ruta49" or amounts[ruta] != 0]
  lines = [
    '<?xml version="1.0" encoding="ISO-8859-1"?>',
    '<eSKDUpload Version="6.0">',
    f"<OrgNr>{org_number}</OrgNr>",
    "<Moms>",
    f"<Period>{period}</Period>",
    *boxes,
    "</Moms>",
    "</eSKDUpload>",
  ]
  return "".join(f"{line}\r\n" for line in lines)
