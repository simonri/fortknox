"""Port of src/lib/core/documents/__tests__/customer-invoice-underlag.test.ts (13 cases) against
api.bookkeeping.customer_invoice_underlag.anchor_customer_invoice_document, on real rows.

The TS fed a queued supabase mock and counted `.from()` calls to show which steps ran. Here the rows exist for real:
the invoice, its archived delivery and PDF, its payment rows and the verifikat. Where the TS asserted that a later
step never ran, the test asserts what that step would have touched: the document stays floating and
first_anchorable_entry (step 5) is never consulted. The delivery history is read as no session user (the service role,
so the member acting is named) unless the case signs one in.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import supplier_invoice_underlag
from api.bookkeeping.customer_invoice_underlag import anchor_customer_invoice_document
from api.common.db import ActorType, DBContext, set_session_context
from api.invoices import delivery_summaries
from api.parties.rpc import RpcError
from api.tests.bookkeeping.conftest import insert_period
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.bookkeeping.journal_fixtures import entry
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_document, insert_user, scalar, seed_company, set_active_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


async def seeded(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1510", "1930", "3001")
  return s


async def insert_invoice(session: AsyncSession, s: Seeded, journal_entry_id: UUID | None = None) -> str:
  customer = await scalar(session, "INSERT INTO customers (user_id, company_id, name) VALUES (:u, :c, 'Kund AB') RETURNING id", u=s.user_id, c=s.company_id)
  invoice_id = await scalar(
    session,
    """INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, subtotal, vat_amount, total,
                             paid_amount, remaining_amount, currency, journal_entry_id)
       VALUES (:u, :c, :cu, :n, '2026-03-01', '2026-03-31', 'sent', 1000, 0, 1000, 0, 1000, 'SEK', :je) RETURNING id""",
    u=s.user_id,
    c=s.company_id,
    cu=customer,
    n=f"F{uuid4().hex[:6]}",
    je=journal_entry_id,
  )
  return str(invoice_id)


async def insert_delivery(session: AsyncSession, s: Seeded, invoice_id: str, document_id: UUID) -> None:
  """A completed email send that archived its PDF (the shape invoice_deliveries_payload_shape requires)."""
  await session.execute(
    text("""
      INSERT INTO invoice_deliveries (company_id, user_id, invoice_id, channel, status, to_addresses, subject, body_text, body_html,
                                      document_attachment_id, attachment_filename, attachment_content_type, attachment_sha256, sent_at,
                                      retention_expires_at)
      VALUES (:c, :u, CAST(:i AS uuid), 'email', 'sent', ARRAY['kund@example.test'], 'Faktura', 'Hej', '<p>Hej</p>', :d, 'Faktura.pdf',
              'application/pdf', :sha, now(), '2033-12-31')
    """),
    {"c": s.company_id, "u": s.user_id, "i": invoice_id, "d": document_id, "sha": "a" * 64},
  )


async def insert_payment(session: AsyncSession, s: Seeded, invoice_id: str, journal_entry_id: UUID, payment_date: str = "2026-04-01") -> None:
  await session.execute(
    text("""
      INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id)
      VALUES (:u, :c, CAST(:i AS uuid), :d, 1000, :je)
    """),
    {"u": s.user_id, "c": s.company_id, "i": invoice_id, "d": date.fromisoformat(payment_date), "je": journal_entry_id},
  )


async def anchored_to(session: AsyncSession, document_id: UUID) -> str | None:
  row = await scalar(session, "SELECT journal_entry_id::text FROM document_attachments WHERE id = :id", id=document_id)
  return row


def spy_first_anchorable(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
  calls: list[list[str]] = []
  real = supplier_invoice_underlag.first_anchorable_entry

  async def spy(session: AsyncSession, company_id: Any, candidates: Any, *args: Any) -> str | None:
    calls.append(list(candidates))
    return await real(session, company_id, candidates, *args)

  monkeypatch.setattr(supplier_invoice_underlag, "first_anchorable_entry", spy)
  return calls


async def archived(session: AsyncSession, s: Seeded, invoice_id: str, *, current: bool = True, anchored: UUID | None = None) -> UUID:
  doc = await insert_document(session, s, anchored)
  if not current:
    await session.execute(text("UPDATE document_attachments SET is_current_version = false WHERE id = :id"), {"id": doc})
  await insert_delivery(session, s, invoice_id, doc)
  return doc


class TestAnchorCustomerInvoiceDocument:
  async def test_anchors_the_archived_pdf_to_the_linked_payment_verifikat_under_kontantmetoden(self, session: AsyncSession) -> None:
    # The reported case: no registration verifikat, the invoice was linked to the bank verifikat that booked the
    # payment, and the verifikat showed no underlag although the sent PDF was archived.
    s = await seeded(session)
    payment = await entry(session, s, number=1)
    invoice = await insert_invoice(session, s)
    doc = await archived(session, s, invoice)
    await insert_payment(session, s, invoice, payment)

    assert await anchor_customer_invoice_document(session, s.company_id, invoice, s.user_id) == str(payment)
    assert await anchored_to(session, doc) == str(payment)
    # The anchor says why it was made.
    link = (await session.execute(text("SELECT link_basis, link_evidence FROM document_attachments WHERE id = :id"), {"id": doc})).one()
    assert tuple(link) == ("system_derived", {"rule_id": "invoice_document_anchor"})

  async def _payable(self, session: AsyncSession) -> tuple[Seeded, UUID, str, UUID]:
    """An invoice emailed by the owner and linked to a posted payment verifikat: (books, verifikat, invoice, PDF)."""
    s = await seeded(session)
    payment = await entry(session, s, number=1)
    invoice = await insert_invoice(session, s)
    doc = await archived(session, s, invoice)
    await insert_payment(session, s, invoice, payment)
    return s, payment, invoice, doc

  async def test_anchors_the_pdf_a_colleague_emailed_it_reads_the_companys_delivery_history(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # invoice_deliveries' SELECT policy showed a member only the deliveries they sent, so when someone other than the
    # sender linked the payment the PDF stayed off the verifikat. The masked history serves every member.
    s, payment, invoice, doc = await self._payable(session)
    colleague = await insert_user(session)
    await insert_company_member(session, s.company_id, colleague, "member")
    await set_active_company(session, colleague, s.company_id)
    service: list[Any] = []

    async def not_asked(*args: Any) -> Any:
      service.append(args)
      raise AssertionError("the session reader answers a signed-in member")

    monkeypatch.setattr(delivery_summaries, "list_invoice_delivery_summaries_for_service", not_asked)
    async with as_user(session, colleague, s.company_id):
      assert await anchor_customer_invoice_document(session, s.company_id, invoice, colleague) == str(payment)
    assert await anchored_to(session, doc) == str(payment)
    assert service == []

  async def test_reads_the_history_in_the_acting_members_name_on_the_service_role(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, payment, invoice, doc = await self._payable(session)
    real = delivery_summaries.list_invoice_delivery_summaries_for_service
    asked: list[tuple[str, str, str]] = []

    async def spy(session: AsyncSession, company_id: Any, user_id: Any, invoice_id: Any) -> list[dict[str, Any]]:
      asked.append((str(company_id), str(user_id), str(invoice_id)))
      return await real(session, company_id, user_id, invoice_id)

    monkeypatch.setattr(delivery_summaries, "list_invoice_delivery_summaries_for_service", spy)
    assert await anchor_customer_invoice_document(session, s.company_id, invoice, s.user_id) == str(payment)
    assert await anchored_to(session, doc) == str(payment)
    assert asked == [(str(s.company_id), str(s.user_id), invoice)]

  @pytest.mark.parametrize("actor", ["api_key", "mcp_oauth"])
  async def test_anchors_for_a_machine_actor_whose_owner_has_another_company_active(self, session: AsyncSession, actor: ActorType) -> None:
    # No TS counterpart: a key ran on the service-role client there, here its context carries the key's owner.
    s, payment, invoice, doc = await self._payable(session)
    other = await seed_company(session)
    await insert_company_member(session, other.company_id, s.user_id, "member")
    await set_active_company(session, s.user_id, other.company_id)

    await set_session_context(session, DBContext(user_id=s.user_id, company_id=s.company_id, actor_type=actor))
    assert await anchor_customer_invoice_document(session, s.company_id, invoice, s.user_id) == str(payment)
    assert await anchored_to(session, doc) == str(payment)

  async def test_leaves_the_pdf_floating_and_says_so_when_the_delivery_history_cannot_be_read(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, _, invoice, doc = await self._payable(session)
    outsider = await insert_user(session)
    calls = spy_first_anchorable(monkeypatch)

    with capture_logs() as logs:
      assert await anchor_customer_invoice_document(session, s.company_id, invoice, outsider) is None
    # Nothing past the history: no candidate read, no UPDATE.
    assert calls == []
    assert await anchored_to(session, doc) is None
    [warned] = logs
    assert warned["event"] == "could not read the delivery history; customer invoice document left floating"
    assert (warned["invoiceId"], warned["code"], warned["sessionReadCode"]) == (invoice, "42501", "42501")

  async def test_does_not_ask_the_service_reader_when_the_session_read_fails_for_another_reason(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, _, invoice, doc = await self._payable(session)
    service: list[Any] = []

    async def timed_out(*_: Any) -> Any:
      raise RpcError("canceling statement due to statement timeout", "57014")

    async def not_asked(*args: Any) -> Any:
      service.append(args)
      return []

    monkeypatch.setattr(delivery_summaries, "list_invoice_delivery_summaries", timed_out)
    monkeypatch.setattr(delivery_summaries, "list_invoice_delivery_summaries_for_service", not_asked)
    with capture_logs() as logs:
      assert await anchor_customer_invoice_document(session, s.company_id, invoice, s.user_id) is None
    assert service == []
    assert await anchored_to(session, doc) is None
    [warned] = logs
    assert warned["event"] == "could not read the delivery history; customer invoice document left floating"
    assert warned["code"] == "57014"
    assert "sessionReadCode" not in warned

  async def test_prefers_the_registration_verifikat_when_the_invoice_has_one(self, session: AsyncSession) -> None:
    s = await seeded(session)
    registration = await entry(session, s, number=1, entry_date="2026-03-01")
    payment = await entry(session, s, number=2)
    invoice = await insert_invoice(session, s, registration)
    doc = await archived(session, s, invoice)
    await insert_payment(session, s, invoice, payment)

    assert await anchor_customer_invoice_document(session, s.company_id, invoice, s.user_id) == str(registration)
    assert await anchored_to(session, doc) == str(registration)

  async def test_is_idempotent_an_already_anchored_pdf_is_never_moved_and_no_duplicate_is_made(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session)
    payment = await entry(session, s, number=1)
    other = await entry(session, s, number=2)
    invoice = await insert_invoice(session, s)
    doc = await archived(session, s, invoice, anchored=payment)
    await insert_payment(session, s, invoice, other)
    calls = spy_first_anchorable(monkeypatch)

    assert await anchor_customer_invoice_document(session, s.company_id, invoice, s.user_id) is None
    assert await anchored_to(session, doc) == str(payment)
    assert calls == []
    assert await scalar(session, "SELECT count(*) FROM document_attachments WHERE company_id = :c", c=s.company_id) == 1

  async def test_does_nothing_when_the_invoice_has_no_archived_pdf_never_renders_a_substitute(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session)
    payment = await entry(session, s, number=1)
    invoice = await insert_invoice(session, s)
    await insert_payment(session, s, invoice, payment)
    calls = spy_first_anchorable(monkeypatch)

    assert await anchor_customer_invoice_document(session, s.company_id, invoice, s.user_id) is None
    assert calls == []
    assert await scalar(session, "SELECT count(*) FROM document_attachments WHERE company_id = :c", c=s.company_id) == 0

  async def test_does_nothing_for_an_invoice_outside_the_company(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    other = await seeded(session)
    payment = await entry(session, other, number=1)
    invoice = await insert_invoice(session, other)
    doc = await archived(session, other, invoice)
    await insert_payment(session, other, invoice, payment)
    calls = spy_first_anchorable(monkeypatch)

    assert await anchor_customer_invoice_document(session, s.company_id, invoice, s.user_id) is None
    assert await anchored_to(session, doc) is None
    assert calls == []

  async def test_leaves_a_superseded_pdf_version_alone(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    payment = await entry(session, s, number=1)
    invoice = await insert_invoice(session, s)
    doc = await archived(session, s, invoice, current=False)
    await insert_payment(session, s, invoice, payment)
    calls = spy_first_anchorable(monkeypatch)

    assert await anchor_customer_invoice_document(session, s.company_id, invoice, s.user_id) is None
    assert await anchored_to(session, doc) is None
    assert calls == []

  async def test_skips_reversed_verifikat_and_verifikat_in_locked_or_closed_periods(self, session: AsyncSession) -> None:
    s = await seeded(session)
    p2024 = await insert_period(session, s.company_id, s.user_id, "2024-01-01", "2024-12-31", name="2024")
    p2025 = await insert_period(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", name="2025")
    reversed_ = await entry(session, s, number=1)
    in_locked = await entry(session, Seeded(s.user_id, s.company_id, p2025), number=1, entry_date="2025-06-01")
    in_closed = await entry(session, Seeded(s.user_id, s.company_id, p2024), number=1, entry_date="2024-06-01")
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": reversed_})
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": p2025})
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"), {"id": p2024})
    invoice = await insert_invoice(session, s)
    doc = await archived(session, s, invoice)
    for i, je in enumerate((reversed_, in_locked, in_closed)):
      await insert_payment(session, s, invoice, je, f"2026-04-0{i + 1}")

    with capture_logs() as logs:
      assert await anchor_customer_invoice_document(session, s.company_id, invoice, s.user_id) is None
    # No UPDATE was attempted: the document is still floating.
    assert await anchored_to(session, doc) is None
    assert [log["event"] for log in logs] == ["customer invoice document is floating but no verifikat can anchor it"]

  async def test_reports_null_when_the_guarded_update_matched_no_rows_a_concurrent_writer_won(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session)
    payment = await entry(session, s, number=1)
    winner = await entry(session, s, number=2)
    invoice = await insert_invoice(session, s)
    doc = await archived(session, s, invoice)
    await insert_payment(session, s, invoice, payment)
    real = supplier_invoice_underlag.first_anchorable_entry

    async def racing(session: AsyncSession, company_id: Any, candidates: Any, *args: Any) -> str | None:
      picked = await real(session, company_id, candidates, *args)
      # Another writer anchors the document between the read and the guarded UPDATE.
      await session.execute(text("UPDATE document_attachments SET journal_entry_id = :je WHERE id = :id"), {"je": winner, "id": doc})
      return picked

    monkeypatch.setattr(supplier_invoice_underlag, "first_anchorable_entry", racing)
    with capture_logs() as logs:
      assert await anchor_customer_invoice_document(session, s.company_id, invoice, s.user_id) is None
    assert await anchored_to(session, doc) == str(winner)
    assert [log["event"] for log in logs] == ["anchor update matched no rows; customer invoice document left floating"]

  async def test_never_throws_an_update_error_is_logged_and_reported_as_null(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    payment = await entry(session, s, number=1)
    invoice = await insert_invoice(session, s)
    doc = await archived(session, s, invoice)
    await insert_payment(session, s, invoice, payment)
    # The period locks after the candidate was picked: the underlag-attach trigger refuses the UPDATE.
    real = supplier_invoice_underlag.first_anchorable_entry

    async def then_locked(session: AsyncSession, company_id: Any, candidates: Any, *args: Any) -> str | None:
      picked = await real(session, company_id, candidates, *args)
      await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})
      return picked

    monkeypatch.setattr(supplier_invoice_underlag, "first_anchorable_entry", then_locked)
    with capture_logs() as logs:
      assert await anchor_customer_invoice_document(session, s.company_id, invoice, s.user_id) is None
    assert await anchored_to(session, doc) is None
    assert [log["event"] for log in logs] == ["failed to anchor customer invoice document to verifikat"]
    assert logs[0]["reason"]
