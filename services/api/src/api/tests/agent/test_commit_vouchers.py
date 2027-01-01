"""Approved verifikat, periods, underlag links and SIE imports, booked for real. Ports of
src/lib/pending-operations/__tests__/{voucher-executors,link-documents-copy-executor}.test.ts and the matching parts of executors.test.ts and
account-and-note-executors.test.ts. The engine mocks are the engine; submit_sie_job is a stand-in, as in the TS."""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from api.agent.pending.commit import vouchers
from api.bookkeeping.actor_context import get_actor
from api.common.user_facing import user_facing
from api.sie.import_jobs import SIEJobValidationError, job_database_error
from api.tests.agent.commit_world import KEY, CommitWorld
from api.tests.agent.conftest import Calls, scalars
from api.tests.fixtures.pg import insert_cash_account, insert_fiscal_period

pytestmark = pytest.mark.asyncio

MISSING = "00000000-0000-4000-8000-000000000000"


def line(account: str, debit: Any = 0, credit: Any = 0, **more: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **more}


SUPPLIES = [line("5410", 1000), line("2641", 250), line("1930", 0, 1250)]
OPENING = [line("1930", 500), line("2081", 0, 500)]


def voucher(**more: Any) -> dict[str, Any]:
  return {"entry_date": "2026-06-01", "description": "Kontorsmaterial", "lines": SUPPLIES, **more}


@pytest_asyncio.fixture(autouse=True)
async def _chart(world: CommitWorld) -> None:
  await world.chart("1510", "1930", "2081", "2641", "3001", "5410", "6110")


