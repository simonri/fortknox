"""src/lib/vat/__tests__/filed-period-chain.test.ts: the filed-momsperiod warning end to end: the confirm-before-posting guard,
the composition seam, the VAT block's check and the real reading of the declaration, on real Postgres. The unit tests of each
part stub every seam on both sides, so this is the test that fails when two of the parts stop fitting each other.

The guard answers "nothing to ask" when a block fails (a stub included), so tax's skattekonto accounts and reports' reading of
the chart are stood in while they are stubs: no case has an account of its own classification."""

from collections.abc import Awaitable, Callable, Sequence
from datetime import date
from typing import Any
from unittest.mock import Mock

import pytest
from api.agent import service as agent
from api.bookkeeping.voucher_warnings_guard import run_voucher_warnings_guard
from api.reports import vat_revenue_accounts
from api.tax import service as tax_service
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry
from api.tests.parties.owner_fakes import fake_if_stubbed
from api.tests.vat.conftest import Filer, MakeFiler
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

Lines = list[dict[str, Any]]
SILENT = {"ok": True, "acknowledged": []}


def line(account: str, debit: int = 0, credit: int = 0) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


def purchase(cost: str, vat: int) -> Lines:
  return [line(cost, debit=vat * 4), line("2641", debit=vat), line("1930", credit=vat * 5)]


def mirrored(lines: Lines) -> Lines:
  return [{**row, "debit_amount": row["credit_amount"], "credit_amount": row["debit_amount"]} for row in lines]


BANK_FEE = [line("6570", debit=45), line("1930", credit=45)]


@pytest.fixture(autouse=True)
def _owner_reads(monkeypatch: pytest.MonkeyPatch) -> None:
  async def tax_accounts(*_: Any) -> list[str]:
    return ["1630"]

  async def no_own_classification(session: Any, company_id: Any) -> dict[str, Any]:
    await session.execute(text("SELECT 1 FROM chart_of_accounts WHERE company_id = :c LIMIT 1"), {"c": company_id})
    return {"mappingByAccount": {}, "explicitAccounts": set()}

  fake_if_stubbed(monkeypatch, tax_service, "skattekonto_shape_accounts", tax_accounts)
  fake_if_stubbed(monkeypatch, vat_revenue_accounts, "fetch_dynamic_vat_accounts", no_own_classification)


@pytest.fixture
def q3_filer(make_filer: MakeFiler) -> Callable[..., Awaitable[Filer]]:
  """A calendar-year company on kvartalsmoms with Q3 2026 filed on 11 November."""

  async def make(**settings: Any) -> Filer:
    filer = await make_filer(**{"vat_registered": True, "moms_period": "quarterly", **settings})
    await filer.years(("2026-01-01", "2026-12-31"))
    await filer.deadline(
      tax_period="2026-Q3", is_completed=True, completed_at="2026-11-11T12:00:00+00:00", status="submitted", notes=None, due_date="2026-11-12"
    )
    return filer

  return make


async def guard(filer: Filer, entry_date: str, lines: Lines | None = None, **fields: Any) -> Any:
  voucher: Any = {"entry_date": entry_date, "description": "x", "lines": purchase("6540", 100) if lines is None else lines, **fields}
  return await run_voucher_warnings_guard(filer.session, filer.company_id, voucher, Mock(), check_duplicates=False)


def filed_periods(result: Any) -> list[dict[str, Any]] | None:
  """The filed periods the guard's answer names, or None when it asked nothing."""
  if result["ok"]:
    return None
  return [period for w in result["details"]["warnings"] if w["code"] == "VAT_PERIOD_ALREADY_FILED" for period in w["details"]["filed_periods"]]


def changes(result: Any) -> list[tuple[str, dict[str, Any]]]:
  return [(period["tax_period"], period["rutor_change"]) for period in filed_periods(result) or []]


