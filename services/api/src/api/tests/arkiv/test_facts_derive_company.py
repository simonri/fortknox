"""Port of src/lib/arkiv/facts/__tests__/derive-company.test.ts; the derivation runs on the real books, graph and fact store."""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from api.arkiv.facts import derive_company
from api.arkiv.facts.derive_company import (
  CompanyFactDraft,
  CompanyFactInputs,
  Counterparty,
  LedgerLine,
  LoanBalance,
  company_facts_from,
  derive_company_facts,
  period_start,
)
from api.arkiv.predicates import PREDICATES
from api.tests.arkiv.books import Books
from api.tests.arkiv.conftest import insert_fact, insert_party
from api.tests.documents.conftest import row, rows
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TODAY = "2026-09-22"
NAMES = {"5420": "Programvaror", "7210": "Löner till tjänstemän"}
TIC = {
  "sniCodes": [{"code": "62010", "name": "Dataprogrammering"}, {"code": "64920", "name": "Annan kreditgivning"}],
  "beneficialOwners": [{"name": "Anna Exempel", "extentDescription": "100 %"}],
  "employeeRange": "Inga anställda",
}


def line(account: str, day: str, debit: int = 0, credit: int = 0) -> LedgerLine:
  return LedgerLine(account, day, Decimal(debit), Decimal(credit))


def facts_of(**inputs: Any) -> list[CompanyFactDraft]:
  return company_facts_from(CompanyFactInputs(**{"today": TODAY, "account_name": NAMES.get, **inputs}))


def by(drafts: list[CompanyFactDraft], predicate: str) -> list[CompanyFactDraft]:
  return [d for d in drafts if d.predicate == predicate]


class TestCompanyFactsFrom:
  def test_every_predicate_it_writes_is_in_the_vocabulary_on_the_company_with_the_right_cardinality(self) -> None:
    drafts = facts_of(
      lines=[
        *(line("7210", day, 70000) for day in ("2026-07-25", "2026-08-25")),
        line("3010", "2026-08-01", 0, 100000),
        line("5420", "2026-06-01", 30000),
        line("5420", "2026-07-01", 20000),
        line("5420", "2026-08-01", 50000),
      ],
      loan_balances=[LoanBalance("2359", Decimal(500000))],
      active_employees=2,
      accounting_method="accrual",
      fiscal_year_start_month=1,
      tic=TIC,
      bank_connections=[{"bank_name": "Swedbank", "created_at": "2026-02-01T10:00:00Z"}],
      counterparties=[Counterparty("Almi", Decimal(60000))],
    )
    assert len(drafts) == 12
    for d in drafts:
      assert (PREDICATES[d.predicate].subject, PREDICATES[d.predicate].single_valued) == ("company", d.single_valued), d.predicate

  def test_averages_salary_over_the_months_that_had_any_nets_revenue_and_states_the_loan_balance_it_is_handed(self) -> None:
    drafts = facts_of(
      lines=[
        line("7210", "2026-07-25", 50000),
        line("7210", "2026-08-25", 70000),
        line("7290", "2026-08-25", 8400),
        line("3010", "2026-08-01", 0, 100000),
        line("3010", "2026-08-15", 20000),  # a credit note
      ],
      # Paid out before the period and amortised once: what stands on 2359 today.
      loan_balances=[LoanBalance("2359", Decimal(489583))],
    )
    [salary], [revenue], [loan] = (by(drafts, p) for p in ("monthly_salary_cost", "revenue_12m", "loan_balance"))
    assert (salary.value, salary.value_text, salary.source_kind) == (64200, "64 200 kr/mån (2 mån med lön)", "ledger")
    assert revenue.value == 80000
    assert (loan.value, loan.value_text) == (489583, "489 583 kr (2359)")
    assert loan.evidence == {"accounts": [{"account": "2359", "balance": 489583}], "as_of": TODAY}

  def test_counts_a_convertible_on_2320_as_a_loan_and_breaks_the_balance_down_per_account(self) -> None:
    [loan] = by(facts_of(loan_balances=[LoanBalance("2359", Decimal(7390)), LoanBalance("2320", Decimal(400000))]), "loan_balance")
    assert (loan.value, loan.value_text) == (407390, "407 390 kr (2320: 400 000 kr; 2359: 7 390 kr)")

  def test_writes_a_baseline_only_for_accounts_with_three_months_of_cost_with_the_typical_month_and_its_range(self) -> None:
    drafts = facts_of(
      lines=[
        line("5420", "2026-06-01", 30000),
        line("5420", "2026-06-15", 5000),
        line("5420", "2026-07-01", 20000),
        line("5420", "2026-08-01", 50000),
        line("6570", "2026-08-01", 140),
        line("6570", "2026-09-01", 140),
      ]
    )
    [baseline] = by(drafts, "monthly_cost_baseline")
    assert baseline.value == {"account": "5420", "name": "Programvaror", "median": 35000, "low": 20000, "high": 50000, "months": 3}
    assert baseline.value_text == "5420 Programvaror: typiskt 35 000 kr/mån (20 000 kr till 50 000 kr, 3 mån)"

  def test_keeps_the_five_biggest_counterparties_by_flow_in_order_each_pointing_at_its_graph_node(self) -> None:
    counterparties = [Counterparty(name, Decimal(i * 1000), f"party:{name}") for i, name in enumerate("ABCDEF", 1)]
    top = by(facts_of(counterparties=counterparties), "top_counterparty")
    assert [d.value["name"] for d in top] == ["F", "E", "D", "C", "B"]
    assert top[0].value_text == "F: 6 000 kr (12 mån)"
    assert top[0].evidence == {"node": "party:F", "from": "2025-09-22", "to": TODAY}

  def test_leaves_fiscal_year_and_board_to_a_document_or_a_person_when_they_hold_it_and_says_where_a_registry_value_comes_from(self) -> None:
    held = facts_of(fiscal_year_start_month=1, accounting_method="cash", held_by_higher_trust={"fiscal_year"})
    assert by(held, "fiscal_year") == []
    assert by(held, "accounting_method")[0].value_text == "Bokslutsmetoden (kontantmetoden), enligt inställningarna"
    [free] = facts_of(fiscal_year_start_month=7)
    assert (free.value, free.source_kind) == ("0701 - 0630", "registry")

  def test_reads_industry_owners_and_the_registry_employee_range_from_the_bolagsverket_snapshot(self) -> None:
    assert {d.predicate: d.value_text for d in facts_of(tic=TIC)} == {
      "sni_codes": "62010 Dataprogrammering; 64920 Annan kreditgivning",
      "beneficial_owners": "Anna Exempel (100 %)",
      "employee_range_registry": "Inga anställda (enligt registret)",
    }

  def test_writes_nothing_from_an_empty_company(self) -> None:
    assert facts_of() == []
    assert period_start(TODAY) == "2025-09-22"


