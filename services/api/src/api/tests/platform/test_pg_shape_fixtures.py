"""The pg fixtures platform.knowledge.03 ports (tests/pg/bank-row-shapes.ts, tests/pg/kontantmetod-carry-fixtures.ts,
tests/pg/nested-plans.ts). Accounted has no tests of its own for them; these pin that each builds rows the migrated
database accepts, and the contracts the banking, bookkeeping and invoicing tests rely on.
"""

from datetime import date
from decimal import Decimal
from typing import get_args
from uuid import UUID

import pytest
from api.tests.fixtures import bank_row_shapes, kontantmetod_carry
from api.tests.fixtures.bank_row_shapes import AMOUNT, SHAPES, Shape
from api.tests.fixtures.kontantmetod_carry import CUSTOMER_CARRY_LINES, PERIOD_END, SUPPLIER_CARRY_LINES, CashCompany
from api.tests.fixtures.nested_plans import PlanNode, main_tree_scans, nested_plans
from api.tests.fixtures.pg import insert_transaction, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ANCHORED = "SELECT EXISTS (SELECT 1 FROM bank_row_anchors a WHERE a.transaction_id = :t)"


class TestBankRowShapes:
  def test_every_shape_states_its_answer(self) -> None:
    assert set(SHAPES) == set(get_args(Shape))

  @pytest.mark.asyncio
  @pytest.mark.parametrize("shape", list(SHAPES))
  @pytest.mark.parametrize("amount", [AMOUNT, -AMOUNT])
  async def test_shape_is_anchored_as_it_states(self, session: AsyncSession, shape: Shape, amount: int) -> None:
    # Accounted's head is_transaction_booked is exactly this EXISTS over the anchor view.
    b = await bank_row_shapes.books(session)
    tx = await bank_row_shapes.row(session, b, shape, amount)
    assert await scalar(session, ANCHORED, t=tx) is SHAPES[shape].booked

  @pytest.mark.asyncio
  async def test_books_has_one_primary_1930_account_and_is_the_users_active_company(self, session: AsyncSession) -> None:
    b = await bank_row_shapes.books(session)
    assert await scalar(session, "SELECT ledger_account FROM cash_accounts WHERE id = :id AND is_primary", id=b.cash) == "1930"
    assert await scalar(session, "SELECT active_company_id FROM user_preferences WHERE user_id = :u", u=b.user_id) == b.company_id

  def test_bank_lines_put_the_bank_leg_on_the_side_of_the_money(self) -> None:
    incoming, income = bank_row_shapes.bank_lines(AMOUNT)
    assert (incoming.account_number, incoming.debit_amount, income.account_number, income.credit_amount) == ("1930", AMOUNT, "3001", AMOUNT)
    outgoing, cost = bank_row_shapes.bank_lines(Decimal("-12.50"), "1931")
    assert (outgoing.account_number, outgoing.credit_amount, cost.account_number, cost.debit_amount) == (
      "1931",
      Decimal("12.50"),
      "6110",
      Decimal("12.50"),
    )


async def _mark_and_link(session: AsyncSession, company: CashCompany, carry: UUID, invoice: UUID) -> None:
  """What record_kontantmetod_cutoff_link writes for a customer invoice (its port is bookkeeping's)."""
  await session.execute(
    text("""
      INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id, invoice_id)
      VALUES (:c, :fp, 'receivable_invoice', :e, :i)
    """),
    {"c": company.company_id, "fp": company.fiscal_period_id, "e": carry, "i": invoice},
  )
  await session.execute(text("UPDATE invoices SET journal_entry_id = :e WHERE id = :i"), {"e": carry, "i": invoice})


