"""Ports of src/lib/composition/__tests__/unbooked-bank-lines.test.ts (4), reconciliation-signoffs.test.ts (4) and
closing-reconciliation.test.ts (6).

Each plug-in is static wiring: owned by the module of the leaves it calls, importing only those leaves (and the contract
type, which the TS imported as a type), and calling them unchanged with the arguments the caller passed. The leaves are
replaced on their own modules, as the TS mocked them. `module` is Accounted's lib/modules id of the leaves
(moduleForLibPath, not ported yet: the expected id is spelled out).
"""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.common.composition.closing_reconciliation import CLOSING_RECONCILIATION
from api.common.composition.reconciliation_signoffs import RECONCILIATION_SIGNOFFS
from api.common.composition.unbooked_bank_lines import UNBOOKED_BANK_LINES
from api.reconciliation import accounts, attachments_store, manual_reconciliation, schemas, signoff_store
from api.tests.platform.composition_helpers import api_imports, is_frozen
from api.transactions import unbooked

pytestmark = pytest.mark.asyncio

SESSION: Any = object()


class TestUnbookedBankLines:
  async def test_is_frozen_owned_by_the_module_of_its_leaf_and_imports_only_that_leaf(self) -> None:
    assert is_frozen(UNBOOKED_BANK_LINES)
    assert UNBOOKED_BANK_LINES.module == "transactions"
    assert api_imports("api.common.composition.unbooked_bank_lines") - {"api.bookkeeping.unbooked_bank_lines"} == {"api.transactions.unbooked"}

  async def test_count_with_the_same_arguments_its_result_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
    counts = {"total": 3, "untriaged": 2, "business_unbooked": 1}
    leaf = AsyncMock(return_value=counts)
    monkeypatch.setattr(unbooked, "count_unbooked_bank_transactions", leaf)
    assert await UNBOOKED_BANK_LINES.count(SESSION, "company-1", from_date="2026-03-01", to_date="2026-03-31") is counts
    leaf.assert_awaited_once_with(SESSION, "company-1", from_date="2026-03-01", to_date="2026-03-31")

  async def test_count_passes_no_range_when_the_ledger_passes_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
    leaf = AsyncMock(return_value={"total": 0, "untriaged": 0, "business_unbooked": 0})
    monkeypatch.setattr(unbooked, "count_unbooked_bank_transactions", leaf)
    await UNBOOKED_BANK_LINES.count(SESSION, "company-1")
    leaf.assert_awaited_once_with(SESSION, "company-1")

  async def test_count_passes_a_failure_through_untouched_so_the_lock_guard_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
    failure = RuntimeError("untriaged transaction count failed: timeout")
    monkeypatch.setattr(unbooked, "count_unbooked_bank_transactions", AsyncMock(side_effect=failure))
    with pytest.raises(RuntimeError) as caught:
      await UNBOOKED_BANK_LINES.count(SESSION, "company-1")
    assert caught.value is failure


class TestReconciliationSignoffs:
  async def test_is_frozen_owned_by_the_module_of_its_leaves_and_imports_only_those_leaves(self) -> None:
    assert is_frozen(RECONCILIATION_SIGNOFFS)
    assert RECONCILIATION_SIGNOFFS.module == "transactions"
    imported = api_imports("api.common.composition.reconciliation_signoffs") - {"api.reports.reconciliation_signoffs"}
    assert imported == {"api.reconciliation.schemas", "api.reconciliation.signoff_store"}

  async def test_latest_its_result_and_its_failure_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
    signoffs = {"bank:ca-1": {"through_date": "2026-08-31"}}
    leaf = AsyncMock(return_value=signoffs)
    monkeypatch.setattr(signoff_store, "get_latest_signoffs", leaf)
    assert await RECONCILIATION_SIGNOFFS.latest(SESSION, "company-1") is signoffs
    leaf.assert_awaited_once_with(SESSION, "company-1")

    failure = RuntimeError("Kunde inte hämta avstämningssigneringar: timeout")
    leaf.side_effect = failure
    with pytest.raises(RuntimeError) as caught:
      await RECONCILIATION_SIGNOFFS.latest(SESSION, "company-1")
    assert caught.value is failure

  async def test_from_row_map_signoff_row_ore_rounding_included(self) -> None:
    row = {
      "id": "s1",
      "account_key": "manual:2350",
      "through_date": "2026-12-31",
      "external_balance": "-250000.004",
      "ledger_balance": -250000,
      "unexplained_difference": None,
      "note": None,
      "signed_by": "u1",
      "signed_at": "2027-01-10T08:00:00Z",
      "reopened_at": None,
      "reopened_by": None,
      "reopen_reason": None,
    }
    assert RECONCILIATION_SIGNOFFS.from_row(row) == signoff_store.map_signoff_row(row)
    assert RECONCILIATION_SIGNOFFS.from_row(row)["external_balance"] == -250000

  async def test_bank_account_key_the_key_a_cash_account_is_filed_under(self) -> None:
    assert RECONCILIATION_SIGNOFFS.bank_account_key("ca-1") == schemas.bank_account_key("ca-1")
    assert RECONCILIATION_SIGNOFFS.bank_account_key("ca-1") == "bank:ca-1"


