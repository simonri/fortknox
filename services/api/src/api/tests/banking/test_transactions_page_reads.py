"""The transactions page's browser reads (api.transactions.page_reads), which replace the supabase-js queries of
BankSyncStatusChip (banking.web.02) and BankTransactionPicker (banking.web.03). Fortknox-only
routes with no Accounted test: these cases pin the PostgREST filters the components sent, against real rows, and the
company scope RLS gave them."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import ANY
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.conftest import insert_bank_connection, insert_transaction, replica
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MARK = "2026-05-01T12:00:00.000Z"


class TestBankConnectionStatus:
  async def test_lists_the_companys_connections_with_the_chip_columns(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    conn = await insert_bank_connection(session, company, user.id, status="expired")
    await session.execute(
      text("UPDATE bank_connections SET accounts_data = CAST(:a AS jsonb) WHERE id = :id"),
      {"id": conn, "a": '[{"uid": "u-1", "enabled": false}]'},
    )
    other = await make_company(session, user.id, name="Annat AB", active=False)
    await insert_bank_connection(session, other, user.id)

    res = await client.get("/bank-connections/status")

    assert res.status_code == 200
    assert res.json() == {
      "data": [
        {
          "id": str(conn),
          "status": "expired",
          "last_synced_at": None,
          "consent_expires": None,
          "aggregator": "enable_banking",
          "accounts_data": [{"uid": "u-1", "enabled": False}],
        }
      ]
    }

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/bank-connections/status")).status_code == 401


# ── The transactions page's own reads ───────────────────────────────────────────────────────────────────────────


async def _entry(session: AsyncSession, company: UUID, user: User, *, status: str = "posted", voucher_number: int = 1) -> UUID:
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar()
  period = period or await insert_period(session, company, user.id)
  je, _ = await insert_entry(session, company, user.id, period, [("1930", 0, 800), ("6110", 800, 0)], status=status, voucher_number=voucher_number)
  return je


async def _customer_invoice(session: AsyncSession, company: UUID, user: User, *, status: str = "sent", remaining: int = 15000, **cols: Any) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": user.id, "c": company},
  )
  invoice_id = uuid4()
  values = {
    "id": invoice_id,
    "user_id": user.id,
    "company_id": company,
    "customer_id": customer_id,
    "invoice_number": f"F-{str(invoice_id)[:8]}",
    "invoice_date": date(2026, 1, 15),
    "due_date": date(2026, 2, 14),
    "currency": "SEK",
    "subtotal": 12000,
    "vat_amount": 3000,
    "total": 15000,
    "vat_treatment": "standard_25",
    "vat_rate": 25,
    "status": status,
    "paid_amount": 0,
    "remaining_amount": remaining,
    **cols,
  }
  await session.execute(text(f"INSERT INTO invoices ({', '.join(values)}) VALUES ({', '.join(':' + k for k in values)})"), values)
  return invoice_id


async def _supplier_invoice(session: AsyncSession, company: UUID, user: User, *, status: str = "approved", remaining: int = 15000, **cols: Any) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Leverantör AB')"), {"id": supplier_id, "u": user.id, "c": company}
  )
  invoice_id = uuid4()
  values = {
    "id": invoice_id,
    "user_id": user.id,
    "company_id": company,
    "supplier_id": supplier_id,
    "arrival_number": int(str(invoice_id.int)[:6]),
    "supplier_invoice_number": f"LF-{str(invoice_id)[:8]}",
    "invoice_date": date(2026, 1, 15),
    "due_date": date(2026, 2, 14),
    "subtotal": 12000,
    "vat_amount": 3000,
    "total": 15000,
    "status": status,
    "remaining_amount": remaining,
    **cols,
  }
  await session.execute(text(f"INSERT INTO supplier_invoices ({', '.join(values)}) VALUES ({', '.join(':' + k for k in values)})"), values)
  return invoice_id


class TestPageWindow:
  async def test_newest_first_with_id_tiebreak_and_the_voucher_links_embedded(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    older = await insert_transaction(session, company, user.id, tx_date=date(2026, 3, 1))
    a = await insert_transaction(session, company, user.id, tx_date=date(2026, 3, 5))
    b = await insert_transaction(session, company, user.id, tx_date=date(2026, 3, 5))
    je = await _entry(session, company, user, voucher_number=7)
    async with replica(session):
      await session.execute(
        text("""INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
                VALUES (:u, :c, :t, :je, -100, 'bank_line')"""),
        {"u": user.id, "c": company, "t": older, "je": je},
      )
    other = await make_company(session, user.id, name="Annat AB", active=False)
    await insert_transaction(session, other, user.id, tx_date=date(2026, 3, 9))

    res = await client.get("/transactions/page-window", params={"offset": 0, "limit": 50})

    assert res.status_code == 200
    rows = res.json()["data"]
    assert [r["id"] for r in rows] == [*sorted([str(a), str(b)]), str(older)]
    assert rows[2]["transaction_voucher_links"] == [
      {"journal_entry_id": str(je), "role": "bank_line", "journal_entry": {"voucher_series": "A", "voucher_number": 7}}
    ]
    assert rows[0]["transaction_voucher_links"] == []

  async def test_is_booked_tells_a_stale_pointer_from_a_live_one_and_parts_are_counted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    posted = await _entry(session, company, user, voucher_number=11)
    reversed_entry = await _entry(session, company, user, voucher_number=12)
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": reversed_entry})
      live = await insert_transaction(session, company, user.id, tx_date=date(2026, 3, 3), journal_entry_id=posted)
      stale = await insert_transaction(session, company, user.id, tx_date=date(2026, 3, 2), journal_entry_id=reversed_entry)
      split = await insert_transaction(session, company, user.id, tx_date=date(2026, 3, 1))
      for seq, amount in enumerate((-60, -40), 1):
        await session.execute(
          text("INSERT INTO bank_transaction_parts (company_id, transaction_id, seq, amount, currency) VALUES (:c, :t, :s, :a, 'SEK')"),
          {"c": company, "t": split, "s": seq, "a": amount},
        )

    rows = {r["id"]: r for r in (await client.get("/transactions/page-window", params={"offset": 0, "limit": 50})).json()["data"]}

    assert {i: rows[str(i)]["is_booked"] for i in (live, stale, split)} == {live: True, stale: False, split: False}
    assert rows[str(split)]["parts_count"] == [{"count": 2}]
    assert rows[str(live)]["parts_count"] == [{"count": 0}]

  async def test_the_period_filter_and_the_range(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_transaction(session, company, user.id, tx_date=date(2026, 2, 28))
    inside = [await insert_transaction(session, company, user.id, tx_date=date(2026, 3, d)) for d in (1, 15, 31)]
    await insert_transaction(session, company, user.id, tx_date=date(2026, 4, 1))

    res = await client.get("/transactions/page-window", params={"start": "2026-03-01", "end": "2026-03-31", "offset": 1, "limit": 1})

    assert [r["id"] for r in res.json()["data"]] == [str(inside[1])]

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/transactions/page-window")).status_code == 401


class TestPendingRows:
  async def test_every_untriaged_unignored_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    pending = await insert_transaction(session, company, user.id)
    await insert_transaction(session, company, user.id, is_ignored=True)
    await insert_transaction(session, company, user.id, is_business=True)

    rows = (await client.get("/transactions/pending-rows")).json()["data"]

    assert [r["id"] for r in rows] == [str(pending)]
    assert "transaction_voucher_links" in rows[0] and rows[0]["parts_count"] == [{"count": 0}]


class TestIgnoredRows:
  async def test_every_ignored_row_of_the_period_newest_first(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    before = await insert_transaction(session, company, user.id, tx_date=date(2025, 12, 31), is_ignored=True)
    early = await insert_transaction(session, company, user.id, tx_date=date(2026, 1, 1), is_ignored=True)
    late = await insert_transaction(session, company, user.id, tx_date=date(2026, 12, 31), is_ignored=True)
    await insert_transaction(session, company, user.id, tx_date=date(2026, 6, 1))
    other = await make_company(session, user.id, name="Annat AB", active=False)
    await insert_transaction(session, other, user.id, tx_date=date(2026, 6, 1), is_ignored=True)

    scoped = (await client.get("/transactions/ignored-rows", params={"start": "2026-01-01", "end": "2026-12-31"})).json()["data"]
    everything = (await client.get("/transactions/ignored-rows")).json()["data"]

    assert [r["id"] for r in scoped] == [str(late), str(early)]
    assert scoped[0]["is_booked"] is False
    assert [r["id"] for r in everything] == [str(late), str(early), str(before)]

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/transactions/ignored-rows")).status_code == 401


class TestRowCount:
  async def test_counts_the_companys_rows_of_every_state(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    assert (await client.get("/transactions/row-count")).json() == {"count": 0}
    await insert_transaction(session, company, user.id)
    await insert_transaction(session, company, user.id, is_ignored=True)
    other = await make_company(session, user.id, name="Annat AB", active=False)
    await insert_transaction(session, other, user.id)

    assert (await client.get("/transactions/row-count")).json() == {"count": 2}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/transactions/row-count")).status_code == 401


class TestGiroRegister:
  async def test_the_companys_own_giros_and_the_suppliers_that_carry_one(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user.id, name="Annat AB", active=False)
    await session.execute(
      text("""INSERT INTO company_settings (company_id, user_id, bankgiro) VALUES (:c, :u, '5050-1055')
              ON CONFLICT (company_id) DO UPDATE SET bankgiro = EXCLUDED.bankgiro"""),
      {"c": company, "u": user.id},
    )
    for owner, name, bankgiro in ((company, "Med giro AB", "123-4567"), (company, "Utan giro AB", None), (other, "Främmande AB", "765-4321")):
      await session.execute(
        text("INSERT INTO suppliers (company_id, user_id, name, supplier_type, bankgiro) VALUES (:c, :u, :n, 'swedish_business', :bg)"),
        {"c": owner, "u": user.id, "n": name, "bg": bankgiro},
      )

    data = (await client.get("/transactions/giro-register")).json()["data"]

    assert {"bankgiro": "5050-1055", "plusgiro": None} in data["own"]
    assert data["suppliers"] == [{"id": ANY, "name": "Med giro AB", "bankgiro": "123-4567", "plusgiro": None}]

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/transactions/giro-register")).status_code == 401


class TestPotentialMatches:
  async def test_revalidates_each_hint_and_reads_the_open_rot_rut_pool(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    open_invoice = await _customer_invoice(session, company, user)
    settled = await _customer_invoice(session, company, user, status="paid", remaining=0)
    open_supplier = await _supplier_invoice(session, company, user)
    draft_supplier = await _supplier_invoice(session, company, user, status="disputed")
    posted = await _entry(session, company, user, voucher_number=3)
    draft = await _entry(session, company, user, status="draft", voucher_number=4)

    res = await client.post(
      "/transactions/potential-matches",
      json={
        "invoice_ids": [str(open_invoice), str(settled), "not-a-uuid"],
        "supplier_invoice_ids": [str(open_supplier), str(draft_supplier)],
        "journal_entry_ids": [str(posted), str(draft)],
        "rot_rut": True,
      },
    )

    assert res.status_code == 200
    body = res.json()
    assert [i["id"] for i in body["invoices"]["data"]] == [str(open_invoice)]
    assert body["invoices"]["data"][0]["customer"]["name"] == "Kund AB"
    assert [i["id"] for i in body["supplier_invoices"]["data"]] == [str(open_supplier)]
    assert body["supplier_invoices"]["data"][0]["supplier"]["name"] == "Leverantör AB"
    assert body["journal_entries"]["data"] == [{"id": str(posted), "voucher_series": "A", "voucher_number": 3, "entry_date": ANY, "description": ANY}]
    assert body["rot_rut_payout_requests"] == {"data": [], "error": None}

  async def test_another_companys_invoice_is_never_a_hint(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user.id, name="Annat AB", active=False)
    foreign = await _customer_invoice(session, other, user)

    body = (await client.post("/transactions/potential-matches", json={"invoice_ids": [str(foreign)]})).json()

    assert body["invoices"]["data"] == []
    assert body["rot_rut_payout_requests"] == {"data": None, "error": None}


class TestRegisteredExpenseClaims:
  async def test_the_companys_registered_claims_in_date_order(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user.id, name="Annat AB", active=False)
    ids = []
    for d, owner in ((date(2026, 3, 2), company), (date(2026, 3, 1), company), (date(2026, 2, 1), other)):
      claim = uuid4()
      ids.append(claim)
      await session.execute(
        text("""INSERT INTO expense_claims (id, company_id, user_id, claimant_name, description, expense_date, amount_sek, expense_account)
                VALUES (:id, :c, :u, 'Anna', 'Tåg', :d, 250, '5800')"""),
        {"id": claim, "c": owner, "u": user.id, "d": d},
      )

    rows = (await client.get("/transactions/registered-expense-claims")).json()["data"]

    assert [r["id"] for r in rows] == [str(ids[1]), str(ids[0])]
    assert set(rows[0]) == {"id", "employee_id", "claimant_name", "liability_account", "amount_sek", "expense_date"}

    # A claim on a payslip is repaid by the salary run, so it no longer waits for a bank transfer.
    async with replica(session):
      await session.execute(
        text("""INSERT INTO salary_line_items (salary_run_employee_id, company_id, item_type, description, amount, source_expense_claim_id)
                VALUES (gen_random_uuid(), :c, 'expense_reimbursement', 'Utlägg', 250, :claim)"""),
        {"c": company, "claim": ids[0]},
      )
    rows = (await client.get("/transactions/registered-expense-claims")).json()["data"]

    assert [r["id"] for r in rows] == [str(ids[1])]


class TestUnderlagStatusReads:
  async def test_posted_entries_documents_and_exemptions(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    posted = await _entry(session, company, user, voucher_number=5)
    exempt = await _entry(session, company, user, voucher_number=6)
    await session.execute(
      text("INSERT INTO journal_entry_no_doc_required (journal_entry_id, company_id, user_id) VALUES (:je, :c, :u)"),
      {"je": exempt, "c": company, "u": user.id},
    )

    res = await client.post("/transactions/underlag-status-reads", json={"journal_entry_ids": [str(posted), str(exempt)]})

    assert res.status_code == 200
    body = res.json()
    assert sorted(e["id"] for e in body["entries"]) == sorted([str(posted), str(exempt)])
    assert body["documents"] == []
    assert body["exempt"] == [{"journal_entry_id": str(exempt)}]
    assert body["supplier_invoices"] == [] and body["supplier_invoice_payments"] == []

  async def test_invoice_references(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    je = await _entry(session, company, user, voucher_number=8)
    invoice = await _customer_invoice(session, company, user, journal_entry_id=je)

    refs = (await client.post("/transactions/invoice-references", json={"journal_entry_ids": [str(je)]})).json()

    assert refs == {"data": {str(je): [str(invoice)]}}


class TestPickers:
  async def test_open_invoices_and_the_paid_guard(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    early = await _customer_invoice(session, company, user, due_date=date(2026, 2, 1), invoice_date=date(2026, 1, 1))
    late = await _customer_invoice(session, company, user, due_date=date(2026, 3, 1), invoice_date=date(2026, 1, 20))
    await _customer_invoice(session, company, user, status="draft")
    await _customer_invoice(session, company, user, document_type="proforma")

    by_date = (await client.get("/transactions/open-invoices", params={"limit": 200})).json()["data"]
    paid = (await client.post("/transactions/paid-invoice-ids", json={"ids": [str(early)]})).json()

    assert [r["id"] for r in by_date] == [str(late), str(early)]
    assert by_date[0]["customer"]["name"] == "Kund AB"
    assert paid == {"data": []}

  async def test_open_supplier_invoices_offer_a_registered_one_too(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    approved = await _supplier_invoice(session, company, user)
    registered = await _supplier_invoice(session, company, user, status="registered", invoice_date=date(2026, 1, 10), due_date=date(2026, 1, 20))
    await _supplier_invoice(session, company, user, status="paid", remaining=0)

    picker = (await client.get("/transactions/open-supplier-invoices", params={"limit": 200})).json()["data"]
    paid = (await client.post("/transactions/paid-supplier-invoice-ids", json={"ids": [str(approved)]})).json()

    assert [r["id"] for r in picker] == [str(approved), str(registered)]
    assert picker[0]["supplier"]["name"] == "Leverantör AB"
    assert paid == {"data": []}

  async def test_a_search_finds_an_open_invoice_older_than_the_newest(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    old = await _customer_invoice(session, company, user, invoice_number="1011", invoice_date=date(2024, 3, 1))
    new = await _customer_invoice(session, company, user, invoice_number="2000", invoice_date=date(2026, 1, 20))

    async def found(term: str) -> list[str]:
      res = await client.get("/transactions/open-invoices", params={"limit": 1 if term == "" else 200, "q": term})
      return [r["id"] for r in res.json()["data"]]

    assert await found("") == [str(new)]
    assert await found(" 101 ") == [str(old)]
    # The number or the customer's name, newest first, each invoice once.
    assert await found("kund ab") == [str(new), str(old)]
    # LIKE wildcards are literal characters.
    assert await found("%") == []
    assert await found("1_11") == []

  async def test_a_search_matches_the_supplier_invoice_number_and_the_supplier(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    telia = await _supplier_invoice(session, company, user, supplier_invoice_number="T-77", invoice_date=date(2025, 2, 1))
    other = await _supplier_invoice(session, company, user, supplier_invoice_number="X-1", invoice_date=date(2025, 5, 1))

    by_number = (await client.get("/transactions/open-supplier-invoices", params={"q": "t-7"})).json()["data"]
    by_name = (await client.get("/transactions/open-supplier-invoices", params={"q": "leverantör"})).json()["data"]

    assert [r["id"] for r in by_number] == [str(telia)]
    assert [r["id"] for r in by_name] == [str(other), str(telia)]

  async def test_an_unlinked_credit_note_is_never_open(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await _customer_invoice(session, company, user, total=-15000, subtotal=-12000, vat_amount=-3000)

    assert (await client.get("/transactions/open-invoices")).json() == {"data": []}

  async def test_a_paste_reads_every_open_customer_invoice_then_the_named_ones_outside_that_set(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # loadInvoicesForPaste's queries (open-invoice-search.test.ts).
    open_ids = {
      str(await _customer_invoice(session, company, user, invoice_number="1001")),
      str(await _customer_invoice(session, company, user, invoice_number="1003", status="partially_paid")),
    }
    paid = await _customer_invoice(session, company, user, invoice_number="1002", status="paid", remaining=0)
    await _customer_invoice(session, company, user, invoice_number="1004", status="paid", remaining=0)
    other = await make_company(session, user.id, name="Annat AB", active=False)
    await _customer_invoice(session, other, user, invoice_number="1002")

    res = await client.post("/transactions/invoices-for-paste", json={"kind": "customer", "numbers": ["1001", "1002", "1003"]})

    data = res.json()["data"]
    assert [r["id"] for r in data["open"]] == sorted(open_ids)
    assert data["closed"] == [
      {
        "id": str(paid),
        "invoice_number": "1002",
        "status": "paid",
        "total": 15000,
        "remaining_amount": 0,
        "currency": "SEK",
        "exchange_rate": None,
        "due_date": "2026-02-14",
        "invoice_date": "2026-01-15",
        "customer": {"name": "Kund AB"},
      }
    ]

  async def test_a_paste_reads_supplier_invoices_by_number_and_by_payment_reference_each_once(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    registered = await _supplier_invoice(session, company, user, supplier_invoice_number="A-1", status="registered")
    both = await _supplier_invoice(session, company, user, supplier_invoice_number="B-2", payment_reference="B-2", status="paid", remaining=0)
    by_ocr = await _supplier_invoice(session, company, user, supplier_invoice_number="C-3", payment_reference="5551234", status="paid", remaining=0)

    res = await client.post("/transactions/invoices-for-paste", json={"kind": "supplier", "numbers": ["A-1", "B-2", "5551234"]})

    data = res.json()["data"]
    assert [r["id"] for r in data["open"]] == [str(registered)]
    assert [r["id"] for r in data["closed"]] == sorted([str(both), str(by_ocr)])
    assert data["open"][0]["supplier"] == {"name": "Leverantör AB"}

  async def test_invoices_by_id_are_the_companys_own_with_the_counterparty(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    paid = await _customer_invoice(session, company, user, status="paid", remaining=0)
    supplier_invoice = await _supplier_invoice(session, company, user)
    other = await make_company(session, user.id, name="Annat AB", active=False)
    foreign = await _customer_invoice(session, other, user)
    ids = [str(paid), str(foreign), str(supplier_invoice), "inte-ett-id"]

    customers = (await client.post("/transactions/invoices-by-id", json={"kind": "customer", "ids": ids})).json()["data"]
    suppliers = (await client.post("/transactions/invoices-by-id", json={"kind": "supplier", "ids": ids})).json()["data"]

    assert [(r["id"], r["customer"]["name"]) for r in customers] == [(str(paid), "Kund AB")]
    assert [(r["id"], r["supplier"]["name"]) for r in suppliers] == [(str(supplier_invoice), "Leverantör AB")]

  @pytest.mark.parametrize("path", ["/transactions/invoices-for-paste", "/transactions/invoices-by-id"])
  async def test_the_dialogs_reads_return_401_when_not_authenticated(self, app: FastAPI, company: UUID, path: str) -> None:
    assert (await anonymous(app, "POST", path)).status_code == 401

  async def test_open_rot_rut_payout_requests_are_the_unsettled_ones_newest_first(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    async def begaran(name: str, day: int, **cols: Any) -> None:
      values = {"company_id": company, "user_id": user.id, "deduction_type": "rot", "name": name, "status": "submitted", "requested_total": 5000}
      values |= {"file_name": f"{name}.xml", "created_at": datetime(2026, 1, day, tzinfo=UTC), **cols}
      await session.execute(text(f"INSERT INTO rot_rut_payout_requests ({', '.join(values)}) VALUES ({', '.join(':' + k for k in values)})"), values)

    await begaran("Januari", 1)
    await begaran("Februari", 2, status="generated")
    await begaran("Avslagen", 3, status="rejected")
    await begaran("Reglerad", 4, status="paid", settlement_journal_entry_id=await _entry(session, company, user, voucher_number=9))

    rows = (await client.get("/transactions/open-rot-rut-payout-requests")).json()["data"]

    assert [r["name"] for r in rows] == ["Februari", "Januari"]
    assert rows[0]["items"] == []

  async def test_sync_list(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    active = await insert_bank_connection(session, company, user.id, status="active")
    await insert_bank_connection(session, company, user.id, status="revoked")

    conns = (await client.get("/bank-connections/sync-list")).json()["data"]

    assert [c["id"] for c in conns] == [str(active)]
    assert set(conns[0]) == {"id", "bank_name", "status", "provider", "last_synced_at", "aggregator"}


class TestUnmatchedOutgoing:
  """BankTransactionPicker's read (banking.web.03): outgoing, unbooked, unlinked rows, newest first, at most 200."""

  async def test_lists_only_unmatched_outgoing_rows_newest_first(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    older = await insert_transaction(session, company, user.id, amount=Decimal("-1250.50"), tx_date=date(2026, 3, 1), currency="EUR")
    newer = await insert_transaction(session, company, user.id, amount=-800, tx_date=date(2026, 3, 5), description="Hyra")
    await insert_transaction(session, company, user.id, amount=500, tx_date=date(2026, 3, 6))
    je = await _entry(session, company, user, voucher_number=9)
    await insert_transaction(session, company, user.id, tx_date=date(2026, 3, 7), journal_entry_id=je)
    supplier_invoice = await _supplier_invoice(session, company, user)
    await insert_transaction(session, company, user.id, tx_date=date(2026, 3, 8), supplier_invoice_id=supplier_invoice)
    invoice = await _customer_invoice(session, company, user)
    await insert_transaction(session, company, user.id, tx_date=date(2026, 3, 9), invoice_id=invoice)
    # The open rows, as open_bank_rows answers them: neither an ignored row nor one booked only through a link.
    await insert_transaction(session, company, user.id, tx_date=date(2026, 3, 11), is_ignored=True)
    other = await make_company(session, user.id, name="Annat AB", active=False)
    await insert_transaction(session, other, user.id, tx_date=date(2026, 3, 10))

    res = await client.get("/transactions/unmatched-outgoing")

    assert res.status_code == 200
    assert res.json() == {
      "data": [
        {"id": str(newer), "date": "2026-03-05", "description": "Hyra", "amount": -800, "currency": "SEK"},
        {"id": str(older), "date": "2026-03-01", "description": "Kortköp", "amount": -1250.5, "currency": "EUR"},
      ]
    }

  async def test_a_term_searches_the_description_of_every_row_its_wildcards_as_typed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # Older than the 200 newest rows, which the browser used to filter.
    old = await insert_transaction(session, company, user.id, tx_date=date(2024, 1, 1), description="50%_Rabatt AB")
    await insert_transaction(session, company, user.id, tx_date=date(2024, 1, 2), description="50 kr rabatt")
    for day in range(200):
      await insert_transaction(session, company, user.id, tx_date=date(2025, 1, 1) + timedelta(days=day))

    res = await client.get("/transactions/unmatched-outgoing", params={"q": " 50%_rabatt "})

    assert [r["id"] for r in res.json()["data"]] == [str(old)]

  async def test_caps_the_list_at_200(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    for day in range(201):
      await insert_transaction(session, company, user.id, tx_date=date(2025, 1, 1) + timedelta(days=day))

    data = (await client.get("/transactions/unmatched-outgoing")).json()["data"]

    assert len(data) == 200
    assert data[0]["date"] == "2025-07-20"

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/transactions/unmatched-outgoing")).status_code == 401
