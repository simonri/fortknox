"""Ports of src/lib/invoices/counterparty-setoff/__tests__/open-items.test.ts (5 cases) and open-items-full-sides.test.ts (2 cases):
one relation from every card of the party, the open invoices of both sides with their set-off eligibility, the net per currency and
the set-offs. Against real rows: the id slices the TS pins kept the gateway's URL limit, which no query here meets."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.db import DBContext, set_session_context
from api.invoices import counterparty_setoff_open_items
from api.invoices.counterparty_setoff_open_items import OPEN_ITEM_LIMIT, load_counterparty_balance
from api.invoices.counterparty_setoff_state import payment_in_flight_supplier_invoice_ids
from api.tests.fixtures.pg import Seeded, insert_cash_account, scalar, seed_company
from api.tests.integrity.test_pg_collection_settlements import insert_case, insert_connection
from api.tests.parties.test_counterparty_setoff_pg import (
  ORG,
  book,
  d,
  insert_booked_invoice,
  insert_counterparty,
  insert_invoice_row,
  insert_pair,
  insert_registered_supplier_invoice,
  run,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_orders(session: AsyncSession, s: Seeded, supplier_invoice_id: UUID, status: str, *, payment_id: UUID | None = None, count: int = 1) -> None:
  cash = await scalar(session, "SELECT id FROM cash_accounts WHERE company_id = :c LIMIT 1", c=s.company_id)
  await run(
    session,
    """INSERT INTO payment_orders (company_id, user_id, purpose, amount, requested_execution_date, cash_account_id, debtor_snapshot, payee_type,
                                   payee_name, payee_bankgiro, payee_source, reference_type, reference, idempotency_key, supplier_invoice_id, status,
                                   provider, supplier_invoice_payment_id)
       SELECT :c, :u, 'supplier_invoice', 400, '2026-10-31', :cash, '{}'::jsonb, 'bankgiro', 'Exempel Energi AB', '1234567', 'invoice', 'message',
              'LF', :key || n, :si, :status, 'open_payments', :payment
         FROM generate_series(1, :count) n""",
    c=s.company_id,
    u=s.user_id,
    cash=cash,
    key=f"{uuid4()}-",
    si=supplier_invoice_id,
    status=status,
    payment=payment_id,
    count=count,
  )


async def insert_supplier_payment(session: AsyncSession, s: Seeded, supplier_invoice_id: UUID) -> UUID:
  return await scalar(
    session,
    """INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency)
       VALUES (:u, :c, :si, '2026-10-01', 100, 'SEK') RETURNING id""",
    u=s.user_id,
    c=s.company_id,
    si=supplier_invoice_id,
  )


async def insert_payment_file(session: AsyncSession, s: Seeded, supplier_invoice_id: UUID, status: str) -> None:
  batch_id = uuid4()
  await run(
    session,
    """INSERT INTO supplier_payment_batches (id, company_id, user_id, format, status, total_amount, item_count, msg_id, debtor_snapshot)
       VALUES (:id, :c, :u, 'pain001', :status, 400, 1, :msg, '{}'::jsonb)""",
    id=batch_id,
    c=s.company_id,
    u=s.user_id,
    status=status,
    msg=str(batch_id)[:20],
  )
  await run(
    session,
    """INSERT INTO supplier_payment_batch_items (batch_id, company_id, supplier_invoice_id, amount, payment_date, payee_type, payee_bankgiro,
                                                 payee_name, reference_type, reference)
       VALUES (:b, :c, :si, 400, '2026-10-31', 'bankgiro', '50501055', 'Exempel Energi AB', 'invoice_number', 'LF')""",
    b=batch_id,
    c=s.company_id,
    si=supplier_invoice_id,
  )


async def balance_of(session: AsyncSession, s: Seeded, **ref: Any) -> dict[str, Any]:
  found = await load_counterparty_balance(session, s.company_id, **ref)
  assert found is not None
  return found


class TestLoadCounterpartyBalance:
  async def test_shows_a_two_way_relation_both_cards_both_open_invoices_and_the_net_we_pay(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    pair = await insert_pair(session, s)
    await run(session, "UPDATE parties SET legal_name = 'Exempel Energi Sverige AB' WHERE id = :id", id=pair.party_id)
    # A proforma and a credit note are no open items; another company's cards are not this counterparty.
    for index, over in enumerate(("document_type = 'proforma'", "credited_invoice_id = :open")):
      other = uuid4()
      await insert_invoice_row(session, s, pair.customer_id, other, net=d(100 + index), vat=d(0), journal_entry_id=None)
      await run(session, f"UPDATE invoices SET {over} WHERE id = :id", id=other, **({"open": pair.invoice_id} if index else {}))
    credit = await insert_registered_supplier_invoice(session, s, pair.supplier_id, 300)
    await run(session, "UPDATE supplier_invoices SET is_credit_note = true, status = 'credited' WHERE id = :id", id=credit)
    await insert_pair(session, await seed_company(session))
    number = f"F-{str(pair.invoice_id)[:8]}"
    arrival = await scalar(session, "SELECT arrival_number FROM supplier_invoices WHERE id = :id", id=pair.supplier_invoice_id)

    expected = {
      "party": {"party_id": str(pair.party_id), "name": "Exempel Energi Sverige AB", "org_number": ORG},
      "customers": [{"customer_id": str(pair.customer_id), "name": "Exempel Energi AB (Anläggning Norr)"}],
      "suppliers": [{"supplier_id": str(pair.supplier_id), "name": "Exempel Energi AB (Anläggning)"}],
      "receivables": [
        {
          "invoice_id": str(pair.invoice_id),
          "customer_id": str(pair.customer_id),
          "number": number,
          "invoice_date": "2026-08-31",
          "due_date": "2026-09-10",
          "currency": "SEK",
          "total": 1388,
          "remaining_amount": 1388,
          "status": "sent",
          "setoff_eligible": True,
          "ineligible_reason": None,
        }
      ],
      "payables": [
        {
          "supplier_invoice_id": str(pair.supplier_invoice_id),
          "supplier_id": str(pair.supplier_id),
          "number": f"SF-CE-{str(pair.supplier_invoice_id)[:6]}",
          "arrival_number": arrival,
          "invoice_date": "2026-09-11",
          "due_date": "2026-10-11",
          "currency": "SEK",
          "total": 4504,
          "remaining_amount": 4504,
          "status": "registered",
          "setoff_eligible": True,
          "ineligible_reason": None,
        }
      ],
      "totals": [{"currency": "SEK", "receivable": 1388, "payable": 4504, "net": -3116, "direction": "we_pay"}],
      "setoffs": [],
    }
    for ref in ({"customer_id": pair.customer_id}, {"supplier_id": pair.supplier_id}, {"party_id": pair.party_id}):
      assert await balance_of(session, s, **ref) == expected

  async def test_marks_what_cannot_be_set_off_now_and_why(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    pair = await insert_pair(session, s)
    earlier = await book(session, s, pair, amount=500, note="Flexavtal")
    await set_session_context(session, DBContext(user_id=s.user_id, company_id=s.company_id, actor_type="user"))
    foreign = await insert_booked_invoice(session, s, pair.customer_id, 100, currency="EUR")
    paying = await insert_registered_supplier_invoice(session, s, pair.supplier_id, 200)
    # Both sides are ordered by invoice date.
    await run(session, "UPDATE invoices SET invoice_date = '2026-09-01' WHERE id = :id", id=foreign)
    await run(session, "UPDATE supplier_invoices SET invoice_date = '2026-09-12' WHERE id = :id", id=paying)
    await insert_case(session, s.company_id, pair.invoice_id, await insert_connection(session, s))
    await insert_cash_account(session, s.company_id, "1930")
    await insert_orders(session, s, paying, "approved")

    balance = await balance_of(session, s, party_id=pair.party_id)
    assert [(r["invoice_id"], r["setoff_eligible"], r["ineligible_reason"]) for r in balance["receivables"]] == [
      (str(pair.invoice_id), False, "collection_open"),
      (str(foreign), False, "currency"),
    ]
    assert [(p["supplier_invoice_id"], p["setoff_eligible"], p["ineligible_reason"]) for p in balance["payables"]] == [
      (str(pair.supplier_invoice_id), True, None),
      (str(paying), False, "payment_in_flight"),
    ]
    assert balance["totals"] == [
      {"currency": "EUR", "receivable": 100, "payable": 0, "net": 100, "direction": "they_pay"},
      {"currency": "SEK", "receivable": 888, "payable": 4204, "net": -3316, "direction": "we_pay"},
    ]
    assert balance["party"]["name"] == "Exempel Energi AB"
    assert balance["setoffs"] == [
      {
        "setoff_id": earlier["setoff_id"],
        "setoff_date": "2026-09-30",
        "amount": 500,
        "status": "booked",
        "invoice_id": str(pair.invoice_id),
        "supplier_invoice_id": str(pair.supplier_invoice_id),
        "journal_entry_id": earlier["journal_entry_id"],
        "note": "Flexavtal",
      }
    ]

  async def test_follows_a_merged_party_to_its_survivor_and_gathers_the_cards_of_every_merged_party(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    oldest, _, old_supplier = await insert_counterparty(session, s, "5560000001")
    older, _, _ = await insert_counterparty(session, s, "5560000019")
    survivor, _, _ = await insert_counterparty(session, s)
    await run(session, "UPDATE parties SET merged_into = :into WHERE id = :id", id=oldest, into=older)
    await run(session, "UPDATE parties SET merged_into = :into WHERE id = :id", id=older, into=survivor)

    balance = await balance_of(session, s, supplier_id=old_supplier)
    assert balance["party"]["party_id"] == str(survivor)
    assert (len(balance["customers"]), len(balance["suppliers"])) == (3, 3)
    assert balance["totals"] == []

  async def test_answers_none_for_a_card_without_a_party_and_for_another_companys_party(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    party_id, customer_id, _ = await insert_counterparty(session, s)
    other = await seed_company(session)
    assert await load_counterparty_balance(session, other.company_id, party_id=party_id) is None
    # The one way a card is left without a party: its party is deleted.
    await run(session, "DELETE FROM parties WHERE id = :id", id=party_id)
    assert await load_counterparty_balance(session, s.company_id, customer_id=customer_id) is None

  async def test_raises_on_a_failed_read_instead_of_answering_a_partial_balance(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    pair = await insert_pair(session, s)
    read_rows = counterparty_setoff_open_items.read_rows

    async def fail_on_cards(session: AsyncSession, sql: str, **params: Any) -> Any:
      if "FROM customers" in sql:
        raise DBAPIError("statement", {}, Exception("boom"))
      return await read_rows(session, sql, **params)

    monkeypatch.setattr(counterparty_setoff_open_items, "read_rows", fail_on_cards)
    with pytest.raises(DBAPIError, match="boom"):
      await load_counterparty_balance(session, s.company_id, party_id=pair.party_id)


async def test_a_full_side_of_open_items_marks_every_open_case_and_every_payment_in_flight(session: AsyncSession) -> None:
  s = await seed_company(session)
  party_id, customer_id, supplier_id = await insert_counterparty(session, s)
  ids = {"u": s.user_id, "c": s.company_id}
  # One more a side than is read, dated last.
  await run(
    session,
    """WITH entries AS (
         INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
         SELECT :u, :c, :fp, 0, 'A', '2026-10-01', 'Faktura', 'invoice_created', 'draft' FROM generate_series(1, :side) RETURNING id
       ), numbered AS (SELECT id, row_number() OVER () AS n FROM entries)
       INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, subtotal, vat_amount, total,
                             vat_treatment, vat_rate, status, paid_amount, remaining_amount, journal_entry_id)
       SELECT :u, :c, :customer, (50000 + n)::text, date '2026-01-01' + (n / 2)::int, '2026-12-31', 'SEK', 1000, 0, 1000, 'exempt', 0, 'sent', 0, 1000, id
         FROM numbered""",
    fp=s.fiscal_period_id,
    customer=customer_id,
    side=OPEN_ITEM_LIMIT + 1,
    **ids,
  )
  registration = await scalar(session, "SELECT id FROM journal_entries WHERE company_id = :c LIMIT 1", c=s.company_id)
  await run(
    session,
    """INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status,
                                      currency, subtotal, vat_amount, total, remaining_amount, registration_journal_entry_id)
       SELECT :u, :c, :supplier, n, 'LF-' || n, date '2026-01-01' + (n / 2)::int, '2026-12-31', 'approved', 'SEK', 400, 0, 400, 400, :je
         FROM generate_series(1, :side) n""",
    supplier=supplier_id,
    je=registration,
    side=OPEN_ITEM_LIMIT + 1,
    **ids,
  )
  await insert_cash_account(session, s.company_id, "1930")

  async def invoice(n: int) -> UUID:
    return await scalar(session, "SELECT id FROM invoices WHERE company_id = :c AND invoice_number = :n", c=s.company_id, n=str(50000 + n))

  async def supplier_invoice(n: int) -> UUID:
    return await scalar(session, "SELECT id FROM supplier_invoices WHERE company_id = :c AND arrival_number = :n", c=s.company_id, n=n)

  connection_id = await insert_connection(session, s)
  for n in (50, 250, 500, 400):
    await insert_case(session, s.company_id, await invoice(n), connection_id)
  # A closed case counts for nothing.
  await run(
    session,
    "UPDATE collection_cases SET is_open = false, closed_at = now(), stage = 'closed_other' WHERE invoice_id = :i",
    i=await invoice(400),
  )
  await insert_orders(session, s, await supplier_invoice(150), "approved")
  # Executed and matched to its payment: no longer in flight. Executed, its debit not matched yet: still in flight.
  settled = await supplier_invoice(350)
  await insert_orders(session, s, settled, "executed", payment_id=await insert_supplier_payment(session, s, settled))
  await insert_orders(session, s, await supplier_invoice(450), "executed")
  await insert_payment_file(session, s, await supplier_invoice(499), "created")
  await insert_payment_file(session, s, await supplier_invoice(300), "cancelled")

  balance = await balance_of(session, s, party_id=party_id)
  assert (len(balance["receivables"]), len(balance["payables"])) == (OPEN_ITEM_LIMIT, OPEN_ITEM_LIMIT)
  assert {(r["number"], r["ineligible_reason"]) for r in balance["receivables"] if not r["setoff_eligible"]} == {
    (str(50000 + n), "collection_open") for n in (50, 250, 500)
  }
  assert {(p["arrival_number"], p["ineligible_reason"]) for p in balance["payables"] if not p["setoff_eligible"]} == {
    (n, "payment_in_flight") for n in (150, 450, 499)
  }


async def test_an_open_order_is_seen_past_a_thousand_settled_ones(session: AsyncSession) -> None:
  s = await seed_company(session)
  _, _, supplier_id = await insert_counterparty(session, s)
  settled_many = await insert_registered_supplier_invoice(session, s, supplier_id, 5000)
  paying_now = await insert_registered_supplier_invoice(session, s, supplier_id, 400)
  at_the_bank = await insert_registered_supplier_invoice(session, s, supplier_id, 400, bank_entered=True)
  await insert_cash_account(session, s.company_id, "1930")
  await insert_orders(session, s, settled_many, "executed", payment_id=await insert_supplier_payment(session, s, settled_many), count=1000)
  await insert_orders(session, s, paying_now, "approved")

  rows = [{"id": str(id_), "bank_entered_at": entered} for id_, entered in ((settled_many, None), (paying_now, None), (at_the_bank, str(date.today())))]
  assert await payment_in_flight_supplier_invoice_ids(session, s.company_id, rows) == {str(paying_now), str(at_the_bank)}
