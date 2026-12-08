"""Port of src/lib/handles/__tests__/handles.test.ts."""

import re
from typing import cast

import pytest
from api.common.handles import (
  HANDLE_RESOURCES,
  HandleType,
  normalize_handle_fields,
  normalize_handle_path,
  normalize_query_value,
  parse_handle,
  to_handle,
  type_for_field,
)

JE_ID = "0e9c41d2-a1b0-4c6f-9a3e-5b7d8c9f0a1b"
INV_ID = "7b3a0000-1111-4222-8333-444455556666"
JE = "je_0e9c41d2a1b04c6f9a3e5b7d8c9f0a1b"
INV = "inv_7b3a0000111142228333444455556666"


class TestThePrefixTable:
  def test_never_renames_reuses_or_drops_a_prefix(self) -> None:
    # Agents store handles for years. Adding a row is fine: append it here. Changing or removing one breaks every
    # stored handle of that type.
    assert {r.type: r.prefix for r in HANDLE_RESOURCES} == {
      "company": "cmp",
      "journal_entry": "je",
      "invoice": "inv",
      "supplier_invoice": "sinv",
      "customer": "cus",
      "supplier": "sup",
      "transaction": "txn",
      "document": "doc",
      "pending_operation": "pop",
      "fiscal_period": "fp",
      "employee": "emp",
      "salary_run": "srun",
      "article": "art",
      "asset": "ast",
      "dimension": "dim",
      "dimension_value": "dimv",
      "inbox_item": "inbx",
      "expense_claim": "exp",
      "cash_account": "cash",
      "payment_order": "pmt",
      "supplier_payment_batch": "spb",
      "webhook": "wh",
      "webhook_delivery": "whd",
      "operation": "op",
      "service_account": "svc",
      "api_key": "key",
      "audit_log_entry": "aud",
      "reconciliation_signoff": "rso",
      "voucher_gap_explanation": "vgap",
      "team": "team",
      "business_event": "bev",
      "sie_import": "sie",
      "accrual_schedule": "acs",
    }

  def test_keeps_prefixes_types_segments_and_field_bases_unique_and_well_formed(self) -> None:
    prefixes = [r.prefix for r in HANDLE_RESOURCES]
    assert len(set(prefixes)) == len(prefixes)
    for p in prefixes:
      assert re.fullmatch(r"[a-z]{2,5}", p)
    types = [r.type for r in HANDLE_RESOURCES]
    assert len(set(types)) == len(types)
    segments = [s for r in HANDLE_RESOURCES for s in r.segments]
    assert len(set(segments)) == len(segments)
    fields = [f for r in HANDLE_RESOURCES for f in r.fields]
    assert len(set(fields)) == len(fields)


class TestToHandleParseHandle:
  def test_round_trips_every_type(self) -> None:
    for r in HANDLE_RESOURCES:
      handle = to_handle(cast(HandleType, r.type), JE_ID)
      assert handle is not None
      assert re.fullmatch(r"[a-z]+_[0-9a-f]{32}", handle)
      assert parse_handle(handle) == {"type": r.type, "prefix": handle.split("_")[0], "uuid": JE_ID}

  def test_formats_as_prefix_and_32_lowercase_hex(self) -> None:
    assert to_handle("journal_entry", JE_ID) == JE
    assert to_handle("journal_entry", JE_ID.upper()) == JE

  def test_stamps_nothing_on_an_id_that_is_not_a_uuid(self) -> None:
    assert to_handle("invoice", "not-a-uuid") is None
    assert to_handle("invoice", None) is None
    assert to_handle("invoice", 42) is None

  def test_reads_only_well_formed_handles_of_a_known_prefix(self) -> None:
    assert parse_handle(JE_ID) is None
    assert parse_handle("foo_0e9c41d2a1b04c6f9a3e5b7d8c9f0a1b") is None
    assert parse_handle("je_0E9C41D2A1B04C6F9A3E5B7D8C9F0A1B") is None
    assert parse_handle("JE_0e9c41d2a1b04c6f9a3e5b7d8c9f0a1b") is None
    assert parse_handle("je_0e9c41d2a1b04c6f9a3e5b7d8c9f0a1") is None
    assert parse_handle(f" {JE}") is None
    assert parse_handle(f"{JE}\n") is None
    assert parse_handle(None) is None


