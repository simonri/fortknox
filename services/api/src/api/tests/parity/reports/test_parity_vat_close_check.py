"""The VAT close check and the VAT report against Node (docs/port/tools/parity/record_reports_vat_close_check.py): the reads answer from
the case, as reports_vat_close_check_stand_ins.ts does; every finding, deadline, comparison and sentence is the port's own."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
from functools import partial
from typing import Any

import pytest
from api.common.js_error import error_message
from api.common.js_json import to_js_value
from api.parties.collation import SvKey
from api.reconciliation import bank_reconciliation
from api.reconciliation.cash_account_scope import CashAccountScope
from api.reports import periodisk_sammanstallning, rc_basis_gaps, vat_close_check, vat_report
from api.reports.missing_underlag_errands import MissingUnderlagErrands
from api.reports.repository import VatCloseCheckRepository
from api.reports.vat_period_args import parse_vat_period_args
from api.reports.vat_settlement_account_drift import SettlementFloor, SettlementFloors, settlement_account_drift
from api.vat import check_review_store, kontantmetod_cutoff_vat_facts
from api.vat.check_reviews import vat_check_fingerprint


def decimals(value: Any) -> Any:
  """The numbers as the port holds them: amounts are Decimals, counts and periods ints."""
  if isinstance(value, float):
    return Decimal(str(value))
  if isinstance(value, dict):
    return {key: decimals(inner) for key, inner in value.items()}
  return [decimals(inner) for inner in value] if isinstance(value, list) else value


def settlement_drift(books: dict[str, Any], as_of: str, label_key: SvKey) -> Any:
  known = {name: {a: SettlementFloor(f["date"], f["entryIds"]) for a, f in floors.items()} for name, floors in books["floors"].items()}
  rows: Any = [{**row, "debit": Decimal(str(row["debit"])), "credit": Decimal(str(row["credit"]))} for row in books["rows"]]
  return settlement_account_drift(rows, as_of, books["cutover"], label_key, SettlementFloors(known["asOf"], known["cutover"]))


class Session:
  @asynccontextmanager
  async def begin_nested(self) -> AsyncIterator[None]:
    yield


class Reads:
  """What each read answers in one case. A source in `unread` fails."""

  def __init__(self, world: dict[str, Any], label_key: SvKey) -> None:
    self.label_key = label_key
    self.world = decimals(world)

  def read(self, source: str, answer: Any) -> Any:
    if source in self.world["unread"]:
      raise RuntimeError(f"{source} down")
    return answer

  async def declaration(self, _session: Any, _company: Any, _type: str, year: int, period: int) -> dict[str, Any]:
    declaration = self.world["declaration"]
    if (declaration["period"]["year"], declaration["period"]["period"]) == (year, period):
      return {"declaration": declaration, "periodSource": self.world["periodSource"], "settlementShapedEntries": self.world["shaped"]}
    previous = {**declaration, "rutor": self.read("previous", self.world["previousRutor"])}
    return {"declaration": previous, "periodSource": "calendar", "settlementShapedEntries": []}

  async def lines(self, _session: Any, ids: list[str], *_: Any) -> list[dict[str, Any]]:
    return [{"journal_entry_id": entry} for entry in self.world["onNetAccount"] if entry in ids]

  async def gaps(self, *_: Any, **__: Any) -> Any:
    return self.read("gaps", self.world["gaps"])

  async def cutoff(self, *_: Any) -> Any:
    return self.world["cutoff"]

  async def reviews(self, session: Any, company: Any, *_: Any, **__: Any) -> Any:
    declaration = self.world["declaration"]
    verdict = await vat_close_check.vat_filing_verdict(session, company, declaration, kontantmetod_cutoff=self.world["cutoff"])
    mark = {"reviewed_at": "2026-10-01T08:00:00.000Z", "reviewed_by": "user-1", "reviewed_by_label": "Anna", "note": None, "source": "web"}
    reviews = [
      {"check_code": check["code"], "fingerprint": vat_check_fingerprint(check, {"declaration": declaration, "gaps": self.world["gaps"]}), **mark}
      for check in verdict["checks"]
      if check["code"] in self.world["reviewed"]
    ]
    return self.read("reviews", reviews)

  async def scope(self, *_: Any) -> CashAccountScope:
    return CashAccountScope(self.world["scope"]["accountNumber"], "SEK", "ca-1", True, True)

  async def reconciliation(self, *_: Any) -> Any:
    return self.world["reconciliation"]

  async def unbooked(self, *_: Any, **__: Any) -> Any:
    return {"total": self.world["unbooked"]}

  async def sales(self, *_: Any) -> Any:
    return self.read("sales", self.world["sales"])

  async def underlag(self, _session: Any, _company: Any, _since: str, _least: int, limit: int, offset: int, _until: str) -> Any:
    return {"ok": True, "total_count": self.world["underlagTotal"], "verifikat": self.world["underlag"][offset : offset + limit]}

  async def errands(self, *_: Any) -> Any:
    return self.read("errands", self.world["errands"])

  async def label_order(self, *_: Any) -> SvKey:
    return self.label_key

  async def drift(self, _session: Any, _company: Any, as_of: str) -> Any:
    return self.read("drift", settlement_drift(self.world["settlement"], as_of, self.label_key))

  async def settings(self) -> Any:
    return self.world["settings"]

  async def tagged(self, *_: Any) -> Any:
    return self.world["tagged"]

  async def unattested(self, *_: Any) -> Any:
    return self.world["unattested"]

  async def no_status(self, *_: Any, **__: Any) -> None:
    return None

  def install(self, patch: pytest.MonkeyPatch) -> None:
    patch.setattr(vat_report, "compute_vat_declaration", self.declaration)
    patch.setattr(vat_report, "sv_numeric_key", self.label_order)
    patch.setattr(vat_report, "fetch_lines_by_entry_ids", self.lines)
    patch.setattr(vat_report, "build_range_data_status", self.no_status)
    patch.setattr(rc_basis_gaps, "find_rc_basis_gaps", self.gaps)
    patch.setattr(kontantmetod_cutoff_vat_facts, "fetch_kontantmetod_cutoff_vat_facts", self.cutoff)
    patch.setattr(check_review_store, "list_vat_check_reviews", self.reviews)
    patch.setattr(periodisk_sammanstallning, "find_unattributed_eu_sales", self.sales)
    patch.setattr(bank_reconciliation, "get_reconciliation_status", self.reconciliation)
    patch.setattr(vat_close_check, "resolve_cash_account_scope", self.scope)
    patch.setattr(vat_close_check, "count_unbooked_bank_transactions", self.unbooked)
    patch.setattr(vat_close_check, "verifikat_without_documents", self.underlag)
    patch.setattr(vat_close_check, "MISSING_UNDERLAG_ERRANDS", MissingUnderlagErrands("inbox", 250, self.errands))
    patch.setattr(vat_close_check, "compute_settlement_account_drift", self.drift)
    patch.setattr(vat_close_check, "today_iso_stockholm", lambda: self.world["today"])
    patch.setattr(VatCloseCheckRepository, "settings", self.settings)
    patch.setattr(VatCloseCheckRepository, "tagged_settlements", self.tagged)
    patch.setattr(VatCloseCheckRepository, "count_unattested_supplier_invoices", self.unattested)


def close_check(world: dict[str, Any], label_key: SvKey) -> dict[str, Any]:
  asked = {"period_type": world["declaration"]["period"]["type"], **{key: world["declaration"]["period"][key] for key in ("year", "period")}}

  async def both() -> dict[str, Any]:
    session: Any = Session()
    return {
      "check": await vat_close_check.compute_vat_close_check(session, "company-1", asked),
      "report": await vat_report.compute_vat_report(session, "company-1", asked),
    }

  with pytest.MonkeyPatch.context() as patch:
    Reads(world, label_key).install(patch)
    return asyncio.run(both())


def rebranded(fixture: Any) -> Any:
  """The product's name is the one intended difference."""

  def renamed(value: Any) -> Any:
    if isinstance(value, dict):
      return {key: renamed(inner) for key, inner in value.items()}
    if isinstance(value, list):
      return [renamed(inner) for inner in value]
    return value.replace("Accounted", "Fortknox") if isinstance(value, str) else value

  return replace(fixture, cases=[replace(case, result=renamed(case.result)) for case in fixture.cases])