class TestKontantmetodCarry:
  def test_carry_lines_balance_as_their_docstrings_state(self) -> None:
    for lines, total in ((CUSTOMER_CARRY_LINES, 1250), (SUPPLIER_CARRY_LINES, 500)):
      assert sum(Decimal(line.debit_amount) for line in lines) == sum(Decimal(line.credit_amount) for line in lines) == total
    assert [line.account_number for line in CUSTOMER_CARRY_LINES] == ["1510", "3001", "2611"]
    assert [line.account_number for line in SUPPLIER_CARRY_LINES] == ["6110", "2641", "2440"]

  @pytest.mark.asyncio
  async def test_seeds_a_cash_method_company_with_the_next_year_open(self, session: AsyncSession) -> None:
    company = await kontantmetod_carry.seed_cash_company(session)
    assert await scalar(session, "SELECT accounting_method FROM company_settings WHERE company_id = :c", c=company.company_id) == "cash"
    assert await scalar(session, "SELECT period_start FROM fiscal_periods WHERE id = :id", id=company.next_period_id) == date(2027, 1, 1)
    accrual = await kontantmetod_carry.seed_cash_company(session, "accrual", sandbox=True)
    assert await scalar(session, "SELECT is_sandbox FROM company_settings WHERE company_id = :c", c=accrual.company_id) is True

  @pytest.mark.asyncio
  async def test_invoices_total_their_subtotal_and_vat(self, session: AsyncSession) -> None:
    company = await kontantmetod_carry.seed_cash_company(session)
    invoice = await kontantmetod_carry.insert_customer_invoice(session, company, subtotal=Decimal("100.10"), vat=Decimal("25.03"))
    assert await scalar(session, "SELECT total FROM invoices WHERE id = :id", id=invoice) == Decimal("125.13")
    supplier = await kontantmetod_carry.insert_supplier_invoice(session, company)
    credit = await kontantmetod_carry.insert_supplier_invoice(session, company, is_credit_note=True, credited_invoice_id=supplier)
    assert await scalar(session, "SELECT status FROM supplier_invoices WHERE id = :id", id=supplier) == "registered"
    assert await scalar(session, "SELECT status FROM supplier_invoices WHERE id = :id", id=credit) == "credited"
    assert await kontantmetod_carry.invoice_link(session, invoice) is None
    assert await kontantmetod_carry.supplier_invoice_link(session, supplier) is None

  @pytest.mark.asyncio
  async def test_post_carry_dates_it_on_period_end_with_the_closing_year_as_source(self, session: AsyncSession) -> None:
    company = await kontantmetod_carry.seed_cash_company(session)
    carry = await kontantmetod_carry.post_carry(session, company, supplier=True)
    row = (
      await session.execute(text("SELECT entry_date, source_type, source_id, description, status FROM journal_entries WHERE id = :id"), {"id": carry})
    ).one()
    assert tuple(row) == (
      PERIOD_END,
      "year_end",
      company.fiscal_period_id,
      "Leverantörsfaktura LF-1: obetald vid bokslut (kontantmetoden)",
      "posted",
    )
    unsourced = await kontantmetod_carry.post_carry(session, company, source_id=None)
    assert await scalar(session, "SELECT source_id FROM journal_entries WHERE id = :id", id=unsourced) is None

  @pytest.mark.asyncio
  async def test_storno_mirrors_the_lines_and_ends_the_live_carry(self, session: AsyncSession) -> None:
    company = await kontantmetod_carry.seed_cash_company(session)
    invoice = await kontantmetod_carry.insert_customer_invoice(session, company)
    carry = await kontantmetod_carry.post_carry(session, company)
    await _mark_and_link(session, company, carry, invoice)
    assert await kontantmetod_carry.live_carry(session, invoice, None) == [carry]
    assert await kontantmetod_carry.marker_kinds(session, company.company_id) == ["receivable_invoice"]

    storno = await kontantmetod_carry.storno_entry(session, company, carry)
    assert await kontantmetod_carry.entry_status(session, carry) == "reversed"
    assert await kontantmetod_carry.entry_status(session, storno) == "posted"
    mirrored = (
      await session.execute(
        text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order"),
        {"id": storno},
      )
    ).all()
    assert [tuple(line) for line in mirrored] == [("1510", 0, 1250), ("3001", 1000, 0), ("2611", 250, 0)]
    assert await scalar(session, "SELECT description FROM journal_entries WHERE id = :id", id=storno) == (
      "Makulering: Kundfaktura F-1: obetald vid bokslut (kontantmetoden)"
    )
    assert await kontantmetod_carry.live_carry(session, invoice, None) == []

  @pytest.mark.asyncio
  async def test_a_refused_cas_leaves_the_storno_posted_and_the_original_intact(self, session: AsyncSession) -> None:
    company = await kontantmetod_carry.seed_cash_company(session)
    carry = await kontantmetod_carry.post_carry(session, company)
    first = await kontantmetod_carry.storno_entry(session, company, carry)
    second = await kontantmetod_carry.post_storno(session, company, carry)
    await kontantmetod_carry.mark_reversed(session, carry, second)
    assert await scalar(session, "SELECT reversed_by_id FROM journal_entries WHERE id = :id", id=carry) == first
    assert await kontantmetod_carry.entry_status(session, second) == "posted"

  @pytest.mark.asyncio
  async def test_payment_rows_default_to_the_invoice_totals(self, session: AsyncSession) -> None:
    company = await kontantmetod_carry.seed_cash_company(session)
    invoice = await kontantmetod_carry.insert_customer_invoice(session, company)
    supplier = await kontantmetod_carry.insert_supplier_invoice(session, company)
    paid = await kontantmetod_carry.insert_invoice_payment_row(session, company, invoice, date(2027, 1, 20))
    paid_out = await kontantmetod_carry.insert_supplier_payment_row(session, company, supplier, date(2027, 1, 21))
    assert await scalar(session, "SELECT amount FROM invoice_payments WHERE id = :id", id=paid) == 1250
    assert await scalar(session, "SELECT amount FROM supplier_invoice_payments WHERE id = :id", id=paid_out) == 500

  @pytest.mark.asyncio
  @pytest.mark.needs_stub("api.bookkeeping.kontantmetod_cutoff.record_kontantmetod_cutoff_link")
  async def test_carry_customer_invoice_marks_and_links_a_live_carry(self, session: AsyncSession) -> None:
    company = await kontantmetod_carry.seed_cash_company(session)
    invoice = await kontantmetod_carry.insert_customer_invoice(session, company)
    carry = await kontantmetod_carry.carry_customer_invoice(session, company, invoice)
    assert await kontantmetod_carry.invoice_link(session, invoice) == carry
    assert await kontantmetod_carry.live_carry(session, invoice, None) == [carry]


