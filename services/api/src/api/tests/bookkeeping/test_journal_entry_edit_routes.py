"""Ports of the verifikat DELETE / PATCH / notes route tests (bookkeeping.api.02):

- journal-entries/[id]/__tests__/route.test.ts (12: the DELETE; the it.each over utlägg/supplier vouchers is 1, so is the one
  over the SIE trigger refusals)
- journal-entries/[id]/notes/__tests__/route.test.ts (5)

The DELETE runs the ported delete_last_voucher against real rows; where the TS asserted calls to the payment sync and
the re-anchoring, the Python test records them with the real functions behind. Extra cases pin the draft PATCH.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import engine, journal_rpc, payment_sync, supplier_invoice_underlag, voucher_delete_guard
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.journal_fixtures import Calls, entry, ledger
from api.tests.fixtures.pg import Seeded, insert_document, insert_posted_journal_entry
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/journal-entries"


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


@pytest_asyncio.fixture
async def s(session: AsyncSession, user: User, company: UUID) -> Seeded:
  return await ledger(session, user, company)


def spy(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, order: list[str] | None = None, label: str = "") -> Calls:
  """Records the calls and runs the real function."""
  calls = Calls()
  real = getattr(module, name)

  async def wrapper(*args: Any, **kwargs: Any) -> Any:
    calls.args.append(args)
    calls.kwargs.append(kwargs)
    if order is not None:
      order.append(label)
    return await real(*args, **kwargs)

  monkeypatch.setattr(module, name, wrapper)
  return calls


async def exists(session: AsyncSession, entry_id: UUID) -> bool:
  return (await session.execute(text("SELECT count(*) FROM journal_entries WHERE id = :id"), {"id": entry_id})).scalar_one() == 1


class TestDelete:
  async def test_re_anchors_the_documents_the_deleted_voucher_orphaned(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reanchor = spy(monkeypatch, supplier_invoice_underlag, "reanchor_orphaned_supplier_invoice_documents")
    entry_id = await entry(session, s, number=12)
    docs = [await insert_document(session, s, entry_id), await insert_document(session, s, entry_id)]
    res = await client.delete(f"{URL}/{entry_id}")
    assert res.status_code == 200
    assert res.json()["data"] == {"deleted": True, "voucher_series": "A", "voucher_number": 12, "was_period_ib": False}
    assert reanchor.args[0][1] == s.company_id
    assert sorted(reanchor.args[0][2]) == sorted(str(d) for d in docs)
    assert not await exists(session, entry_id)
    floating = (
      await session.execute(text("SELECT count(*) FROM document_attachments WHERE id = ANY(:ids) AND journal_entry_id IS NULL"), {"ids": docs})
    ).scalar_one()
    assert floating == 2

  async def test_emits_journal_entry_deleted_with_the_freed_voucher(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    """Fortknox-only (the TS mocked the bus): the event carries the entry, its series and number, and the actor."""
    from api.events.bus import event_bus

    seen: list[Any] = []

    async def handler(payload: Any, _session: Any = None) -> None:
      seen.append(getattr(payload, "payload", payload))

    unsubscribe = event_bus.on("journal_entry.deleted", handler)
    try:
      entry_id = await entry(session, s, number=4)
      res = await client.delete(f"{URL}/{entry_id}")
    finally:
      unsubscribe()
    assert res.status_code == 200
    assert len(seen) == 1
    payload = seen[0]
    assert (str(payload.entry_id), payload.voucher_series, payload.voucher_number) == (str(entry_id), "A", 4)
    assert (str(payload.user_id), str(payload.company_id)) == (str(s.user_id), str(s.company_id))

  async def test_does_not_re_anchor_when_the_rpc_refused_the_delete(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reanchor = spy(monkeypatch, supplier_invoice_underlag, "reanchor_orphaned_supplier_invoice_documents")
    first = await entry(session, s, number=1)
    await insert_document(session, s, first)
    await entry(session, s, number=2)
    res = await client.delete(f"{URL}/{first}")
    assert res.status_code == 400
    assert "Kan bara radera det sista verifikatet i serien" in res.json()["error"]
    assert reanchor.args == []
    assert await exists(session, first)

  async def test_passes_an_empty_list_when_the_voucher_had_no_documents(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reanchor = spy(monkeypatch, supplier_invoice_underlag, "reanchor_orphaned_supplier_invoice_documents")
    entry_id = await entry(session, s, number=3)
    res = await client.delete(f"{URL}/{entry_id}")
    assert res.status_code == 200
    assert reanchor.args[0][2] == []

  @pytest.mark.parametrize("source_type", ["expense_claim", "supplier_invoice_paid", "supplier_invoice_cash_payment"])
  async def test_leaves_utlagg_and_supplier_vouchers_to_the_rpc_no_load_no_sync(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, source_type: str
  ) -> None:
    load = spy(monkeypatch, payment_sync, "load_payment_entry_links")
    sync = spy(monkeypatch, payment_sync, "sync_invoice_status_from_payment_entry")
    entry_id = await entry(session, s, number=44, source_type=source_type, source_id=uuid4())
    res = await client.delete(f"{URL}/{entry_id}")
    assert res.status_code == 200
    assert load.args == []
    assert sync.args == []

  async def test_answers_400_with_the_rpc_refusal_verbatim_when_the_utlagg_is_already_paid_out(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reanchor = spy(monkeypatch, supplier_invoice_underlag, "reanchor_orphaned_supplier_invoice_documents")
    entry_id = await entry(session, s, number=1, source_type="expense_claim")
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await session.execute(
      text("""
        INSERT INTO expense_claims (user_id, company_id, journal_entry_id, status, payout_batch_id, description, expense_date, amount_sek,
                                    claimant_name, expense_account)
        VALUES (:u, :c, :je, 'paid', gen_random_uuid(), 'Taxi', DATE '2026-06-01', 100, 'Anna', '5800')
      """),
      {"u": s.user_id, "c": s.company_id, "je": entry_id},
    )
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    res = await client.delete(f"{URL}/{entry_id}")
    assert res.status_code == 400
    assert res.json()["error"] == "Verifikatet kan inte raderas: utlägget är redan utbetalt eller ligger i en utbetalning. Ångra utbetalningen först."
    assert reanchor.args == []
    assert await exists(session, entry_id)

  async def test_loads_the_payment_links_before_the_delete_and_passes_them_to_the_sync(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.bookkeeping import engine

    order: list[str] = []
    spy(monkeypatch, payment_sync, "load_payment_entry_links", order, "load")
    spy(monkeypatch, engine, "delete_last_voucher", order, "rpc")
    sync = spy(monkeypatch, payment_sync, "sync_invoice_status_from_payment_entry", order, "sync")
    invoice_id = uuid4()
    entry_id = await entry(session, s, number=67, source_type="invoice_paid", source_id=invoice_id)
    res = await client.delete(f"{URL}/{entry_id}")
    assert res.status_code == 200
    assert order == ["load", "rpc", "sync"]
    assert sync.args[0][2] == {"id": str(entry_id), "source_type": "invoice_paid", "source_id": str(invoice_id), "import_batch_id": None, "reverses_id": None}
    assert sync.args[0][3] is not None

  async def test_refuses_the_delete_when_the_payment_links_cannot_be_read(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def fail(*args: Any, **kwargs: Any) -> Any:
      raise RuntimeError("canceling statement due to statement timeout")

    monkeypatch.setattr(payment_sync, "load_payment_entry_links", fail)
    sync = spy(monkeypatch, payment_sync, "sync_invoice_status_from_payment_entry")
    entry_id = await entry(session, s, number=1, source_type="invoice_paid", source_id=uuid4())
    res = await client.delete(f"{URL}/{entry_id}")
    assert res.status_code >= 500
    assert sync.args == []
    assert await exists(session, entry_id)

  async def test_requires_auth(self, app: FastAPI) -> None:
    """Extra: requireAuth's 401."""
    assert (await anonymous(app, "DELETE", f"{URL}/{uuid4()}")).status_code == 401