class TestTypeForField:
  @pytest.mark.parametrize(
    ("field", "type_"),
    [
      ("journal_entry_id", "journal_entry"),
      ("journal_entry_ids", "journal_entry"),
      ("expected_journal_entry_ids", "journal_entry"),
      ("registration_journal_entry_id", "journal_entry"),
      ("invoice_id", "invoice"),
      ("credited_invoice_id", "invoice"),
      ("supplier_invoice_id", "supplier_invoice"),
      ("created_supplier_invoice_id", "supplier_invoice"),
      ("supplier_id", "supplier"),
      ("matched_supplier_id", "supplier"),
      ("customer_id", "customer"),
      ("transaction_id", "transaction"),
      ("expected_duplicate_transaction_id", "transaction"),
      ("document_id", "document"),
      ("underlag_document_id", "document"),
      ("fiscal_period_id", "fiscal_period"),
      ("period_id", "fiscal_period"),
      ("previous_period_id", "fiscal_period"),
      ("company_id", "company"),
      ("pending_operation_id", "pending_operation"),
      ("dimension_value_id", "dimension_value"),
      ("dimension_id", "dimension"),
      ("cash_account_id", "cash_account"),
      ("target_cash_account_id", "cash_account"),
      ("employee_id", "employee"),
      ("value_id", "dimension_value"),
      ("team_id", "team"),
      ("reconciliation_signoff_id", "reconciliation_signoff"),
      ("voucher_gap_explanation_id", "voucher_gap_explanation"),
      ("audit_log_entry_id", "audit_log_entry"),
    ],
  )
  def test_holds_a_typed_id(self, field: str, type_: str) -> None:
    assert type_for_field(field) == type_

  @pytest.mark.parametrize(
    "field",
    [
      "id",
      "ids",
      "operation_id",
      "connection_id",
      "external_id",
      "external_customer_id",
      "provider_transaction_id",
      "salary_run_employee_id",
      "skattekonto_transaction_id",
      "skattekonto_transaction_ids",
      "journal_entry_line_id",
      "invoice_item_id",
      "signoff_id",
      "record_id",
      "description",
      "reference",
    ],
  )
  def test_is_not_a_typed_id_field(self, field: str) -> None:
    assert type_for_field(field) is None

  def test_takes_a_surface_override_first(self) -> None:
    assert type_for_field("operation_id", {"operation_id": "pending_operation"}) == "pending_operation"
    assert type_for_field("invoice_id", {"invoice_id": None}) is None


