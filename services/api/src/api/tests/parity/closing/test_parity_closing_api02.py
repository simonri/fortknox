"""Golden parity of the whole årsredovisning and its disclosure matrix (recorded by
docs/port/tools/parity/record_closing_api02.py), with the reads answered from the recorded books."""

import re
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import fields, replace
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.annual_report import build_data
from api.annual_report.asset_note_figures import PostedScheduleRow, TransitionSplitOpening
from api.annual_report.company_facts_repository import CompanyFacts
from api.annual_report.disclosures.evaluation import disclosure_issues, evaluate_disclosures
from api.annual_report.disclosures.facts import DeferredTaxInBooks, DisclosureFacts
from api.annual_report.disclosures.types import DisclosureContext
from api.annual_report.repository import FiscalYear
from api.common.zod import js_trim
from api.companies.accounting_framework import FiscalPeriodFramework
from api.reports.cash_flow_tax import CashFlowTaxAllocationError
from api.tests.parity.conftest import UNDEFINED, _plain, load_parity, parity_diff

type Row = dict[str, Any]

COMPANY = UUID(int=1)


def _branded(value: Any) -> Any:
  """A recorded value with the product's name, whose genitive takes no s."""
  if isinstance(value, Mapping):
    return {key: _branded(item) for key, item in value.items()}
  if isinstance(value, str):
    return re.sub("Accounteds?", "Fortknox", value)
  return [_branded(item) for item in value] if isinstance(value, list) else value


def _snake(value: Any) -> Any:
  """A recorded value with its camelCase keys as the port spells them, and a key set to undefined left out."""
  if isinstance(value, Mapping):
    return {re.sub(r"(?<=[a-z0-9])([A-Z])", lambda m: f"_{m[1].lower()}", key): _snake(item) for key, item in value.items() if item is not UNDEFINED}
  return [_snake(item) for item in value] if isinstance(value, list) else value


def _without_nones(value: Any) -> Any:
  """A TypedDict of the port says None where the TS left the key out."""
  value = value._asdict() if isinstance(value, DeferredTaxInBooks) else _plain(value)
  if isinstance(value, Mapping):
    return {key: _without_nones(item) for key, item in value.items() if item is not None}
  return [_without_nones(item) for item in value] if isinstance(value, list | tuple) else value


class _Session:
  @asynccontextmanager
  async def begin_nested(self) -> AsyncIterator[None]:
    yield


def _answer(monkeypatch: pytest.MonkeyPatch, target: str, answer: Callable[..., Any]) -> None:
  async def read(*args: Any, **kwargs: Any) -> Any:
    return answer(*args, **kwargs)

  monkeypatch.setattr(target, read)


