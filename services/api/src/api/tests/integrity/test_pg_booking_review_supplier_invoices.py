"""Port of tests/pg/booking-review-supplier-invoices.pg.test.ts: hard blocks on supplier invoices and Inkorg documents
(accounted#145, migration 20261031231512) against the real schema, one source type at a time:

  1. supplier_invoice_registered: the registration verifikat is judged on its lines and on its supplier invoice (the
     supplier card's name, the total in SEK). A key, an agent, a grant, a one click or a person's plain commit is refused
     before a voucher number is drawn; a person's reviewed commit posts it with a stamp of the invoice amount, and a
     booking_review limit is judged on that amount.
  2. supplier_invoice_cash_payment: the kontantmetoden payment that books the purchase, with or without a bank row; the
     stamp's amount is the bank row's when it has one.
  3. inbox_item: an Inkorg document booked without a bank row, judged on its matched supplier, the reading's seller and
     the verifikat's gross.
  4. expense_claim: an utlägg is judged on its cost, VAT, gross and the seller its Inkorg reading names, never on the
     claimant (accounted#166). Its repayment stays exempt.
  5. Never judged: the payment of a registered invoice, a supplier credit note, a customer invoice.

The RPCs are api.bookkeeping.booking_review_rpc and journal_rpc, the matching api.bookkeeping.booking_review; the steps "as"
someone are those of test_pg_booking_review_rules.py. Accounted held its SQL and BOOKING_REVIEW_SOURCES to each other; here the
one table drives the gate, so the last case holds the gate to the source types Accounted judges.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.booking_review import BOOKING_REVIEW_SOURCES, booking_review_entry_matches
from api.tests.fixtures.pg import insert_company_member, insert_user, scalar, seed_company
from api.tests.integrity.test_pg_booking_review_rules import (
  DATE,
  Line,
  Step,
  commit_as,
  entry_state,
  expect_refused,
  posted_number,
  reviewed,
  save_rule,
  stamp,
  step,
)
from api.tests.integrity.test_pg_booking_review_rules import World as RulesWorld
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def _line(account: str, debit: int = 0, credit: int = 0) -> Line:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


# A 1 250 kr supplier invoice at 25 % moms, as its registration books it.
REGISTRATION_25 = [_line("6540", 1000), _line("2641", 250), _line("2440", credit=1250)]
# The same purchase from abroad under omvänd betalningsskyldighet.
REGISTRATION_REVERSE = [_line("6540", 1000), _line("2645", 250), _line("2614", credit=250), _line("2440", credit=1000)]
# The kontantmetoden payment that books the purchase, from the bank.
CASH_PAYMENT_25 = [_line("6540", 1000), _line("2641", 250), _line("1930", credit=1250)]


@dataclass(frozen=True, slots=True)
class World(RulesWorld):
  supplier_id: UUID


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  seeded = await seed_company(session)
  member_id = await insert_user(session)
  await insert_company_member(session, seeded.company_id, member_id, "member")
  supplier_id = await scalar(
    session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Spotify AB') RETURNING id", u=seeded.user_id, c=seeded.company_id
  )
  return World(seeded.user_id, seeded.user_id, member_id, member_id, seeded.company_id, seeded.fiscal_period_id, supplier_id)


@asynccontextmanager
async def rolled_back(session: AsyncSession) -> AsyncIterator[None]:
  """One case of a loop in its own savepoint, undone afterwards."""
  savepoint = await session.begin_nested()
  try:
    yield
  finally:
    await savepoint.rollback()


async def supplier_invoice(
  session: AsyncSession, w: World, *, total: int = 1250, currency: str = "SEK", rate: Decimal | None = None, total_sek: int | None = None
) -> UUID:
  """A registered supplier invoice of the supplier, its total in its currency."""
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
                                     currency, exchange_rate, subtotal, vat_amount, total, total_sek, remaining_amount)
      VALUES (:id, :u, :c, :s, (SELECT coalesce(max(arrival_number), 0) + 1 FROM supplier_invoices WHERE company_id = :c), :n, :d,
              '2026-07-01', :cur, :rate, :total * 0.8, :total * 0.2, :total, :sek, :total)
    """),
    {
      "id": invoice_id,
      "u": w.owner_id,
      "c": w.company_id,
      "s": w.supplier_id,
      "n": f"F-{invoice_id.hex[:8]}",
      "d": DATE,
      "cur": currency,
      "rate": rate,
      "total": Decimal(total),
      "sek": total_sek,
    },
  )
  return invoice_id


