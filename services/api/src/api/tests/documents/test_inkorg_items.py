"""The server half of src/lib/inkorg/__tests__/items.test.ts (documents.api.06): doorOf and inboxScope, the parts of
items.ts GET /items reads. The whole test file runs verbatim against the web copy (apps/web/src/lib/inkorg/items.test.ts).
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from api.documents.inkorg_items import ROUTED_AWAY_NOTICE_MS, door_of, inbox_scope, mail_provider_of


def make_item(**overrides: Any) -> dict[str, Any]:
  """An inbox item as GET /items answers it: received, unread, from an upload (fixtures.ts makeItem)."""
  return {
    "id": "item-1",
    "status": "received",
    "source": "upload",
    "created_at": "2026-10-01T09:00:00.000Z",
    "channel_context": None,
    "document_id": "doc-1",
    "extracted_data": None,
    "kind_hint": None,
    "routed_to_arkiv_at": None,
    "matched_transaction_id": None,
    "created_supplier_invoice_id": None,
    "created_journal_entry_id": None,
    "matched_transaction_journal_entry_id": None,
    "underlag_status": None,
    "email_from": None,
    "email_subject": None,
    "error_message": None,
    **overrides,
  }


class TestDoorOf:
  def test_reads_the_door_through_the_one_vocabulary(self) -> None:
    assert door_of(make_item(source="email")) == "intake_email"
    assert door_of(make_item(source="peppol")) == "peppol"
    assert door_of(make_item(source="mail_hunt")) == "mailbox"
    assert door_of(make_item(source="upload", channel_context={"intake_source": "mcp"})) == "mcp"
    assert door_of(make_item(source="upload", channel_context={"intake_source": "partner_api"})) == "partner_api"

  def test_an_unknown_source_reads_as_an_upload_never_as_nothing(self) -> None:
    assert door_of(make_item(source="something-new")) == "upload"


NOW_DT = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
NOW = NOW_DT.timestamp() * 1000


def _days_ago(n: int) -> str:
  return (NOW_DT - timedelta(days=n)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _open(**over: Any) -> dict[str, Any]:
  return make_item(status="received", extracted_data={"supplier": {"name": "Telia"}}, **over)


WHOLE = [
  _open(id="open-upload"),
  # An invoice still in the inbox and its receipt (one purchase).
  _open(id="inv-open", pairing={"role": "invoice", "receipt_item_id": "rcpt-open", "basis": "invoice_number"}),
  _open(id="rcpt-open", pairing={"role": "receipt", "invoice_item_id": "inv-open", "basis": "invoice_number"}),
  # A registered (booked) invoice whose receipt is still open: kept as the receipt's other half.
  make_item(
    id="inv-registered", created_supplier_invoice_id="si-1", pairing={"role": "invoice", "receipt_item_id": "rcpt-of-registered", "basis": "invoice_number"}
  ),
  _open(id="rcpt-of-registered", pairing={"role": "receipt", "invoice_item_id": "inv-registered", "basis": "invoice_number"}),
  # An open half of a purchase already booked.
  _open(id="half-open", pairing={"role": "booked_companion", "booked_item_id": "half-booked", "booked_kind": "invoice", "basis": "supplier_amount_date"}),
  make_item(id="half-booked", created_journal_entry_id="je-1"),
  # Years of booked underlag, through doors that have nothing waiting now.
  *[make_item(id=f"booked-{i}", source="peppol", created_journal_entry_id=f"je-b{i}") for i in range(40)],
  make_item(id="mail-booked", source="email", channel_context={"intake_source": "mailbox", "mail_provider": "microsoft"}, created_supplier_invoice_id="si-2"),
  # Taken by Arkiv: three days ago (still named) and a month ago (not).
  make_item(id="routed-recent", routed_to_arkiv_at=_days_ago(3)),
  make_item(id="routed-old", routed_to_arkiv_at=_days_ago(30)),
]


class TestInboxScope:
  def test_keeps_what_is_in_the_inbox_the_recently_routed_and_the_other_half_of_every_kept_pair(self) -> None:
    items = inbox_scope(WHOLE, NOW)["items"]
    assert sorted(i["id"] for i in items) == sorted(
      ["half-booked", "half-open", "inv-open", "inv-registered", "open-upload", "rcpt-of-registered", "rcpt-open", "routed-recent"]
    )

  def test_names_every_door_ever_used_and_the_mailbox_provider_apart_from_the_cut(self) -> None:
    """The doors and provider half of 'gives every view the page derives the same answer as the whole list': the
    queue and view comparisons run on the web copy, where queueFor and doorsInUse live."""
    scoped = inbox_scope(WHOLE, NOW)
    assert scoped["doors"] == ["mailbox", "upload", "peppol"]
    assert scoped["mail_provider"] == mail_provider_of(WHOLE) == "microsoft"

  def test_reads_a_routed_moment_as_a_datetime_too(self) -> None:
    item = make_item(id="routed", routed_to_arkiv_at=NOW_DT - timedelta(milliseconds=ROUTED_AWAY_NOTICE_MS))
    assert [i["id"] for i in inbox_scope([item], NOW)["items"]] == ["routed"]
    late = make_item(id="late", routed_to_arkiv_at=NOW_DT - timedelta(milliseconds=ROUTED_AWAY_NOTICE_MS + 1))
    assert inbox_scope([late], NOW)["items"] == []
