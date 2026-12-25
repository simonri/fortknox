"""The declaration the INK2 SRU tests start from: makeDeclaration of src/lib/reports/ink2/__tests__/sru-generator.test.ts."""

import re
from typing import Any

from api.tax.ink2.types import INK2R_ASSET_CODES, INK2R_EQUITY_LIABILITY_CODES, INK2R_INCOME_CODES, INK2CompanyInfo, INK2Declaration

_INK2R_AMOUNTS = {
  "7215": 50_000,
  "7251": 25_000,
  "7281": 100_000,
  "7301": 50_000,
  "7302": 20_000,
  "7365": 30_000,
  "7369": 70_000,
  "7410": 500_000,
  "7513": 100_000,
  "7514": 80_000,
  "7515": 10_000,
  "7517": 5_000,
  "7522": 3_000,
  "7450": 302_000,
}
INK2S_NUMERIC_CODES = ("7650", "7750", "7651", "7652", "7653", "7753", "7754", "7654", "7673", "7763", "7666", "7765", "7670", "7770")


def make_declaration(
  *,
  start: str = "2025-01-01",
  end: str = "2025-12-31",
  ink2: dict[str, Any] | None = None,
  ink2r: dict[str, int] | None = None,
  ink2s: dict[str, Any] | None = None,
  company: dict[str, Any] | None = None,
) -> INK2Declaration:
  """The form of a year with 302 000 kr in profit; every argument overrides the named fields only."""
  company_info: INK2CompanyInfo = {
    "companyName": "Test AB",
    "entityType": "aktiebolag",
    "orgNumber": "556677-8899",
    "addressLine1": "Testgatan 1",
    "postalCode": "11122",
    "city": "Stockholm",
    "email": "test@example.com",
    **(company or {}),  # type: ignore[typeddict-item]
  }
  codes = (*INK2R_ASSET_CODES, *INK2R_EQUITY_LIABILITY_CODES, *INK2R_INCOME_CODES)
  dates = {"7011": "20250101", "7012": "20251231"}
  return {
    "fiscalYear": {"id": "period-1", "name": "Räkenskapsår 2025", "start": start, "end": end, "isClosed": True},
    "ink2": {**dates, "7104": 302_000, "7114": 0, "7132": 0, "7133": 0, **(ink2 or {})},
    "ink2r": {**dict.fromkeys(codes, 0), **_INK2R_AMOUNTS, **(ink2r or {})},
    "ink2s": {**dates, **dict.fromkeys(INK2S_NUMERIC_CODES, 0), "7650": 302_000, "7670": 302_000, **(ink2s or {})},
    "breakdown": {},
    "totals": {"totalAssets": 175_000, "totalEquityLiabilities": 175_000, "operatingResult": 305_000, "aretsResultat": 302_000},
    "companyInfo": company_info,
    "warnings": [],
    "sruBlockers": [],
  }


def extract_block(content: str, prefix: str) -> str:
  """One blankett block of a BLANKETTER.SRU: INK2-, INK2R or INK2S."""
  match = re.search(rf"#BLANKETT {prefix}[^\r\n]*[\s\S]*?#BLANKETTSLUT", content)
  assert match, f"no {prefix} block"
  return match[0]
