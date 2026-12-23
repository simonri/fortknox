"""Port of src/lib/bookkeeping/__tests__/voucher-warnings-guard.test.ts (6 cases): the confirm-before-posting guard's
third source of warnings, the blocks' own. The plausibility and duplicate halves have their own tests
(test_voucher_plausibility.py, test_voucher_duplicate_check.py)."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from api.bookkeeping import voucher_duplicate_check
from api.bookkeeping.voucher_warnings_guard import run_voucher_warnings_guard
from api.common.composition import voucher_block_warnings
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMPANY = uuid4()
LINES = [
  {"account_number": "6540", "debit_amount": 400, "credit_amount": 0},
  {"account_number": "2641", "debit_amount": 100, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 500},
]
FILED = {
  "code": "VAT_PERIOD_ALREADY_FILED",
  "message_sv": "Verifikationen ändrar momsen i en period som redan är deklarerad: 2026-Q3 (inlämnad 2026-11-11).",
  "message_en": "The voucher changes the VAT of a period already declared: 2026-Q3 (filed 2026-11-11).",
  "details": {"entry_date": "2026-09-27", "filed_periods": []},
}


@pytest.fixture
def warn(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  warn = AsyncMock(return_value=None)
  monkeypatch.setattr(voucher_block_warnings, "VOUCHER_BLOCK_WARNINGS", (SimpleNamespace(id="vat-period-already-filed", module="vat", warn=warn),))
  monkeypatch.setattr(voucher_duplicate_check, "detect_voucher_duplicates", AsyncMock(return_value=[]))
  return warn


def voucher(**fields: Any) -> Any:
  return {"entry_date": "2026-09-27", "description": "Loopia", "lines": LINES, **fields}


class TestTheBlocksWarnings:
  async def test_refuses_until_a_blocks_warning_is_confirmed_then_passes_it_on_as_acknowledged(self, session: AsyncSession, warn: AsyncMock) -> None:
    warn.return_value = FILED
    refused = await run_voucher_warnings_guard(session, COMPANY, voucher(), Mock())
    assert refused == {"ok": False, "code": "VOUCHER_NEEDS_CONFIRMATION", "details": {"warnings": [FILED]}}
    confirmed = await run_voucher_warnings_guard(session, COMPANY, voucher(), Mock(), acknowledged=["VAT_PERIOD_ALREADY_FILED"])
    assert confirmed == {"ok": True, "acknowledged": [FILED]}

  async def test_asks_the_block_about_a_new_verifikat_with_its_own_date_and_no_original(self, session: AsyncSession, warn: AsyncMock) -> None:
    await run_voucher_warnings_guard(session, COMPANY, voucher(), Mock())
    warn.assert_awaited_once_with(session, COMPANY, {"entry_date": "2026-09-27", "lines": LINES, "replaces": None})

  async def test_asks_the_block_about_a_rattelse_without_its_own_date_on_its_originals_date(self, session: AsyncSession, warn: AsyncMock) -> None:
    replaces = {"entry_date": "2026-09-27", "lines": LINES}
    await run_voucher_warnings_guard(session, COMPANY, voucher(entry_date="", description="", replaces=replaces), Mock(), check_duplicates=False)
    warn.assert_awaited_once_with(session, COMPANY, {"entry_date": "2026-09-27", "lines": LINES, "replaces": replaces})

  async def test_still_asks_the_block_when_the_door_skips_the_duplicate_half(self, session: AsyncSession, warn: AsyncMock) -> None:
    warn.return_value = FILED
    result = await run_voucher_warnings_guard(session, COMPANY, voucher(), Mock(), check_duplicates=False)
    assert result["ok"] is False

  async def test_never_lets_a_block_that_cannot_tell_stop_a_booking(self, session: AsyncSession, warn: AsyncMock) -> None:
    warn.side_effect = RuntimeError("filing record unreadable")
    log = Mock()
    result = await run_voucher_warnings_guard(session, COMPANY, voucher(), log)
    assert result == {"ok": True, "acknowledged": []}
    log.warning.assert_called_once_with("voucher block warning vat-period-already-filed failed (continuing)", error="filing record unreadable")

  async def test_keeps_a_plausibility_warning_and_a_block_warning_as_two_things_to_confirm(self, session: AsyncSession, warn: AsyncMock) -> None:
    warn.return_value = FILED
    # Reverse-charge output VAT with no input side: REVERSE_CHARGE_ONE_SIDED.
    one_sided = [
      {"account_number": "6540", "debit_amount": 156.24, "credit_amount": 0},
      {"account_number": "2614", "debit_amount": 39.06, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 195.3},
    ]
    half = await run_voucher_warnings_guard(session, COMPANY, voucher(lines=one_sided), Mock(), acknowledged=["REVERSE_CHARGE_ONE_SIDED"])
    assert half["ok"] is False
    assert [w["code"] for w in half["details"]["warnings"]] == ["REVERSE_CHARGE_ONE_SIDED", "VAT_PERIOD_ALREADY_FILED"]
