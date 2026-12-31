"""Port of src/lib/arkiv/__tests__/folders.test.ts."""

import pytest
from api.arkiv.folders import FOLDER_ORDER, FolderQuery, folder_for, folder_query, folders_from_counts, open_by_default
from api.documents.classify.taxonomy import DOC_TYPES


def test_puts_every_type_on_one_shelf_a_booked_document_with_no_type_on_its_own_and_the_untyped_last() -> None:
  shelves = {
    "agreement.loan": "agreements",
    "registration.bolagsverket": "authority",
    "filing.bolagsverket": "authority",
    "decision.skatteverket": "authority",
    "minutes.agm": "corporate",
    "share_subscription_list": "corporate",
    "annual_report": "corporate",
    "receipt": "receipts",
    "supplier_invoice": "supplier_invoices",
    "credit_note": "supplier_invoices",
    "customer_invoice": "customer_invoices",
    "bank_statement": "bank_statements",
    "tax_account_statement": "bank_statements",
    "other": "other",
    "": "untyped",
  }
  assert {t: folder_for(t) for t in shelves} == shelves
  assert folder_for(None) == "untyped"
  assert folder_for(None, True) == "booked"
  assert folder_for("receipt", True) == "receipts"
  assert FOLDER_ORDER[-2:] == ("booked", "untyped")


@pytest.mark.parametrize(("count", "opens"), [(200, False), (3, True), (7, True), (174, False)])
def test_opens_a_folder_only_while_small(count: int, opens: bool) -> None:
  assert open_by_default(count) is opens


def test_asks_every_folder_for_exactly_its_own_types() -> None:
  assert folder_query("receipts") == FolderQuery("in", ["receipt"])
  assert set(folder_query("supplier_invoices").types or []) == {"supplier_invoice", "credit_note"}
  assert folder_query("untyped") == FolderQuery("untyped", None)
  assert folder_query("booked") == FolderQuery("booked", None)
  other = folder_query("other")
  assert other.mode == "not_in"
  # Every known type lands in exactly one folder: the other folder excludes all the rest and nothing of its own.
  assert set(other.types or []) == {t for t in DOC_TYPES if folder_for(t) != "other"}


def test_sums_the_database_counts_into_folders_in_order_the_mix_most_common_first_empty_folders_left_out() -> None:
  assert folders_from_counts(
    [
      {"doc_type": "credit_note", "n": 2},
      {"doc_type": "supplier_invoice", "n": 30},
      {"doc_type": "supplier_invoice", "booked": True, "n": 4},
      {"doc_type": None, "n": 5},
      {"doc_type": None, "booked": True, "n": 2170},
      {"doc_type": "receipt", "n": 0},
    ]
  ) == [
    {"key": "supplier_invoices", "count": 36, "types": [{"doc_type": "supplier_invoice", "count": 34}, {"doc_type": "credit_note", "count": 2}]},
    {"key": "booked", "count": 2170, "types": []},
    {"key": "untyped", "count": 5, "types": []},
  ]
