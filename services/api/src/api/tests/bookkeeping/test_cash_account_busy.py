"""Port of src/lib/bookkeeping/__tests__/cash-account-busy.test.ts (6 cases)."""

from typing import Any

import pytest
from api.bookkeeping.cash_account_busy import CASH_ACCOUNT_BUSY_RETRY, is_cash_account_busy, retry_while_cash_account_busy
from api.bookkeeping.service import BookkeepingDatabaseError

BUSY = {"error": {"message": "CASH_ACCOUNT_OPERATION_BUSY"}}


@pytest.fixture(autouse=True)
def _no_real_waits(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(CASH_ACCOUNT_BUSY_RETRY, "delays_ms", [0, 0, 0, 0])


class _Attempt:
  """vi.fn(): one queued outcome per call, the last repeated."""

  def __init__(self, *outcomes: dict[str, Any]) -> None:
    self.outcomes = list(outcomes)
    self.calls = 0

  async def __call__(self) -> dict[str, Any]:
    outcome = self.outcomes[min(self.calls, len(self.outcomes) - 1)]
    self.calls += 1
    return outcome


def _busy(outcome: dict[str, Any]) -> bool:
  return is_cash_account_busy(outcome["error"])


class TestIsCashAccountBusy:
  def test_reads_the_refusal_the_guards_raise(self) -> None:
    assert is_cash_account_busy({"code": "PT409", "message": "CASH_ACCOUNT_OPERATION_BUSY", "details": None, "hint": None}) is True

  def test_reads_the_engine_wrapping_of_the_same_refusal(self) -> None:
    assert is_cash_account_busy(BookkeepingDatabaseError("create_reversal_lines", "CASH_ACCOUNT_OPERATION_BUSY", "PT409")) is True

  def test_is_false_for_other_refusals_and_for_nothing(self) -> None:
    assert is_cash_account_busy({"code": "PT409", "message": "BANK_ANCHOR_SETTLEMENT_CHANGED"}) is False
    assert is_cash_account_busy(RuntimeError("network")) is False
    assert is_cash_account_busy(None) is False


@pytest.mark.asyncio
class TestRetryWhileCashAccountBusy:
  async def test_returns_the_first_outcome_that_is_not_busy(self) -> None:
    attempt = _Attempt(BUSY, {"error": None, "data": [1]})
    assert await retry_while_cash_account_busy(attempt, _busy) == {"error": None, "data": [1]}
    assert attempt.calls == 2

  async def test_does_not_retry_an_outcome_that_was_never_busy(self) -> None:
    attempt = _Attempt({"error": {"message": "Update failed"}})
    await retry_while_cash_account_busy(attempt, _busy)
    assert attempt.calls == 1

  async def test_gives_up_after_the_configured_waits_with_the_last_outcome(self) -> None:
    attempt = _Attempt(BUSY)
    assert _busy(await retry_while_cash_account_busy(attempt, _busy)) is True
    # The first try plus one per configured wait.
    assert attempt.calls == 5