@pytest.mark.asyncio
class TestDeriveCompanyFacts:
  async def test_reads_the_books_retires_what_an_earlier_run_derived_and_this_one_does_not_and_marks_the_graph_stale(
    self, session: AsyncSession, tenant: Seeded
  ) -> None:
    books = Books(session, tenant)
    await insert_fiscal_period(session, tenant.user_id, tenant.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
    # Two years of 2320: the loan and the ingående balans that restates it. The sum of the postings is 800 000; what
    # stands on the account is 400 000.
    await books.entry("2025-10-16", {"2320": -400000, "1930": 400000})
    await books.entry("2026-01-01", {"2320": -400000, "1930": 400000}, "opening_balance")
    # A reversed cost and its storno: both stay in, so the account has cost in three months.
    for day in ("2026-05-01", "2026-06-01"):
      await books.entry(day, {"5420": 1000, "1930": -1000})
    wrong = await books.entry("2026-07-01", {"5420": 1000, "1930": -1000})
    await books.entry("2026-07-01", {"5420": -1000, "1930": 1000}, "storno", reverses_id=wrong)
    almi = await insert_party(session, tenant, "Almi")
    await books.bank_row("2026-08-31", await books.entry("2026-08-31", {"8410": 500, "1930": -500}), "Almi")
    await books.bank_row("2026-08-30", await books.entry("2026-08-30", {"8410": 200, "1930": -200}), "Konsult")
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, accounting_method, fiscal_year_start_month) VALUES (:c, :u, 'cash', 1)"),
      {"c": tenant.company_id, "u": tenant.user_id},
    )
    await session.execute(text("UPDATE companies SET tic_snapshot = '{\"employeeRange\": \"1-4 anställda\"}' WHERE id = :c"), {"c": tenant.company_id})
    for bank, status in (("Swedbank", "active"), ("Nordea", "expired")):
      await books.owned("bank_connections", provider="x", bank_name=bank, status=status, created_at="2026-02-01T23:30:00Z")

    async def held(predicate: str, value_text: str, source_kind: str) -> Any:
      many = predicate != "loan_balance"
      return await insert_fact(session, tenant, predicate, value_text, source_kind=source_kind, single_valued=not many)

    old = await held("top_counterparty", "Utbetalning: 502 713 kr (12 mån)", "ledger")
    old_loan = await held("loan_balance", "7 390 kr (2359)", "ledger")
    persons = await held("top_counterparty", "Kund AB", "person")
    await insert_fact(session, tenant, "fiscal_year", "0101 - 1231", source_kind="extraction", single_valued=True)

    out = await derive_company_facts(session, tenant.company_id, TODAY, {"5420": "Programvaror"}.get)
    assert (out["recorded"], out["retired"]) == (8, 1)
    assert out["predicates"] == [
      "loan_balance",
      "monthly_cost_baseline",
      "top_counterparty",
      "employee_count",
      "accounting_method",
      "bank_connection",
      "employee_range_registry",
    ]
    live = await rows(session, "SELECT predicate, value_text, value, sources FROM company_facts WHERE sys_to IS NULL AND rank <> 'deprecated'")
    texts = {(f["predicate"], f["value_text"]) for f in live}
    assert texts == {
      ("loan_balance", "400 000 kr (2320)"),
      ("monthly_cost_baseline", "5420 Programvaror: typiskt 1 000 kr/mån (1 000 kr till 1 000 kr, 3 mån)"),
      ("top_counterparty", "Almi: 500 kr (12 mån)"),
      ("top_counterparty", "Konsult: 200 kr (12 mån)"),
      ("top_counterparty", "Kund AB"),
      ("employee_count", "0 aktiva anställda i lönesystemet"),
      ("accounting_method", "Bokslutsmetoden (kontantmetoden), enligt inställningarna"),
      ("bank_connection", "Swedbank, ansluten 2026-02-01"),
      ("employee_range_registry", "1-4 anställda (enligt registret)"),
      ("fiscal_year", "0101 - 1231"),
    }
    # The counterparty that fell out is retired; a single-valued fact is superseded by the record itself; a person's fact is theirs.
    retired = await row(session, "SELECT rank, deprecation_reason FROM company_facts WHERE id = :id", id=old)
    assert retired == {"rank": "deprecated", "deprecation_reason": "not derived by the latest run"}
    assert await scalar(session, "SELECT supersedes_id FROM company_facts WHERE value_text = '400 000 kr (2320)'") == old_loan
    assert await scalar(session, "SELECT rank FROM company_facts WHERE id = :id", id=persons) == "normal"
    # The graph's flow, halved into money moved, keeps the node ref.
    nodes = {f["value"]["name"]: f["sources"][0]["node"] for f in live if isinstance(f["value"], dict) and "flow" in f["value"]}
    assert nodes == {"Almi": f"party:{almi}", "Konsult": "merchant:konsult"}
    assert await scalar(session, "SELECT stale FROM arkiv_graph_snapshots WHERE company_id = :c", c=tenant.company_id) is True

    # A nightly run leaves no churn.
    before = await scalar(session, "SELECT count(*) FROM company_facts")
    assert (await derive_company_facts(session, tenant.company_id, TODAY, {"5420": "Programvaror"}.get))["retired"] == 0
    assert await scalar(session, "SELECT count(*) FROM company_facts") == before

  async def test_leaves_the_graph_alone_when_there_was_nothing_to_record(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    # The register always answers how many employees there are; Accounted's test had it answer nothing.
    monkeypatch.setattr(derive_company, "company_facts_from", lambda _inputs: [])
    out = await derive_company_facts(session, tenant.company_id, TODAY, lambda _account: None)
    assert out == {"recorded": 0, "retired": 0, "predicates": []}
    assert await rows(session, "SELECT id FROM company_facts") == []
    assert await scalar(session, "SELECT stale FROM arkiv_graph_snapshots WHERE company_id = :c", c=tenant.company_id) is False

  async def test_a_loan_balance_that_cannot_be_read_stops_the_run(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await Books(session, tenant).entry("2026-01-16", {"2320": -400000, "1930": 400000})

    async def unreadable(*_args: Any) -> None:
      return None

    monkeypatch.setattr(derive_company, "account_balance_through", unreadable)
    with pytest.raises(RuntimeError, match="^company facts input failed: balance of 2320$"):
      await derive_company_facts(session, tenant.company_id, TODAY, lambda _account: None)
    assert await rows(session, "SELECT id FROM company_facts") == []
