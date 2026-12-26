"""Ports of src/lib/collections/__tests__/rebook.test.ts and of posting-events.test.ts's storno case, against the migrated database. The
storno is the TS's injected double, writing a real storno; collections_rebook_release is the service's own (the TS faked the RPC)."""

import itertools
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import posting_port
from api.bookkeeping.service import TargetPeriodLockedError
from api.invoices import collections_rebook
from api.invoices.collections_rebook import CollectionsRebookError, rebook_collected_payment
from api.invoices.collections_rows import read_rows
from api.models.user import User
from api.tests.fixtures.pg import Line, insert_posted_journal_entry
from api.tests.invoicing import test_collected_payments as collected_payments
from api.tests.invoicing.test_collected_payments import assert_matches
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 10, 7, 9, tzinfo=UTC)
UNKNOWN = "11111111-1111-4111-8111-111111111111"
_numbers = itertools.count(5000)


@dataclass
class World(collected_payments.World):
  reversed: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
  reverse_error: Exception | None = None
  storno: str = ""
  lease_during_storno: Any = None

  async def booked(self, **overrides: Any) -> str:
    """The payment as a booking left it: its C voucher, its collections payment row and its record."""
    entry = await self.voucher()
    values = {"journal_entry_id": entry, "invoice_payment_id": await self.payment_row(entry), **overrides}
    return await self.collected(
      **{"status": "booked", "payment_record_document_id": await self.document(), "booked_at": NOW, "booked_by": str(self.user), **values}
    )

  async def recovered_payment(self) -> str:
    """The payment as a booking on the written-off invoice left it: a recovered loss, no payment row."""
    entry, record = await self.voucher(), await self.document()
    await self.write_off()
    return await self.collected(
      status="booked",
      journal_entry_id=entry,
      write_off_id=await self.recovery(entry, record),
      payment_record_document_id=record,
      booked_at=NOW,
      booked_by=str(self.user),
    )

  async def post_storno(self, entry_id: str) -> str:
    lines = [Line("1510", debit_amount=1000), Line("1689", credit_amount=1000)]
    kwargs: dict[str, Any] = {"entry_date": date(2026, 9, 27), "voucher_series": "C", "voucher_number": next(_numbers), "source_type": "storno"}
    self.storno = str(await insert_posted_journal_entry(self.session, self.seeded, lines=lines, reverses_id=UUID(entry_id), **kwargs))
    await self.set("journal_entries", entry_id, status="reversed", reversed_by_id=UUID(self.storno))
    return self.storno

  async def reverse(self, _session: AsyncSession, company_id: Any, user_id: Any, entry_id: str, options: Any) -> dict[str, Any]:
    """The storno: the voucher reversed, the payment row left for the release."""
    assert str(company_id) == str(self.company)
    self.reversed.append((str(user_id), entry_id, dict(options)))
    if self.reverse_error:
      raise self.reverse_error
    [row] = await read_rows(self.session, "SELECT booking_lease_until FROM collection_collected_payments WHERE journal_entry_id = CAST(:e AS uuid)", e=entry_id)
    self.lease_during_storno = row["booking_lease_until"]
    return {"id": await self.post_storno(entry_id)}

  async def rebook(self, payment_id: str, **overrides: Any) -> dict[str, Any]:
    doubles = {**self.doubles(), "now": NOW, "reverse": self.reverse, **overrides}
    return await rebook_collected_payment(self.session, self.company, payment_id, user_id=self.user, **doubles)

  async def payment_rows(self) -> list[str]:
    return [r["id"] for r in await read_rows(self.session, "SELECT id FROM invoice_payments WHERE company_id = :c", c=self.company)]


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User) -> World:
  base = await collected_payments.world.__wrapped__(session, user)  # type: ignore[attr-defined]
  return World(session, base.user, base.opener, base.company, base.seeded, base.connection, base.invoice, base.case)


