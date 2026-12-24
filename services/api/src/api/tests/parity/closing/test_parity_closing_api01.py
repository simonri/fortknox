"""Golden parity of the year-end accrual proposals and the note on anläggningstillgångar (recorded by
docs/port/tools/parity/record_closing_api01.py)."""

import asyncio
import re
from collections.abc import Callable
from dataclasses import asdict
from typing import Any, cast
from uuid import uuid4

import pytest
from api.annual_report.anlaggningstillgangar_note import (
  AnlaggningAsset,
  build_anlaggningstillgangar_note,
  build_rollforward,
  compute_rollforward_totals,
  depreciation_principles,
)
from api.annual_report.asset_note_figures import AssetDepreciationFigures
from api.annual_report.pdf_format import format_note_kronor
from api.closing import service
from api.closing.accruals.accrual_detector import assess_vacation_liability
from api.closing.accruals.auto_detect import suggest_periodiseringar
from api.closing.accruals.date_range_parser import parse_invoice_date_range
from api.closing.accruals.materiality import accrual_materiality
from api.closing.accruals.templates import PERIODISERING_TEMPLATES
from api.closing.asset_write_downs import WriteDownMovement
from api.closing.repository import AccrualCandidate
from api.reports import service as reports
from api.tests.bookkeeping.journal_fixtures import replace
from api.tests.parity.conftest import ParityFixture
from sqlalchemy.ext.asyncio import AsyncSession

type Load = Callable[[str], ParityFixture]
type Check = Callable[..., None]
type Row = dict[str, Any]


def _camel_keys(row: Row) -> Row:
  return {re.sub(r"_([a-z])", lambda m: m.group(1).upper(), key): value for key, value in row.items()}


def test_parse_invoice_date_range(parity_fixture: Load, assert_parity: Check) -> None:
  def parse(text: str | None) -> Row | None:
    found = parse_invoice_date_range(text)
    return None if found is None else _camel_keys(asdict(found))

  assert_parity(parse, parity_fixture("closing/date_range.expected.json.gz"))


@pytest.mark.parametrize("name", ["audit_fee", "manual_prepaid", "manual_accrued", "revenue_deferral", "accrued_interest", "accrued_utility"])
def test_calculators(name: str, parity_fixture: Load, assert_parity: Check) -> None:
  propose = getattr(service, f"propose_{name}")
  assert_parity(
    lambda given: propose({re.sub("[A-Z]", lambda m: "_" + m.group().lower(), key): value for key, value in given.items()}),
    parity_fixture(f"closing/{name}.expected.json.gz"),
  )


def test_assess_vacation_liability(monkeypatch: pytest.MonkeyPatch, parity_fixture: Load, assert_parity: Check) -> None:
  def assess(report: Row, trial_balance: Row, closing_date: str, employee_detail: bool) -> Row:
    replace(monkeypatch, reports, "generate_vacation_liability", returns=report)
    replace(monkeypatch, reports, "generate_trial_balance", returns=trial_balance)
    session = cast(AsyncSession, None)
    found = asyncio.run(assess_vacation_liability(session, uuid4(), "period", closing_date=closing_date, employee_detail=employee_detail))
    # The rebranded product name is the one intended difference.
    notice = found.notice and found.notice.replace("Fortknox", "Accounted")
    proposal = cast(Row | None, found.proposal)
    if proposal:
      proposal = {**proposal, "warnings": [warning.replace("Fortknox", "Accounted") for warning in proposal["warnings"]]}
    return {"proposal": proposal, "notice": notice}

  # A small decrease rounds its avgifter to JS -0, which its JSON response writes as 0.
  assert_parity(assess, parity_fixture("closing/vacation.expected.json.gz"), signed_zero=False)


def _candidate(row: Row, *, supplier: bool) -> AccrualCandidate:
  party = row["suppliers" if supplier else "customers"]
  items = row["supplier_invoice_items" if supplier else "invoice_items"]
  return AccrualCandidate(
    id=row["id"],
    number=row["supplier_invoice_number" if supplier else "invoice_number"],
    subtotal=row["subtotal"],
    currency=row["currency"],
    subtotal_sek=row["subtotal_sek"],
    notes=row["notes"],
    party_name=party and party["name"],
    item_descriptions=tuple(item["description"] for item in items),
    item_accounts=tuple(item["account_number"] for item in items) if supplier else (),
  )


def test_suggest_periodiseringar(parity_fixture: Load, assert_parity: Check) -> None:
  def suggest(customers: list[Row], suppliers: list[Row], period: Row, framework: Any, entity_type: Any) -> Any:
    return suggest_periodiseringar(
      [_candidate(row, supplier=False) for row in customers],
      [_candidate(row, supplier=True) for row in suppliers],
      period["period_end"],
      accrual_materiality(entity_type, framework, **period),
    )

  assert_parity(suggest, parity_fixture("closing/periodisering.expected.json.gz"))


def test_templates(parity_fixture: Load, assert_parity: Check) -> None:
  assert_parity(lambda: PERIODISERING_TEMPLATES, parity_fixture("closing/templates.expected.json.gz"))


def _assets(rows: list[Row]) -> list[AnlaggningAsset]:
  out = []
  for row in rows:
    asset = {key: value for key, value in row.items() if key not in ("figures", "writeDowns")}
    figures = row["figures"]
    asset["figures"] = AssetDepreciationFigures(figures["ibAck"], figures["aretsAvskrivning"], figures["avgaendeAck"])
    if moved := row.get("writeDowns"):
      asset["write_downs"] = WriteDownMovement(moved["opening"], moved["writtenDown"], moved["reversed"], moved["disposed"], moved["closing"])
    out.append(cast(AnlaggningAsset, asset))
  return out


def test_build_rollforward(parity_fixture: Load, assert_parity: Check) -> None:
  assert_parity(
    lambda rows, start, end: [_camel_keys(asdict(row)) for row in build_rollforward(_assets(rows), start, end)],
    parity_fixture("closing/rollforward.expected.json.gz"),
  )


def test_compute_rollforward_totals(parity_fixture: Load, assert_parity: Check) -> None:
  assert_parity(
    lambda rows, start, end: _camel_keys(compute_rollforward_totals(_assets(rows), start, end)._asdict()),
    parity_fixture("closing/rollforward_totals.expected.json.gz"),
  )


def test_build_anlaggningstillgangar_note(parity_fixture: Load, assert_parity: Check) -> None:
  def note(given: Row) -> Any:
    return build_anlaggningstillgangar_note(
      note_number=int(given["noteNumber"]), assets=_assets(given["assets"]), period_start=given["periodStart"], period_end=given["periodEnd"]
    )

  assert_parity(note, parity_fixture("closing/asset_note.expected.json.gz"))


def test_depreciation_principles(parity_fixture: Load, assert_parity: Check) -> None:
  assert_parity(lambda rows: _camel_keys(depreciation_principles(rows)._asdict()), parity_fixture("closing/depreciation_principles.expected.json.gz"))


def test_format_note_kronor(parity_fixture: Load, assert_parity: Check) -> None:
  assert_parity(format_note_kronor, parity_fixture("closing/note_kronor.expected.json.gz"))