def _plant(monkeypatch: pytest.MonkeyPatch, books: Row) -> None:
  tables = books["tables"]
  (settings,), (company,) = tables["company_settings"], tables["companies"]
  years = sorted(tables["fiscal_periods"], key=lambda year: year["period_start"])
  frameworks = {row["fiscal_period_id"]: row for row in tables["fiscal_period_frameworks"]}
  narratives = {row["fiscal_period_id"]: row for row in tables["arsredovisning_narratives"]}
  repository = "api.annual_report.repository."

  facts = CompanyFacts(
    name="Bolaget" if settings["company_name"] is None else settings["company_name"],
    org_number=settings["org_number"] or "",
    entity_type=company["entity_type"] or "unknown",
    registered_office=js_trim(settings["registered_office"] or "") or None,
    aktiekapital=settings["aktiekapital"],
    antal_aktier=settings["antal_aktier"],
  )

  def framework_of(_session: Any, _company_id: Any, period_id: Any) -> FiscalPeriodFramework:
    row = frameworks.get(str(period_id))
    names = [field.name for field in fields(FiscalPeriodFramework)]
    if row is None:
      row = dict.fromkeys(names) | {"fiscal_period_id": str(period_id), "framework": company["accounting_framework"], "source": "company_fallback"}
    return FiscalPeriodFramework(**{name: row[name] for name in names})

  def trial_balance(_session: Any, _company_id: Any, period_id: str, *, closing_entry: str, chart: Any) -> Row:
    pair = books["trial_balances"][period_id]
    if pair is None:
      raise RuntimeError("no trial balance")
    return {"rows": pair["full" if closing_entry == "include" else "pre_closing"]}

  def cash_flow(*_args: Any) -> Any:
    if books["cash_flow"] == "tax":
      raise CashFlowTaxAllocationError()
    if books["cash_flow"] is None:
      raise RuntimeError("no cash flow")
    return books["cash_flow"]

  def entries(_session: Any, _company_id: Any, *, start: date, end: date, accounts: Any, **_kwargs: Any) -> list[Row]:
    return [
      entry
      for entry in books["entries"]
      if start.isoformat() <= entry["entry_date"] <= end.isoformat() and any(line["account_number"] in accounts for line in entry["lines"])
    ]

  posted = [PostedScheduleRow(**row) for row in tables["depreciation_schedules"] if row["journal_entry_id"]]
  _answer(monkeypatch, repository + "fiscal_years", lambda *_: [FiscalYear(**{f.name: year[f.name] for f in fields(FiscalYear)}) for year in years])
  _answer(monkeypatch, "api.annual_report.company_facts_repository.company_facts", lambda *_: facts)
  _answer(monkeypatch, repository + "employment_windows", lambda *_: tables["employees"])
  _answer(monkeypatch, repository + "fixed_asset_note_rows", lambda *_: {period: row["fixed_asset_note_rows"] for period, row in narratives.items()})
  _answer(monkeypatch, repository + "posted_schedules", lambda *_: posted)
  _answer(monkeypatch, repository + "transition_split_openings", lambda *_: [TransitionSplitOpening(**row) for row in tables["asset_transition_splits"]])
  _answer(monkeypatch, repository + "opening_balance_entry_ids", lambda *_: {year["id"]: year["opening_balance_entry_id"] for year in years})
  _answer(monkeypatch, repository + "sie_imports_in_place", lambda *_: [])
  _answer(monkeypatch, "api.annual_report.equity_specification.fetch_entries_with_account_lines", entries)
  _answer(monkeypatch, "api.annual_report.build_data.get_narrative", lambda _session, _company_id, period_id: narratives.get(str(period_id)))
  _answer(monkeypatch, "api.annual_report.build_data.get_fiscal_period_framework", framework_of)
  _answer(monkeypatch, "api.companies.accounting_framework.get_fiscal_period_framework", framework_of)
  _answer(monkeypatch, "api.reports.service.fetch_trial_balance_chart", lambda *_: [])
  _answer(monkeypatch, "api.reports.service.generate_trial_balance", trial_balance)
  _answer(monkeypatch, "api.reports.service.generate_kassaflodesanalys", cash_flow)
  _answer(monkeypatch, "api.closing.service.list_assets", lambda *_: books["assets"])
  _answer(monkeypatch, "api.corporate.service.load_register_note_texts", lambda *_: books["register_texts"])


async def _build(books: Row) -> Row:
  build = await build_data.build_arsredovisning_report(_Session(), COMPANY, books["fiscal_period_id"], books["overrides"])  # type: ignore[arg-type]
  result: Row = {
    "data": build.data,
    "comparison": build.statements.comparison,
    "share_capital": build.share_capital,
    "framework_source": build.framework_source,
    "k3": build.k3,
  }
  if build.k3:
    facts = replace(build.k3.facts, public_company=books["public_company"])
    evaluations = evaluate_disclosures(DisclosureContext("k3", books["size"], facts, build.k3.answers, books["first_year"]))
    result["evaluations"] = [{key: each[key] for key in ("id", "applicability", "status", "content", "message")} for each in evaluations]
    result["issues"] = disclosure_issues(evaluations)
  return result


@pytest.mark.asyncio
async def test_the_whole_report(monkeypatch: pytest.MonkeyPatch) -> None:
  failures: list[str] = []
  for index, case in enumerate(load_parity("closing/build_report.expected.json.gz").cases):
    (books,) = case.args
    _plant(monkeypatch, books)
    try:
      actual = await _build(books)
    except Exception as error:
      failures.append(f"case {index}: raised {error!r}")
      continue
    recorded = _branded(case.result)
    # The report's own keys are stored and hashed as the TS spells them; a zero's sign is not (JSON.stringify).
    failures += parity_diff(actual.pop("data"), recorded["data"], f"case {index}: data", signed_zero=False)
    for part, given in actual.items():
      failures += parity_diff(_without_nones(given), _without_nones(_snake(recorded[part])), f"case {index}: {part}", signed_zero=False)
  report = "\n".join(failures[:20])
  assert not failures, f"{len(failures)} differences\n{report}"


def test_the_texts_of_the_disclosure_matrix() -> None:
  for case in load_parity("closing/disclosure_matrix.expected.json.gz").cases:
    size = case.args[0]
    evaluated = evaluate_disclosures(DisclosureContext("k3", size, DisclosureFacts(public_company=False), {}, "unknown"))
    assert parity_diff(_without_nones(evaluated), _without_nones(_snake(_branded(case.result))), size) == []