@pytest.fixture
def label_key(parity_fixture: Any) -> SvKey:
  """Node's order of the fixtures' voucher labels, which test_vat_settlement_account_drift holds sv_numeric_key to."""
  (order,) = parity_fixture("reports/voucher_label_order.expected.json.gz").cases
  return {label: rank for rank, equal in enumerate(order.result) for label in equal}.__getitem__


def test_the_close_check_and_the_report(parity_fixture: Any, assert_parity: Any, label_key: SvKey) -> None:
  assert_parity(partial(close_check, label_key=label_key), rebranded(parity_fixture("reports/vat_close_check.expected.json.gz")), signed_zero=False)


def test_the_verifikat_of_one_day_in_the_order_of_their_labels(parity_fixture: Any, assert_parity: Any, label_key: SvKey) -> None:
  """Series as a SIE file names them: numbers, letters with numbers, Swedish letters."""
  drift = partial(settlement_drift, label_key=label_key)
  assert_parity(drift, parity_fixture("reports/vat_settlement_drift.expected.json.gz"), signed_zero=False)


def period_args(args: dict[str, Any]) -> dict[str, Any]:
  try:
    return {"asked": list(parse_vat_period_args(to_js_value(args)))}
  except Exception as refused:
    return {"refused": error_message(refused)}


def test_the_period_a_vat_tool_is_asked_for(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(period_args, parity_fixture("reports/vat_period_args.expected.json.gz"))
