"""Port of src/lib/intake/__tests__/sources.test.ts (documents.api.08): every case, same scenarios and expected values,
against api.documents.intake_sources. The label case reads the web messages, where the TS read @/messages."""

import json
from pathlib import Path

import pytest
from api.documents.intake_sources import (
  INTAKE_SOURCE_IDS,
  INTAKE_SOURCES,
  IntakeSourceId,
  inbox_source_for_intake,
  intake_source_for_inbox_item,
  intake_source_from_channel,
  intake_source_from_inbox_source,
  intake_source_from_processing_channel,
  intake_source_from_upload_source,
  is_intake_source_id,
)

MESSAGES = Path(__file__).resolve().parents[6] / "apps" / "web" / "src" / "messages"
OWN_INBOX_VALUES: tuple[IntakeSourceId, ...] = ("intake_email", "mailbox", "whatsapp", "peppol")


class TestTheCanonicalIntakeSources:
  def test_are_exactly_the_agreed_ids_in_the_agreed_order(self) -> None:
    assert list(INTAKE_SOURCE_IDS) == [
      "intake_email",
      "mailbox",
      "whatsapp",
      "upload",
      "peppol",
      "partner_api",
      "mcp",
      "migration",
      "system",
      "bank_feed",
      "bank_file",
      "sie",
      "billo",
      "kivra",
      "paypal",
      "portal",
    ]

  def test_register_every_id_once_under_its_own_key_with_a_kind_and_a_live_flag(self) -> None:
    assert sorted(INTAKE_SOURCES) == sorted(INTAKE_SOURCE_IDS)
    for id_ in INTAKE_SOURCE_IDS:
      entry = INTAKE_SOURCES[id_]
      assert entry.id == id_
      assert entry.kind in ("document", "bank", "ledger")
      assert isinstance(entry.live, bool)

  def test_mark_only_the_doors_that_are_built_as_live(self) -> None:
    planned = [id_ for id_ in INTAKE_SOURCE_IDS if not INTAKE_SOURCES[id_].live]
    assert planned == ["paypal", "portal"]

  def test_put_the_bank_and_ledger_doors_in_their_kinds(self) -> None:
    def of(kind: str) -> list[str]:
      return [id_ for id_ in INTAKE_SOURCE_IDS if INTAKE_SOURCES[id_].kind == kind]

    assert of("bank") == ["bank_feed", "bank_file", "paypal"]
    assert of("ledger") == ["migration", "sie"]

  def test_have_a_swedish_and_an_english_label_for_every_id(self) -> None:
    sv_labels = json.loads((MESSAGES / "sv.json").read_text(encoding="utf-8"))["intake_sources"]
    en_labels = json.loads((MESSAGES / "en.json").read_text(encoding="utf-8"))["intake_sources"]
    for id_ in INTAKE_SOURCE_IDS:
      namespace, key = INTAKE_SOURCES[id_].label_key.split(".")
      assert namespace == "intake_sources"
      assert isinstance(sv_labels.get(key), str), f"sv {id_}"
      assert isinstance(en_labels.get(key), str), f"en {id_}"
    assert sorted(sv_labels) == sorted(en_labels)

  def test_recognise_only_the_canonical_ids(self) -> None:
    for id_ in INTAKE_SOURCE_IDS:
      assert is_intake_source_id(id_) is True
    for value in ["api", "mail_hunt", "email", "file_upload", "gmail", "", None, 3, {}]:
      assert is_intake_source_id(value) is False


class TestIntakeSourceFromUploadSource:
  # Every value the document_attachments_upload_source_check allows.
  @pytest.mark.parametrize(
    ("legacy", "canonical"),
    [
      ("camera", "upload"),
      ("file_upload", "upload"),
      ("scan", "upload"),
      ("email", "intake_email"),
      ("e_invoice", "peppol"),
      ("system", "system"),
      ("whatsapp", "whatsapp"),
      ("mail_hunt", "mailbox"),
      ("api", "partner_api"),
    ],
  )
  def test_reads_as(self, legacy: str, canonical: str) -> None:
    assert intake_source_from_upload_source(legacy) == canonical

  def test_lets_the_caller_name_the_door_behind_api(self) -> None:
    assert intake_source_from_upload_source("api", {"caller": "mcp"}) == "mcp"
    assert intake_source_from_upload_source("api", {"caller": "migration"}) == "migration"
    assert intake_source_from_upload_source("api", {"caller": "bank_feed"}) == "bank_feed"
    assert intake_source_from_upload_source("api", {"caller": "partner_api"}) == "partner_api"

  def test_reads_the_bank_syncs_raw_answer_archive_as_bank_feed_and_a_caller_hint_wins(self) -> None:
    name = "psd2-response_conn_acc_2026-10-15T08-00-00-000Z_p1.json"
    assert intake_source_from_upload_source("api", {"file_name": name}) == "bank_feed"
    assert intake_source_from_upload_source("api", {"file_name": "kvitto.pdf"}) == "partner_api"
    assert intake_source_from_upload_source("api", {"caller": "mcp", "file_name": name}) == "mcp"

  def test_ignores_hints_for_every_value_but_api(self) -> None:
    assert intake_source_from_upload_source("file_upload", {"caller": "mcp"}) == "upload"

  def test_answers_none_for_a_missing_or_unknown_value(self) -> None:
    assert intake_source_from_upload_source(None) is None
    assert intake_source_from_upload_source("fax") is None


