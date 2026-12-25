"""Port of src/app/api/supplier-invoices/[id]/uncredit/__tests__/route.test.ts (11): POST
/supplier-invoices/{id}/uncredit ("Ångra kreditering").

The original, its payments and its credit note are rows; the TS mocked reverseEntry, so `stornos` stands in for
engine.reverse_entry (answering, or raising what the case raised) and records its calls.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import engine
from api.bookkeeping.service import CannotReverseNonPostedError
from api.events.bus import event_bus
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.si_fakes import insert_si, put, rows
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass
class Stornos:
  calls: list[tuple[Any, ...]] = field(default_factory=list)
  answer: Any = None
  events: list[Any] = field(default_factory=list)


@pytest.fixture
def stornos(monkeypatch: pytest.MonkeyPatch) -> Stornos:
  s = Stornos(answer={"id": "je-reversal"})

  async def reverse(*args: Any, **kwargs: Any) -> Any:
    s.calls.append(args)
    if isinstance(s.answer, BaseException):
      raise s.answer
    return s.answer

  async def emit(evt: Any, *args: Any, **kwargs: Any) -> None:
    s.events.append(evt)

  monkeypatch.setattr(engine, "reverse_entry", reverse)
  monkeypatch.setattr(event_bus, "emit", emit)
  return s


def url(invoice_id: str) -> str:
  return f"/supplier-invoices/{invoice_id}/uncredit"


async def credited(session: AsyncSession, company: UUID, user: User, *, total: int = 10000, registration: bool = True, **columns: Any) -> str:
  """A credited original (remaining 0)."""
  values: dict[str, Any] = {"status": "credited", "total": total, "remaining_amount": 0, "due_date": "2099-12-31", **columns}
  if registration:
    values["registration_journal_entry_id"] = str(await posted_entry(session, company, user))
  return await insert_si(session, company, user.id, **values)


async def credit_row(session: AsyncSession, company: UUID, user: User, original: str, *, with_entry: bool = True) -> tuple[str, str | None]:
  entry = str(await posted_entry(session, company, user)) if with_entry else None
  credit_id = await insert_si(
    session,
    company,
    user.id,
    status="credited",
    is_credit_note=True,
    credited_invoice_id=original,
    remaining_amount=0,
    supplier_invoice_number=f"KREDIT-{uuid4().hex[:6]}",
    registration_journal_entry_id=entry,
  )
  return credit_id, entry


async def test_returns_401_when_not_authenticated(app: FastAPI) -> None:
  res = await anonymous(app, "POST", url(str(uuid4())))
  assert res.status_code == 401


async def test_returns_404_when_original_invoice_not_found(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post(url(str(uuid4())))
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SI_NOT_FOUND"


async def test_idempotently_returns_200_when_invoice_is_not_credited(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, stornos: Stornos
) -> None:
  invoice = await insert_si(session, company, user.id, status="approved", approved_at="2026-01-01T08:00:00Z")
  res = await client.post(url(invoice))
  assert res.status_code == 200
  assert res.json()["data"]["status"] == "approved"
  assert stornos.calls == []


async def test_refuses_a_credit_notes_own_id_in_swedish_and_writes_nothing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, stornos: Stornos
) -> None:
  original = await credited(session, company, user, total=5000)
  credit_id, _ = await credit_row(session, company, user, original)
  res = await client.post(url(credit_id))
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "SI_UNCREDIT_CREDIT_NOTE"
  assert error["details"] == {"credit_note_id": credit_id, "credit_note_status": "credited", "credited_invoice_id": original}
  assert error["message"] == (
    "En kreditering ångras på originalfakturan, inte på kreditfakturan. Är kreditfakturan kopplad till en krediterad originalfaktura och inte redan "
    + 'ångrad, gå till originalfakturan och välj "Ångra kreditering" där. Annars går krediteringen inte att ångra här.'
  )
  assert {r["status"] for r in await rows(session, "SELECT status FROM supplier_invoices WHERE company_id = :c", c=company)} == {"credited"}
  assert stornos.calls == []


async def test_reverses_credit_je_soft_deletes_credit_row_and_restores_to_approved(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, stornos: Stornos
) -> None:
  original = await credited(session, company, user, total=10000, approved_at="2026-01-15T10:00:00Z")
  credit_id, credit_entry = await credit_row(session, company, user, original)
  res = await client.post(url(original))
  assert res.status_code == 200
  body = res.json()
  assert body["data"]["status"] == "approved"
  assert body["data"]["remaining_amount"] == 10000
  assert body["reversal_entry_id"] == "je-reversal"
  assert len(stornos.calls) == 1
  _, company_arg, user_arg, entry_arg = stornos.calls[0]
  assert (company_arg, str(user_arg), entry_arg) == (str(company), str(user.id), credit_entry)
  assert (await rows(session, "SELECT status FROM supplier_invoices WHERE id = :id", id=credit_id))[0]["status"] == "reversed"


async def test_restores_to_paid_when_full_payments_exist(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, stornos: Stornos) -> None:
  original = await credited(session, company, user, total=10000)
  await put(
    session,
    "supplier_invoice_payments",
    {"user_id": user.id, "company_id": company, "supplier_invoice_id": original, "payment_date": "2024-06-15", "amount": 10000, "currency": "SEK"},
  )
  await credit_row(session, company, user, original)
  res = await client.post(url(original))
  assert res.status_code == 200
  assert res.json()["data"]["status"] == "paid"


async def test_handles_cash_method_skips_reverse_entry_and_restores_to_registered(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, stornos: Stornos
) -> None:
  original = await credited(session, company, user, total=5000, registration=False)
  await credit_row(session, company, user, original, with_entry=False)
  res = await client.post(url(original))
  assert res.status_code == 200
  assert res.json()["data"]["status"] == "registered"
  assert stornos.calls == []
  assert res.json()["reversal_entry_id"] is None


async def test_continues_cleanup_when_je_was_already_manually_reversed(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, stornos: Stornos
) -> None:
  original = await credited(session, company, user, total=5000)
  await credit_row(session, company, user, original)
  stornos.answer = CannotReverseNonPostedError("draft")
  res = await client.post(url(original))
  assert res.status_code == 200


async def test_returns_400_with_swedish_message_when_reverse_entry_hits_a_locked_period(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, stornos: Stornos
) -> None:
  original = await credited(session, company, user, total=5000, due_date="2024-07-01")
  await credit_row(session, company, user, original)
  stornos.answer = Exception("Cannot create entry in locked/closed fiscal period")
  res = await client.post(url(original))
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "SI_UNCREDIT_FAILED"
  assert any(word in error["message"].lower() for word in ("låst", "stängd"))


async def test_restores_original_even_when_no_active_credit_row_is_found(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, stornos: Stornos
) -> None:
  original = await credited(session, company, user, total=5000)
  credit_id, _ = await credit_row(session, company, user, original)
  await session.execute(text("UPDATE supplier_invoices SET status = 'reversed' WHERE id = :id"), {"id": credit_id})
  res = await client.post(url(original))
  assert res.status_code == 200
  # Never attested: it goes back to wait for attest (crm#2165).
  assert res.json()["data"]["status"] == "registered"
  assert res.json()["reversal_entry_id"] is None
  assert stornos.calls == []


async def test_emits_supplier_invoice_uncredited_event(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, stornos: Stornos) -> None:
  original = await credited(session, company, user, total=5000)
  credit_id, _ = await credit_row(session, company, user, original)
  res = await client.post(url(original))
  assert res.status_code == 200
  uncredited = [e for e in stornos.events if e.type == "supplier_invoice.uncredited"]
  assert len(uncredited) == 1
  payload = uncredited[0].payload
  assert payload.reversed_credit_note_id == credit_id
  assert payload.reversal_entry_id == "je-reversal"
  assert payload.user_id == str(user.id)
