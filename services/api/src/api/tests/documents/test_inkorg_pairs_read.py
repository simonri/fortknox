"""src/lib/inkorg/__tests__/pairs-read.test.ts (documents.api.07): readRegisteredStates on real rows, where the TS
mocked the supplier_invoices read; the read's filters show as rows outside them. Plus the delivery reads the
bank-match refresh leans on (read_delivery_siblings), which the TS covered only through its callers."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.documents import inkorg_pairs_read, repository
from api.documents.inkorg_pairs_read import InboxPairingReadError, read_delivery_siblings, read_registered_states
from api.tests.documents.conftest import Seeded, insert_doc, seed
from api.tests.fixtures.pg import Line, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def supplier_invoice(session: AsyncSession, s: Seeded, status: str, payment_journal_entry_id: UUID | None = None) -> str:
  supplier_id, invoice_id = uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name, supplier_type) VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business')"),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id},
  )
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, received_date, status,
         currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, reverse_charge, is_credit_note,
         payment_journal_entry_id)
      VALUES (:id, :u, :c, :sup, (SELECT coalesce(max(arrival_number), 0) + 1 FROM supplier_invoices WHERE company_id = :c), '1001',
        '2026-10-01', '2026-10-31', '2026-10-02', :status, 'SEK', 100, 25, 125, 0, 125, 'standard_25', false, false, :pay)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "sup": supplier_id, "status": status, "pay": payment_journal_entry_id},
  )
  return str(invoice_id)


def item(item_id: str, **overrides: Any) -> dict[str, Any]:
  return {"id": item_id, "status": "received", **overrides}


class TestReadRegisteredStates:
  async def test_says_which_registered_invoices_can_still_take_a_payment_and_which_are_paid_with_the_payment_verifikat(self, session: AsyncSession) -> None:
    s = await seed(session)
    other = await seed(session, name="Annat AB", org_number="559000-0001")
    pay = await insert_posted_journal_entry(session, s, voucher_number=1, lines=(Line("2440", debit_amount=125), Line("1930", credit_amount=125)))
    unpaid = await supplier_invoice(session, s, "registered")
    paid = await supplier_invoice(session, s, "paid", pay)
    credited = await supplier_invoice(session, s, "credited")
    elsewhere = await supplier_invoice(session, other, "registered")
    states = await read_registered_states(
      session,
      s.company_id,
      [
        item("registered-unpaid", created_supplier_invoice_id=unpaid),
        item("registered-paid", created_supplier_invoice_id=paid),
        item("registered-credited", created_supplier_invoice_id=credited),
        item("open"),
        # Booked on a verifikat as well, or moved to Arkiv: never read.
        item("booked", created_supplier_invoice_id=unpaid, created_journal_entry_id="je-1"),
        item("archived", created_supplier_invoice_id=unpaid, routed_to_arkiv_at="2026-10-04T00:00:00Z"),
        # Another company's invoice: the read filters by the company.
        item("stranger", created_supplier_invoice_id=elsewhere),
      ],
    )
    assert states["awaiting_payment"] == {"registered-unpaid"}
    assert states["paid"] == {"registered-paid"}
    assert states["payment_entry"].get("registered-paid") == str(pay)

  async def test_reads_nothing_when_no_item_is_registered(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)
    sql: list[str] = []
    real = repository.fetch

    async def fetch(session: AsyncSession, query: str, params: Any = None) -> repository.Fetched:
      sql.append(query)
      return await real(session, query, params)

    monkeypatch.setattr(repository, "fetch", fetch)
    states = await read_registered_states(session, s.company_id, [item("open")])
    assert len(states["awaiting_payment"]) + len(states["paid"]) == 0
    assert sql == []

  async def test_throws_on_a_failed_read_the_caller_treats_a_pairing_it_could_not_read_as_none(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed(session)

    async def fetch(session: AsyncSession, query: str, params: Any = None) -> repository.Fetched:
      return repository.Fetched(rows=[], error={"message": "boom"})

    monkeypatch.setattr(repository, "fetch", fetch)
    with pytest.raises(InboxPairingReadError, match="supplier invoice status read failed"):
      await read_registered_states(session, s.company_id, [item(str(uuid4()), created_supplier_invoice_id=str(uuid4()))])


async def inbox_item(session: AsyncSession, s: Seeded, **columns: Any) -> UUID:
  doc = await insert_doc(session, s)
  values = {"status": "received", "source": "email", **columns}
  names = ", ".join(values)
  params = ", ".join(f"CAST(:{k} AS jsonb)" if k in ("extracted_data", "channel_context") else f":{k}" for k in values)
  found = await session.execute(
    text(f"INSERT INTO invoice_inbox_items (company_id, user_id, document_id, {names}) VALUES (:c, :u, :d, {params}) RETURNING id"),
    {"c": s.company_id, "u": s.user_id, "d": doc, **values},
  )
  return found.scalar_one()


async def arrival(session: AsyncSession, s: Seeded, *outputs: UUID) -> UUID:
  arrival_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO arrivals (id, company_id, source, source_ref, received_at, original_path, original_mime)
      VALUES (:id, :c, 'email', :ref, now(), 'arrivals/x.eml', 'message/rfc822')
    """),
    {"id": arrival_id, "c": s.company_id, "ref": str(arrival_id)},
  )
  for position, output in enumerate(outputs):
    await session.execute(
      text("INSERT INTO arrival_outputs (arrival_id, company_id, output_kind, output_id, role, position) VALUES (:a, :c, 'inbox_item', :o, 'attachment', :p)"),
      {"a": arrival_id, "c": s.company_id, "o": output, "p": position},
    )
  return arrival_id


