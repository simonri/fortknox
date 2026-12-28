"""SIE files as import_export's parser reads them (src/lib/import/sie-parser.ts), as far as an annual report's balance file goes:
stands in for the parser until import_export ports it."""

import re
from datetime import datetime
from decimal import Decimal
from typing import Any

_BALANCES = {"#IB": "openingBalances", "#UB": "closingBalances", "#RES": "resultBalances"}


def _iso(day: str) -> str:
  return datetime.strptime(day, "%Y%m%d").date().isoformat()


def parse_sie_file(content: str) -> dict[str, Any]:
  parsed: dict[str, Any] = {
    "accounts": [],
    "vouchers": [],
    "openingBalances": [],
    "closingBalances": [],
    "resultBalances": [],
    "stats": {"fiscalYearStart": None, "fiscalYearEnd": None},
  }
  for line in content.splitlines():
    label, *fields = [quoted or plain for quoted, plain in re.findall(r'"([^"]*)"|(\S+)', line)] or [""]
    if label in _BALANCES:
      parsed[_BALANCES[label]].append({"yearIndex": int(fields[0]), "account": fields[1], "amount": Decimal(fields[2])})
    elif label == "#KONTO":
      parsed["accounts"].append({"number": fields[0], "name": fields[1]})
    elif label == "#VER":
      parsed["vouchers"].append({"series": fields[0], "number": fields[1]})
    elif label == "#RAR" and fields[0] == "0":
      parsed["stats"] = {"fiscalYearStart": _iso(fields[1]), "fiscalYearEnd": _iso(fields[2])}
  return parsed


def get_effective_opening_balances(parsed: dict[str, Any]) -> dict[str, Any]:
  return {"balances": [balance for balance in parsed["openingBalances"] if balance["yearIndex"] == 0], "derivedFromPriorYearUB": False}


def apply_sie_fiscal_year(parsed: dict[str, Any], period: dict[str, str] | None) -> None:
  if period and not (parsed["stats"]["fiscalYearStart"] and parsed["stats"]["fiscalYearEnd"]):
    parsed["stats"] = {"fiscalYearStart": period["start"], "fiscalYearEnd": period["end"]}
