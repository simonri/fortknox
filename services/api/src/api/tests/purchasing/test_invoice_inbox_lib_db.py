"""Ports of the invoice inbox's lib tests that read and write rows (purchasing.api.03): sweep.test.ts at f55bc8614 (9 cases),
inbox-provisioning.test.ts (7) and duplicate-kind-hint.test.ts (9).

The TS fed a queued Supabase mock and asserted the payloads and filters it saw. Here the rows are real and each case
asserts what they hold afterwards. A queued `{ error }` is the database refusing (a BEFORE trigger, a failed cast or a
renamed column for a SELECT); the race cases ("a worker finished between the scan and the flip", "a concurrent
booking wins") change the row between the read and the guarded write. What the TS mocked outright stays faked:
route-from-arkiv in the sweep's requeue-failure case, and the processing-history append of the duplicate branch,
whose payload is the assertion.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.audit.processing_history import AppendEventInput
from api.models.user import User
from api.settings import settings
from api.supplier_invoices import inbox_sweep, provider_retry, route_from_arkiv, upload_and_extract
from api.supplier_invoices.extract_invoice_fields import empty_result
from api.supplier_invoices.inbox_provisioning import (
  InboxRenameRefused,
  compose_inbox_address,
  get_active_inbox,
  inbox_receives_mail,
  list_previous_inboxes,
  rename_company_inbox,
  rotate_company_inbox,
)
from api.supplier_invoices.inbox_sweep import PROCESSING_STUCK_MS, run_inbox_sweep
from api.tests.banking.conftest import insert_document, insert_inbox_item, insert_transaction, refuse, replica
from api.tests.fixtures.pg import as_user
from api.tests.purchasing.conftest import set_role
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NO_REREAD = {"attempted": 0, "read": 0, "unavailable": 0}
STALE = timedelta(milliseconds=PROCESSING_STUCK_MS + 60_000)


async def row_of(session: AsyncSession, table: str, row_id: Any) -> dict[str, Any]:
  return dict((await session.execute(text(f"SELECT * FROM {table} WHERE id = CAST(:id AS uuid)"), {"id": str(row_id)})).mappings().one())


async def processing(session: AsyncSession, company: UUID, user: User, *, age: timedelta = STALE, **columns: Any) -> UUID:
  return await insert_inbox_item(session, company, user.id, status="processing", created_at=datetime.now(UTC) - age, **columns)


async def agreement_item(session: AsyncSession, company: UUID, user: User) -> UUID:
  """A queue row whose document Arkiv typed as an agreement: the catch-up routes it."""
  document = await insert_document(session, company, user.id)
  await session.execute(text("UPDATE document_attachments SET doc_type = 'agreement.loan', admission_state = 'admitted' WHERE id = :id"), {"id": document})
  return await insert_inbox_item(session, company, user.id, document_id=document, source="email")


# ── sweep.test.ts ─────────────────────────────────────────────────────────────────────────────────────────────────


class TestRunInboxSweep:
  @pytest.fixture(autouse=True)
  def errors(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """What the sweep logged as an error; no company sees the Dokument section unless a case says so."""
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "")
    logged: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(inbox_sweep.log, "error", lambda event, **fields: logged.append((event, fields)))
    return logged

  async def test_flips_stale_processing_rows_to_received_with_the_empty_skeleton(self, session: AsyncSession, company: UUID, user: User) -> None:
    stale = [await processing(session, company, user), await processing(session, company, user)]
    # The stale scan targets processing rows older than the threshold.
    fresh = await processing(session, company, user, age=timedelta(milliseconds=PROCESSING_STUCK_MS - 60_000))
    assert await run_inbox_sweep(session) == {"flipped": 2, "routed": 0, "requeued": 0, "reread": NO_REREAD}
    for item in stale:
      row = await row_of(session, "invoice_inbox_items", item)
      assert (row["status"], row["extracted_data"], row["extraction_skipped"]) == ("received", empty_result(), False)
    assert (await row_of(session, "invoice_inbox_items", fresh))["status"] == "processing"

  async def test_counts_only_the_rows_the_guarded_update_actually_claimed(
    self, session: AsyncSession, company: UUID, user: User, errors: list[tuple[str, dict[str, Any]]]
  ) -> None:
    # A worker finished i2 between the scan and the flip: it carries its reading, so the guard leaves it, and its
    # result wins.
    died = await processing(session, company, user)
    finished = await processing(session, company, user, extracted_data=json.dumps({"documentKind": "receipt"}))
    assert await run_inbox_sweep(session) == {"flipped": 1, "routed": 0, "requeued": 0, "reread": NO_REREAD}
    row = await row_of(session, "invoice_inbox_items", finished)
    assert (row["status"], row["extracted_data"]) == ("processing", {"documentKind": "receipt"})
    # A reading that died is reported as an error, naming the item: it was an info line nobody read.
    assert errors == [("inbox readings died before they finished, items left unread for manual entry", {"flipped": 1, "items": [str(died)]})]

  async def test_does_nothing_when_no_processing_row_is_stale(
    self, session: AsyncSession, company: UUID, user: User, errors: list[tuple[str, dict[str, Any]]]
  ) -> None:
    fresh = await processing(session, company, user, age=timedelta(0))
    assert await run_inbox_sweep(session) == {"flipped": 0, "routed": 0, "requeued": 0, "reread": NO_REREAD}
    assert (await row_of(session, "invoice_inbox_items", fresh))["status"] == "processing"
    assert errors == []

  async def test_never_throws_a_failed_select_reports_zero_flips(self, session: AsyncSession, company: UUID, user: User) -> None:
    stale = await processing(session, company, user)
    # A SELECT cannot be refused by a trigger: a column the scan names that the table lost is the real failure.
    await session.execute(text("ALTER TABLE invoice_inbox_items RENAME COLUMN created_at TO created_at_gone"))
    try:
      assert await run_inbox_sweep(session) == {"flipped": 0, "routed": 0, "requeued": 0, "reread": NO_REREAD}
    finally:
      await session.execute(text("ALTER TABLE invoice_inbox_items RENAME COLUMN created_at_gone TO created_at"))
    assert (await row_of(session, "invoice_inbox_items", stale))["status"] == "processing"

  async def test_never_throws_a_failed_update_reports_zero_flips(self, session: AsyncSession, company: UUID, user: User) -> None:
    stale = await processing(session, company, user)
    async with refuse(session, "invoice_inbox_items", "UPDATE"):
      assert await run_inbox_sweep(session) == {"flipped": 0, "routed": 0, "requeued": 0, "reread": NO_REREAD}
    assert (await row_of(session, "invoice_inbox_items", stale))["status"] == "processing"

  async def test_brings_routed_rows_back_to_underlag_and_routes_stale_ones_on_every_pass(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    hidden = await make_company(session, user, name="Dold AB", active=False)
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", str(company))
    routed = [await insert_inbox_item(session, hidden, user.id, routed_to_arkiv_at=datetime.now(UTC), routed_doc_type="agreement") for _ in range(3)]
    stale = await agreement_item(session, company, user)
    assert await run_inbox_sweep(session) == {"flipped": 0, "routed": 1, "requeued": 3, "reread": NO_REREAD}
    for item in routed:
      assert (await row_of(session, "invoice_inbox_items", item))["routed_to_arkiv_at"] is None
    assert (await row_of(session, "invoice_inbox_items", stale))["routed_doc_type"] == "agreement.loan"

  async def test_reads_again_the_readings_the_provider_could_not_take_on_every_pass_after_the_cheap_steps(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    order: list[str] = []

    async def route(_: AsyncSession) -> int:
      order.append("route")
      return 0

    async def retry(_: AsyncSession) -> dict[str, int]:
      order.append("retry")
      return {"attempted": 2, "read": 1, "unavailable": 1}

    monkeypatch.setattr(route_from_arkiv, "route_stale_queue_items", route)
    monkeypatch.setattr(provider_retry, "retry_provider_unavailable_readings", retry)
    summary = await run_inbox_sweep(session)
    assert summary == {"flipped": 0, "routed": 0, "requeued": 0, "reread": {"attempted": 2, "read": 1, "unavailable": 1}}
    assert order == ["route", "retry"]

  async def test_never_throws_a_failed_routing_still_lets_the_re_read_run(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    retried: list[bool] = []

    async def boom(_: AsyncSession) -> int:
      raise RuntimeError("boom")

    async def retry(_: AsyncSession) -> dict[str, int]:
      retried.append(True)
      return dict(NO_REREAD)

    monkeypatch.setattr(route_from_arkiv, "route_stale_queue_items", boom)
    monkeypatch.setattr(provider_retry, "retry_provider_unavailable_readings", retry)
    assert await run_inbox_sweep(session) == {"flipped": 0, "routed": 0, "requeued": 0, "reread": NO_REREAD}
    assert retried == [True]

  async def test_never_throws_a_failed_requeue_still_lets_the_routing_run(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", str(company))

    async def boom(_: AsyncSession) -> int:
      raise RuntimeError("boom")

    monkeypatch.setattr(route_from_arkiv, "requeue_hidden_routed_items", boom)
    for _ in range(2):
      await agreement_item(session, company, user)
    assert await run_inbox_sweep(session) == {"flipped": 0, "routed": 2, "requeued": 0, "reread": NO_REREAD}


# ── inbox-provisioning.test.ts ────────────────────────────────────────────────────────────────────────────────────


class TestComposeInboxAddress:
  async def test_joins_local_part_and_domain_with_at(self) -> None:
    assert compose_inbox_address("acme-ab-x7f2", "arcim.io") == "acme-ab-x7f2@arcim.io"


class TestGetActiveInbox:
  async def test_returns_the_active_inbox_row(self, session: AsyncSession, company: UUID) -> None:
    # The kept auto_provision_company_inbox trigger gave the company its first address.
    row = await get_active_inbox(session, company)
    assert row is not None
    assert (row["company_id"], row["status"]) == (str(company), "active")
    stored = (await session.execute(text("SELECT local_part FROM company_inboxes WHERE company_id = :c AND status = 'active'"), {"c": company})).scalar_one()
    assert row["local_part"] == stored

  async def test_returns_null_when_no_active_inbox_exists(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE company_inboxes SET status = 'deprecated', deprecated_at = now() WHERE company_id = :c"), {"c": company})
    assert await get_active_inbox(session, company) is None

  async def test_throws_on_database_error(self, session: AsyncSession) -> None:
    with pytest.raises(RuntimeError, match="Failed to load inbox"):
      await get_active_inbox(session, "company-1")


class TestRotateCompanyInbox:
  async def test_delegates_to_the_rotate_company_inbox_rpc_and_returns_the_new_row(self, session: AsyncSession, company: UUID, user: User) -> None:
    before = await get_active_inbox(session, company)
    assert before is not None
    async with as_user(session, user.id, company):
      result = await rotate_company_inbox(session, company)
    assert result["status"] == "active"
    assert result["local_part"] != before["local_part"]
    assert (await get_active_inbox(session, company) or {})["id"] == result["id"]

  async def test_returns_the_one_new_row_on_every_rotation(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The TS accepted the RPC's SETOF shape (the row wrapped in an array); the port's RPC returns the row itself.
    async with as_user(session, user.id, company):
      first = await rotate_company_inbox(session, company)
      second = await rotate_company_inbox(session, company)
    assert isinstance(second, dict)
    assert second["local_part"] != first["local_part"]
    statuses = dict((await session.execute(text("SELECT local_part, status FROM company_inboxes WHERE company_id = :c"), {"c": company})).all())
    assert (statuses[first["local_part"]], statuses[second["local_part"]]) == ("deprecated", "active")

  async def test_surfaces_rpc_errors(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "member")
    async with as_user(session, user.id, company):
      with pytest.raises(RuntimeError, match="Not authorized"):
        await rotate_company_inbox(session, company)


class TestInboxReceivesMail:
  async def test_files_mail_for_the_active_address_and_the_previous_ones_a_rename_kept(self) -> None:
    assert inbox_receives_mail("active") is True
    assert inbox_receives_mail("previous") is True

  async def test_refuses_retired_blocked_and_unknown_addresses(self) -> None:
    assert inbox_receives_mail("deprecated") is False
    assert inbox_receives_mail("blocked") is False
    assert inbox_receives_mail(None) is False


class TestListPreviousInboxes:
  async def test_lists_the_local_parts_of_the_previous_addresses(self, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user, name="Annat AB")
    for owner, local_part, days in ((company, "older-ab-m4tz", 1), (company, "old-ab-x7f2", 2), (other, "annat-ab-x7f2", 3)):
      await session.execute(
        text("""
          INSERT INTO company_inboxes (company_id, local_part, slug_seed, status, created_at)
          VALUES (:c, :l, 'old-ab', 'previous', now() - make_interval(days => :d))
        """),
        {"c": owner, "l": local_part, "d": days},
      )
    assert await list_previous_inboxes(session, company) == ["old-ab-x7f2", "older-ab-m4tz"]

  async def test_throws_on_database_error(self, session: AsyncSession) -> None:
    with pytest.raises(RuntimeError, match="Failed to load previous inboxes"):
      await list_previous_inboxes(session, "company-1")


class TestRenameCompanyInbox:
  async def test_delegates_to_the_rename_company_inbox_rpc_and_returns_the_new_row(self, session: AsyncSession, company: UUID, user: User) -> None:
    await session.execute(text("UPDATE companies SET name = 'New Name AB' WHERE id = :c"), {"c": company})
    async with as_user(session, user.id, company):
      result = await rename_company_inbox(session, company)
    assert result["local_part"].startswith("new-name-ab-")
    assert (await get_active_inbox(session, company) or {})["id"] == result["id"]

  async def test_names_the_refusals_the_route_answers_differently(self, session: AsyncSession, company: UUID, user: User) -> None:
    async with as_user(session, user.id, company):
      with pytest.raises(InboxRenameRefused) as unchanged:
        await rename_company_inbox(session, company)
      await session.execute(text("UPDATE company_inboxes SET status = 'deprecated', deprecated_at = now() WHERE company_id = :c"), {"c": company})
      with pytest.raises(InboxRenameRefused) as missing:
        await rename_company_inbox(session, company)
    assert (unchanged.value.name, unchanged.value.reason) == ("InboxRenameRefused", "unchanged")
    assert missing.value.reason == "no_active_inbox"

  async def test_surfaces_any_other_rpc_error(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "member")
    async with as_user(session, user.id, company):
      with pytest.raises(RuntimeError, match="Not authorized"):
        await rename_company_inbox(session, company)


# ── duplicate-kind-hint.test.ts ───────────────────────────────────────────────────────────────────────────────────

FILE = {"name": "faktura.pdf", "buffer": bytes(8), "type": "application/pdf"}


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """The processing-history append, mocked as the TS mocked it: the payloads it was handed."""
  payloads: list[dict[str, Any]] = []

  async def append(_session: AsyncSession, event: AppendEventInput) -> None:
    payloads.append(dict(event.payload))

  monkeypatch.setattr(upload_and_extract, "append_processing_history_with_session", append)
  return payloads


async def adopted(session: AsyncSession, company: UUID, user: User, **columns: Any) -> tuple[str, UUID]:
  """The open item of an already-archived document, read as a receipt; `columns` override."""
  document = await insert_document(session, company, user.id)
  values: dict[str, Any] = {"extracted_data": json.dumps({"documentKind": "receipt"}), "kind_hint": None, **columns}
  async with replica(session):
    item = await insert_inbox_item(session, company, user.id, document_id=document, **values)
  return str(document), item


async def deliver_again(
  session: AsyncSession, company: UUID, user: User, document: str, source: str = "email", email_meta: dict[str, Any] | None = None
) -> Any:
  return await upload_and_extract.process_archived_document(
    session, user.id, company, {"id": document, "mime_type": "application/pdf", "deduplicated": True}, FILE, source, email_meta
  )  # type: ignore[arg-type]


async def hint_of(session: AsyncSession, item: UUID) -> Any:
  return (await row_of(session, "invoice_inbox_items", item))["kind_hint"]


class TestDuplicateDeliveryKeepsTheSenderKindHint:
  async def test_adopts_an_incoming_supplier_invoice_hint_on_an_unhinted_open_item(
    self, session: AsyncSession, company: UUID, user: User, history: list[dict[str, Any]]
  ) -> None:
    document, item = await adopted(session, company, user)
    result = await deliver_again(session, company, user, document, email_meta={"from": "sender@example.com", "kindHint": "supplier_invoice"})
    assert (result["duplicate"], result["inbox_item_id"]) == (True, str(item))
    assert await hint_of(session, item) == "supplier_invoice"
    keys = ("reason", "kind_hint_incoming", "kind_hint_before", "kind_hint_after", "kind_hint_skipped")
    assert {k: history[0][k] for k in keys} == {
      "reason": "duplicate_content",
      "kind_hint_incoming": "supplier_invoice",
      "kind_hint_before": None,
      "kind_hint_after": "supplier_invoice",
      "kind_hint_skipped": None,
    }

  async def test_guards_the_update_on_the_item_itself_not_just_the_document(
    self, session: AsyncSession, company: UUID, user: User, history: list[dict[str, Any]]
  ) -> None:
    # The TS pinned the guard's filters. Here: the write names the adopted (first) item by id, and a second item of the
    # same document keeps its hint.
    document, first = await adopted(session, company, user)
    await session.execute(text("UPDATE invoice_inbox_items SET created_at = now() - interval '1 hour' WHERE id = :id"), {"id": first})
    async with replica(session):
      second = await insert_inbox_item(session, company, user.id, document_id=UUID(document), kind_hint=None)
    await deliver_again(session, company, user, document, email_meta={"kindHint": "supplier_invoice"})
    assert (await hint_of(session, first), await hint_of(session, second)) == ("supplier_invoice", None)

  async def test_does_not_re_badge_when_a_concurrent_booking_wins_the_race(
    self, session: AsyncSession, company: UUID, user: User, history: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    document, item = await adopted(session, company, user, kind_hint="receipt")
    fetch = upload_and_extract.repository.fetch

    async def booked_meanwhile(s: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Any:
      # The lookup saw an open item; by the time the UPDATE runs another request has booked it.
      if sql.lstrip().startswith("UPDATE invoice_inbox_items SET kind_hint"):
        async with replica(s):
          await s.execute(text("UPDATE invoice_inbox_items SET created_supplier_invoice_id = :si WHERE id = :id"), {"si": uuid4(), "id": item})
      return await fetch(s, sql, params)

    monkeypatch.setattr(upload_and_extract.repository, "fetch", booked_meanwhile)
    await deliver_again(session, company, user, document, email_meta={"kindHint": "supplier_invoice"})
    assert await hint_of(session, item) == "receipt"
    assert {k: history[0][k] for k in ("kind_hint_incoming", "kind_hint_before", "kind_hint_after", "kind_hint_skipped")} == {
      "kind_hint_incoming": "supplier_invoice",
      "kind_hint_before": "receipt",
      "kind_hint_after": "receipt",
      "kind_hint_skipped": "consumed",
    }

  async def test_lets_the_newer_tag_win_over_an_older_one_ver_first_then_lev(
    self, session: AsyncSession, company: UUID, user: User, history: list[dict[str, Any]]
  ) -> None:
    document, item = await adopted(session, company, user, kind_hint="receipt")
    await deliver_again(session, company, user, document, email_meta={"kindHint": "supplier_invoice"})
    assert await hint_of(session, item) == "supplier_invoice"
    assert {k: history[0][k] for k in ("kind_hint_before", "kind_hint_after", "kind_hint_skipped")} == {
      "kind_hint_before": "receipt",
      "kind_hint_after": "supplier_invoice",
      "kind_hint_skipped": None,
    }

  async def test_leaves_a_consumed_item_alone_history_records_the_hint_that_was_not_applied(
    self, session: AsyncSession, company: UUID, user: User, history: list[dict[str, Any]]
  ) -> None:
    document, item = await adopted(session, company, user, kind_hint="receipt", created_supplier_invoice_id=uuid4())
    await deliver_again(session, company, user, document, email_meta={"kindHint": "supplier_invoice"})
    assert await hint_of(session, item) == "receipt"
    assert {k: history[0][k] for k in ("kind_hint_incoming", "kind_hint_before", "kind_hint_after", "kind_hint_skipped")} == {
      "kind_hint_incoming": "supplier_invoice",
      "kind_hint_before": "receipt",
      "kind_hint_after": "receipt",
      "kind_hint_skipped": "consumed",
    }

  async def test_leaves_an_item_alone_once_it_is_booked_directly_or_matched_to_a_transaction(
    self, session: AsyncSession, company: UUID, user: User, history: list[dict[str, Any]]
  ) -> None:
    for consumed in ({"created_journal_entry_id": uuid4()}, {"matched_transaction_id": await insert_transaction(session, company, user.id)}):
      history.clear()
      document, item = await adopted(session, company, user, **consumed)
      await deliver_again(session, company, user, document, email_meta={"kindHint": "supplier_invoice"})
      assert await hint_of(session, item) is None
      assert (history[0]["kind_hint_after"], history[0]["kind_hint_skipped"]) == (None, "consumed")

  async def test_does_not_write_when_the_hint_is_unchanged(self, session: AsyncSession, company: UUID, user: User, history: list[dict[str, Any]]) -> None:
    document, item = await adopted(session, company, user, kind_hint="supplier_invoice")
    async with refuse(session, "invoice_inbox_items", "UPDATE"):
      # Any write would be refused and reported as write_failed.
      await deliver_again(session, company, user, document, email_meta={"kindHint": "supplier_invoice"})
    assert await hint_of(session, item) == "supplier_invoice"
    assert {k: history[0][k] for k in ("kind_hint_before", "kind_hint_after", "kind_hint_skipped")} == {
      "kind_hint_before": "supplier_invoice",
      "kind_hint_after": "supplier_invoice",
      "kind_hint_skipped": None,
    }

  async def test_does_not_clear_an_existing_hint_when_the_duplicate_carries_none(
    self, session: AsyncSession, company: UUID, user: User, history: list[dict[str, Any]]
  ) -> None:
    document, item = await adopted(session, company, user, kind_hint="receipt")
    await deliver_again(session, company, user, document, source="upload")
    assert await hint_of(session, item) == "receipt"
    assert {k: history[0][k] for k in ("kind_hint_incoming", "kind_hint_before", "kind_hint_after", "kind_hint_skipped")} == {
      "kind_hint_incoming": None,
      "kind_hint_before": "receipt",
      "kind_hint_after": "receipt",
      "kind_hint_skipped": None,
    }

  async def test_reports_the_unchanged_hint_when_the_update_fails(
    self, session: AsyncSession, company: UUID, user: User, history: list[dict[str, Any]]
  ) -> None:
    document, item = await adopted(session, company, user)
    async with refuse(session, "invoice_inbox_items", "UPDATE"):
      result = await deliver_again(session, company, user, document, email_meta={"kindHint": "supplier_invoice"})
    assert result["duplicate"] is True
    assert await hint_of(session, item) is None
    assert {k: history[0][k] for k in ("kind_hint_incoming", "kind_hint_after", "kind_hint_skipped")} == {
      "kind_hint_incoming": "supplier_invoice",
      "kind_hint_after": None,
      "kind_hint_skipped": "write_failed",
    }
