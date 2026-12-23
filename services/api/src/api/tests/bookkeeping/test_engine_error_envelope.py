"""The structured-error envelope of the engine's RPC wrappers (bookkeeping.api.05 fix round, DECISIONS 2026-11-16).

Accounted's BookkeepingDatabaseError carries no cause, so getStructuredError reads it as itself: code
BOOKKEEPING_DATABASE_ERROR (or the conflict code of a PT409 refusal) and its own message. In Python a raise chained
`from e` on an RpcError would hand as_js the RpcError's SQLSTATE one __cause__ hop down, and the MCP/agent envelope
would read as the raw driver error (UNKNOWN_ERROR and the driver text). Each wrapper here is refused with an RpcError
and the envelope must be the typed error's.
"""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from api.assets import service as assets
from api.bookkeeping import engine, journal_rpc
from api.bookkeeping.service import BookkeepingDatabaseError
from api.common.errors import error_response, get_structured_error
from api.sie import service as sie
from api.tests.bookkeeping.engine_api05 import seeded
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

JOB = {"company_id": "c", "id": "job-1", "worker_id": "w", "job_attempt": 1, "job_kind": "import"}


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


def refusing(message: str, code: str) -> Callable[..., Awaitable[Any]]:
  async def rpc(*args: Any, **kwargs: Any) -> Any:
    raise journal_rpc.RpcError(message, code)

  return rpc


async def call_allocate_voucher_number(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, message: str, code: str) -> None:
  monkeypatch.setattr(journal_rpc, "next_voucher_number", refusing(message, code))
  s = await seeded(session)
  await engine.allocate_voucher_number(session, s.company_id, s.fiscal_period_id)


async def call_commit_entry(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, message: str, code: str) -> None:
  monkeypatch.setattr(journal_rpc, "commit_journal_entry", refusing(message, code))
  s = await seeded(session)
  await engine.commit_entry(session, s.company_id, s.user_id, "00000000-0000-4000-8000-000000000001")


async def call_commit_sie_import_chunk(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, message: str, code: str) -> None:
  monkeypatch.setattr(sie, "import_sie_chunk", refusing(message, code))
  await engine.commit_sie_import_chunk(session, JOB, 0, "vouchers")


async def call_reverse_sie_import_chunk(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, message: str, code: str) -> None:
  monkeypatch.setattr(sie, "undo_sie_import_chunk", refusing(message, code))
  await engine.reverse_sie_import_chunk(session, JOB)


async def call_reverse_sie_duplicate_repair_chunk(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, message: str, code: str) -> None:
  monkeypatch.setattr(sie, "undo_sie_duplicate_repair_chunk", refusing(message, code))
  await engine.reverse_sie_import_chunk(session, {**JOB, "job_kind": "duplicate_repair"})


async def call_commit_asset_disposal(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, message: str, code: str) -> None:
  monkeypatch.setattr(journal_rpc, "commit_asset_disposal", refusing(message, code))
  s = await seeded(session)
  await engine.commit_asset_disposal(session, s.company_id, s.user_id, None, {"asset_id": "aaaaaaaa-0000-4000-8000-000000000001"})


async def call_create_asset_depreciation_entry(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, message: str, code: str) -> None:
  monkeypatch.setattr(assets, "commit_asset_depreciation", refusing(message, code))
  s = await seeded(session, "7832", "1229")
  entry = {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-12-31",
    "description": "Planenlig avskrivning 2026: Maskin",
    "source_type": "year_end",
    "lines": [
      {"account_number": "7832", "debit_amount": 20000, "credit_amount": 0},
      {"account_number": "1229", "debit_amount": 0, "credit_amount": 20000},
    ],
  }
  link = {"asset_id": "aaaaaaaa-0000-4000-8000-000000000001", "planned_depreciation": 20000, "opening_accumulated_depreciation": 0}
  await engine.create_asset_depreciation_entry(session, s.company_id, s.user_id, entry, link)


async def call_replace_opening_balance_entry(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, message: str, code: str) -> None:
  monkeypatch.setattr(sie, "commit_opening_balance_replacement", refusing(message, code))
  s = await seeded(session, "1930", "2010")
  replacement = {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-01-01",
    "description": "Replacement opening balance",
    "source_type": "opening_balance",
    "voucher_series": "A",
    "lines": [
      {"account_number": "1930", "debit_amount": 150, "credit_amount": 0},
      {"account_number": "2010", "debit_amount": 0, "credit_amount": 150},
    ],
  }
  await engine.replace_opening_balance_entry(session, s.company_id, s.user_id, "old-entry", replacement)


Call = Callable[[AsyncSession, pytest.MonkeyPatch, str, str], Awaitable[None]]

# (wrapper, operation, whether the TS passed error.code on, so a PT409 refusal keeps its conflict code)
WRAPPERS: list[tuple[Call, str, bool]] = [
  (call_allocate_voucher_number, "get_next_voucher_number", False),
  (call_commit_entry, "commit_entry", True),
  (call_commit_sie_import_chunk, "import_sie_chunk", False),
  (call_reverse_sie_import_chunk, "undo_sie_import_chunk", False),
  (call_reverse_sie_duplicate_repair_chunk, "undo_sie_duplicate_repair_chunk", False),
  (call_commit_asset_disposal, "commit_asset_disposal", True),
  (call_create_asset_depreciation_entry, "commit_asset_depreciation", True),
  (call_replace_opening_balance_entry, "replace_opening_balance", True),
]
IDS = [operation for _, operation, _ in WRAPPERS]


@pytest.mark.parametrize(("call", "operation", "keeps_code"), WRAPPERS, ids=IDS)
async def test_a_p0001_refusal_surfaces_as_bookkeeping_database_error(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, call: Call, operation: str, keeps_code: bool
) -> None:
  with pytest.raises(BookkeepingDatabaseError) as raised:
    await call(session, monkeypatch, "boom", "P0001")
  error = raised.value
  assert error.__cause__ is None
  assert error.operation == operation
  structured = get_structured_error(error)
  assert structured.code == "BOOKKEEPING_DATABASE_ERROR"
  assert structured.message_en == f'Database operation "{operation}" failed: boom'
  assert error_response(error).status_code == 500


@pytest.mark.parametrize(("call", "operation", "keeps_code"), WRAPPERS, ids=IDS)
async def test_a_pt409_refusal_surfaces_as_its_conflict_code(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, call: Call, operation: str, keeps_code: bool
) -> None:
  with pytest.raises(BookkeepingDatabaseError) as registered:
    await call(session, monkeypatch, "BANK_BOOKING_SOURCE_CHANGED", "PT409")
  # The TS's getNextVoucherNumber and the SIE chunk wrappers threw with the message only: no pgCode, no conflict code.
  assert get_structured_error(registered.value).code == ("BANK_BOOKING_SOURCE_CHANGED" if keeps_code else "BOOKKEEPING_DATABASE_ERROR")


@pytest.mark.parametrize(("call", "operation", "keeps_code"), [w for w in WRAPPERS if w[2]], ids=[w[1] for w in WRAPPERS if w[2]])
async def test_an_unregistered_pt409_name_surfaces_as_conflict(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, call: Call, operation: str, keeps_code: bool
) -> None:
  with pytest.raises(BookkeepingDatabaseError) as raised:
    await call(session, monkeypatch, "SOMETHING_ELSE_CHANGED", "PT409")
  assert get_structured_error(raised.value).code == "CONFLICT"