async def insert_tx(session: AsyncSession, w: World, amount: int = -1250) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO transactions (company_id, user_id, currency, amount, date, description, merchant_name, category)
    VALUES (:c, :u, 'SEK', :a, :d, 'BG 5555-1234', NULL, 'uncategorized') RETURNING id
    """,
    c=w.company_id,
    u=w.owner_id,
    a=amount,
    d=DATE,
  )


async def draft(session: AsyncSession, w: World, source_type: str, lines: list[Line], *, source_id: UUID | None = None, tx_id: UUID | None = None) -> UUID:
  """A draft of the source type, pointing at its document, with a bank row when tx_id is given."""
  entry_id = uuid4()
  context: list[dict[str, Any]] = []
  if tx_id is not None:
    row = {"transaction_id": str(tx_id), "cash_account_id": None, "settlement_account": "1930", "date": DATE.isoformat()}
    context.append({**row, "amount": -1250, "currency": "SEK"})
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, company_id, user_id, fiscal_period_id, voucher_number, entry_date, description,
                                   source_type, source_id, status, bank_booking_context)
      VALUES (:id, :c, :u, :fp, 0, :d, 'PG booking review', :st, :sid, 'draft', CAST(:ctx AS jsonb))
    """),
    {
      "id": entry_id,
      "c": w.company_id,
      "u": w.owner_id,
      "fp": w.fiscal_period_id,
      "d": DATE,
      "st": source_type,
      "sid": source_id,
      "ctx": json.dumps(context),
    },
  )
  await session.execute(
    text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:e, :a, :d, :c)"),
    [{"e": entry_id, "a": line["account_number"], "d": line["debit_amount"], "c": line["credit_amount"]} for line in lines],
  )
  return entry_id


async def matches(session: AsyncSession, w: World, entry_id: UUID) -> list[Any]:
  return list(await booking_review_entry_matches(session, w.company_id, entry_id))


async def review(session: AsyncSession, w: World, entry_id: UUID, reviewer: UUID) -> Step:
  """The person's reviewed commit, from their own signed-in session."""
  return await step(session, w, reviewer, reviewed(session, w, entry_id, None))


async def expect_unreviewed_refused(session: AsyncSession, w: World, entry_id: UUID) -> None:
  """Every door that is no person's review: a key, an agent, a bulk accept or one click, cron, the person's own plain
  commit."""
  doors: list[tuple[str | None, str | None, UUID | None]] = [
    ("api_key", "api_key", None),
    ("mcp_oauth", "api_key", None),
    ("agent_chat", "agent", None),
    ("user", "bulk_accept", None),
    ("user", "user_accept", None),
    (None, None, None),
    ("user", "user_accept", w.owner_id),
  ]
  for actor, method, as_ in doors:
    expect_refused(await commit_as(session, w, entry_id, actor, method, as_), "BOOKING_REVIEW_REQUIRED")
    state = await entry_state(session, entry_id)
    assert (state["status"], state["voucher_number"]) == ("draft", 0)


async def expect_stamp(session: AsyncSession, entry_id: UUID, reviewed_by: UUID, amount: int, limit: int | None = None) -> None:
  found = await stamp(session, entry_id)
  assert found is not None
  assert (found["reviewed_by"], found["amount_sek"], found["limit_sek"]) == (reviewed_by, amount, limit)


