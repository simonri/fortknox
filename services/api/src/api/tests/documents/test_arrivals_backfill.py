"""Port of src/lib/intake/__tests__/backfill.test.ts."""

from datetime import UTC, datetime
from typing import Any

from api.documents.arrivals_backfill import document_ids_to_read, plan_arrivals, whatsapp_ids_to_read

COMPANY = "11111111-1111-4111-8111-111111111111"


def item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "company_id": COMPANY,
    "user_id": "user-1",
    "source": "email",
    "document_id": "doc-1",
    "created_at": "2026-09-01T10:00:00Z",
    "email_from": "faktura@leverantor.example",
    "email_subject": "Faktura 1001",
    "email_received_at": "2026-09-01T09:59:00Z",
    "email_body_text": "Se bifogad faktura.",
    "resend_email_id": "em_1",
    "resend_attachment_id": "att_1",
    "raw_email_payload": {"messageId": "<m@x>"},
    "whatsapp_message_id": None,
    "channel_context": None,
    **overrides,
  }


NO_LOOKUPS: dict[str, Any] = {"whatsapp": {}, "documents": {}}


def matches(actual: Any, expected: Any) -> None:
  """toMatchObject: every expected key (recursively, for objects) equals the actual one."""
  if isinstance(expected, dict):
    assert isinstance(actual, dict), actual
    for key, value in expected.items():
      assert key in actual, key
      matches(actual[key], value)
  else:
    assert actual == expected