class TestNestedPlans:
  @pytest.mark.asyncio
  async def test_reports_the_statement_inside_a_function_body(self, session: AsyncSession) -> None:
    b = await bank_row_shapes.books(session)
    tx = await insert_transaction(session, b.company_id, b.user_id, cash_account_id=b.cash)
    call = "SELECT public.bank_anchor_settlement_account(:c, :cash, 'SEK')"
    plans = await nested_plans(session, b.user_id, call, {"c": b.company_id, "cash": b.cash}, company_id=b.company_id)
    assert any("cash_accounts" in plan["query"] and "bank_anchor_settlement_account" not in plan["query"] for plan in plans)
    assert all("Node Type" in plan["plan"] for plan in plans)
    # The savepoint took the settings with it: the next statement is not explained.
    assert await scalar(session, "SELECT current_setting('auto_explain.log_min_duration')") == "-1"
    assert await scalar(session, "SELECT count(*) FROM transactions WHERE id = :t", t=tx) == 1

  def test_main_tree_scans_skip_subplans_and_mark_join_sides(self) -> None:
    plan: PlanNode = {
      "Node Type": "Nested Loop",
      "Plans": [
        {"Node Type": "Index Scan", "Relation Name": "transactions", "Parent Relationship": "Outer"},
        {
          "Node Type": "Seq Scan",
          "Relation Name": "journal_entries",
          "Parent Relationship": "Inner",
          "Plans": [{"Node Type": "Seq Scan", "Relation Name": "transactions", "Parent Relationship": "SubPlan"}],
        },
      ],
    }
    assert main_tree_scans(plan, "transactions") == [{"node_type": "Index Scan", "under_join": True}]
    assert main_tree_scans({"Node Type": "Seq Scan", "Relation Name": "transactions"}, "transactions") == [{"node_type": "Seq Scan", "under_join": False}]
    init_plan: PlanNode = {"Node Type": "Hash Join", "Plans": [{"Node Type": "Seq Scan", "Relation Name": "x", "Parent Relationship": "InitPlan"}]}
    assert main_tree_scans(init_plan, "x") == []
