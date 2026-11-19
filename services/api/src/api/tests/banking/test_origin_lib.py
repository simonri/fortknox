"""Port of src/lib/transactions/__tests__/origin.test.ts (10, the it.each one parametrized case): is_imported_transaction
(api.transactions.origin, ported early by banking.api.01)."""

import pytest
from api.transactions.origin import is_imported_transaction


class TestImportedIgnoreOnlyNeverDeletable:
  def test_treats_a_row_with_a_live_bank_connection_as_imported(self) -> None:
    assert is_imported_transaction({"bank_connection_id": "bc-1", "import_source": None}) is True

  def test_treats_a_row_with_a_bank_connection_as_imported_even_if_import_source_looks_in_app(self) -> None:
    # The bank link wins: a PSD2 row is imported regardless of the source tag.
    assert is_imported_transaction({"bank_connection_id": "bc-1", "import_source": "manual"}) is True

  def test_treats_enable_banking_sync_rows_as_imported(self) -> None:
    assert is_imported_transaction({"bank_connection_id": None, "import_source": "enable_banking"}) is True

  def test_treats_camt053_bank_file_imports_as_imported(self) -> None:
    assert is_imported_transaction({"bank_connection_id": None, "import_source": "camt053"}) is True

  @pytest.mark.parametrize("source", ["csv_nordea", "csv_lunar", "csv_seb"])
  def test_treats_csv_bank_file_import_as_imported(self, source: str) -> None:
    assert is_imported_transaction({"bank_connection_id": None, "import_source": source}) is True

  def test_treats_an_unknown_future_import_source_as_imported_safe_default(self) -> None:
    assert is_imported_transaction({"bank_connection_id": None, "import_source": "some_new_feed"}) is True


class TestUserCreatedDeletableWhenUnbooked:
  def test_treats_a_null_source_with_no_bank_link_as_user_created_manual_add(self) -> None:
    assert is_imported_transaction({"bank_connection_id": None, "import_source": None}) is False

  def test_treats_create_from_document_manual_as_user_created(self) -> None:
    assert is_imported_transaction({"bank_connection_id": None, "import_source": "manual"}) is False

  def test_treats_mcp_agent_created_rows_as_user_created(self) -> None:
    assert is_imported_transaction({"bank_connection_id": None, "import_source": "mcp"}) is False

  def test_tolerates_omitted_undefined_origin_fields(self) -> None:
    assert is_imported_transaction({}) is False
