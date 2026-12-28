"""Port of src/lib/reports/__tests__/statement-reconciliation.test.ts: the comparison a customer used to do for us, over a closed
year booked as verifikat."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.reports import statement_reconciliation
from api.reports.statement_reconciliation import reconcile_statements
from api.tax.ink2 import engine as ink2_engine
from api.tests.reports import closed_year
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("no_tax_adjustments")]

INK2R = "INK2R (3.26/3.27)"


async def reconcile(books: Books, period_id: Any = None) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
  """The reconciliation, and its figures by family."""
  made = await reconcile_statements(books.session, books.company_id, str(period_id or await closed_year.book_closed_year(books)))
  return made, {figure["family"]: figure for figure in made["figures"]}


class TestTheComparison:
  async def test_reports_the_ledger_statutory_and_operational_figures_side_by_side(self, books: Books) -> None:
    _, figures = await reconcile(books)
    assert figures["ledger"]["aretsResultat"] == closed_year.NET_RESULT
    assert (figures["statutory"]["surface"], figures["statutory"]["aretsResultat"]) == (INK2R, closed_year.NET_RESULT)
    # Before dispositions and tax, and says so.
    assert figures["operational"]["aretsResultat"] == closed_year.RESULT_AFTER_FINANCIAL
    assert "före bokslutsdispositioner" in figures["operational"]["note"]

  async def test_reconciles_when_the_declaration_matches_the_books(self, books: Books) -> None:
    made, _ = await reconcile(books)
    assert (made["disagreements"], made["isReconciled"]) == ([], True)

  async def test_flags_a_declaration_that_reads_the_closed_books(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    """The reported shape: the form reads 0 while 2099 carries the result."""
    generate = ink2_engine.reports.generate_trial_balance

    async def closed_whatever_the_mode(*args: Any, **options: Any) -> Any:
      return await generate(*args, **{**options, "closing_entry": "include"})

    monkeypatch.setattr(ink2_engine.reports, "generate_trial_balance", closed_whatever_the_mode)
    made, _ = await reconcile(books)
    assert made["isReconciled"] is False
    assert "stämmer inte med det fastställda bokslutet" in made["disagreements"][0]
    assert "442000" in made["disagreements"][0]

  async def test_does_not_flag_an_open_year_where_2099_is_empty(self, books: Books) -> None:
    await books.verifikat("2026-05-01", ("1930", 1_000, 0), ("3001", 0, 1_000))
    await books.settings(entity_type="aktiebolag")
    made, figures = await reconcile(books, books.period_id)
    assert (figures["ledger"]["aretsResultat"], figures["statutory"]["aretsResultat"]) == (0, 1_000)
    assert "inte stängt" in figures["ledger"]["note"]
    assert made["isReconciled"] is True


class TestAFailingGenerator:
  async def test_a_declaration_that_cannot_be_generated_is_a_finding(self, books: Books) -> None:
    """Caught as "wrong entity type" it read as reconciled."""
    period_id = await closed_year.book_closed_year(books)
    await books.session.execute(text("SET LOCAL session_replication_role = replica"))
    await books.session.execute(text("UPDATE fiscal_periods SET closing_entry_id = NULL WHERE id = :p"), {"p": period_id})
    await books.session.execute(text("SET LOCAL session_replication_role = origin"))
    made, figures = await reconcile(books, period_id)
    assert made["isReconciled"] is False
    assert any("kunde inte genereras" in said for said in made["disagreements"])
    assert figures["statutory"]["aretsResultat"] is None
    assert "closing_entry_id" in figures["statutory"]["note"]

  async def test_a_form_without_a_declaration_has_no_figure_and_no_disagreement(self, books: Books) -> None:
    made, figures = await reconcile(books, await closed_year.book_closed_year(books, "ideell_forening"))
    assert figures["statutory"]["aretsResultat"] is None
    assert "stöds" in figures["statutory"]["note"]
    assert made["isReconciled"] is True


class TestTheEntityType:
  async def test_an_ekonomisk_forening_reconciles_against_ink2r(self, books: Books) -> None:
    made, figures = await reconcile(books, await closed_year.book_closed_year(books, "ekonomisk_forening"))
    assert (figures["statutory"]["surface"], figures["statutory"]["aretsResultat"]) == (INK2R, closed_year.NET_RESULT)
    assert made["isReconciled"] is True

  async def test_a_failed_lookup_is_raised_not_read_as_no_entity_type(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    period_id = await closed_year.book_closed_year(books)
    monkeypatch.setattr(statement_reconciliation, "_entity_type", AsyncMock(side_effect=RuntimeError("permission denied")))
    with pytest.raises(RuntimeError, match="permission denied"):
      await reconcile(books, period_id)

  async def test_a_company_without_settings_falls_back_to_its_own(self, books: Books) -> None:
    period_id = await closed_year.book_closed_year(books)
    await books.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": books.company_id})
    _, figures = await reconcile(books, period_id)
    assert figures["statutory"]["surface"] == INK2R