class TestSupplierInvoiceRegistered:
  async def test_refuses_every_door_but_a_person_review_when_the_supplier_is_blocked_and_stamps_the_invoice_amount(
    self, session: AsyncSession, w: World
  ) -> None:
    await save_rule(session, w, counterparty="Spotify AB")
    entry_id = await draft(session, w, "supplier_invoice_registered", REGISTRATION_25, source_id=await supplier_invoice(session, w))
    await expect_unreviewed_refused(session, w, entry_id)

    assert posted_number(await review(session, w, entry_id, w.member_id)) == 1
    state = await entry_state(session, entry_id)
    assert (state["status"], state["voucher_number"]) == ("posted", 1)
    await expect_stamp(session, entry_id, w.member_id, 1250)

  async def test_matches_each_criterion_on_its_own_accounts_vat_the_supplier_the_amount_in_sek(self, session: AsyncSession, w: World) -> None:
    sek = await supplier_invoice(session, w)
    euro = await supplier_invoice(session, w, total=100, currency="EUR", rate=Decimal("11.5"))
    euro_booked = await supplier_invoice(session, w, total=100, currency="EUR", rate=Decimal("11.5"), total_sek=1100)
    cases: list[tuple[str, dict[str, Any], list[Line], UUID, bool]] = [
      ("a blocked cost account", {"accounts": ["6540"]}, REGISTRATION_25, sek, True),
      ("another account", {"accounts": ["5410"]}, REGISTRATION_25, sek, False),
      ("blocked 25 % moms", {"vat": "standard_25"}, REGISTRATION_25, sek, True),
      ("blocked reverse charge", {"vat": "reverse_charge"}, REGISTRATION_REVERSE, sek, True),
      ("reverse charge on a 25 % invoice", {"vat": "reverse_charge"}, REGISTRATION_25, sek, False),
      ("another supplier", {"counterparty": "Telia Sverige AB"}, REGISTRATION_25, sek, False),
      ("an amount the invoice reaches", {"amount_from": 1250}, REGISTRATION_25, sek, True),
      ("an amount above it", {"amount_from": 1251}, REGISTRATION_25, sek, False),
      ("a foreign total at its rate", {"amount_from": 1150}, REGISTRATION_25, euro, True),
      ("above a foreign total at its rate", {"amount_from": 1151}, REGISTRATION_25, euro, False),
      ("the booked SEK total first", {"amount_from": 1101}, REGISTRATION_25, euro_booked, False),
      ("the supplier from an amount", {"counterparty": "Spotify AB", "amount_from": 1000}, REGISTRATION_25, sek, True),
    ]
    for label, rule, lines, invoice_id, expected in cases:
      async with rolled_back(session):
        await save_rule(session, w, **rule)
        entry_id = await draft(session, w, "supplier_invoice_registered", lines, source_id=invoice_id)
        assert bool(await matches(session, w, entry_id)) is expected, label

  async def test_judges_a_booking_review_limit_on_the_invoice_amount(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, accounts=["6540"])
    await session.execute(
      text("""
        INSERT INTO company_attest_limits (company_id, user_id, scope, max_amount_sek, updated_by)
        VALUES (:c, :owner, 'booking_review', 1000, :owner), (:c, :member, 'booking_review', 5000, :owner)
      """),
      {"c": w.company_id, "owner": w.owner_id, "member": w.member_id},
    )
    entry_id = await draft(session, w, "supplier_invoice_registered", REGISTRATION_25, source_id=await supplier_invoice(session, w))
    expect_refused(await review(session, w, entry_id, w.owner_id), "BOOKING_REVIEW_LIMIT")
    state = await entry_state(session, entry_id)
    assert (state["status"], state["voucher_number"]) == ("draft", 0)
    assert (await review(session, w, entry_id, w.member_id)).error is None
    await expect_stamp(session, entry_id, w.member_id, 1250, 5000)

  async def test_commits_as_before_when_no_block_matches_from_any_door(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, accounts=["5410"])
    entry_id = await draft(session, w, "supplier_invoice_registered", REGISTRATION_25, source_id=await supplier_invoice(session, w))
    assert (await commit_as(session, w, entry_id, "api_key", "api_key")).error is None
    assert await stamp(session, entry_id) is None