class TestANewVerifikatDatedInAFiledMomsperiod:
  async def test_asks_when_it_carries_input_moms_with_the_rutor_that_move(self, q3_filer: Any) -> None:
    assert filed_periods(await guard(await q3_filer(), "2026-09-27")) == [
      {
        "tax_period": "2026-Q3",
        "period_start": "2026-07-01",
        "period_end": "2026-09-30",
        "filed_on": "2026-11-11",
        "rutor_change": {"ruta48": 100, "ruta49": -100},
      }
    ]

  async def test_is_not_asked_about_a_bank_fee(self, q3_filer: Any) -> None:
    # No ruta moves.
    assert await guard(await q3_filer(), "2026-09-27", BANK_FEE) == SILENT

  async def test_asks_on_the_first_and_the_last_day_of_the_period_and_on_neither_neighbour(self, q3_filer: Any) -> None:
    filer = await q3_filer()
    asked = [not (await guard(filer, day))["ok"] for day in ("2026-07-01", "2026-09-30", "2026-06-30", "2026-10-01")]
    assert asked == [True, True, False, False]

  async def test_asks_about_a_reverse_charge_purchase_although_the_moms_to_pay_nets_to_zero(self, q3_filer: Any) -> None:
    reverse_charge = [line("4535", debit=1000), line("2614", credit=250), line("2645", debit=250), line("2440", credit=1000)]
    assert (await guard(await q3_filer(), "2026-09-27", reverse_charge))["ok"] is False

  async def test_is_not_asked_about_the_momsredovisning_itself_which_the_declaration_leaves_out(self, q3_filer: Any) -> None:
    momsredovisning = [line("2611", debit=2500), line("2641", credit=1500), line("2650", credit=1000)]
    assert await guard(await q3_filer(), "2026-09-30", momsredovisning) == SILENT

  async def test_is_not_asked_in_a_company_that_is_not_registered_for_moms(self, q3_filer: Any) -> None:
    assert await guard(await q3_filer(vat_registered=False), "2026-09-27") == SILENT

  async def test_judges_helarsmoms_by_the_rakenskapsar_it_declares_a_broken_year_included(self, make_filer: MakeFiler) -> None:
    filer = await make_filer(vat_registered=True, moms_period="yearly", fiscal_year_start_month=7)
    await filer.years(("2024-07-01", "2025-06-30"), ("2025-07-01", "2026-06-30"), ("2026-07-01", "2027-06-30"))
    await filer.deadline(
      tax_deadline_type="moms_yearly",
      tax_period="2025/2026",
      is_completed=True,
      completed_at="2026-08-20T12:00:00+00:00",
      status="submitted",
      notes=None,
      due_date="2026-08-26",
    )
    days = ("2025-07-01", "2025-09-15", "2026-06-30", "2025-06-30", "2026-07-01")
    assert [not (await guard(filer, day))["ok"] for day in days] == [True, True, True, False, False]

  @pytest.mark.parametrize("table", ["deadlines", "chart_of_accounts"])
  async def test_never_stops_a_booking_when_the_filing_record_or_the_chart_cannot_be_read(
    self, q3_filer: Any, monkeypatch: pytest.MonkeyPatch, table: str
  ) -> None:
    filer = await q3_filer()
    execute = filer.session.execute
    unreadable: list[str] = []

    async def fail_on_table(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if table in str(statement):
        unreadable.append(table)
        raise RuntimeError(f"{table} unreadable")
      return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(filer.session, "execute", fail_on_table)
    assert await guard(filer, "2026-09-27") == SILENT
    assert unreadable


ORIGINAL = {"entry_date": "2026-09-27", "lines": purchase("6540", 100)}


async def rattelse(filer: Filer, entry_date: str, lines: Lines, replaces: dict[str, Any] = ORIGINAL) -> Any:
  return await guard(filer, entry_date, lines, description="", replaces=replaces)


class TestARattelseOfAVerifikatDatedInAFiledMomsperiod:
  async def test_is_not_asked_when_only_the_cost_account_changes(self, q3_filer: Any) -> None:
    assert await rattelse(await q3_filer(), "", purchase("5410", 100)) == SILENT

  async def test_is_not_asked_when_it_lands_on_another_day_of_the_same_period_with_the_same_moms(self, q3_filer: Any) -> None:
    assert await rattelse(await q3_filer(), "2026-08-02", purchase("6540", 100)) == SILENT

  async def test_asks_with_the_net_when_the_moms_changes(self, q3_filer: Any) -> None:
    result = await rattelse(await q3_filer(), "", purchase("6540", 125))
    assert changes(result) == [("2026-Q3", {"ruta48": 25, "ruta49": -25})]

  async def test_asks_with_the_moms_leaving_the_period_when_the_rattelse_is_dated_in_an_open_one(self, q3_filer: Any) -> None:
    result = await rattelse(await q3_filer(), "2026-11-17", purchase("6540", 100))
    assert changes(result) == [("2026-Q3", {"ruta48": -100, "ruta49": 100})]

  async def test_asks_with_the_moms_entering_the_period_when_an_october_verifikat_is_corrected_into_it(self, q3_filer: Any) -> None:
    october = {"entry_date": "2026-10-05", "lines": purchase("6540", 100)}
    result = await rattelse(await q3_filer(), "2026-09-30", purchase("6540", 100), october)
    assert changes(result) == [("2026-Q3", {"ruta48": 100, "ruta49": -100})]

  async def test_asks_when_the_rattelse_turns_the_purchase_into_a_verifikat_the_declaration_leaves_out(self, q3_filer: Any) -> None:
    result = await rattelse(await q3_filer(), "", [line("2641", debit=100), line("2650", credit=100)])
    # The new lines are not read, so the original's moms leaves the period.
    assert changes(result) == [("2026-Q3", {"ruta48": -100, "ruta49": 100})]


async def note(filer: Filer, operation_type: str, preview_data: dict[str, Any], params: dict[str, Any] | None = None) -> str | None:
  """The staged note's text, as compliance_warning carries it."""
  op = {"operation_type": operation_type, "params": params or {}, "preview_data": preview_data}
  staged = await agent.staged_filed_vat_note(filer.session, filer.company_id, op, user_id=filer.user_id, log=Mock())
  return staged["text"] if staged is not None else None


async def posted(filer: Filer, lines: Sequence[dict[str, Any]], source_type: str = "manual", entry_date: str = "2026-09-27") -> str:
  """The verifikat a correction touches."""
  period_id = (await filer.session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": filer.company_id})).scalar_one()
  seeded = Seeded(user_id=filer.user_id, company_id=filer.company_id, fiscal_period_id=period_id)
  rows = [Line(row["account_number"], debit_amount=row["debit_amount"], credit_amount=row["credit_amount"]) for row in lines]
  entry_id = await insert_posted_journal_entry(
    filer.session, seeded, voucher_number=1, lines=rows, source_type=source_type, entry_date=date.fromisoformat(entry_date)
  )
  return str(entry_id)


@pytest.mark.needs_stub("api.agent.service.staged_filed_vat_note")
class TestAStagedProposalThatWouldChangeAFiledMomsdeklaration:
  async def test_a_bank_row_with_moms_carries_the_note_a_bank_fee_carries_none(self, q3_filer: Any) -> None:
    filer = await q3_filer()
    assert await note(filer, "categorize_transaction", {"date": "2026-09-27", "lines": purchase("6540", 100)}) == (
      "Momsdeklarationen för 2026-Q3 är redan inlämnad (2026-11-11), och bokningen ändrar underlaget för den. "
      + "Godkänns förslaget kan deklarationen behöva rättas."
    )
    assert await note(filer, "categorize_transaction", {"date": "2026-09-27", "lines": BANK_FEE}) is None

  async def test_a_makulering_of_a_purchase_carries_the_note(self, q3_filer: Any) -> None:
    reversal = {"entry_date": "2026-09-27", "lines": mirrored(purchase("6540", 100))}
    text_ = await note(await q3_filer(), "reverse_entry", {"reversal": reversal})
    assert text_ is not None
    assert "och makuleringen ändrar underlaget för den" in text_

  async def test_a_momsredovisning_corrected_inside_itself_carries_no_note(self, q3_filer: Any) -> None:
    """Judged whole, it stays one."""
    kept = line("2650", credit=1000)
    struck = [line("2611", debit=2500), line("2641", credit=1500)]
    added = [line("2611", debit=2600), line("2641", credit=1600)]
    filer = await q3_filer()
    entry_id = await posted(filer, [kept, *struck], entry_date="2026-09-30")
    preview = {"journal_entry_id": entry_id, "entry_date": "2026-09-30", "struck_lines": struck, "added_lines": added, "resulting_lines": [kept, *added]}
    assert await note(filer, "correct_entry_lines_inline", preview) is None

  async def test_a_purchase_corrected_inside_itself_carries_the_note_when_its_moms_changes(self, q3_filer: Any) -> None:
    struck = [line("2641", debit=100)]
    added = [line("2641", debit=125)]
    resulting = [line("6540", debit=375), line("1930", credit=500), *added]
    filer = await q3_filer()
    entry_id = await posted(filer, purchase("6540", 100))
    preview = {"journal_entry_id": entry_id, "entry_date": "2026-09-27", "struck_lines": struck, "added_lines": added, "resulting_lines": resulting}
    text_ = await note(filer, "correct_entry_lines_inline", preview)
    assert text_ is not None
    assert "och rättelsen ändrar underlaget för den" in text_

  async def test_the_makulering_of_an_ingaende_balans_carries_no_note(self, q3_filer: Any) -> None:
    """The declaration leaves the chain out."""
    balances = [line("2641", debit=300), line("2099", credit=300)]
    filer = await q3_filer()
    entry_id = await posted(filer, balances, source_type="opening_balance", entry_date="2026-07-01")
    reversal = {"entry_date": "2026-07-01", "lines": mirrored(balances)}
    assert await note(filer, "reverse_entry", {"reversal": reversal}, {"entry_id": entry_id}) is None

  async def test_a_rattelse_carries_the_note_only_when_the_moms_changes(self, q3_filer: Any) -> None:
    filer = await q3_filer()
    assert await note(filer, "correct_entry", {"original": ORIGINAL}, {"lines": purchase("5410", 100)}) is None
    text_ = await note(filer, "correct_entry", {"original": ORIGINAL}, {"lines": purchase("6540", 125)})
    assert text_ is not None
    assert "och rättelsen ändrar underlaget för den" in text_
