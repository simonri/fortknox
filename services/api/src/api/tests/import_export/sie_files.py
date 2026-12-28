"""SIE files for the import's tests: as text, and parsed (a ParsedSIEFile dict as api.sie.service.parse_sie_file answers it)."""

from datetime import date
from decimal import Decimal
from typing import Any


def sie(*records: str) -> str:
  return "\n".join(records)


SIE4 = ("#FLAGGA 0", "#SIETYP 4", '#FNAMN "Test AB"')
HEAD = (*SIE4, "#RAR 0 20240101 20241231")
_CHART = ('#KONTO 1510 "Kundfordringar"', '#KONTO 1930 "Företagskonto"', '#KONTO 3001 "Försäljning"', '#KONTO 2611 "Utgående moms 25%"')

VOUCHERS = sie(
  *HEAD,
  *_CHART,
  '#VER A 1 20240115 "Faktura 1001"',
  "{",
  "#TRANS 1510 {} 12500.00",
  "#TRANS 3001 {} -10000.00",
  "#TRANS 2611 {} -2500.00",
  "}",
  '#VER A 2 20240220 "Inbetalning faktura 1001"',
  "{",
  "#TRANS 1930 {} 12500.00",
  "#TRANS 1510 {} -12500.00",
  "}",
)
BALANCES = sie(
  *HEAD,
  "#IB 0 1510 50000.00",
  "#IB 0 1930 100000.00",
  "#IB 0 2440 -150000.00",
  "#UB 0 1510 75000.00",
  "#UB 0 1930 125000.00",
  "#UB 0 2440 -200000.00",
)
UNBALANCED = sie(*HEAD, *_CHART, '#VER A 1 20240115 "Obalanserad"', "{", "#TRANS 1510 {} 10000.00", "#TRANS 3001 {} -5000.00", "}")
OMITTED_NUMBERS = sie(
  *SIE4,
  '#VER "" "" 20240115 "Dagsrapport"',
  "{",
  "#TRANS 1930 {} 10000.00",
  "#TRANS 3001 {} -10000.00",
  "}",
  '#VER "" "" 20240116 "Dagsrapport"',
  "{",
  "#TRANS 1930 {} 2500.00",
  "#TRANS 3001 {} -2500.00",
  "}",
)


def parsed_file(**overrides: Any) -> dict[str, Any]:
  """makeParsedFile: a balanced opening balance of 150 000 kr and one invoice, 2024."""
  return {
    "header": {
      "sieType": 4,
      "flagga": 0,
      "program": "TestProg",
      "programVersion": "1.0",
      "generatedDate": "2024-01-01",
      "format": "PC8",
      "companyName": "Test AB",
      "orgNumber": "5566778899",
      "address": None,
      "fiscalYears": [{"yearIndex": 0, "start": "2024-01-01", "end": "2024-12-31"}],
      "currency": "SEK",
      "kontoPlanType": None,
    },
    "accounts": [{"number": "1510", "name": "Kundfordringar"}, {"number": "1930", "name": "Företagskonto"}, {"number": "2440", "name": "Leverantörsskulder"}],
    "openingBalances": balances(("1510", 50000), ("1930", 100000), ("2440", -150000)),
    "closingBalances": [],
    "resultBalances": [],
    "dimensions": [],
    "dimensionValues": [],
    "vouchers": [voucher("A", 1, ("1510", 12500), ("3001", -10000), ("2611", -2500), description="Faktura 1001")],
    "issues": [],
    "stats": {"totalAccounts": 3, "totalVouchers": 1, "totalTransactionLines": 3, "fiscalYearStart": "2024-01-01", "fiscalYearEnd": "2024-12-31"},
    **overrides,
  }


def balances(*rows: tuple[str, float], year: int = 0) -> list[dict[str, Any]]:
  return [{"yearIndex": year, "account": account, "amount": amount} for account, amount in rows]


def voucher(series: str, number: int, *lines: tuple[str, float], day: date = date(2024, 1, 15), **overrides: Any) -> dict[str, Any]:
  return {
    "series": series,
    "number": number,
    "date": day,
    "description": f"Voucher {series}{number}",
    "lines": [{"account": account, "amount": amount} for account, amount in lines],
    **overrides,
  }


def identity(*accounts: str) -> dict[str, str]:
  return {account: account for account in accounts}


def mapping(source: str, target: str, confidence: float = 1.0, **overrides: Any) -> dict[str, Any]:
  return {
    "sourceAccount": source,
    "sourceName": f"Konto {source}",
    "targetAccount": target,
    "targetName": f"BAS {target}",
    "confidence": confidence,
    "matchType": "exact" if target else "manual",
    "isOverride": False,
    **overrides,
  }


def sek(amount: str) -> Decimal:
  return Decimal(amount)