class TestReadDeliverySiblings:
  async def test_reads_the_items_of_the_items_mail_message_and_arrivals_the_item_first_never_another_companys(self, session: AsyncSession) -> None:
    s = await seed(session)
    other = await seed(session, name="Annat AB", org_number="559000-0001")
    me = await inbox_item(session, s, resend_email_id="mail-1", channel_context='{"mail_message_id": "gm-1"}')
    by_mail = await inbox_item(session, s, resend_email_id="mail-1")
    by_message = await inbox_item(session, s, channel_context='{"mail_message_id": "gm-1"}')
    by_arrival = await inbox_item(session, s)
    await inbox_item(session, s, resend_email_id="mail-2")
    await inbox_item(session, other, resend_email_id="mail-1")
    arrival_id = await arrival(session, s, me, by_arrival)
    me_row = await inkorg_pairs_read.read_pairable_item(session, s.company_id, str(me))
    assert me_row is not None

    siblings = await read_delivery_siblings(session, s.company_id, me_row)
    ids = [str(r["id"]) for r in siblings["items"]]
    assert ids[0] == str(me)
    assert set(ids) == {str(me), str(by_mail), str(by_message), str(by_arrival)}
    assert siblings["arrival_ids"] == {str(me): [str(arrival_id)], str(by_arrival): [str(arrival_id)]}

  async def test_stands_the_documents_reading_in_for_an_item_that_has_none(self, session: AsyncSession) -> None:
    s = await seed(session)
    me = await inbox_item(session, s, resend_email_id="mail-1")
    doc = await insert_doc(session, s, extracted_data={"documentKind": "receipt"})
    unread = await inbox_item(session, s, resend_email_id="mail-1")
    await session.execute(text("UPDATE invoice_inbox_items SET document_id = :d WHERE id = :i"), {"d": doc, "i": unread})
    me_row = await inkorg_pairs_read.read_pairable_item(session, s.company_id, str(me))
    assert me_row is not None
    siblings = await read_delivery_siblings(session, s.company_id, me_row)
    by_id = {str(r["id"]): r for r in siblings["items"]}
    assert by_id[str(unread)]["extracted_data"] == {"documentKind": "receipt"}