class TestNormalizeHandleFields:
  def test_returns_the_very_same_object_when_it_holds_no_handle(self) -> None:
    body = {"journal_entry_id": JE_ID, "items": [{"invoice_id": INV_ID, "amount": 10}], "note": JE}
    r = normalize_handle_fields(body)
    assert r == {"ok": True, "value": body, "changed": False}
    assert r["ok"] and r["value"] is body

  def test_replaces_handles_of_the_field_type_nested_and_in_lists(self) -> None:
    body = {
      "journal_entry_id": JE,
      "invoice_ids": [INV, INV_ID],
      "allocations": [{"invoice_id": INV, "amount": 100}],
      "description": f"see {JE}",
      "reference": JE,
    }
    assert normalize_handle_fields(body) == {
      "ok": True,
      "changed": True,
      "value": {
        "journal_entry_id": JE_ID,
        "invoice_ids": [INV_ID, INV_ID],
        "allocations": [{"invoice_id": INV_ID, "amount": 100}],
        "description": f"see {JE}",
        "reference": JE,
      },
    }
    assert body["journal_entry_id"] == JE
    assert body["invoice_ids"] == [INV, INV_ID]

  def test_refuses_a_handle_of_another_type_naming_every_field_at_fault(self) -> None:
    r = normalize_handle_fields({"journal_entry_id": INV, "lines": [{"supplier_invoice_id": INV}]})
    assert r["ok"] is False
    mismatches = r["mismatches"]  # type: ignore[typeddict-item]
    assert len(mismatches) == 2
    assert {k: mismatches[0][k] for k in ("field", "expected_type", "expected_prefix", "received_type", "received_prefix")} == {
      "field": "journal_entry_id",
      "expected_type": "journal_entry",
      "expected_prefix": "je",
      "received_type": "invoice",
      "received_prefix": "inv",
    }
    assert (mismatches[1]["field"], mismatches[1]["expected_prefix"], mismatches[1]["received_prefix"]) == ("lines.0.supplier_invoice_id", "sinv", "inv")
    assert mismatches[0]["message"] == (
      "journal_entry_id takes a journal entry id (a je_ handle or a plain UUID); the inv_ handle sent names a customer invoice."
    )

  def test_leaves_a_handle_with_an_unknown_prefix_to_field_validation(self) -> None:
    body = {"invoice_id": "zz_7b3a0000111142228333444455556666"}
    assert normalize_handle_fields(body) == {"ok": True, "value": body, "changed": False}


class TestNormalizeQueryValue:
  def test_replaces_a_handle_and_a_comma_list_of_handles_on_ids(self) -> None:
    assert normalize_query_value("customer_id", "cus_7b3a0000111142228333444455556666") == {"value": INV_ID, "changed": True}
    assert normalize_query_value("journal_entry_ids", f"{JE},{INV_ID}") == {"value": f"{JE_ID},{INV_ID}", "changed": True}

  def test_leaves_plain_values_and_untyped_keys_alone(self) -> None:
    assert normalize_query_value("customer_id", INV_ID) == {"value": INV_ID, "changed": False}
    assert normalize_query_value("q", JE) == {"value": JE, "changed": False}

  def test_refuses_a_wrong_type_handle(self) -> None:
    r = normalize_query_value("customer_id", INV)
    assert "mismatches" in r
    assert r["mismatches"][0]["expected_prefix"] == "cus"  # type: ignore[typeddict-item]


class TestNormalizeHandlePath:
  COMPANY = "8fd5b1f4-0000-4000-8000-000000000001"
  CMP = "cmp_8fd5b1f4000040008000000000000001"

  def test_types_each_parameter_by_the_collection_segment_before_it(self) -> None:
    assert normalize_handle_path(f"/api/v1/companies/{self.CMP}/journal-entries/{JE}/reverse") == {
      "ok": True,
      "changed": True,
      "value": f"/api/v1/companies/{self.COMPANY}/journal-entries/{JE_ID}/reverse",
    }

  def test_leaves_a_path_without_handles_exactly_as_it_was(self) -> None:
    path = f"/api/v1/companies/{self.COMPANY}/reconciliation/accounts/bank:{JE_ID}/items"
    assert normalize_handle_path(path) == {"ok": True, "value": path, "changed": False}

  def test_refuses_a_handle_of_another_type_in_a_typed_segment(self) -> None:
    r = normalize_handle_path(f"/api/v1/companies/{self.COMPANY}/journal-entries/{INV}")
    assert r["ok"] is False
    m = r["mismatches"][0]  # type: ignore[typeddict-item]
    assert (m["field"], m["expected_prefix"], m["received_prefix"]) == ("path.journal-entries", "je", "inv")

  def test_refuses_any_handle_where_the_parameter_takes_a_plain_uuid_only(self) -> None:
    r = normalize_handle_path(f"/api/v1/companies/{self.COMPANY}/employees/{JE_ID}/benefits/{JE}")
    assert r["ok"] is False
    m = r["mismatches"][0]  # type: ignore[typeddict-item]
    assert (m["field"], m["expected_type"], m["expected_prefix"]) == ("path.benefits", None, None)
    assert m["message"] == "path.benefits takes a plain UUID; the je_ handle sent names a journal entry."
