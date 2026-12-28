"""Ports of src/lib/measures/__tests__/explain.test.ts, explain-year-end.test.ts and refusals.test.ts.

Explanations: the contributors add up to the value, each contributor to its journal lines or invoices, every line carries its
typed handle, and the explain handle a value answers pins the same figure.

Failing loudly: a measure that cannot be computed answers a coded refusal with a Swedish sentence, never a zero. A transient
database failure is raised again for the door to answer as retryable."""

import re
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.db_error import DatabaseError
from api.common.structured_errors import get_error_entry
from api.reports import ar_ledger_invoices, trial_balance
from api.reports.ar_ledger import generate_ar_ledger
from api.reports.measures import balances, vat
from api.reports.measures.definitions import MEASURE_DEFINITIONS
from api.reports.measures.explain import ledger_for_accounts, ties_out
from api.reports.measures.registry import REGISTERED_MEASURE_IDS, explain_measure, get_measure, list_measures
from api.reports.measures.types import MEASURE_IDS, MeasureContext
from api.reports.vat_accounts import ACCOUNT_RUTA
from api.reports.vat_declaration import RUTA_49_TERMS, rutor_from_totals
from api.tests.reconciliation.rows import raise_db_error
from api.tests.reports.conftest import Books
from api.tests.reports.measure_world import FP, SCENARIOS, insert_world
from api.vat import declaration_totals_rpc
from sqlalchemy import text

E1, E3, E5, E7 = (f"e0000000-0000-4000-8000-{n:012}" for n in (1, 3, 5, 7))
CUS1, INV1 = "c1000000-0000-4000-8000-000000000001", "a1000000-0000-4000-8000-000000000001"
SINV1 = "b2000000-0000-4000-8000-000000000001"


async def explained(books: Books, id_: str, page: dict[str, int] | None = None, **params: Any) -> dict[str, Any]:
  outcome = await explain_measure(books.session, books.company_id, id_, params, **(page or {}))
  assert outcome.ok, f"{id_} refused: {outcome.code} {outcome.message_sv}"
  return outcome.data


def total(contributors: list[dict[str, Any]]) -> Decimal:
  return sum((c["amount"] for c in contributors), Decimal(0))


@pytest.mark.asyncio
class TestBalanceExplanations:
  async def test_accounts_receivable_the_role_account_its_opening_balance_and_every_line_to_the_date(self, books: Books) -> None:
    await insert_world(books)
    e = await explained(books, "accounts_receivable", as_of_date="2026-06-30")
    assert e["value"] == 12500
    assert e["contributors"] == [
      {"kind": "account", "account_number": "1510", "name": "Kundfordringar", "amount": 12500, "opening_balance": 12000, "role": "accounts_receivable"}
    ]
    assert e["drilldown"]["kind"] == "journal_lines"
    assert [(x["journal_entry_id"], x["debit"], x["credit"]) for x in e["drilldown"]["items"]] == [(E1, 12500, 0), (E3, 0, 12000)]
    assert e["drilldown"]["items"][0]["handle"] == "je_e0000000000040008000000000000001"
    assert (e["reconciles"], e["reconciliation_note"]) == (True, None)

  async def test_bank_balance_one_contributor_per_registered_bank_account(self, books: Books) -> None:
    await insert_world(books)
    e = await explained(books, "bank_balance", as_of_date="2026-06-30")
    assert [(c["account_number"], c["amount"], c.get("role"), c.get("cash_account_id")) for c in e["contributors"]] == [
      ("1930", 55350, "bank", "ca000000-0000-4000-8000-000000000001"),
      ("1940", 6250, None, "ca000000-0000-4000-8000-000000000002"),
    ]
    assert total(e["contributors"]) == e["value"]
    assert e["reconciles"]

  async def test_liquid_funds_every_19xx_account_the_cash_position_adds(self, books: Books) -> None:
    await insert_world(books)
    e = await explained(books, "liquid_funds", as_of_date="2026-06-30")
    assert [c["account_number"] for c in e["contributors"]] == ["1910", "1930", "1940"]
    assert e["reconciles"]