class TestCreateVoucher:
  async def test_posts_the_staged_lines(self, world: CommitWorld) -> None:
    lines = [line("5410", "1000", dimensions={"6": "P1"}, line_description="Papper"), line("2641", 250), line("1930", 0, 1250)]
    data = await world.done("create_voucher", voucher(fiscal_period_id=str(world.tenant.fiscal_period_id), notes="Kvitto", lines=lines))
    entry = await world.row("journal_entries", data["journal_entry_id"])
    assert (entry["status"], entry["source_type"], entry["description"], entry["notes"]) == ("posted", "manual", "Kontorsmaterial", "Kvitto")
    assert (data["voucher_number"], data["voucher_series"], data["fiscal_period_id"]) == (1, "A", str(world.tenant.fiscal_period_id))
    assert await world.lines(data["journal_entry_id"]) == {"1930": -1250, "2641": 250, "5410": 1000}
    papper = (
      "SELECT account_number FROM journal_entry_lines WHERE dimensions ->> '6' = 'P1' AND line_description = 'Papper' AND journal_entry_id = CAST(:id AS uuid)"
    )
    assert await scalars(world.session, papper, id=data["journal_entry_id"]) == ["5410"]

  async def test_runs_as_the_approver_and_keeps_how_it_was_committed(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    seen, post = [], vouchers.posting_port.post_journal_entry

    async def watched(*args: Any, **kwargs: Any) -> Any:
      seen.append(get_actor())
      return await post(*args, **kwargs)

    monkeypatch.setattr(vouchers.posting_port, "post_journal_entry", watched)
    data = await world.done("create_voucher", voucher(), commit_method="bulk_accept", actor=KEY)
    await world.done("create_voucher", voucher(description="Annat", lines=[line("6110", 10), line("1930", 0, 10)]), actor=None)
    assert [(actor.type, actor.label) if actor else None for actor in seen] == [tuple(KEY.values()), None]
    assert (await world.row("journal_entries", data["journal_entry_id"]))["commit_method"] == "bulk_accept"

  async def test_refuses_a_date_no_year_covers_in_swedish(self, world: CommitWorld) -> None:
    approved = await world.approve("create_voucher", voucher(entry_date="2031-01-01"))
    assert approved.refusal == (400, None, "rejected")
    assert approved.result["error"].startswith("Ingen öppen räkenskapsperiod täcker datumet 2031-01-01.")

  @pytest.mark.parametrize("gone", ["entry_date", "description", "lines"])
  async def test_refuses_missing_fields(self, world: CommitWorld, gone: str) -> None:
    assert (await world.approve("create_voucher", {**voucher(), gone: None})).refusal == (400, None, "rejected")

  async def test_never_trusts_a_staged_source_type(self, world: CommitWorld) -> None:
    data = await world.done("create_voucher", voucher(source_type="bank_transaction"))
    assert (await world.row("journal_entries", data["journal_entry_id"]))["source_type"] == "manual"

  async def test_refuses_unbalanced_lines_in_swedish(self, world: CommitWorld) -> None:
    approved = await world.approve("create_voucher", voucher(lines=[line("5410", 1000), line("1930", 0, "999.5")]))
    assert approved.result["error"] == "Verifikationen balanserar inte: debet 1000 SEK, kredit 999.5 SEK."
    assert (approved.refusal, await world.count("journal_entries")) == ((400, None, "rejected"), 0)

  async def test_says_when_it_was_linked_to_its_open_bank_row(self, world: CommitWorld) -> None:
    row = await world.transaction(-1250, cash_account_id=await insert_cash_account(world.session, world.company, "1930", is_primary=True))
    data = await world.done("create_voucher", voucher())
    assert data["bank_rows_linked"] == 1
    assert str((await world.row("transactions", row))["journal_entry_id"]) == data["journal_entry_id"]


class TestOpeningBalance:
  def staged(self, **more: Any) -> dict[str, Any]:
    return voucher(**{"entry_date": "2026-01-01", "description": "Ingående balans", "lines": OPENING, "is_opening_balance": True, **more})

  async def test_posts_the_years_ib_and_points_the_year_at_it(self, world: CommitWorld) -> None:
    data = await world.done("create_voucher", self.staged())
    assert (await world.row("journal_entries", data["journal_entry_id"]))["source_type"] == "opening_balance"
    period = await world.row("fiscal_periods", world.tenant.fiscal_period_id)
    assert str(period["opening_balance_entry_id"]) == data["journal_entry_id"]

  @pytest.mark.parametrize("pointer", [True, False])
  async def test_refuses_a_second_ib_with_or_without_the_years_pointer(self, world: CommitWorld, pointer: bool) -> None:
    if pointer:
      await world.done("create_voucher", self.staged())
    else:
      await world.voucher(("1930", 500, 0), ("2081", 0, 500), day="2026-01-01", source_type="opening_balance")
    approved = await world.approve("create_voucher", self.staged())
    assert approved.refusal == (409, "OB_PERIOD_ALREADY_HAS_BALANCES", "rejected")
    assert await world.count("journal_entries") == 1

  async def test_fails_closed_when_the_ib_check_cannot_run(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vouchers, "find_existing_opening_balance", Calls(RuntimeError("connection reset")))
    approved = await world.approve("create_voucher", self.staged())
    assert (approved.refusal, await world.count("journal_entries")) == ((500, None, "rejected"), 0)

  async def test_refuses_result_accounts_and_any_other_day(self, world: CommitWorld) -> None:
    approved = await world.approve("create_voucher", self.staged(lines=[line("1930", 500), line("3001", 0, 500)]))
    assert (approved.result["http_status"], "3001" in approved.result["error"]) == (400, True)
    approved = await world.approve("create_voucher", self.staged(entry_date="2026-01-02"))
    assert (approved.result["http_status"], "(2026-01-01)" in approved.result["error"]) == (400, True)
    assert await world.count("journal_entries") == 0


class TestVoucherFromTheInbox:
  async def test_books_links_the_item_and_attaches_the_document(self, world: CommitWorld) -> None:
    document = await world.document()
    item = await world.inbox_item(document_id=document)
    data = await world.done("create_voucher", voucher(inbox_item_id=item, document_id=document))
    assert (data["inbox_item_id"], data["inbox_linked"]) == (item, True)
    assert str((await world.row("invoice_inbox_items", item))["created_journal_entry_id"]) == data["journal_entry_id"]
    assert str((await world.row("document_attachments", document))["journal_entry_id"]) == data["journal_entry_id"]

  async def test_the_receipt_the_invoice_came_with_follows_onto_the_verifikat(self, world: CommitWorld) -> None:
    reading = {"supplier": {"name": "X Corp."}, "invoice": {"invoiceNumber": "J-3", "invoiceDate": "2026-06-01", "currency": "SEK"}, "totals": {"total": 1250}}
    halves = {}
    for kind in ("supplier_invoice", "receipt"):
      document = await world.document()
      halves[kind] = (await world.inbox_item(document_id=document, resend_email_id="mail-x", extracted_data={**reading, "documentKind": kind}), document)
    (invoice, document), (receipt, receipt_document) = halves["supplier_invoice"], halves["receipt"]
    entry = (await world.done("create_voucher", voucher(inbox_item_id=invoice, document_id=document)))["journal_entry_id"]
    assert str((await world.row("invoice_inbox_items", receipt))["created_journal_entry_id"]) == entry
    assert str((await world.row("document_attachments", receipt_document))["journal_entry_id"]) == entry
    # Its other half is booked now: no second verifikat on the receipt.
    assert (await world.approve("create_voucher", voucher(inbox_item_id=receipt))).refusal[0] == 409
    assert await world.count("journal_entries") == 1

  async def test_without_a_document_links_the_item_only(self, world: CommitWorld) -> None:
    item = await world.inbox_item()
    data = await world.done("create_voucher", voucher(inbox_item_id=item))
    assert str((await world.row("invoice_inbox_items", item))["created_journal_entry_id"]) == data["journal_entry_id"]

  async def test_a_document_that_cannot_be_attached_leaves_the_verifikat_posted(self, world: CommitWorld) -> None:
    held = await world.document(await world.voucher(("1930", 100, 0), ("3001", 0, 100)))
    data = await world.done("create_voucher", voucher(inbox_item_id=await world.inbox_item(), document_id=held))
    assert (await world.row("journal_entries", data["journal_entry_id"]))["status"] == "posted"
    assert str((await world.row("document_attachments", held))["journal_entry_id"]) != data["journal_entry_id"]

  async def test_refuses_an_item_that_is_booked_already(self, world: CommitWorld) -> None:
    item = await world.inbox_item()
    entry = (await world.done("create_voucher", voucher(inbox_item_id=item)))["journal_entry_id"]
    approved = await world.approve("create_voucher", voucher(inbox_item_id=item))
    assert approved.refusal == (409, "INBOX_ITEM_ALREADY_BOOKED", "rejected")
    assert (approved.data, await world.count("journal_entries")) == ({"journal_entry_id": entry}, 1)

  async def test_replaces_a_pointer_at_a_reversed_verifikat(self, world: CommitWorld) -> None:
    item = await world.inbox_item()
    entry = (await world.done("create_voucher", voucher(inbox_item_id=item)))["journal_entry_id"]
    await world.done("reverse_entry", {"entry_id": entry})
    again = await world.done("create_voucher", voucher(inbox_item_id=item))
    assert str((await world.row("invoice_inbox_items", item))["created_journal_entry_id"]) == again["journal_entry_id"]

  async def test_the_second_claim_loses_and_its_verifikat_is_reversed(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    document = await world.document()
    item = await world.inbox_item(document_id=document)
    first = (await world.done("create_voucher", voucher(inbox_item_id=item)))["journal_entry_id"]
    # Both approvals read the item before either had posted.
    monkeypatch.setattr(vouchers, "read_inbox_item_booking_state", Calls({"state": "open", "replaces": None, "extracted_data": None}))
    monkeypatch.setattr(vouchers, "run_voucher_warnings_guard", Calls({"ok": True, "acknowledged": []}))
    approved = await world.approve("create_voucher", voucher(inbox_item_id=item, document_id=document))
    assert approved.refusal == (409, "partial_commit", "failed_partial")
    lost = approved.data["posted_ids"]["journal_entry_id"]
    assert (await world.row("journal_entries", lost))["status"] == "reversed"
    assert await world.count("journal_entries", "source_type = 'storno'") == 1
    assert str((await world.row("invoice_inbox_items", item))["created_journal_entry_id"]) == first
    assert (await world.row("document_attachments", document))["journal_entry_id"] is None

  async def test_refuses_a_foreign_underlag_at_its_face_amount_in_kronor(self, world: CommitWorld) -> None:
    extracted = {"invoice": {"currency": "EUR"}, "totals": {"subtotal": 1000, "vatAmount": 250, "total": 1250}}
    approved = await world.approve("create_voucher", voucher(inbox_item_id=await world.inbox_item(extracted_data=extracted)))
    assert approved.refusal == (400, "INBOX_BOOK_DIRECT_FX_FACE_AMOUNT", "rejected")
    assert (approved.data, await world.count("journal_entries")) == ({"currency": "EUR"}, 0)

  async def test_refuses_an_item_whose_other_half_is_booked(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    pair = {"code": "INBOX_ITEM_PAIR_ALREADY_BOOKED", "message_sv": "Kvittot är redan bokfört som A1.", "details": {"journal_entry_id": MISSING}}
    monkeypatch.setattr(vouchers, "refuse_when_pair_booked", Calls(pair))
    approved = await world.approve("create_voucher", voucher(inbox_item_id=await world.inbox_item()))
    assert (approved.refusal, approved.result["error"]) == ((409, pair["code"], "rejected"), pair["message_sv"])
    assert (approved.data, await world.count("journal_entries")) == (pair["details"], 0)


class TestBookingTimeWarnings:
  """The same voucher twice: the second is a possible duplicate."""

  @pytest_asyncio.fixture(autouse=True)
  async def booked(self, world: CommitWorld) -> None:
    await world.done("create_voucher", voucher())

  async def test_the_app_keeps_it_pending_and_names_the_warnings(self, world: CommitWorld) -> None:
    approved = await world.approve("create_voucher", voucher(), keep_fixable_refusals=True)
    assert approved.refusal == (409, "VOUCHER_NEEDS_CONFIRMATION", "pending")
    assert [warning["code"] for warning in approved.data["warnings"]] == ["POSSIBLE_DUPLICATE_VOUCHER"]
    assert await world.count("journal_entries") == 1

  async def test_every_other_door_closes_it(self, world: CommitWorld) -> None:
    assert (await world.approve("create_voucher", voucher())).refusal == (409, "VOUCHER_NEEDS_CONFIRMATION", "rejected")

  async def test_a_refusal_not_on_the_list_closes_it_in_the_app_too(self, world: CommitWorld) -> None:
    approved = await world.approve("create_voucher", voucher(entry_date="2031-01-01"), keep_fixable_refusals=True)
    assert approved.row["status"] == "rejected"

  @pytest.mark.parametrize("at", ["staging", "approval"])
  async def test_the_confirmed_codes_let_the_booking_through(self, world: CommitWorld, at: str) -> None:
    codes = ["POSSIBLE_DUPLICATE_VOUCHER"]
    if at == "staging":
      await world.done("create_voucher", voucher(acknowledged_warnings=codes))
    else:
      await world.done("create_voucher", voucher(), acknowledged_warnings=codes)
    assert await world.count("journal_entries") == 2


class TestCorrectEntry:
  CORRECTED = [line("6110", 1000), line("2641", 250), line("1930", 0, 1250)]
  WITHOUT_VAT = [line("5410", 1250), line("1930", 0, 1250)]

  async def original(self, world: CommitWorld, day: str = "2026-06-01", **more: Any) -> str:
    return await world.voucher(("5410", 1000, 0), ("2641", 250, 0), ("1930", 0, 1250), day=day, **more)

  async def test_posts_the_storno_and_the_correction(self, world: CommitWorld) -> None:
    entry = await self.original(world)
    data = await world.done("correct_entry", {"entry_id": entry, "lines": self.CORRECTED, "description": "Rättat konto"})
    assert (data["original_entry_id"], data["storno_voucher_number"], data["corrected_voucher_number"]) == (entry, 2, 3)
    assert "moved_to_first_open_period" not in data
    assert await world.lines(data["storno_entry_id"]) == {"1930": 1250, "2641": -250, "5410": -1000}
    assert await world.lines(data["corrected_entry_id"]) == {"1930": -1250, "2641": 250, "6110": 1000}
    assert (await world.row("journal_entries", data["corrected_entry_id"]))["description"] == "Rättat konto"
    assert (await world.row("journal_entries", entry))["status"] == "reversed"

  async def test_swapped_sides_need_the_staged_confirmation(self, world: CommitWorld) -> None:
    entry = await self.original(world)
    swapped = [line("5410", 0, 1000), line("2641", 0, 250), line("1930", 1250)]
    approved = await world.approve("correct_entry", {"entry_id": entry, "lines": swapped})
    assert (approved.row["status"], (await world.row("journal_entries", entry))["status"]) == ("rejected", "posted")
    data = await world.done("correct_entry", {"entry_id": entry, "lines": swapped, "sides_swapped": True})
    assert (await world.lines(data["corrected_entry_id"]))["1930"] == 1250

  async def test_refuses_a_missing_or_unposted_original_and_missing_fields(self, world: CommitWorld) -> None:
    lines = self.CORRECTED
    assert (await world.approve("correct_entry", {"entry_id": MISSING, "lines": lines})).refusal == (404, None, "rejected")
    entry = await self.original(world)
    await world.done("reverse_entry", {"entry_id": entry})
    approved = await world.approve("correct_entry", {"entry_id": entry, "lines": lines})
    assert (approved.refusal, "Aktuell status: reversed" in approved.result["error"]) == ((409, None, "rejected"), True)
    for params in ({"lines": lines}, {"entry_id": entry, "lines": lines[:1]}):
      assert (await world.approve("correct_entry", params)).refusal == (400, None, "rejected")

  @pytest_asyncio.fixture
  async def locked_year(self, world: CommitWorld) -> str:
    """A posted verifikat of 2026, the year then locked and 2027 open."""
    entry = await self.original(world)
    seeded = world.tenant
    await insert_fiscal_period(world.session, seeded.user_id, seeded.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")
    await world.lock()
    return entry

  async def test_refuses_a_pair_that_moved_since_the_staging_and_changes_vat(self, world: CommitWorld, locked_year: str) -> None:
    preview = {"correction": {"description": "Rättelse", "line_count": 2}}
    approved = await world.approve("correct_entry", {"entry_id": locked_year, "lines": self.WITHOUT_VAT}, row={"preview_data": preview})
    assert approved.refusal == (409, "CORRECTION_MOVED_SINCE_STAGED", "rejected")
    assert approved.data["entry_date"] > "2026-12-31"
    assert Decimal(str(approved.data["vat_warning"]["details"]["vat_account_change"]["2641"])) == -250
    assert await world.count("journal_entries") == 1

  async def test_books_a_moved_pair_that_changes_no_vat_and_says_where_it_landed(self, world: CommitWorld, locked_year: str) -> None:
    data = await world.done("correct_entry", {"entry_id": locked_year, "lines": self.CORRECTED})
    assert (data["moved_to_first_open_period"], data["entry_date"] > "2026-12-31") == (True, True)
    assert f"bokfördes {data['entry_date']} i första öppna period" in data["note_sv"]
    assert str((await world.row("journal_entries", data["corrected_entry_id"]))["entry_date"]) == data["entry_date"]

  async def test_books_a_pair_staged_as_moved(self, world: CommitWorld, locked_year: str) -> None:
    preview = {"correction": {"entry_date": "2027-01-01"}}
    data = await world.done("correct_entry", {"entry_id": locked_year, "lines": self.WITHOUT_VAT}, row={"preview_data": preview})
    assert await world.lines(data["corrected_entry_id"]) == {"1930": -1250, "5410": 1250}

  async def test_a_refusal_from_the_engine_writes_nothing(self, world: CommitWorld) -> None:
    entry = await self.original(world)
    approved = await world.approve("correct_entry", {"entry_id": entry, "lines": [line("9999", 100), line("1930", 0, 100)]})
    assert approved.row["status"] in ("rejected", "pending")
    assert await world.count("journal_entries") == 1


class TestReverseEntry:
  async def test_posts_the_storno_in_the_originals_period(self, world: CommitWorld) -> None:
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    data = await world.done("reverse_entry", {"entry_id": entry})
    assert (data["original_entry_id"], data["reversal_voucher_number"], data["reversal_voucher_series"]) == (entry, 2, "A")
    assert data["fiscal_period_id"] == str(world.tenant.fiscal_period_id)
    assert await world.lines(data["reversal_entry_id"]) == {"1930": 100, "5410": -100}

  async def test_on_the_staged_date(self, world: CommitWorld) -> None:
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    data = await world.done("reverse_entry", {"entry_id": entry, "reversal_date": "2026-07-15"})
    assert str((await world.row("journal_entries", data["reversal_entry_id"]))["entry_date"]) == "2026-07-15"

  async def test_refuses_a_missing_id_an_unknown_and_an_already_reversed_original(self, world: CommitWorld) -> None:
    assert (await world.approve("reverse_entry")).refusal == (400, None, "rejected")
    assert (await world.approve("reverse_entry", {"entry_id": MISSING})).refusal == (404, None, "rejected")
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    await world.done("reverse_entry", {"entry_id": entry})
    assert (await world.approve("reverse_entry", {"entry_id": entry})).refusal == (409, None, "rejected")
    assert await world.count("journal_entries") == 2

  @pytest.mark.parametrize("lock", ["year", "company"])
  async def test_refuses_a_locked_year_and_a_date_behind_the_company_lock(self, world: CommitWorld, lock: str) -> None:
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    if lock == "year":
      await world.lock()
    else:
      await world.settings(bookkeeping_locked_through=date(2026, 6, 30))
    assert (await world.approve("reverse_entry", {"entry_id": entry})).refusal == (409, None, "rejected")
    assert await world.count("journal_entries") == 1

  async def test_a_storno_in_another_period_is_an_error(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    monkeypatch.setattr(vouchers.posting_port, "reverse_journal_entry", Calls({"id": MISSING, "fiscal_period_id": MISSING}))
    approved = await world.approve("reverse_entry", {"entry_id": entry})
    assert (approved.refusal, "BFL invariant" in approved.result["error"]) == ((500, None, "rejected"), True)


class TestPeriods:
  async def test_locks_and_unlocks_a_year(self, world: CommitWorld) -> None:
    period = {"fiscal_period_id": str(world.tenant.fiscal_period_id)}
    locked = await world.done("lock_period", period)
    assert (locked["period_id"], locked["locked_at"] is None) == (period["fiscal_period_id"], False)
    data = await world.done("unlock_period", period)
    assert data["locked_at"] is None
    assert (await world.row("fiscal_periods", world.tenant.fiscal_period_id))["locked_at"] is None
    assert (await world.approve("unlock_period", period)).refusal == (409, "PERIOD_UNLOCK_NOT_LOCKED", "rejected")

  async def test_a_missing_year_is_refused(self, world: CommitWorld) -> None:
    assert (await world.approve("unlock_period")).refusal == (400, "VALIDATION_ERROR", "rejected")
    for operation_type in ("lock_period", "close_period", "run_year_end", "set_opening_balances", "run_currency_revaluation"):
      assert (await world.approve(operation_type)).refusal == (400, None, "rejected")

  async def test_a_year_an_sie_import_holds_answers_its_own_code(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    error = RuntimeError("En SIE-import pågår i räkenskapsåret.")
    error.code = "SIE_IMPORT_PERIOD_BUSY"  # type: ignore[attr-defined]
    monkeypatch.setattr(vouchers, "lock_period", Calls(error))
    approved = await world.approve("lock_period", {"fiscal_period_id": str(world.tenant.fiscal_period_id)})
    assert approved.result["code"] != "UNKNOWN_ERROR"

  async def test_opening_balances_are_set_once_per_year(self, world: CommitWorld) -> None:
    seeded = world.tenant
    next_id = await insert_fiscal_period(
      world.session, seeded.user_id, seeded.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027"
    )
    await world.voucher(("1930", 500, 0), ("2081", 0, 500), day="2027-01-01", fiscal_period_id=str(next_id), source_type="opening_balance")
    params = {"closed_period_id": str(seeded.fiscal_period_id), "next_period_id": str(next_id)}
    approved = await world.approve("set_opening_balances", params)
    assert approved.refusal == (409, "OB_PERIOD_ALREADY_HAS_BALANCES", "rejected")
    assert await world.count("journal_entries") == 1

  async def test_nothing_to_revalue_is_a_commit_that_says_so(self, world: CommitWorld) -> None:
    data = await world.done("run_currency_revaluation", {"fiscal_period_id": str(world.tenant.fiscal_period_id), "closing_date": "2026-12-31"})
    assert data == {"entry_id": None, "items_revalued": 0, "message": "No foreign-currency items to revalue"}


class TestVoucherGap:
  def staged(self, world: CommitWorld, explanation: str = "Numret hoppades över.") -> dict[str, Any]:
    gap = {"voucher_series": "A", "gap_start": 2, "gap_end": 2, "explanation": explanation}
    return {"fiscal_period_id": str(world.tenant.fiscal_period_id), **gap}

  async def test_is_explained_once(self, world: CommitWorld) -> None:
    data = await world.done("explain_voucher_gap", self.staged(world))
    assert (await world.row("voucher_gap_explanations", data["explanation_id"]))["explanation"] == "Numret hoppades över."
    assert (await world.approve("explain_voucher_gap", self.staged(world))).refusal == (409, "VOUCHER_GAP_ALREADY_EXPLAINED", "rejected")

  async def test_refuses_an_explanation_that_is_too_long(self, world: CommitWorld) -> None:
    approved = await world.approve("explain_voucher_gap", self.staged(world, "x" * 501))
    assert (approved.result["http_status"], approved.row["status"], await world.count("voucher_gap_explanations")) == (400, "rejected", 0)


class TestLinkDocument:
  async def entry(self, world: CommitWorld, amount: int = 100) -> str:
    return await world.voucher(("5410", amount, 0), ("1930", 0, amount))

  async def test_puts_the_document_on_the_verifikat_and_stamps_its_inbox_item(self, world: CommitWorld) -> None:
    document, entry = await world.document(), await self.entry(world)
    item = await world.inbox_item(document_id=document)
    data = await world.done("link_document_to_voucher", {"document_id": document, "journal_entry_id": entry})
    assert (data["document_id"], data["journal_entry_id"], "copy_of_document_id" in data) == (document, entry, False)
    assert str((await world.row("document_attachments", document))["journal_entry_id"]) == entry
    assert str((await world.row("invoice_inbox_items", item))["created_journal_entry_id"]) == entry

  async def test_as_a_copy_the_document_itself_stays(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    document = await world.document(await self.entry(world))
    entry = await self.entry(world, 200)
    monkeypatch.setattr(vouchers, "link_document_copy_to_voucher", Calls(None))
    copied = Calls(type("Copied", (), {"document": {"id": MISSING, "file_name": "a.pdf", "journal_entry_id": entry}})())
    monkeypatch.setattr(vouchers, "link_document_copy_to_voucher", copied)
    data = await world.done("link_document_to_voucher", {"document_id": document, "journal_entry_id": entry, "copy": True})
    assert (data["document_id"], data["copy_of_document_id"], data["journal_entry_id"]) == (MISSING, document, entry)
    batch = await world.done("link_documents_to_vouchers", {"links": [{"document_id": document, "journal_entry_id": entry, "copy": True}]})
    assert batch["linked"] == [{"document_id": MISSING, "journal_entry_id": entry, "copy_of_document_id": document}]

  async def test_refuses_a_held_document_an_unknown_one_and_a_line_of_another_verifikat(self, world: CommitWorld) -> None:
    entry = await self.entry(world)
    held = await world.document(await self.entry(world, 200))
    approved = await world.approve("link_document_to_voucher", {"document_id": held, "journal_entry_id": entry})
    assert (approved.result["status"], approved.refusal) == ("rejected", (409, "DOC_LINK_ALREADY_LINKED", "rejected"))
    approved = await world.approve("link_document_to_voucher", {"document_id": MISSING, "journal_entry_id": entry})
    assert (approved.refusal[0], approved.result["error"]) == (404, "Bilagan hittades inte.")
    params = {"document_id": await world.document(), "journal_entry_id": entry, "journal_entry_line_id": MISSING}
    approved = await world.approve("link_document_to_voucher", params)
    assert (approved.refusal[0], approved.result["error"]) == (404, "Raden finns inte på verifikationen.")

  async def test_refuses_a_verifikat_in_a_locked_year(self, world: CommitWorld) -> None:
    document, entry = await world.document(), await self.entry(world)
    await world.lock()
    approved = await world.approve("link_document_to_voucher", {"document_id": document, "journal_entry_id": entry})
    assert approved.refusal == (409, "PERIOD_LOCKED", "rejected")
    assert (await world.row("document_attachments", document))["journal_entry_id"] is None

  async def test_the_triggers_own_refusal_is_answered_in_swedish(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """A race or a line-level link the precheck let through: the database refuses it, and the operation can still be recorded."""

    async def race(*_args: Any, **_kwargs: Any) -> Any:
      await world.execute("DO $$ BEGIN RAISE EXCEPTION 'Cannot modify document: BFL_DOCUMENT_IMMUTABILITY'; END $$")

    monkeypatch.setattr(vouchers, "link_document_to_voucher", race)
    approved = await world.approve("link_document_to_voucher", {"document_id": MISSING, "journal_entry_id": MISSING})
    assert approved.refusal[0] in (409, 500)
    assert approved.row["status"] == "rejected"

  async def test_a_batch_links_what_it_can(self, world: CommitWorld) -> None:
    entry, document = await self.entry(world), await world.document()
    held = await world.document(await self.entry(world, 200))
    links = [{"document_id": d, "journal_entry_id": entry} for d in (document, MISSING, held)] + [{"document_id": document}]
    data = await world.done("link_documents_to_vouchers", {"links": links})
    assert (data["linked_count"], data["skipped_count"]) == (1, 3)
    assert data["linked"] == [{"document_id": document, "journal_entry_id": entry}]
    assert [skip["document_id"] for skip in data["skipped"]] == [MISSING, held, document]
    assert data["skipped"][0]["reason"] == "Bilagan hittades inte."
    assert data["skipped"][2] == {"document_id": document, "journal_entry_id": "(saknas)", "reason": "Raden saknar dokument-id eller verifikations-id."}

  async def test_a_batch_that_linked_nothing_is_a_failure(self, world: CommitWorld) -> None:
    approved = await world.approve("link_documents_to_vouchers", {"links": [{"document_id": MISSING, "journal_entry_id": await self.entry(world)}]})
    assert approved.refusal == (409, None, "rejected")
    assert approved.result["error"] == "Inga bilagor kunde länkas (1 hoppades över). Första orsak: Bilagan hittades inte."
    for params in ({}, {"links": []}):
      assert (await world.approve("link_documents_to_vouchers", params)).refusal == (400, None, "rejected")


class TestVoucherNote:
  async def test_sets_and_clears_the_note(self, world: CommitWorld) -> None:
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    data = await world.done("set_voucher_note", {"journal_entry_id": entry, "notes": "Se avtal"})
    assert (data["voucher_number"], (await world.row("journal_entries", entry))["notes"]) == (1, "Se avtal")
    await world.done("set_voucher_note", {"journal_entry_id": entry, "notes": None})
    assert (await world.row("journal_entries", entry))["notes"] is None

  async def test_refuses_an_unknown_verifikat_an_oversized_note_and_a_locked_year(self, world: CommitWorld) -> None:
    assert (await world.approve("set_voucher_note", {"journal_entry_id": MISSING, "notes": "x"})).refusal[0] == 404
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    assert (await world.approve("set_voucher_note", {"journal_entry_id": entry, "notes": "x" * 5001})).refusal[0] == 400
    await world.lock()
    approved = await world.approve("set_voucher_note", {"journal_entry_id": entry, "notes": "x"})
    assert approved.row["status"] == "rejected"
    assert "kan inte skapas" not in approved.result["error"]
    assert (await world.row("journal_entries", entry))["notes"] is None


class TestImportSie:
  JOB = {"id": "imp-1", "fiscal_period_id": "fp-1", "job_state": "queued"}

  @pytest.fixture
  def submit(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    submit = Calls(self.JOB)
    monkeypatch.setattr(vouchers, "submit_sie_job", submit)
    return submit

  def staged(self, **more: Any) -> dict[str, Any]:
    return {"file_content": "#FLAGGA 0\n", "filename": "test.sie", "mappings": [], **more}

  async def options(self, world: CommitWorld, submit: Calls, **more: Any) -> dict[str, Any]:
    await world.done("import_sie", self.staged(**more))
    return submit.seen[-1][0][5]

  async def test_submits_the_job_as_the_approver(self, world: CommitWorld, submit: Calls) -> None:
    data = await world.done("import_sie", self.staged())
    assert data == {
      "import_id": "imp-1",
      "operation_id": "imp-1",
      "state": "queued",
      "accepted": True,
      "status_tool": "gnubok_sie_import_status",
      "fiscal_period_id": "fp-1",
    }
    _, company, user, content, mappings, _, _, kind, source = submit.seen[0][0]
    assert (company, user, content, mappings, kind) == (world.company, world.tenant.user_id, "#FLAGGA 0\n", [], "sie_file")
    assert (source["source"], source["via"], source["fetchedBy"]["user_id"]) == ("sie", "mcp", str(world.tenant.user_id))

  async def test_absent_flags_take_the_jobs_defaults_and_stated_ones_are_kept(self, world: CommitWorld, submit: Calls) -> None:
    flags = ("createFiscalPeriod", "importOpeningBalances", "importTransactions")
    absent = await self.options(world, submit)
    assert [absent[flag] for flag in flags] == [True, True, True]
    stated = await self.options(world, submit, create_fiscal_period=False, import_opening_balances=False, import_transactions=True, update_account_names=False)
    assert [stated[flag] for flag in flags] == [False, False, True]
    assert stated["updateAccountNames"] is False

  async def test_only_a_literal_true_opts_in(self, world: CommitWorld, submit: Calls) -> None:
    for given in (True, "true", None):
      options = await self.options(world, submit, only_used_accounts=given, confirm_org_number_mismatch=given)
      assert (options.get("onlyUsedAccounts"), options["confirmOrgNumberMismatch"]) == ((True, True) if given is True else (None, False))

  async def test_refuses_flags_that_are_no_booleans_and_missing_params(self, world: CommitWorld, submit: Calls) -> None:
    for params in (self.staged(import_transactions="yes"), {"filename": "x"}):
      assert (await world.approve("import_sie", params)).refusal == (400, None, "rejected")
    assert submit.seen == []

  async def test_an_append_carries_its_choices_and_an_ordinary_import_does_not(self, world: CommitWorld, submit: Calls) -> None:
    given = {"include_possible_duplicates": True, "voucher_series": "B", "series_map": {"A": "C"}}
    appended = await self.options(world, submit, on_existing_year="append", **given)
    assert (appended["onExistingPeriod"], appended["includePossibleDuplicates"]) == ("append", True)
    assert (appended["voucherSeries"], appended["seriesMap"]) == ("B", {"A": "C"})
    assert not {"onExistingPeriod", "includePossibleDuplicates", "seriesMap"} & set(await self.options(world, submit, **given))

  async def test_a_refused_job_answers_its_code_the_sentence_and_the_way_out(self, world: CommitWorld, submit: Calls) -> None:
    sentence = "Räkenskapsåret 2026-01-01 till 2026-12-31 har redan en bokförd ingående balans (verifikation A1, 2026-01-01)."
    submit.result = job_database_error(f"SIE_IMPORT_PERIOD_HAS_OPENING_BALANCE: {sentence}", "55000")
    approved = await world.approve("import_sie", self.staged())
    assert (approved.refusal, approved.result["error"]) == ((409, "SIE_IMPORT_PERIOD_HAS_OPENING_BALANCE", "rejected"), sentence)
    remediation = approved.data["remediation"]
    assert (remediation["tool"], remediation["args"]) == ("gnubok_import_sie", {"import_opening_balances": False})

    submit.result = job_database_error("Existing SIE import requires reviewed replacement or reconciliation", "55000")
    approved = await world.approve("import_sie", self.staged())
    assert (approved.result["status"], approved.result["code"]) == ("rejected", "SIE_IMPORT_PERIOD_ALREADY_IMPORTED")
    assert approved.result["error"].startswith("Räkenskapsåret har redan importerats")
    assert approved.data["remediation"]["tool"] == "gnubok_sie_import_status"

    sentence = "1 av filens verifikationer har samma nummer som bokförda verifikationer men annat innehåll: A2."
    submit.result = user_facing(SIEJobValidationError(sentence, "SIE_IMPORT_APPEND_CONFLICT", {"conflicts": []}), "SIE_IMPORT_APPEND_CONFLICT")
    approved = await world.approve("import_sie", self.staged(on_existing_year="append"))
    assert (approved.refusal, approved.result["error"]) == ((409, "SIE_IMPORT_APPEND_CONFLICT", "rejected"), sentence)

  async def test_another_import_not_finished_keeps_it_for_the_app_only(self, world: CommitWorld, submit: Calls) -> None:
    submit.result = job_database_error("SIE import is unfinished: resume or undo it", "55000")
    approved = await world.approve("import_sie", self.staged(), keep_fixable_refusals=True)
    assert approved.refusal == (409, "SIE_IMPORT_UNFINISHED", "pending")
    assert approved.result["error"].startswith("En annan SIE-import för företaget är inte klar än.")
    assert approved.data["remediation"]["tool"] == "gnubok_sie_import_status"
    assert (await world.approve("import_sie", self.staged())).refusal == (409, "SIE_IMPORT_UNFINISHED", "rejected")

  async def test_any_other_failure_consumes_it(self, world: CommitWorld, submit: Calls) -> None:
    submit.result = SIEJobValidationError("Filen saknar verifikat.")
    approved = await world.approve("import_sie", self.staged())
    assert (approved.row["status"], approved.result["error"]) == ("rejected", "Filen saknar verifikat.")
