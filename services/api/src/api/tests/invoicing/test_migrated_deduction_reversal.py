"""Port of src/lib/invoices/__tests__/migrated-deduction-reversal.test.ts: what the two hooks make of the answer of
revert_migrated_invoice_deduction, which test_pg_migrated_invoice_deduction.py runs against Postgres."""

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from api.bookkeeping.service import MigratedDeductionHeldByRequestError
from api.invoices import migrated_deduction_reversal
from api.invoices.migrated_deduction_reversal import assert_migrated_deduction_reversible, sync_migrated_deduction_after_reversal
from api.invoices.migrated_deduction_rpc import RevertResult
from api.parties.rpc import RpcError

pytestmark = pytest.mark.asyncio

SESSION: Any = object()
ENTRY = {"id": "je-reclass", "source_id": "inv-1"}
WITHOUT_SOURCE = {"id": "je-reclass", "source_id": None}


@pytest.fixture
def revert(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  mock = AsyncMock()
  monkeypatch.setattr(migrated_deduction_reversal.migrated_deduction_rpc, "revert_migrated_invoice_deduction", mock)
  return mock


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> Mock:
  mock = Mock()
  monkeypatch.setattr(migrated_deduction_reversal, "_log", mock)
  return mock


class TestAssertMigratedDeductionReversible:
  async def test_passes_when_the_check_answers_ok_asking_in_check_only_mode(self, revert: AsyncMock, log: Mock) -> None:
    revert.return_value = RevertResult(ok=True)
    await assert_migrated_deduction_reversible(SESSION, "company-1", ENTRY)
    revert.assert_awaited_once_with(SESSION, "company-1", "inv-1", "je-reclass", check_only=True)
    assert log.mock_calls == []

  async def test_raises_held_by_request_while_a_begaran_holds_the_invoice(self, revert: AsyncMock) -> None:
    revert.return_value = RevertResult(ok=False, code="HELD_BY_REQUEST")
    with pytest.raises(MigratedDeductionHeldByRequestError) as refusal:
      await assert_migrated_deduction_reversible(SESSION, "company-1", ENTRY)
    assert (refusal.value.invoiceId, refusal.value.code) == ("inv-1", "MIGRATED_DEDUCTION_HELD_BY_REQUEST")

  async def test_raises_the_rpc_error_an_unverifiable_reversal_is_not_reversible(self, revert: AsyncMock) -> None:
    revert.side_effect = error = RpcError("connection reset", "08006")
    with pytest.raises(RpcError) as raised:
      await assert_migrated_deduction_reversible(SESSION, "company-1", ENTRY)
    assert raised.value is error

  async def test_warns_and_lets_the_storno_through_on_any_other_refusal(self, revert: AsyncMock, log: Mock) -> None:
    revert.return_value = RevertResult(ok=False, code="INVOICE_NOT_FOUND")
    await assert_migrated_deduction_reversible(SESSION, "company-1", ENTRY)
    log.warning.assert_called_once()
    assert log.warning.call_args.kwargs == {"entryId": "je-reclass", "invoiceId": "inv-1", "code": "INVOICE_NOT_FOUND"}

  async def test_asks_nothing_for_a_voucher_without_a_source_invoice(self, revert: AsyncMock) -> None:
    await assert_migrated_deduction_reversible(SESSION, "company-1", WITHOUT_SOURCE)
    revert.assert_not_awaited()


class TestSyncMigratedDeductionAfterReversal:
  async def test_reverts_the_invoice_and_logs_the_revert(self, revert: AsyncMock, log: Mock) -> None:
    revert.return_value = RevertResult(ok=True, reverted=True, status="sent")
    await sync_migrated_deduction_after_reversal(SESSION, "company-1", ENTRY)
    revert.assert_awaited_once_with(SESSION, "company-1", "inv-1", "je-reclass")
    log.info.assert_called_once()
    log.error.assert_not_called()

  async def test_logs_and_returns_on_a_refusal_the_storno_stands(self, revert: AsyncMock, log: Mock) -> None:
    revert.return_value = RevertResult(ok=False, code="HELD_BY_REQUEST")
    await sync_migrated_deduction_after_reversal(SESSION, "company-1", ENTRY)
    log.error.assert_called_once()
    assert log.error.call_args.kwargs == {"entryId": "je-reclass", "invoiceId": "inv-1", "code": "HELD_BY_REQUEST"}
    log.info.assert_not_called()

  async def test_logs_and_returns_on_an_rpc_error(self, revert: AsyncMock, log: Mock) -> None:
    revert.side_effect = RpcError("deadlock detected", "40P01")
    await sync_migrated_deduction_after_reversal(SESSION, "company-1", ENTRY)
    log.error.assert_called_once()
    assert "deadlock detected" in log.error.call_args.kwargs["error"]

  async def test_stays_quiet_when_the_invoice_had_nothing_to_revert(self, revert: AsyncMock, log: Mock) -> None:
    revert.return_value = RevertResult(ok=True)
    await sync_migrated_deduction_after_reversal(SESSION, "company-1", ENTRY)
    assert log.mock_calls == []

  async def test_asks_nothing_for_a_voucher_without_a_source_invoice(self, revert: AsyncMock) -> None:
    await sync_migrated_deduction_after_reversal(SESSION, "company-1", WITHOUT_SOURCE)
    revert.assert_not_awaited()