@pytest.mark.asyncio
class TestIncomeStatementExplanations:
  async def test_result_to_date_revenue_positive_expenses_negative_lines_without_bokslut_entries(self, books: Books) -> None:
    await insert_world(books)
    e = await explained(books, "result_to_date", as_of_date="2026-12-31")
    assert e["value"] == 8450
    amounts = {c["account_number"]: c["amount"] for c in e["contributors"]}
    assert (amounts["5010"], amounts["3001"]) == (-8000, 15000)
    assert "7832" not in amounts
    assert all(line["account_number"] != "7832" for line in e["drilldown"]["items"])
    assert total(e["contributors"]) == e["value"]
    assert e["reconciles"]

  async def test_net_revenue_over_a_range_lists_only_the_nettoomsattning_accounts(self, books: Books) -> None:
    await insert_world(books)
    e = await explained(books, "net_revenue", period_id=FP, from_date="2026-04-01", to_date="2026-06-30")
    assert e["value"] == 5000
    assert [c["account_number"] for c in e["contributors"]] == ["3001"]
    assert len(e["drilldown"]["items"]) == 1
    assert e["reconciles"]


@pytest.mark.asyncio
class TestVatPayableExplanation:
  async def test_names_the_ruta_of_each_account_and_the_lines_the_declaration_reads(self, books: Books) -> None:
    await insert_world(books)
    e = await explained(books, "vat_payable", period_type="quarterly", year=2026, period=2)
    assert e["value"] == 1150
    assert [(c["account_number"], c["ruta"], c["amount"]) for c in e["contributors"]] == [("2611", "10", 1250), ("2641", "48", -100)]
    # The April momsredovisning (2611 debit 2 500) is not a line of the declaration.
    assert [line["journal_entry_id"] for line in e["drilldown"]["items"]] == [E5, E7]
    assert e["reconciles"]

  async def test_reads_an_accounts_lines_page_by_page_and_says_when_it_stopped(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(books)
    for day in ("2026-05-02", "2026-05-02", "2026-05-03"):
      await books.verifikat(day, ("1930", 125, 0), ("3001", 0, 100), ("2611", 0, 25), voucher_series="B")
    asked = {"period_type": "quarterly", "year": 2026, "period": 2}
    whole = await explained(books, "vat_payable", **asked)
    monkeypatch.setattr(vat, "VAT_LINE_PAGE", 1)
    paged = await explained(books, "vat_payable", **asked)
    assert paged == whole
    assert (paged["value"], paged["drilldown"]["total"], paged["reconciles"]) == (1225, 5, True)

    monkeypatch.setattr(vat, "VAT_LINE_MAX_PAGES", 3)
    cut = await explained(books, "vat_payable", **asked)
    assert (cut["value"], cut["drilldown"]["total"], cut["reconciles"]) == (1225, 4, False)
    assert cut["reconciliation_note"] == "account 2611: more than 3 lines, drill-down cut"


@pytest.mark.asyncio
class TestInvoiceExplanations:
  async def test_unpaid_customer_invoices_customers_with_handles_invoices_with_inv_handles(self, books: Books) -> None:
    await insert_world(books)
    e = await explained(books, "unpaid_customer_invoices")
    assert e["count"] == 2
    customer = {"kind": "customer", "customer_id": CUS1, "handle": "cus_c1000000000040008000000000000001", "amount": 12500}
    assert e["contributors"][0].items() >= customer.items()
    assert e["drilldown"]["kind"] == "invoices"
    invoice = {"invoice_id": INV1, "handle": "inv_a1000000000040008000000000000001", "number": "1001", "outstanding_sek": 12500}
    assert e["drilldown"]["items"][0].items() >= invoice.items()
    assert e["reconciles"]

  async def test_unpaid_supplier_invoices_the_open_supplier_invoice_with_its_sinv_handle(self, books: Books) -> None:
    await insert_world(books)
    e = await explained(books, "unpaid_supplier_invoices")
    assert e["drilldown"]["kind"] == "supplier_invoices"
    (item,) = e["drilldown"]["items"]
    invoice = {"supplier_invoice_id": SINV1, "handle": "sinv_b2000000000040008000000000000001", "number": "F-77", "outstanding_sek": 10000}
    assert item.items() >= invoice.items()
    assert e["reconciles"]


@pytest.mark.asyncio
class TestPagingAndTheExplainHandle:
  async def test_pages_the_drill_down_with_limit_and_offset(self, books: Books) -> None:
    await insert_world(books)
    first = (await explained(books, "result_to_date", {"limit": 2}, as_of_date="2026-06-30"))["drilldown"]
    assert len(first["items"]) == 2
    assert (first["offset"], first["next_offset"]) == (0, 2)
    rest = (await explained(books, "result_to_date", {"limit": 500, "offset": 2}, as_of_date="2026-06-30"))["drilldown"]
    assert rest["next_offset"] is None
    assert first["total"] == rest["total"]
    assert len(rest["items"]) == first["total"] - 2

  async def test_pins_a_defaulted_scope_so_the_explanation_is_of_the_same_figure(self, books: Books) -> None:
    await insert_world(books)
    value = (await get_measure(books.session, books.company_id, "accounts_receivable", {}, today="2026-06-30")).data
    assert value["explain"] == {
      "tool": "gnubok_explain_measure",
      "arguments": {"measure_id": "accounts_receivable", "as_of_date": "2026-06-30"},
      "v1_path": f"/api/v1/companies/{books.company_id}/measures/accounts_receivable/explain?as_of_date=2026-06-30",
    }
    arguments = dict(value["explain"]["arguments"])
    assert (await explained(books, arguments.pop("measure_id"), **arguments))["value"] == value["value"]

  async def test_pins_the_fiscal_period_of_a_period_measure(self, books: Books) -> None:
    await insert_world(books)
    value = await get_measure(books.session, books.company_id, "net_revenue", {"to_date": "2026-05-31"})
    assert value.data["explain"]["arguments"] == {"measure_id": "net_revenue", "period_id": FP, "to_date": "2026-05-31"}


@pytest.mark.asyncio
class TestLedgerForAccounts:
  """The income measures' drill-down leaves out what the resultaträkning leaves out ('exclude-all-year-end'): the set of
  year_end_chain_entry_ids, which also holds a resultatavslut booked in a previous system or by hand, not only source_type
  'year_end'."""

  @pytest_asyncio.fixture
  async def sale(self, books: Books) -> str:
    sale = await books.verifikat("2026-12-30", ("1930", 10000, 0), ("3001", 0, 10000))
    await books.verifikat("2026-12-31", ("3001", 9950, 0), ("2099", 0, 9950), source_type="import", description="Resultatavslut")
    await books.verifikat("2026-12-31", ("3001", 50, 0), ("2990", 0, 50), source_type="year_end")
    return sale

  async def test_drops_the_exclude_all_year_end_set_when_exclude_year_end_is_set(self, books: Books, sale: str) -> None:
    ledgers = await ledger_for_accounts(MeasureContext(books.session, books.company_id), str(books.period_id), ["3001"], exclude_year_end=True)
    assert [line["journal_entry_id"] for line in ledgers["3001"].lines] == [sale]
    assert ledgers["3001"].closing == -10000

  async def test_keeps_every_line_without_it(self, books: Books, sale: str) -> None:
    ledgers = await ledger_for_accounts(MeasureContext(books.session, books.company_id), str(books.period_id), ["3001"])
    assert len(ledgers["3001"].lines) == 3
    assert ledgers["3001"].closing == 0

  @pytest.mark.parametrize("id_", ["net_revenue", "result_to_date"])
  async def test_a_closed_years_figure_adds_up_from_the_entries_before_its_bokslut(self, books: Books, sale: str, id_: str) -> None:
    params = {"as_of_date": "2026-12-31"} if id_ == "result_to_date" else {"period_id": str(books.period_id)}
    e = await explained(books, id_, **params)
    assert (e["value"], e["reconciles"]) == (10000, True)
    assert [line["journal_entry_id"] for line in e["drilldown"]["items"]] == [sale]


def test_the_tie_out_tolerance_grows_with_the_addends() -> None:
  assert ties_out(Decimal("100.01"), Decimal(100), 2)
  assert not ties_out(Decimal("100.01"), Decimal(100), 1)
  assert not ties_out(Decimal("100.01"), Decimal(100), 0)


def refused(outcome: OperationOutcome, code: str) -> OperationOutcome:
  """Every code is registered with a Swedish message, and the runtime sentence is Swedish too."""
  assert (outcome.ok, outcome.code) == (False, code)
  entry = get_error_entry(code)
  assert entry is not None
  assert entry.thrown_message_sv
  assert outcome.message_sv is not None
  assert len(outcome.message_sv) > 10
  return outcome


def failing(books: Books, message: str, code: str) -> Callable[..., Awaitable[Any]]:
  async def fail(*_args: Any, **_kwargs: Any) -> Any:
    await raise_db_error(books.session, message, code)

  return fail


@pytest.mark.asyncio
class TestRefusals:
  async def ask(self, books: Books, id_: str, *, today: str | None = None, **params: Any) -> OperationOutcome:
    return await get_measure(books.session, books.company_id, id_, params, today=today)

  async def test_an_unknown_measure_lists_the_valid_ids(self, books: Books) -> None:
    outcome = refused(await self.ask(books, "cash"), "MEASURE_NOT_FOUND")
    assert outcome.details["valid"] == list(MEASURE_IDS)
    refused(await explain_measure(books.session, books.company_id, "cash", {}), "MEASURE_NOT_FOUND")

  async def test_vat_payable_without_a_momsperiod_asks_for_one_instead_of_guessing(self, books: Books) -> None:
    assert "period_type" in (refused(await self.ask(books, "vat_payable"), "MEASURE_PERIOD_REQUIRED").message_sv or "")

  async def test_a_quarter_that_does_not_exist_is_refused(self, books: Books) -> None:
    refused(await self.ask(books, "vat_payable", period_type="quarterly", year=2026, period=5), "MEASURE_RANGE_INVALID")

  async def test_period_id_is_only_for_helarsmoms(self, books: Books) -> None:
    await insert_world(books)
    refused(await self.ask(books, "vat_payable", period_type="monthly", year=2026, period=1, period_id=FP), "MEASURE_PARAMETER_NOT_ACCEPTED")

  async def test_a_parameter_the_measure_does_not_take_is_refused_not_ignored(self, books: Books) -> None:
    outcome = refused(await self.ask(books, "accounts_receivable", from_date="2026-01-01"), "MEASURE_PARAMETER_NOT_ACCEPTED")
    assert (outcome.details["refused"], outcome.details["accepted"]) == (["from_date"], ["as_of_date"])

  async def test_a_date_no_fiscal_period_covers_is_refused_not_answered_as_zero(self, books: Books) -> None:
    await insert_world(books)
    outcome = refused(await self.ask(books, "accounts_receivable", as_of_date="2024-06-30"), "MEASURE_PERIOD_NOT_FOUND")
    assert "2024-06-30" in (outcome.message_sv or "")

  async def test_a_default_date_outside_every_fiscal_period_is_refused_too(self, books: Books) -> None:
    await insert_world(books)
    refused(await self.ask(books, "net_revenue", today="2027-02-01"), "MEASURE_PERIOD_NOT_FOUND")

  async def test_a_period_id_that_is_not_the_companys_is_refused(self, books: Books) -> None:
    await insert_world(books)
    refused(await self.ask(books, "net_revenue", period_id=str(uuid4())), "MEASURE_PERIOD_NOT_FOUND")
    await books.session.execute(text("UPDATE fiscal_periods SET company_id = :other WHERE id = :id"), {"other": await self.another_company(books), "id": FP})
    refused(await self.ask(books, "net_revenue", period_id=FP), "MEASURE_PERIOD_NOT_FOUND")

  async def another_company(self, books: Books) -> Any:
    row = await books.session.execute(
      text("INSERT INTO companies (name, entity_type, created_by) VALUES ('Annat AB', 'aktiebolag', :u) RETURNING id"), {"u": books.user_id}
    )
    return row.scalar_one()

  async def test_a_range_outside_the_fiscal_year_is_refused_with_the_reports_own_sentence(self, books: Books) -> None:
    await insert_world(books)
    outcome = refused(await self.ask(books, "net_revenue", period_id=FP, from_date="2025-12-01"), "MEASURE_RANGE_INVALID")
    assert "räkenskapsåret" in (outcome.message_sv or "")

  async def test_a_malformed_as_of_date_is_refused(self, books: Books) -> None:
    refused(await self.ask(books, "unpaid_customer_invoices", as_of_date="2026-02-30"), "MEASURE_RANGE_INVALID")

  @pytest.mark.parametrize("id_", ["accounts_receivable", "accounts_payable", "bank_balance"])
  async def test_a_country_whose_pack_has_no_account_for_the_role_is_refused_never_read_off_bas(
    self, books: Books, monkeypatch: pytest.MonkeyPatch, id_: str
  ) -> None:
    await insert_world(books)

    # companies.jurisdiction is CHECK-pinned to 'SE'.
    async def norway(*_: Any) -> Any:
      return balances.AccountRoleScope("NO")

    monkeypatch.setattr(balances, "_jurisdiction_of", norway)
    outcome = refused(await self.ask(books, id_, as_of_date="2026-06-30"), "MEASURE_ACCOUNT_ROLE_UNAVAILABLE")
    assert outcome.details["jurisdiction"] == "NO"

  async def test_an_unreadable_reskontra_refuses_where_the_report_shows_an_empty_one(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(books)
    monkeypatch.setattr(ar_ledger_invoices, "get_ar_ledger_invoices", failing(books, "permission denied for table invoices", "42501"))
    refused(await self.ask(books, "unpaid_customer_invoices"), "MEASURE_SOURCE_FAILED")
    # The report, on the same failure, answers the plausible wrong number the measure refuses; the session still works.
    assert (await generate_ar_ledger(books.session, books.company_id))["total_outstanding"] == 0

  async def test_an_unreadable_momsdeklaration_refuses(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(books)
    monkeypatch.setattr(declaration_totals_rpc, "get_vat_declaration_totals", failing(books, "function does not exist", "42883"))
    outcome = refused(await self.ask(books, "vat_payable", period_type="quarterly", year=2026, period=1), "MEASURE_SOURCE_FAILED")
    assert outcome.details["report"] == "Momsdeklaration (SKV 4700)"
    # The read failed in the database; the caller's transaction still works.
    assert (await books.session.execute(text("SELECT 1"))).scalar_one() == 1

  async def test_a_period_id_that_is_no_id_refuses(self, books: Books) -> None:
    refused(await self.ask(books, "net_revenue", period_id="2026"), "MEASURE_SOURCE_FAILED")

  @pytest.mark.parametrize("ask", [get_measure, explain_measure])
  async def test_a_transient_failure_is_raised_again_so_the_door_answers_it_as_retryable(self, books: Books, monkeypatch: pytest.MonkeyPatch, ask: Any) -> None:
    await insert_world(books)
    timeout = failing(books, "canceling statement due to statement timeout", "57014")
    monkeypatch.setattr(trial_balance, "get_trial_balance_aggregates", timeout)
    with pytest.raises(DatabaseError, match="statement timeout"):
      await ask(books.session, books.company_id, "accounts_receivable", {"as_of_date": "2026-06-30"})

  async def test_explain_refuses_the_same_way(self, books: Books) -> None:
    refused(await explain_measure(books.session, books.company_id, "vat_payable", {}), "MEASURE_PERIOD_REQUIRED")


class TestTheRegistry:
  def test_lists_every_measure_with_a_definition_parameters_and_the_report_it_equals(self) -> None:
    measures = list_measures()
    assert [m["measure_id"] for m in measures] == list(MEASURE_IDS) == list(REGISTERED_MEASURE_IDS)
    for m in measures:
      assert min(len(m["definition"]), len(m["definition_sv"])) > 80, m["measure_id"]
      assert m["parameters"], m["measure_id"]
      assert m["equals"]["mcp_tool"].startswith("gnubok_"), m["measure_id"]
      assert m["equals"]["v1_path"].startswith("/reports/"), m["measure_id"]
      assert not re.search("[\u2013\u2014]", m["definition"] + m["definition_sv"] + m["name_sv"]), m["measure_id"]

  def test_every_measure_is_asked_in_the_recorded_scenarios(self) -> None:
    """The TS suite's coverage case: a measure without a parity case fails here."""
    asked = {a["measure"] for a in SCENARIOS["base"]["answers"] if a["value"]["ok"]}
    assert {m.id for m in MEASURE_DEFINITIONS} - asked == set()

  @pytest.mark.needs_stub("src/lib/operations/measures.ts:MEASURE_ID_LIST (agent.api.22)")
  def test_keeps_the_id_list_the_operation_documents_in_step_with_the_registry(self) -> None:
    from api.operations.measures import MEASURE_ID_LIST  # type: ignore[import-not-found]

    assert ", ".join(MEASURE_IDS) == MEASURE_ID_LIST

  def test_ruta_49_terms_is_the_sum_rutor_from_totals_files_as_ruta_49(self) -> None:
    totals = {account: {"debit": Decimal((i * 37) % 101), "credit": Decimal((i * 53) % 97)} for i, account in enumerate(ACCOUNT_RUTA)}
    rutor = rutor_from_totals(totals)
    assert sum(sign * rutor[box] for box, sign in RUTA_49_TERMS) == rutor["ruta49"]