async def sie_entry(session: AsyncSession, s: Seeded) -> UUID:
  """A posted SIE-imported verifikat (A1) of a completed import, its number taken."""
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=1, source_type="import")
  await session.execute(
    text("INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :fp, 'A', 1)"),
    {"c": s.company_id, "u": s.user_id, "fp": s.fiscal_period_id},
  )
  return entry_id


async def import_storno(session: AsyncSession, s: Seeded, *, status: str) -> UUID:
  """An SIE-imported verifikat reversed by storno, its import then in the given status."""
  original = await sie_entry(session, s)
  storno = await engine.reverse_entry(session, s.company_id, s.user_id, str(original))
  await session.execute(
    text("UPDATE sie_imports SET status = :st WHERE id = (SELECT import_batch_id FROM journal_entries WHERE id = :id)"),
    {"st": status, "id": original},
  )
  return UUID(str(storno["id"]))


def levels(logs: list[dict[str, Any]], level: str) -> list[str]:
  """What the route logged at a level (the session-timeout signer's own noise aside)."""
  return [r["event"] for r in logs if r.get("log_level") == level and not str(r["event"]).startswith("[session-timeout]")]


class TestDeleteSieImports:
  """PH 212, crm#1438: the database never deletes an SIE-imported verifikat (retain_sie_batch_entry, 55000) nor the storno
  of an undone SIE import (retain_sie_undo_reversal, P0001). The route refuses both up front with a typed 409 that names
  the way out, and never as an error log. The imports and triggers are real rows."""

  async def test_refuses_an_sie_imported_verifikat_before_touching_anything(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy(monkeypatch, engine, "delete_last_voucher")
    load = spy(monkeypatch, payment_sync, "load_payment_entry_links")
    reanchor = spy(monkeypatch, supplier_invoice_underlag, "reanchor_orphaned_supplier_invoice_documents")
    entry_id = await sie_entry(session, s)
    with capture_logs() as logs:
      res = await client.delete(f"{URL}/{entry_id}")
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "JOURNAL_ENTRY_DELETE_SIE_BATCH_ENTRY"
    assert error["message"].startswith("Verifikationen kommer från en SIE-import")
    assert "Importhistorik" in error["message"]
    assert error["remediation"]["tool"] == "gnubok_undo_sie_import"
    assert (rpc.args, load.args, reanchor.args) == ([], [], [])
    assert levels(logs, "error") == []
    assert "JOURNAL_ENTRY_DELETE_SIE_BATCH_ENTRY" in levels(logs, "warning")
    assert await exists(session, entry_id)

  async def test_refuses_the_storno_of_an_undone_sie_import_before_touching_anything(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy(monkeypatch, engine, "delete_last_voucher")
    storno = await import_storno(session, s, status="undone")
    with capture_logs() as logs:
      res = await client.delete(f"{URL}/{storno}")
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "JOURNAL_ENTRY_DELETE_SIE_UNDO_STORNO"
    assert error["message"].startswith("Verifikationen makulerar en ångrad SIE-import")
    assert "Gör om migrering" in error["message"]
    assert rpc.args == []
    assert levels(logs, "error") == []
    assert await exists(session, storno)

  async def test_still_deletes_the_storno_of_one_verifikat_of_a_completed_import(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy(monkeypatch, engine, "delete_last_voucher")
    storno = await import_storno(session, s, status="completed")
    res = await client.delete(f"{URL}/{storno}")
    assert res.status_code == 200
    assert [a[1:] for a in rpc.args] == [(s.company_id, str(storno))]
    assert not await exists(session, storno)

  @pytest.mark.parametrize(
    ("state", "message", "expected"),
    [
      (None, "SIE batch entries cannot be deleted", "JOURNAL_ENTRY_DELETE_SIE_BATCH_ENTRY"),
      ("undone", "undone SIE import cannot be restored", "JOURNAL_ENTRY_DELETE_SIE_UNDO_STORNO"),
    ],
    ids=["55000", "P0001"],
  )
  async def test_answers_the_trigger_refusal_as_the_same_typed_409_logged_as_a_warning(
    self,
    client: httpx.AsyncClient,
    s: Seeded,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    state: str | None,
    message: str,
    expected: str,
  ) -> None:
    """The import changed between the read and the RPC (an undo started): the read answers no block, the trigger
    refuses."""
    reanchor = spy(monkeypatch, supplier_invoice_underlag, "reanchor_orphaned_supplier_invoice_documents")

    async def no_block(*args: Any, **kwargs: Any) -> None:
      return None

    monkeypatch.setattr(voucher_delete_guard, "read_sie_delete_block", no_block)
    if state is None:
      target = await sie_entry(session, s)
    else:
      target = await import_storno(session, s, status=state)
    with capture_logs() as logs:
      res = await client.delete(f"{URL}/{target}")
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == expected
    assert message not in error["message"]
    assert reanchor.args == []
    assert levels(logs, "error") == []
    assert expected in levels(logs, "warning")
    assert await exists(session, target)

  async def test_keeps_logging_an_unexpected_rpc_failure_as_an_error(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
      raise journal_rpc.RpcError("something broke", "XX000")

    monkeypatch.setattr(engine, "delete_last_voucher", broken)
    entry_id = await entry(session, s, number=1)
    with capture_logs() as logs:
      res = await client.delete(f"{URL}/{entry_id}")
    assert res.status_code == 400
    assert "delete_last_voucher failed" in levels(logs, "error")


class TestNotes:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", f"{URL}/{uuid4()}/notes", json={"notes": "hej"})).status_code == 401

  async def test_rejects_an_over_long_note_with_400(self, client: httpx.AsyncClient, s: Seeded) -> None:
    assert (await client.patch(f"{URL}/{uuid4()}/notes", json={"notes": "x" * 2001})).status_code == 400

  async def test_returns_404_instead_of_phantom_success_when_no_row_matches(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.patch(f"{URL}/{uuid4()}/notes", json={"notes": "En anteckning"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "JOURNAL_ENTRY_NOT_FOUND"

  @pytest.mark.needs_stub("journal_entry_edits.set_journal_entry_note period-lock refusal (bookkeeping.delta.26, journal-entry-edits.ts)")
  async def test_returns_409_with_a_sentence_about_the_note_when_the_period_is_closed_or_locked(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    """crm#1234: the period-lock trigger refuses the write (P0001); the route answers a sentence about the note."""
    entry_id = await entry(session, s, number=1)
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})
    res = await client.patch(f"{URL}/{entry_id}/notes", json={"notes": "En anteckning"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "JOURNAL_ENTRY_NOTE_PERIOD_LOCKED"
    assert res.json()["error"]["message"] == "Perioden är stängd eller låst, anteckningen kan inte ändras."

  async def test_updates_the_note_on_the_happy_path(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    # A posted entry: the immutability trigger allows a notes-only update.
    entry_id = await entry(session, s, number=1)
    res = await client.patch(f"{URL}/{entry_id}/notes", json={"notes": "En anteckning"})
    assert res.status_code == 200
    assert res.json()["data"]["updated"] is True
    assert (await session.execute(text("SELECT notes FROM journal_entries WHERE id = :id"), {"id": entry_id})).scalar_one() == "En anteckning"
    # Whitespace-only clears it.
    await client.patch(f"{URL}/{entry_id}/notes", json={"notes": "   "})
    assert (await session.execute(text("SELECT notes FROM journal_entries WHERE id = :id"), {"id": entry_id})).scalar_one() is None


def draft_body(s: Seeded, **overrides: Any) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-07-01",
    "description": "Ändrat utkast",
    "lines": [
      {"account_number": "6110", "debit_amount": 250, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 250},
    ],
    **overrides,
  }


class TestUpdateDraft:
  """Extra cases: the draft PATCH (the route has no TS test of its own)."""

  async def test_replaces_a_drafts_header_and_lines(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    draft = await entry(session, s, number=0, status="draft")
    res = await client.patch(f"{URL}/{draft}", json=draft_body(s))
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["status"], data["description"], data["entry_date"]) == ("draft", "Ändrat utkast", "2026-07-01")
    assert [(line["account_number"], line["debit_amount"]) for line in data["lines"]] == [("6110", 250), ("1930", 0)]

  async def test_refuses_a_posted_entry_with_the_typed_409(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    posted = await entry(session, s, number=1)
    res = await client.patch(f"{URL}/{posted}", json=draft_body(s))
    assert res.status_code == 409
    assert res.json()["error"] == {
      "code": "CANNOT_EDIT_NON_DRAFT",
      "message": res.json()["error"]["message"],
      "details": {"currentStatus": "posted"},
    }

  async def test_unknown_entry_is_a_404(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.patch(f"{URL}/{uuid4()}", json=draft_body(s))
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "JOURNAL_ENTRY_NOT_FOUND"
