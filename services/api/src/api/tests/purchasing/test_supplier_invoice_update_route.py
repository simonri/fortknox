"""Port of src/app/api/supplier-invoices/[id]/__tests__/route.put.test.ts (19): PUT /supplier-invoices/{id} (#1206,
#1230).

The TS captured the update payload and the `.is()` pins of a chain whose `.single()` walked a queue; here the row is
real and `writes` records what the route handed update_rows (the payload and the WHERE it pinned). "The
compare-and-swap matches no row" is a concurrent writer: the case changes the row between the route's read and its
write (`interleave`).
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.supplier_invoices import update_header
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.si_fakes import SELF_BILLED, insert_si, rows
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAST = "2000-01-01"
FUTURE = "2999-01-01"


@dataclass
class Writes:
  payloads: list[dict[str, Any]] = field(default_factory=list)
  wheres: list[str] = field(default_factory=list)
  interleave: Callable[[], Awaitable[None]] | None = None

  def pins_entry_column(self) -> bool:
    return any("registration_journal_entry_id IS NULL" in w for w in self.wheres)


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> Writes:
  w = Writes()
  real = update_header.update_rows

  async def update(session: Any, table: str, values: Any, where: str, params: Any = None, **kwargs: Any) -> Any:
    w.payloads.append(dict(values))
    w.wheres.append(where)
    if w.interleave is not None:
      await w.interleave()
    return await real(session, table, values, where, params, **kwargs)

  monkeypatch.setattr(update_header, "update_rows", update)
  return w


async def existing_row(session: AsyncSession, company: UUID, user: User, **overrides: Any) -> str:
  """existingRow: an unbooked registered invoice due in the far future, 1000 left."""
  values: dict[str, Any] = {
    "status": "registered",
    "due_date": FUTURE,
    "remaining_amount": 1000,
    "is_credit_note": False,
    "approved_at": None,
    "invoice_date": "2026-06-30",
    "supplier_invoice_number": "F-1001",
    "registration_journal_entry_id": None,
    **overrides,
  }
  if values["registration_journal_entry_id"] == "je-1":
    values["registration_journal_entry_id"] = str(await posted_entry(session, company, user))
  return await insert_si(session, company, user.id, **values)


async def test_returns_401_when_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "PUT", f"/supplier-invoices/{uuid4()}", json={"notes": "x"})).status_code == 401


async def test_returns_404_when_the_invoice_does_not_exist(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.put(f"/supplier-invoices/{uuid4()}", json={"notes": "x"})
  assert res.status_code == 404


async def test_answers_the_404_in_the_canonical_envelope(client: httpx.AsyncClient, company: UUID, writes: Writes) -> None:
  res = await client.put(f"/supplier-invoices/{uuid4()}", json={"notes": "x"})
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SI_NOT_FOUND"
  assert writes.payloads == []


async def test_refuses_a_new_number_or_date_on_an_issued_self_billing_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  await set_settings(session, company, accounting_method="accrual")
  invoice = await existing_row(session, company, user, **SELF_BILLED)
  res = await client.put(f"/supplier-invoices/{invoice}", json={"supplier_invoice_number": "SF-099"})
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SI_SELF_BILL_IMMUTABLE"
  assert res.json()["error"]["details"]["fields"] == ["supplier_invoice_number"]
  assert writes.payloads == []


async def test_returns_400_for_a_settled_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes) -> None:
  invoice = await existing_row(session, company, user, status="paid", remaining_amount=0)
  res = await client.put(f"/supplier-invoices/{invoice}", json={"notes": "x"})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_EDIT_INVALID_STATUS"
  assert writes.payloads == []


async def test_rejects_an_invalid_body_before_writing_anything(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  invoice = await existing_row(session, company, user)
  res = await client.put(f"/supplier-invoices/{invoice}", json={"due_date": "not-a-date"})
  assert res.status_code == 400
  assert writes.payloads == []


async def test_edits_an_overdue_invoice_and_un_flips_it_when_the_due_date_moves_forward(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  invoice = await existing_row(session, company, user, status="overdue", due_date=PAST)
  res = await client.put(f"/supplier-invoices/{invoice}", json={"due_date": FUTURE})
  assert res.status_code == 200
  assert len(writes.payloads) == 1
  assert writes.payloads[0] == {"due_date": FUTURE, "status": "registered"}
  assert res.json()["data"]["status"] == "registered"


async def test_un_flips_to_approved_when_the_invoice_had_been_attested(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  invoice = await existing_row(session, company, user, status="overdue", due_date=PAST, approved_at="2026-01-01T08:00:00Z")
  res = await client.put(f"/supplier-invoices/{invoice}", json={"due_date": FUTURE})
  assert res.status_code == 200
  assert writes.payloads[0]["status"] == "approved"


async def test_marks_the_invoice_overdue_right_away_when_the_due_date_moves_into_the_past(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  invoice = await existing_row(session, company, user, status="registered", due_date=FUTURE)
  res = await client.put(f"/supplier-invoices/{invoice}", json={"due_date": PAST})
  assert res.status_code == 200
  assert writes.payloads[0] == {"due_date": PAST, "status": "overdue"}


async def test_leaves_the_status_out_of_the_payload_when_it_does_not_change(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  invoice = await existing_row(session, company, user)
  res = await client.put(f"/supplier-invoices/{invoice}", json={"notes": "Betalas via autogiro"})
  assert res.status_code == 200
  assert writes.payloads[0] == {"notes": "Betalas via autogiro"}


async def test_keeps_a_still_past_due_invoice_on_overdue_when_only_metadata_changes(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  invoice = await existing_row(session, company, user, status="overdue", due_date=PAST)
  res = await client.put(f"/supplier-invoices/{invoice}", json={"payment_reference": "1234567890"})
  assert res.status_code == 200
  assert writes.payloads[0] == {"payment_reference": "1234567890"}


async def test_reports_a_conflict_when_the_compare_and_swap_matches_no_row(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  invoice = await existing_row(session, company, user, status="overdue", due_date=PAST)

  async def cron_flip() -> None:
    await session.execute(text("UPDATE supplier_invoices SET approved_at = now(), status = 'overdue' WHERE id = :id"), {"id": invoice})

  writes.interleave = cron_flip
  res = await client.put(f"/supplier-invoices/{invoice}", json={"due_date": FUTURE})
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SI_EDIT_CONFLICT"


async def test_refuses_to_move_the_invoice_date_once_the_registration_entry_is_posted(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  invoice = await existing_row(session, company, user, registration_journal_entry_id="je-1")
  res = await client.put(f"/supplier-invoices/{invoice}", json={"invoice_date": "2026-07-15"})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_EDIT_VERIFIKAT_LOCKED"
  assert res.json()["error"]["details"]["fields"] == ["invoice_date"]
  assert writes.payloads == []


async def test_refuses_to_rewrite_the_invoice_number_once_the_registration_entry_is_posted(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  invoice = await existing_row(session, company, user, registration_journal_entry_id="je-1")
  res = await client.put(f"/supplier-invoices/{invoice}", json={"supplier_invoice_number": "F-2002"})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_EDIT_VERIFIKAT_LOCKED"
  assert res.json()["error"]["details"]["fields"] == ["supplier_invoice_number"]
  assert writes.payloads == []


async def test_still_allows_those_fields_while_unbooked_pinned_against_a_concurrent_posting(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  invoice = await existing_row(session, company, user)
  res = await client.put(f"/supplier-invoices/{invoice}", json={"invoice_date": "2026-07-15"})
  assert res.status_code == 200
  assert writes.payloads[0] == {"invoice_date": "2026-07-15"}
  assert writes.pins_entry_column()


async def test_reports_a_conflict_when_a_registration_entry_lands_mid_flight(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  invoice = await existing_row(session, company, user)
  entry = await posted_entry(session, company, user)

  async def concurrent_posting() -> None:
    await session.execute(text("UPDATE supplier_invoices SET registration_journal_entry_id = :e WHERE id = :id"), {"e": entry, "id": invoice})

  writes.interleave = concurrent_posting
  res = await client.put(f"/supplier-invoices/{invoice}", json={"invoice_date": "2026-07-15"})
  # The TS case's queue had nothing left for the re-read, so it answered SI_EDIT_CONFLICT; the re-read of the real row
  # names the reason that applies (update-header.ts).
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_EDIT_VERIFIKAT_LOCKED"
  assert res.json()["error"]["details"]["reason"] == "race"


async def test_does_not_pin_the_entry_column_for_a_metadata_only_update(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  invoice = await existing_row(session, company, user, registration_journal_entry_id="je-1")
  res = await client.put(f"/supplier-invoices/{invoice}", json={"notes": "Autogiro"})
  assert res.status_code == 200
  assert not writes.pins_entry_column()


async def test_lets_a_booked_invoice_keep_editing_due_date_and_notes_and_resend_unchanged_values(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  invoice = await existing_row(session, company, user, status="overdue", due_date=PAST, registration_journal_entry_id="je-1")
  res = await client.put(
    f"/supplier-invoices/{invoice}",
    json={"due_date": FUTURE, "invoice_date": "2026-06-30", "supplier_invoice_number": "F-1001", "notes": "Uppgörelse om ny förfallodag"},
  )
  assert res.status_code == 200
  assert writes.payloads[0]["due_date"] == FUTURE
  assert writes.payloads[0]["status"] == "registered"


async def test_does_not_un_flip_a_credit_note_into_a_payable_label(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, writes: Writes
) -> None:
  # A registered credit note: what Accounted's rows looked like before supplier_invoices_credit_note_not_payable
  # (NOT VALID, so old rows keep it). The constraint is lifted for this case's transaction only.
  await session.execute(text("ALTER TABLE supplier_invoices DROP CONSTRAINT supplier_invoices_credit_note_not_payable"))
  invoice = await existing_row(session, company, user, status="registered", due_date=PAST, remaining_amount=0, is_credit_note=True)
  res = await client.put(f"/supplier-invoices/{invoice}", json={"notes": "Kreditnota"})
  assert res.status_code == 200
  assert writes.payloads[0] == {"notes": "Kreditnota"}
  assert (await rows(session, "SELECT status FROM supplier_invoices WHERE id = :id", id=invoice))[0]["status"] == "registered"
