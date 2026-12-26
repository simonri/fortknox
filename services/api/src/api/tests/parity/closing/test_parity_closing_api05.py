"""Golden parity of NE-bilaga sida 2, the disposition functions the preview and the commit share, and the whole
bokslutsdispositioner proposal (recorded by docs/port/tools/parity/record_closing_api05.py)."""

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import pytest
from api.closing import (
  asset_building_tax,
  deferred_tax,
  development_fund,
  dispositions_proposal,
  overavskrivningar,
  periodiseringsfond,
  repository,
  sarskild_loneskatt,
  settings_repository,
  tax_adjustments,
)
from api.closing.enskild_firma.declaration_preview import build_ef_declaration_figures
from api.closing.enskild_firma.periodiseringsfond import propose_ef_pfond_ateforing
from api.reports import service as reports

type Row = dict[str, Any]


def test_the_ef_declaration_figures(assert_parity: Callable[..., None], parity_fixture: Callable[..., Any]) -> None:
  def figures(surplus: Any, period: Row, inputs: Row, adjustments: Row) -> Any:
    return build_ef_declaration_figures(
      surplus,
      period_start=period["period_start"],
      period_end=period["period_end"],
      inputs=inputs,
      non_deductible_expenses=adjustments["nonDeductibleExpenses"],
      non_taxable_income=adjustments["nonTaxableIncome"],
    )

  assert_parity(figures, parity_fixture("closing/ef_figures.expected.json.gz"), signed_zero=False)


def test_a_voluntary_ateforing_of_the_ef_fonder(assert_parity: Callable[..., None], parity_fixture: Callable[..., Any]) -> None:
  def ateforing(fonder: list[Row], year: int, amount: Any) -> Any:
    return propose_ef_pfond_ateforing(fonder, year, voluntary_amount=amount)

  assert_parity(ateforing, parity_fixture("closing/ef_voluntary_ateforing.expected.json.gz"), signed_zero=False)


def test_the_disposition_functions(assert_parity: Callable[..., None], parity_fixture: Callable[..., Any]) -> None:
  def dispositions(state: Row, options: Row, pending: Any) -> Any:
    state = {**state, "taxYears": [(year["start"], year["end"]) for year in state["taxYears"]]}
    ateforing = dispositions_proposal.ateforing_dispositions(state, options)
    carried = {
      "pendingResultEffect": pending,
      "schablonintaktAmount": ateforing["schablonintaktAmount"],
      "uppraekningAmount": ateforing["uppraekning"]["amount"],
    }
    return {
      "ateforing": ateforing,
      "uppraekning": dispositions_proposal.fond_uppraekning(state),
      "already": dispositions_proposal.already_provisioned_avsattning(state),
      "avsattning": dispositions_proposal.avsattning_disposition(state, {**carried, "desiredAmount": options.get("desiredAmount")}),
      "tax": dispositions_proposal.bolagsskatt_disposition(state, carried),
    }

  assert_parity(dispositions, parity_fixture("closing/dispositions.expected.json.gz"), signed_zero=False)


class _Session:
  @asynccontextmanager
  async def begin_nested(self) -> AsyncIterator[None]:
    yield


class _Filter:
  """The filters the ledger reads use, as a predicate over a row that has the column."""

  def __init__(self) -> None:
    self._tests: list[Callable[[Row], bool]] = []

  def _on(self, column: str, test: Callable[[Any], bool]) -> "_Filter":
    if column != "company_id":
      self._tests.append(lambda row: test(row[column]))
    return self

  def eq(self, column: str, value: Any) -> "_Filter":
    return self._on(column, lambda v: v == value)

  def in_(self, column: str, values: Any) -> "_Filter":
    return self._on(column, lambda v: v in values)

  def gte(self, column: str, value: Any) -> "_Filter":
    return self._on(column, lambda v: v >= value)

  def lte(self, column: str, value: Any) -> "_Filter":
    return self._on(column, lambda v: v <= value)

  def keeps(self, row: Row) -> bool:
    return all(test(row) for test in self._tests)


def test_the_whole_proposal(assert_parity: Callable[..., None], parity_fixture: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> None:
  books: Row = {}

  def plant(module: Any, name: str, answer: Callable[..., Any]) -> None:
    async def read(*args: Any, **kwargs: Any) -> Any:
      return answer(*args, **kwargs)

    monkeypatch.setattr(module, name, read)

  def entry_lines(_session: Any, *, filter_entries: Any, filter_lines: Any, **_: Any) -> list[Row]:
    entries, lines = filter_entries(_Filter()), filter_lines(_Filter())
    return [
      {**row, "journal_entries": {"id": row["journal_entry_id"], "entry_date": row["entry_date"]}}
      for row in books["ledger"]
      if entries.keeps(row) and lines.keeps(row)
    ]

  plant(repository, "disposition_period", lambda *_: books["fiscal_periods"][-1])
  plant(settings_repository, "settings_entity_type", lambda *_: books["entity_type"])
  plant(repository, "fiscal_period_spans", lambda *_: books["fiscal_periods"])
  plant(dispositions_proposal, "resolve_company_entity_type", lambda *_: books["entity_type"])
  plant(dispositions_proposal, "prior_year_deficit", lambda *_: books["prior_year_deficit"])
  monkeypatch.setattr(dispositions_proposal, "prior_year_deficit_warning", lambda hint: f"hint {hint['fiscalPeriodName']} {hint['deficit']}")
  plant(reports, "generate_trial_balance", lambda *_, **__: {"rows": books["trial_balance"]})
  plant(reports, "generate_income_statement", lambda *_: books["income_statement"])
  plant(periodiseringsfond, "fetch_entry_lines", entry_lines)
  plant(sarskild_loneskatt, "fetch_entry_lines", entry_lines)
  plant(tax_adjustments, "load_tax_adjustment_snapshot", lambda *_: books["adjustments"])
  plant(asset_building_tax, "load_building_tax_adjustment", lambda *_: books["building_tax"])
  plant(overavskrivningar, "calculate_overavskrivningar", lambda *_: books["excess"])
  plant(deferred_tax, "build_deferred_tax_proposal", lambda *_: books["deferred"])
  plant(development_fund, "build_development_fund_proposal", lambda *_: books["fund"])

  async def built(company_id: UUID) -> Row:
    session: Any = _Session()
    period_id = books["fiscal_periods"][-1]["id"]
    proposal: Mapping[str, Any] = await dispositions_proposal.build_dispositions_proposal(session, company_id, period_id)
    corporate = "taxBasis" in proposal
    return {
      "built": proposal,
      "on_ledger": await dispositions_proposal.bolagsskatt_on_ledger(session, company_id, period_id) if corporate else None,
      "correction": await dispositions_proposal.booked_tax_correction(session, company_id, period_id),
    }

  def proposal(case: Row) -> Any:
    books.clear()
    books.update(case)
    return asyncio.run(built(UUID(int=1)))

  assert_parity(proposal, parity_fixture("closing/dispositions_proposal.expected.json.gz"), signed_zero=False)