class TestRebookCollectedPayment:
  async def test_stornos_the_c_voucher_under_the_lease_releases_the_payment_and_books_it_again_with_a_new_record(self, world: World) -> None:
    payment = await world.booked()
    before = await world.row(payment)
    result = await world.rebook(payment)
    after = await world.row(payment)

    assert world.reversed == [(str(world.user), before["journal_entry_id"], {"collectionsRebook": True})]
    assert datetime.fromisoformat(world.lease_during_storno) == NOW + timedelta(minutes=2)
    assert (result["ok"], result["reversedEntryId"], result["stornoEntryId"]) == (True, before["journal_entry_id"], world.storno)
    [payment_row] = await world.payment_rows()
    assert payment_row != before["invoice_payment_id"]
    assert result["booking"] == {
      "ok": True,
      "journalEntryId": after["journal_entry_id"],
      "invoicePaymentId": payment_row,
      "writeOffId": None,
      "alreadyBooked": False,
    }
    assert after["journal_entry_id"] != before["journal_entry_id"]
    assert_matches(
      after, {"status": "booked", "invoice_payment_id": payment_row, "rebooked_entry_ids": [before["journal_entry_id"]], "booking_lease_until": None}
    )
    # The new record sits on the new voucher; the old one stays as it was.
    documents = await world.documents()
    assert documents[after["payment_record_document_id"]] == after["journal_entry_id"]
    assert after["payment_record_document_id"] != before["payment_record_document_id"]
    assert documents[before["payment_record_document_id"]] is None

  async def test_names_the_voucher_it_replaces_and_its_storno_on_the_new_payment_record(self, world: World) -> None:
    payment = await world.booked()
    entry = (await world.row(payment))["journal_entry_id"]
    await world.rebook(payment)
    [archived] = world.archived
    assert archived["model"].replaces == f"{await world.label(entry)}, stornerad genom {await world.label(world.storno)}"

  async def test_goes_on_from_a_voucher_already_reversed(self, world: World) -> None:
    payment = await world.booked()
    entry = (await world.row(payment))["journal_entry_id"]
    storno = await world.post_storno(entry)
    result = await world.rebook(payment)
    assert world.reversed == []
    assert (result["reversedEntryId"], result["stornoEntryId"], result["booking"]["ok"]) == (entry, storno, True)

  async def test_books_a_payment_already_released(self, world: World) -> None:
    reversed_entry = await world.voucher("reversed")
    payment = await world.collected(rebooked_entry_ids=[UUID(reversed_entry)])
    result = await world.rebook(payment)
    assert world.reversed == []
    assert (result["reversedEntryId"], result["stornoEntryId"]) == (reversed_entry, None)
    assert result["booking"]["journalEntryId"] == (await world.row(payment))["journal_entry_id"]

  async def test_answers_needs_review_when_the_new_booking_is_refused_with_the_payment_released(self, world: World) -> None:
    payment = await world.booked()
    entry = (await world.row(payment))["journal_entry_id"]
    world.settle_answer = {"ok": False, "code": "INVOICE_PAID_NO_FISCAL_PERIOD", "details": {}}
    result = await world.rebook(payment)
    assert (result["ok"], result["booking"]) == (True, {"ok": False, "outcome": "needs_review", "reason": "INVOICE_PAID_NO_FISCAL_PERIOD"})
    assert_matches(await world.row(payment), {"status": "needs_review", "journal_entry_id": None, "rebooked_entry_ids": [entry]})

  async def test_changes_nothing_when_the_books_refuse_the_storno_and_hands_the_error_on(self, world: World) -> None:
    payment = await world.booked()
    before = await world.row(payment)
    world.reverse_error = TargetPeriodLockedError("2026-09-27", None)
    with pytest.raises(TargetPeriodLockedError):
      await world.rebook(payment)
    assert world.settled == []
    assert_matches(await world.row(payment), {"status": "booked", "journal_entry_id": before["journal_entry_id"], "booking_lease_until": None})
    assert await world.payment_rows() == [before["invoice_payment_id"]]

  async def test_undoes_the_storno_and_frees_the_lease_when_the_release_fails_so_the_next_click_finishes_it(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Accounted kept the storno its own transaction had committed; here the steps are one transaction."""

    async def fail(*_: Any) -> Any:
      raise CollectionsRebookError("stop here")

    payment = await world.booked()
    entry = (await world.row(payment))["journal_entry_id"]
    with monkeypatch.context() as patched:
      patched.setattr(collections_rebook, "collections_rebook_release", fail)
      with pytest.raises(CollectionsRebookError):
        await world.rebook(payment)
    assert_matches(await world.row(payment), {"status": "booked", "journal_entry_id": entry, "booking_lease_until": None})
    [voucher] = await read_rows(world.session, "SELECT status FROM journal_entries WHERE company_id = :c", c=world.company)
    assert voucher["status"] == "posted"
    result = await world.rebook(payment)
    assert (result["ok"], result["reversedEntryId"], result["booking"]["ok"]) == (True, entry, True)

  async def test_refuses_outside_its_case(self, world: World) -> None:
    payment = await world.booked()
    [settlement] = await read_rows(
      world.session,
      """INSERT INTO collection_settlements (company_id, connection_id, provider_settlement_ref, payment_date, amount, currency, provider_status_ok)
         VALUES (:c, CAST(:conn AS uuid), 'stl-1', '2026-10-05', 875, 'SEK', true) RETURNING id""",
      c=world.company,
      conn=world.connection,
    )
    await world.set("collection_collected_payments", payment, settlement_id=UUID(settlement["id"]))
    assert await world.rebook(payment) == {"ok": False, "outcome": "settled"}
    assert await world.rebook(UNKNOWN) == {"ok": False, "outcome": "not_found"}

    await world.set("collection_collected_payments", payment, settlement_id=None, booking_lease_until=NOW + timedelta(minutes=1))
    assert await world.rebook(payment) == {"ok": False, "outcome": "busy"}

    cancelled = await world.collected(
      provider_payment_ref="pay-2",
      status="booked",
      journal_entry_id=await world.voucher("cancelled"),
      invoice_payment_id=(await world.row(payment))["invoice_payment_id"],
      booked_at=NOW,
      # A lease that ran out is free to claim.
      booking_lease_until=NOW - timedelta(seconds=1),
    )
    assert await world.rebook(cancelled) == {"ok": False, "outcome": "voucher_not_posted"}
    assert (await world.row(cancelled))["booking_lease_until"] is None

    assert await world.rebook(await world.collected(provider_payment_ref="pay-3")) == {"ok": False, "outcome": "not_booked"}
    assert world.reversed == world.settled == []

  @pytest.mark.parametrize("recovered", [False, True])
  async def test_answers_busy_when_another_rebook_wins_between_the_read_and_the_claim(
    self, world: World, monkeypatch: pytest.MonkeyPatch, recovered: bool
  ) -> None:
    payment = await (world.recovered_payment() if recovered else world.booked())
    entry = (await world.row(payment))["journal_entry_id"]
    load = collections_rebook.load_collected_payment
    won: list[dict[str, Any]] = []

    async def overtaken(*args: Any) -> Any:
      row = await load(*args)
      monkeypatch.setattr(collections_rebook, "load_collected_payment", load)
      won.append(await world.rebook(payment))
      return row

    monkeypatch.setattr(collections_rebook, "load_collected_payment", overtaken)
    assert await world.rebook(payment) == {"ok": False, "outcome": "busy"}
    [winner] = won
    assert (winner["ok"], winner["booking"]["ok"]) == (True, True)
    assert [reversed_entry for _, reversed_entry, _ in world.reversed] == [entry]
    assert_matches(
      await world.row(payment),
      {"status": "booked", "journal_entry_id": winner["booking"]["journalEntryId"], "rebooked_entry_ids": [entry], "booking_lease_until": None},
    )

  async def test_reverses_the_c_voucher_through_the_posting_port_with_the_rebook_option_and_a_storno_event(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    requests: list[tuple[str, str, dict[str, Any]]] = []

    async def port(_session: Any, company_id: Any, user_id: Any, **request: Any) -> Any:
      requests.append((str(company_id), str(user_id), request))
      raise RuntimeError("stop here")

    monkeypatch.setattr(posting_port, "reverse_journal_entry", port)
    payment = await world.booked()
    entry = (await world.row(payment))["journal_entry_id"]
    with pytest.raises(RuntimeError, match="stop here"):
      await rebook_collected_payment(world.session, world.company, payment, user_id=world.user, now=NOW)
    [(company_id, user_id, request)] = requests
    assert (company_id, user_id) == (str(world.company), str(world.user))
    assert_matches(request, {"entry_id": entry, "options": {"collectionsRebook": True}, "role": "reversal"})
    assert "reversal_date" not in request
    event = request["event"]()
    assert event["kind"] == "ledger.storno"
    assert event["subject"] == {"type": "journal_entry", "id": entry}


class TestRebookARecoveredLoss:
  async def test_stornos_the_recovery_voucher_under_the_lease_puts_the_payment_back_to_pending_and_recovers_again(self, world: World) -> None:
    payment = await world.recovered_payment()
    before = await world.row(payment)
    result = await world.rebook(payment)
    after = await world.row(payment)
    assert world.reversed == [(str(world.user), before["journal_entry_id"], {"collectionsRebook": True})]
    assert (result["reversedEntryId"], result["stornoEntryId"]) == (before["journal_entry_id"], world.storno)
    assert_matches(
      result["booking"],
      {
        "ok": True,
        "journalEntryId": after["journal_entry_id"],
        "invoicePaymentId": None,
        "writeOffId": after["write_off_id"],
        "alreadyBooked": False,
      },
    )
    assert world.settled == []
    [call] = world.recovered
    assert call["user_id"] == str(world.user)
    assert_matches(call["params"], {"fromCollectedPayment": True, "evidenceDocumentId": after["payment_record_document_id"]})
    assert_matches(after, {"status": "booked", "invoice_payment_id": None, "rebooked_entry_ids": [before["journal_entry_id"]], "booking_lease_until": None})
    assert after["write_off_id"] not in (None, before["write_off_id"])
    assert after["payment_record_document_id"] != before["payment_record_document_id"]

  async def test_releases_nothing_when_the_storno_of_the_recovery_is_not_posted(self, world: World) -> None:
    payment = await world.recovered_payment()
    before = await world.row(payment)
    draft = await world.voucher("cancelled")
    await world.set("journal_entries", before["journal_entry_id"], status="reversed", reversed_by_id=UUID(draft))
    with pytest.raises(CollectionsRebookError, match="posted storno"):
      await world.rebook(payment)
    unchanged = {key: before[key] for key in ("status", "write_off_id", "journal_entry_id")}
    assert_matches(await world.row(payment), {**unchanged, "booking_lease_until": None})
    assert world.recovered == []