class TestSupplierInvoiceCashPayment:
  async def test_is_judged_on_its_supplier_and_its_stamp_carries_the_bank_row_the_payment_left_by(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, counterparty="Spotify AB")
    # The invoice says 1 300; the bank row that settled it moved 1 250.
    invoice_id = await supplier_invoice(session, w, total=1300)
    entry_id = await draft(session, w, "supplier_invoice_cash_payment", CASH_PAYMENT_25, source_id=invoice_id, tx_id=await insert_tx(session, w))
    await expect_unreviewed_refused(session, w, entry_id)
    assert (await review(session, w, entry_id, w.owner_id)).error is None
    await expect_stamp(session, entry_id, w.owner_id, 1250)

  async def test_is_judged_without_a_bank_row_too_mark_paid_on_the_invoice_amount(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, amount_from=1000)
    entry_id = await draft(session, w, "supplier_invoice_cash_payment", CASH_PAYMENT_25, source_id=await supplier_invoice(session, w))
    expect_refused(await commit_as(session, w, entry_id, "api_key", "api_key"), "BOOKING_REVIEW_REQUIRED")
    assert (await review(session, w, entry_id, w.owner_id)).error is None
    await expect_stamp(session, entry_id, w.owner_id, 1250)


async def inbox_item(session: AsyncSession, w: World, *, matched_supplier: bool = False, seller_name: str | None = None) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO invoice_inbox_items (company_id, user_id, source, status, matched_supplier_id, extracted_data)
    VALUES (:c, :u, 'upload', 'received', :s, CAST(:data AS jsonb)) RETURNING id
    """,
    c=w.company_id,
    u=w.owner_id,
    s=w.supplier_id if matched_supplier else None,
    data=json.dumps({"supplier": {"name": seller_name}}),
  )


class TestInboxItem:
  async def test_is_judged_on_its_matched_supplier_the_seller_the_reading_names_and_the_gross(self, session: AsyncSession, w: World) -> None:
    cases: list[tuple[str, dict[str, Any], dict[str, Any], bool]] = [
      ("the matched supplier", {"counterparty": "Spotify AB"}, {"matched_supplier": True}, True),
      ("the seller the reading names", {"counterparty": "Wispr Flow"}, {"seller_name": "Wispr Flow"}, True),
      ("another seller", {"counterparty": "Telia Sverige AB"}, {"matched_supplier": True, "seller_name": "Spotify AB"}, False),
      ("the gross", {"amount_from": 1250}, {}, True),
      ("above the gross", {"amount_from": 1251}, {}, False),
      ("a blocked account", {"accounts": ["6540"]}, {}, True),
    ]
    for label, rule, item, expected in cases:
      async with rolled_back(session):
        await save_rule(session, w, **rule)
        entry_id = await draft(session, w, "inbox_item", CASH_PAYMENT_25, source_id=await inbox_item(session, w, **item))
        assert bool(await matches(session, w, entry_id)) is expected, label

  async def test_refuses_a_one_click_and_posts_from_a_person_review_stamped_with_the_gross(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, vat="standard_25")
    entry_id = await draft(session, w, "inbox_item", CASH_PAYMENT_25, source_id=await inbox_item(session, w, matched_supplier=True))
    await expect_unreviewed_refused(session, w, entry_id)
    assert (await review(session, w, entry_id, w.owner_id)).error is None
    await expect_stamp(session, entry_id, w.owner_id, 1250)


class TestExpenseClaim:
  CLAIM_LINES = (_line("6540", 1000), _line("2641", 250), _line("2893", credit=1250))

  async def claim(self, session: AsyncSession, w: World) -> UUID:
    return await scalar(
      session,
      """
      INSERT INTO expense_claims (company_id, user_id, claimant_name, description, expense_date, amount_sek, vat_sek, expense_account,
                                  liability_account)
      VALUES (:c, :u, 'Anna Anställd', 'PG utlägg', :d, 1250, 250, '6540', '2893') RETURNING id
      """,
      c=w.company_id,
      u=w.owner_id,
      d=DATE,
    )

  async def test_refuses_an_unreviewed_claim_passes_a_reviewed_one_and_ignores_the_payout(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, accounts=["6540"])
    entry_id = await draft(session, w, "expense_claim", [*self.CLAIM_LINES], source_id=await self.claim(session, w))
    await expect_unreviewed_refused(session, w, entry_id)
    assert (await review(session, w, entry_id, w.owner_id)).error is None
    await expect_stamp(session, entry_id, w.owner_id, 1250)

    payout_id = await draft(session, w, "expense_payout", [_line("2893", 1250), _line("1930", credit=1250)])
    assert await matches(session, w, payout_id) == []
    assert (await commit_as(session, w, payout_id, "api_key", "api_key")).error is None

  async def test_matches_the_seller_in_the_inkorg_reading_and_the_gross_never_the_claimant(self, session: AsyncSession, w: World) -> None:
    claim_id = await self.claim(session, w)
    entry_id = await draft(session, w, "expense_claim", [*self.CLAIM_LINES], source_id=claim_id)
    item_id = await inbox_item(session, w, seller_name="Wispr Flow")
    await session.execute(
      text("UPDATE expense_claims SET metadata = jsonb_build_object('inbox_item_id', CAST(:item AS text)) WHERE id = :id"),
      {"item": str(item_id), "id": claim_id},
    )
    async with rolled_back(session):
      await save_rule(session, w, counterparty="Wispr Flow", amount_from=1250)
      assert await matches(session, w, entry_id) != []

    await save_rule(session, w, counterparty="Anna Anställd")
    await save_rule(session, w, counterparty="Wispr Flow", amount_from=1251)
    assert await matches(session, w, entry_id) == []


class TestTheSourceTypesABlockJudges:
  @pytest.mark.parametrize(
    ("source_type", "lines"),
    [
      pytest.param("supplier_invoice_paid", [_line("2440", 1250), _line("1930", credit=1250)], id="the payment of a registered invoice"),
      pytest.param("supplier_credit_note", [_line("2440", 1250), _line("6540", credit=1000), _line("2641", credit=250)], id="a supplier credit note"),
      pytest.param("invoice_created", [_line("1510", 1250), _line("3001", credit=1000), _line("2611", credit=250)], id="a customer invoice"),
    ],
  )
  async def test_never_judges_it_a_key_commits_it_as_before(self, session: AsyncSession, w: World, source_type: str, lines: list[Line]) -> None:
    await save_rule(session, w, amount_from=1)
    await save_rule(session, w, accounts=[line["account_number"] for line in lines])
    await save_rule(session, w, vat="standard_25")
    source_id = await supplier_invoice(session, w) if source_type.startswith("supplier") else None
    entry_id = await draft(session, w, source_type, lines, source_id=source_id)
    assert await matches(session, w, entry_id) == []
    assert (await commit_as(session, w, entry_id, "api_key", "api_key")).error is None
    assert (await entry_state(session, entry_id))["status"] == "posted"

  async def test_agrees_with_booking_review_sources_for_every_source_type_a_draft_can_carry(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, accounts=["6540"])
    judged: list[str] = []
    checked: list[str] = []
    for source_type, source in BOOKING_REVIEW_SOURCES.items():
      async with rolled_back(session):
        try:
          async with session.begin_nested():
            entry_id = await draft(session, w, source_type, REGISTRATION_25)
        except DBAPIError:
          continue
        matched = await matches(session, w, entry_id) != []
        assert matched is (source in ("supplier_invoice", "inbox_item")), source_type
        if matched:
          judged.append(source_type)
        checked.append(source_type)
    assert sorted(judged) == ["expense_claim", "inbox_item", "supplier_invoice_cash_payment", "supplier_invoice_registered"]
    assert {"bank_transaction", "manual", "supplier_invoice_paid", "invoice_created", "storno"} <= set(checked)
