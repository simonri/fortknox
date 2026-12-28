"""Stand-ins for the mapping suggestions, the import theater and the continuity check later import_export chunks port, enough
for the parse route's tests. Each is installed only while the real one is still a stub (docs/port/manifest/stubs/import_export.csv),
so the tests move onto the real ones by themselves."""

from typing import Any

import pytest
from api.sie import service
from api.tests.ledger.owner_fakes import fake_if_stubbed


def build_theater_model(parsed: dict[str, Any]) -> dict[str, Any]:
  return {"totalVouchers": len(parsed["vouchers"]), "years": []}


def suggest_sie_mappings(
  parsed: dict[str, Any], targets: list[dict[str, Any]], stored: list[dict[str, Any]] | None = None, accounts: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
  bas = {target["account_number"]: target["account_name"] for target in targets}
  remembered = {row["source_account"]: row["target_account"] for row in stored or []}
  used = {line["account"] for voucher in parsed["vouchers"] for line in voucher["lines"]}
  used |= {balance["account"] for key in ("openingBalances", "closingBalances", "resultBalances") for balance in parsed[key]}
  mappable = [account for account in (parsed["accounts"] if accounts is None else accounts) if len(account["number"]) == 4]
  unused = [account for account in mappable if account["number"] not in used]
  return {
    "mappings": [
      {
        "sourceAccount": number,
        "sourceName": account["name"],
        "targetAccount": remembered.get(number, number),
        "targetName": bas.get(remembered.get(number, number), account["name"]),
        "confidence": 1.0,
        "matchType": "manual" if number in remembered else "exact" if number in bas else "bas_range",
        "isOverride": number in remembered,
      }
      for account in mappable
      for number in [account["number"]]
    ],
    "excludedSystemAccounts": [],
    "archivedOnlyAccounts": [account for account in parsed["accounts"] if len(account["number"]) != 4],
    "unusedAccounts": [account for account in unused if account["number"] in bas],
    "unusedOwnAccounts": [account for account in unused if account["number"] not in bas],
  }


async def diagnose_opening_balance_continuity(*_args: Any, **_options: Any) -> None:
  return None


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fakes = {
    "suggest_sie_mappings": suggest_sie_mappings,
    "build_theater_model": build_theater_model,
    "diagnose_opening_balance_continuity": diagnose_opening_balance_continuity,
  }
  for name, fake in fakes.items():
    fake_if_stubbed(monkeypatch, service, name, fake)