class TestIntakeSourceFromInboxSource:
  # Every value the invoice_inbox_items_source_check allows.
  @pytest.mark.parametrize(
    ("legacy", "canonical"),
    [("email", "intake_email"), ("upload", "upload"), ("whatsapp", "whatsapp"), ("mail_hunt", "mailbox"), ("peppol", "peppol")],
  )
  def test_reads_as(self, legacy: str, canonical: str) -> None:
    assert intake_source_from_inbox_source(legacy) == canonical

  def test_answers_none_for_a_missing_or_unknown_value(self) -> None:
    assert intake_source_from_inbox_source(None) is None
    assert intake_source_from_inbox_source("api") is None


class TestIntakeSourceFromChannel:
  @pytest.mark.parametrize(("legacy", "canonical"), [("whatsapp", "whatsapp"), ("mail_hunt", "mailbox"), ("peppol", "peppol")])
  def test_channel_context_channel_reads_as(self, legacy: str, canonical: str) -> None:
    assert intake_source_from_channel(legacy) == canonical

  def test_answers_none_for_anything_else(self) -> None:
    assert intake_source_from_channel(None) is None
    assert intake_source_from_channel("sms") is None


class TestIntakeSourceFromProcessingChannel:
  @pytest.mark.parametrize(
    ("legacy", "canonical"),
    [
      ("upload", "upload"),
      ("email", "intake_email"),
      ("whatsapp", "whatsapp"),
      ("mail_hunt", "mailbox"),
      ("peppol", "peppol"),
      ("mcp", "mcp"),
    ],
  )
  def test_payload_channel_reads_as(self, legacy: str, canonical: str) -> None:
    assert intake_source_from_processing_channel(legacy) == canonical

  def test_reads_app_as_no_door(self) -> None:
    assert intake_source_from_processing_channel("app") is None
    assert intake_source_from_processing_channel(None) is None


class TestIntakeSourceForInboxItem:
  def test_takes_the_stamp_a_writer_left_in_channel_context_first(self) -> None:
    assert (
      intake_source_for_inbox_item({"source": "upload", "channel_context": {"intake_source": "partner_api"}, "document_upload_source": "api"}) == "partner_api"
    )
    assert intake_source_for_inbox_item({"source": "email", "channel_context": {"intake_source": "upload"}}) == "upload"

  def test_ignores_a_stamp_that_is_not_a_canonical_id(self) -> None:
    assert intake_source_for_inbox_item({"source": "upload", "channel_context": {"intake_source": "api"}, "document_upload_source": "file_upload"}) == "upload"

  def test_reads_a_receipt_hunt_item_as_mailbox_whichever_provider_the_mailbox_is(self) -> None:
    for provider in ("gmail", "microsoft"):
      item = {"source": "mail_hunt", "channel_context": {"channel": "mail_hunt", "mail_provider": provider}}
      assert intake_source_for_inbox_item(item) == "mailbox"  # type: ignore[arg-type]

  def test_reads_the_channel_next(self) -> None:
    assert intake_source_for_inbox_item({"source": "mail_hunt", "channel_context": {"channel": "mail_hunt"}}) == "mailbox"
    assert intake_source_for_inbox_item({"source": "whatsapp", "channel_context": {"channel": "whatsapp"}}) == "whatsapp"
    assert intake_source_for_inbox_item({"source": "peppol", "channel_context": {"channel": "peppol"}}) == "peppol"

  def test_reads_the_source_column_for_the_doors_with_a_value_of_their_own(self) -> None:
    assert intake_source_for_inbox_item({"source": "email"}) == "intake_email"
    assert intake_source_for_inbox_item({"source": "whatsapp", "channel_context": None}) == "whatsapp"
    assert intake_source_for_inbox_item({"source": "mail_hunt"}) == "mailbox"
    assert intake_source_for_inbox_item({"source": "peppol"}) == "peppol"

  def test_reads_an_upload_item_over_an_api_document_as_an_mcp_upload(self) -> None:
    assert intake_source_for_inbox_item({"source": "upload", "document_upload_source": "api"}) == "mcp"

  def test_reads_any_other_upload_item_through_its_document_and_an_unread_document_as_upload(self) -> None:
    assert intake_source_for_inbox_item({"source": "upload", "document_upload_source": "file_upload"}) == "upload"
    assert intake_source_for_inbox_item({"source": "upload", "document_upload_source": "camera"}) == "upload"
    assert intake_source_for_inbox_item({"source": "upload", "document_upload_source": "email"}) == "intake_email"
    assert intake_source_for_inbox_item({"source": "upload", "document_upload_source": "system"}) == "system"
    assert intake_source_for_inbox_item({"source": "upload", "document_upload_source": None}) == "upload"
    assert intake_source_for_inbox_item({"source": "upload"}) == "upload"

  def test_answers_none_for_an_item_whose_source_is_unknown_and_carries_no_context(self) -> None:
    assert intake_source_for_inbox_item({"source": "fax"}) is None


class TestInboxSourceForIntake:
  def test_keeps_the_four_doors_that_have_an_inbox_source_value_of_their_own(self) -> None:
    assert inbox_source_for_intake("intake_email") == "email"
    assert inbox_source_for_intake("mailbox") == "mail_hunt"
    assert inbox_source_for_intake("whatsapp") == "whatsapp"
    assert inbox_source_for_intake("peppol") == "peppol"

  def test_files_every_other_door_as_upload_the_value_the_check_allows(self) -> None:
    for id_ in INTAKE_SOURCE_IDS:
      if id_ not in OWN_INBOX_VALUES:
        assert inbox_source_for_intake(id_) == "upload"

  def test_round_trips_through_intake_source_from_inbox_source_for_the_four_own_values(self) -> None:
    for id_ in OWN_INBOX_VALUES:
      assert intake_source_from_inbox_source(inbox_source_for_intake(id_)) == id_