class TestClosingReconciliation:
  async def test_is_frozen_owned_by_the_module_of_its_leaves_and_imports_only_those_leaves(self) -> None:
    assert is_frozen(CLOSING_RECONCILIATION)
    assert CLOSING_RECONCILIATION.module == "transactions"
    imported = api_imports("api.common.composition.closing_reconciliation") - {"api.reports.closing_reconciliation"}
    assert imported == {"api.reconciliation.accounts", "api.reconciliation.attachments_store", "api.reconciliation.manual_reconciliation"}

  async def test_list_accounts_with_the_same_arguments_its_result_and_failure_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"account_key": "manual:2350"}]
    leaf = AsyncMock(return_value=rows)
    monkeypatch.setattr(accounts, "list_reconciliation_accounts", leaf)
    options = {"today": "2026-12-31", "window_from": "2026-01-01", "window_to": "2026-12-31"}
    assert await CLOSING_RECONCILIATION.list_accounts(SESSION, "company-1", **options) is rows
    leaf.assert_awaited_once_with(SESSION, "company-1", **options)

    failure = RuntimeError("Kunde inte hämta kassakonton: timeout")
    leaf.side_effect = failure
    with pytest.raises(RuntimeError) as caught:
      await CLOSING_RECONCILIATION.list_accounts(SESSION, "company-1", **options)
    assert caught.value is failure

  async def test_balance_sheet_snapshot_with_the_as_of_date(self, monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = {"as_of": "2026-12-31"}
    leaf = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(manual_reconciliation, "load_balance_sheet_snapshot", leaf)
    assert await CLOSING_RECONCILIATION.balance_sheet_snapshot(SESSION, "company-1", "2026-12-31") is snapshot
    leaf.assert_awaited_once_with(SESSION, "company-1", "2026-12-31")

  async def test_specification_amounts_with_the_snapshot_and_only_accounts(self, monkeypatch: pytest.MonkeyPatch) -> None:
    amounts = {"1510": {"amount": 11500, "unconverted_fx_count": 0}}
    leaf = AsyncMock(return_value=amounts)
    monkeypatch.setattr(manual_reconciliation, "load_specification_amounts", leaf)
    snapshot: Any = {"as_of": "2026-12-31"}
    only = {"1510"}
    assert await CLOSING_RECONCILIATION.specification_amounts(SESSION, "company-1", snapshot, only) is amounts
    leaf.assert_awaited_once_with(SESSION, "company-1", snapshot, only)

  async def test_specification_providers_specification_providers_itself(self) -> None:
    assert CLOSING_RECONCILIATION.specification_providers is manual_reconciliation.SPECIFICATION_PROVIDERS

  async def test_attachment_rows_in_range_with_the_same_arguments(self, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"id": "a1"}]
    leaf = AsyncMock(return_value=rows)
    monkeypatch.setattr(attachments_store, "list_attachment_rows_in_range", leaf)
    assert await CLOSING_RECONCILIATION.attachment_rows_in_range(SESSION, "company-1", "2026-01-01", "2026-12-31", include_removed=True) is rows
    leaf.assert_awaited_once_with(SESSION, "company-1", "2026-01-01", "2026-12-31", include_removed=True)
