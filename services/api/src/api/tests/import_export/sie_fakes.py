"""Stand-ins for the SIE parser, mapping suggestions and preview later import_export chunks port, enough for the parse
route's tests. Each is installed only while the real one is still a stub (docs/port/manifest/stubs/import_export.csv), so
the tests move onto the real ones by themselves."""

import shlex
from datetime import date, datetime
from typing import Any
from uuid import UUID

import pytest
from api.sie import service
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def _day(value: str) -> date:
  return datetime.strptime(value, "%Y%m%d").date()


def parse_sie_file(content: str) -> dict[str, Any]:
  parsed: dict[str, Any] = {
    "header": {"companyName": None, "orgNumber": None, "fiscalYears": []},
    **{key: [] for key in ("accounts", "openingBalances", "closingBalances", "resultBalances", "vouchers", "issues")},
  }
  balances = {"#IB": "openingBalances", "#UB": "closingBalances", "#RES": "resultBalances"}
  for line in content.splitlines():
    if not line.startswith("#"):
      continue
    tag, *fields = shlex.split(line)
    if tag == "#FNAMN":
      parsed["header"]["companyName"] = fields[0]
    elif tag == "#ORGNR":
      parsed["header"]["orgNumber"] = fields[0]
    elif tag == "#RAR":
      parsed["header"]["fiscalYears"].append({"yearIndex": int(fields[0]), "start": _day(fields[1]).isoformat(), "end": _day(fields[2]).isoformat()})
    elif tag == "#KONTO":
      parsed["accounts"].append({"number": fields[0], "name": fields[1]})
    elif tag in balances:
      parsed[balances[tag]].append({"yearIndex": int(fields[0]), "account": fields[1], "amount": float(fields[2])})
    elif tag == "#VER":
      parsed["vouchers"].append({"series": fields[0], "number": int(fields[1]), "date": _day(fields[2]), "description": fields[3], "lines": []})
    elif tag == "#TRANS":
      parsed["vouchers"][-1]["lines"].append({"account": fields[0], "amount": float(fields[2])})
  year = next((year for year in parsed["header"]["fiscalYears"] if year["yearIndex"] == 0), {"start": None, "end": None})
  parsed["stats"] = {
    "totalAccounts": len(parsed["accounts"]),
    "totalVouchers": len(parsed["vouchers"]),
    "totalTransactionLines": sum(len(voucher["lines"]) for voucher in parsed["vouchers"]),
    "fiscalYearStart": year["start"],
    "fiscalYearEnd": year["end"],
  }
  return parsed


def validate_sie_file(parsed: dict[str, Any]) -> dict[str, Any]:
  errors = [
    f"Verifikation {voucher['series']}{voucher['number']} balanserar inte"
    for voucher in parsed["vouchers"]
    if round(sum(line["amount"] for line in voucher["lines"]), 2)
  ]
  return {"valid": not errors, "errors": errors, "warnings": [issue["message"] for issue in parsed["issues"]]}


def merge_parsed_sie_files(files: list[dict[str, Any]]) -> dict[str, Any]:
  merged = {**files[-1], "accounts": sorted({a["number"]: a for parsed in files for a in parsed["accounts"]}.values(), key=lambda a: a["number"])}
  for key in ("openingBalances", "closingBalances", "resultBalances", "vouchers", "issues"):
    merged[key] = [row for parsed in files for row in parsed[key]]
  return merged


def build_theater_model(parsed: dict[str, Any]) -> dict[str, Any]:
  return {"totalVouchers": len(parsed["vouchers"]), "years": []}


def sie_accounts_offered_for_mapping(accounts: list[dict[str, Any]], files: list[dict[str, Any]]) -> list[dict[str, Any]]:
  moved = {line["account"] for parsed in files for voucher in parsed["vouchers"] for line in voucher["lines"] if line["amount"]}
  return [account for account in accounts if not account["number"].startswith("0") or account["number"] in moved]


def apply_source_vat_codes(mappings: list[dict[str, Any]], codes: dict[str, str], translate: Any) -> list[dict[str, Any]]:
  def coded(mapping: dict[str, Any]) -> dict[str, Any]:
    number = mapping["sourceAccount"]
    if number != mapping["targetAccount"] or number[0] not in "3456" or number not in codes:
      return mapping
    treatment = translate(codes[number], number)
    facts = {**mapping, "providerVatCode": codes[number], "providerVatTreatment": treatment}
    suggested = {"defaultVatTreatment": treatment, "vatTreatmentReviewed": False, "requiresVatTreatmentReview": True}
    return {**facts, **suggested} if treatment else facts

  return [coded(mapping) for mapping in mappings]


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


def generate_import_preview(parsed: dict[str, Any], mappings: list[dict[str, Any]]) -> dict[str, Any]:
  mapped = sum(1 for mapping in mappings if mapping["targetAccount"])
  return {
    "companyName": parsed["header"]["companyName"],
    "mappingStatus": {"total": len(mappings), "mapped": mapped, "unmapped": len(mappings) - mapped, "lowConfidence": 0},
    "issues": parsed["issues"],
  }


async def precheck_fiscal_period(session: AsyncSession, company_id: UUID, start_date: str, end_date: str) -> dict[str, Any]:
  containing = await session.execute(
    text("SELECT id FROM fiscal_periods WHERE company_id = :c AND period_start <= :s AND period_end >= :e"),
    {"c": company_id, "s": date.fromisoformat(start_date), "e": date.fromisoformat(end_date)},
  )
  found = containing.scalar_one_or_none()
  return {"verdict": "match", "periodId": str(found)} if found else {"verdict": "create", "replacesEmptyPeriodId": None}


async def diagnose_opening_balance_continuity(*_args: Any, **_options: Any) -> None:
  return None


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fakes = {
    "detect_sie_encoding": lambda data: "utf8",
    "decode_sie_file": lambda data: data.decode("utf-8-sig"),
    "parse_sie_file": parse_sie_file,
    "validate_sie_file": validate_sie_file,
    "suggest_sie_mappings": suggest_sie_mappings,
    "generate_import_preview": generate_import_preview,
    "merge_parsed_sie_files": merge_parsed_sie_files,
    "build_theater_model": build_theater_model,
    "sie_accounts_offered_for_mapping": sie_accounts_offered_for_mapping,
    "apply_source_vat_codes": apply_source_vat_codes,
    "precheck_fiscal_period": precheck_fiscal_period,
    "diagnose_opening_balance_continuity": diagnose_opening_balance_continuity,
  }
  for name, fake in fakes.items():
    fake_if_stubbed(monkeypatch, service, name, fake)