class TestPlanArrivals:
  def test_folds_the_attachments_and_body_of_one_mail_into_one_arrival_in_order(self) -> None:
    planned = plan_arrivals(
      [
        item(id="item-1", document_id="doc-1", resend_attachment_id="att_1"),
        item(id="item-2", document_id="doc-2", resend_attachment_id=None),
        item(id="item-3", document_id=None, resend_attachment_id="att_3"),
      ],
      **NO_LOOKUPS,
    )["planned"]
    assert len(planned) == 1
    matches(
      planned[0],
      {
        "key": f"{COMPANY}|intake_email|em_1",
        "source": "intake_email",
        "source_ref": "em_1",
        "received_at": "2026-09-01T09:59:00Z",
        "sender": {"from": "faktura@leverantor.example"},
        "subject": "Faktura 1001",
        "message_text": "Se bifogad faktura.",
        "source_meta": {"backfilled": True, "original_missing": "backfilled_without_raw", "message_id": "<m@x>"},
      },
    )
    assert [(o["kind"], o["id"], o["role"], o.get("position")) for o in planned[0]["outputs"]] == [
      ("document", "doc-1", "attachment", 0),
      ("inbox_item", "item-1", "attachment", 0),
      ("document", "doc-2", "body", 1),
      ("inbox_item", "item-2", "body", 1),
      ("inbox_item", "item-3", "attachment", 2),
    ]

  def test_keeps_one_mail_to_two_companies_as_two_arrivals(self) -> None:
    other = "22222222-2222-4222-8222-222222222222"
    planned = plan_arrivals([item(), item(id="item-9", company_id=other)], **NO_LOOKUPS)["planned"]
    assert [p["company_id"] for p in planned] == [COMPANY, other]

  def test_reads_whatsapp_from_its_message_row_caption_only_the_chat_payload_is_never_the_original(self) -> None:
    whatsapp = {
      "wa-1": {
        "id": "wa-1",
        "wamid": "wamid.1",
        "body_text": None,
        "raw_payload": {"timestamp": "1756720800", "type": "image"},
        "created_at": "2026-09-01T10:00:00Z",
        "phone_link_id": "link-1",
        "message_type": "image",
        "media_mime": "image/jpeg",
      },
      "wa-2": {
        "id": "wa-2",
        "wamid": None,
        "body_text": None,
        "raw_payload": None,
        "created_at": "2026-06-01T10:00:00Z",
        "phone_link_id": "link-1",
        "message_type": "image",
        "media_mime": "image/jpeg",
      },
    }
    plan = plan_arrivals(
      [
        item(id="i-1", source="whatsapp", whatsapp_message_id="wa-1", channel_context={"channel": "whatsapp", "caption": "Taxi"}),
        item(id="i-2", source="whatsapp", whatsapp_message_id="wa-2"),
        item(id="i-3", source="whatsapp", whatsapp_message_id="wa-gone"),
      ],
      whatsapp=whatsapp,
      documents={},
    )
    assert plan["skipped"] == {"whatsapp_without_message": 1}
    planned = plan["planned"]
    matches(
      planned[0],
      {
        "source": "whatsapp",
        "source_ref": "wamid.1",
        "message_text": "Taxi",
        "received_at": datetime.fromtimestamp(1756720800, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "source_meta": {"original_missing": "chat_transcript_not_kept"},
      },
    )
    assert "original_ref" not in planned[0]
    matches(planned[1], {"source_ref": "wa-2", "received_at": "2026-06-01T10:00:00Z"})

  def test_points_a_peppol_arrival_at_the_archived_xml_and_an_upload_at_its_own_document(self) -> None:
    documents = {
      "xml-1": {
        "id": "xml-1",
        "storage_path": "documents/c/u/peppol.xml",
        "sha256_hash": "a" * 64,
        "mime_type": "application/xml",
        "file_size_bytes": 900,
        "file_name": "peppol.xml",
        "upload_source": "e_invoice",
      },
      "up-1": {
        "id": "up-1",
        "storage_path": "documents/c/u/kvitto.pdf",
        "sha256_hash": "b" * 64,
        "mime_type": "application/pdf",
        "file_size_bytes": 100,
        "file_name": "kvitto.pdf",
        "upload_source": "file_upload",
      },
      "api-1": {
        "id": "api-1",
        "storage_path": "documents/c/u/api.pdf",
        "sha256_hash": None,
        "mime_type": "application/pdf",
        "file_size_bytes": 100,
        "file_name": "api.pdf",
        "upload_source": "api",
      },
    }
    items = [
      item(
        id="p-1",
        source="peppol",
        document_id="pdf-1",
        channel_context={"channel": "peppol", "peppol_document_id": "prov-1", "peppol_xml_document_id": "xml-1", "peppol_provider": "qvalia"},
      ),
      item(id="u-1", source="upload", document_id="up-1"),
      item(id="u-2", source="upload", document_id="api-1"),
    ]
    assert sorted(document_ids_to_read(items)) == ["api-1", "up-1", "xml-1"]
    planned = plan_arrivals(items, whatsapp={}, documents=documents)["planned"]
    matches(planned[0], {"source": "peppol", "source_ref": "prov-1", "original_ref": {"path": "documents/c/u/peppol.xml", "sha256": "a" * 64}})
    assert [(o["kind"], o["id"], o["role"]) for o in planned[0]["outputs"]] == [
      ("document", "xml-1", "xml"),
      ("document", "pdf-1", "rendering"),
      ("inbox_item", "p-1", "rendering"),
    ]
    matches(
      planned[1],
      {"source": "upload", "source_ref": "up-1", "fetched_by": {"type": "user", "user_id": "user-1"}, "original_ref": {"path": "documents/c/u/kvitto.pdf"}},
    )
    matches(planned[2], {"source": "mcp", "source_ref": "api-1"})

  def test_groups_a_hunted_message_per_mailbox_door_whatever_the_provider_and_skips_what_it_cannot_place(self) -> None:
    def hunt(id_: str, **extra: Any) -> dict[str, Any]:
      return item(
        id=id_,
        source="mail_hunt",
        document_id=f"doc-{id_}",
        channel_context={
          "channel": "mail_hunt",
          "mail_provider": "gmail",
          "mail_message_id": "g-1",
          "mail_from": "kvitto@sj.example",
          "mail_subject": "Ditt kvitto",
          "mail_mailbox": "me@x.example",
          **extra,
        },
      )

    plan = plan_arrivals(
      [
        hunt("h-1"),
        hunt("h-2"),
        hunt("h-3", mail_provider="microsoft", mail_message_id="o-1", mail_mailbox="me@y.example"),
        hunt("h-4", mail_message_id=None),
        item(id="e-0", resend_email_id=None),
        item(id="x-0", source="portal"),
        item(id="u-0", source="upload", document_id="missing"),
      ],
      **NO_LOOKUPS,
    )
    planned = plan["planned"]
    assert len(planned) == 2
    matches(
      planned[0],
      {
        "source": "mailbox",
        "source_ref": "g-1",
        "sender": {"from": "kvitto@sj.example"},
        "message_text": None,
        "source_meta": {"provider": "gmail", "mailbox": "me@x.example"},
      },
    )
    assert [(o["id"], o.get("position")) for o in planned[0]["outputs"] if o["kind"] == "inbox_item"] == [("h-1", 0), ("h-2", 1)]
    matches(planned[1], {"source": "mailbox", "source_ref": "o-1", "source_meta": {"provider": "microsoft", "mailbox": "me@y.example"}})
    assert plan["skipped"] == {
      "mail_hunt_without_message_id": 1,
      "email_without_resend_id": 1,
      "unknown_source": 1,
      "upload_without_document": 1,
    }

  def test_lists_the_whatsapp_rows_a_page_needs(self) -> None:
    assert whatsapp_ids_to_read([item(source="whatsapp", whatsapp_message_id="wa-1"), item(source="whatsapp", whatsapp_message_id="wa-1"), item()]) == ["wa-1"]
