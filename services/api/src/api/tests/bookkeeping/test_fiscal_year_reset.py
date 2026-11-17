"""Port of src/lib/core/bookkeeping/__tests__/fiscal-year-reset.test.ts (8 cases): the api.bookkeeping.fiscal_year_reset
wrapper's envelope mapping (service result -> typed outcome), the fail-closed default code, and that the execution
passes the authorising user explicitly.

The guards themselves live in the reset services (Accounted's RPCs, api.bookkeeping.fiscal_year_reset_rpc) and are
pinned against real Postgres elsewhere. As in Accounted, the services are replaced here: Accounted mocked
supabase.rpc and the bulk-delete client (rpcClientForBulkDelete), which has no Fortknox counterpart (there is no
service-role client; the service takes `user_id` directly). A transport error is a DBAPIError from the service.
"""

from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import fiscal_year_reset, service
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMPANY = uuid4()
PERIOD = uuid4()
USER = uuid4()

SNAPSHOT: dict[str, Any] = {
  "ok": True,
  "eligible": True,
  "blockers": [],
  "period": {"id": "period-1", "name": "2026", "period_start": "2026-01-01", "period_end": "2026-12-31"},
  "counts": {"vouchers": 7, "documents_to_detach": 2},
  "next_period": {"id": "period-2", "name": "2027", "has_opening_balances": True},
}


class _Nested:
  async def __aenter__(self) -> None:
    return None

  async def __aexit__(self, *exc: Any) -> bool:
    return False


class _Session:
  def begin_nested(self) -> _Nested:
    return _Nested()


SESSION: AsyncSession = _Session()  # type: ignore[assignment]


def _boom() -> DBAPIError:
  return DBAPIError("SELECT 1", {}, Exception("boom"))


@pytest.fixture
def calls() -> list[tuple[str, tuple[Any, ...]]]:
  return []


def _fake(monkeypatch: pytest.MonkeyPatch, name: str, calls: list[tuple[str, tuple[Any, ...]]], result: Any) -> None:
  async def fake(*args: Any) -> Any:
    calls.append((name, args[1:]))
    if isinstance(result, BaseException):
      raise result
    return result

  monkeypatch.setattr(service, name, fake)


class TestGetFiscalYearResetEligibility:
  async def test_maps_the_rpc_snapshot_to_a_typed_eligibility(self, monkeypatch: pytest.MonkeyPatch, calls: list[Any]) -> None:
    _fake(monkeypatch, "get_fiscal_year_reset_eligibility", calls, SNAPSHOT)
    result = await fiscal_year_reset.get_fiscal_year_reset_eligibility(SESSION, COMPANY, str(PERIOD))
    assert result == fiscal_year_reset.FiscalYearResetEligibilityOutcome(
      ok=True,
      eligibility={
        "eligible": True,
        "blockers": [],
        "period": SNAPSHOT["period"],
        "counts": SNAPSHOT["counts"],
        "next_period": SNAPSHOT["next_period"],
      },
    )
    assert calls == [("get_fiscal_year_reset_eligibility", (COMPANY, PERIOD))]

  async def test_passes_through_blockers_for_an_ineligible_year(self, monkeypatch: pytest.MonkeyPatch, calls: list[Any]) -> None:
    blockers = [{"code": "period_locked"}, {"code": "vat_declared", "count": 1}]
    _fake(monkeypatch, "get_fiscal_year_reset_eligibility", calls, {**SNAPSHOT, "eligible": False, "blockers": blockers})
    result = await fiscal_year_reset.get_fiscal_year_reset_eligibility(SESSION, COMPANY, str(PERIOD))
    assert result.ok is True
    assert result.eligibility is not None
    assert result.eligibility["eligible"] is False
    assert result.eligibility["blockers"] == blockers

  async def test_returns_the_rpc_error_code_when_the_rpc_refuses(self, monkeypatch: pytest.MonkeyPatch, calls: list[Any]) -> None:
    _fake(monkeypatch, "get_fiscal_year_reset_eligibility", calls, {"ok": False, "code": "FISCAL_YEAR_RESET_FORBIDDEN"})
    result = await fiscal_year_reset.get_fiscal_year_reset_eligibility(SESSION, COMPANY, str(PERIOD))
    assert result == fiscal_year_reset.FiscalYearResetEligibilityOutcome(ok=False, code="FISCAL_YEAR_RESET_FORBIDDEN")

  async def test_fails_closed_on_a_transport_error(self, monkeypatch: pytest.MonkeyPatch, calls: list[Any]) -> None:
    _fake(monkeypatch, "get_fiscal_year_reset_eligibility", calls, _boom())
    result = await fiscal_year_reset.get_fiscal_year_reset_eligibility(SESSION, COMPANY, str(PERIOD))
    assert result == fiscal_year_reset.FiscalYearResetEligibilityOutcome(ok=False, code="FISCAL_YEAR_RESET_FAILED")

  async def test_fails_closed_on_a_null_rpc_payload(self, monkeypatch: pytest.MonkeyPatch, calls: list[Any]) -> None:
    _fake(monkeypatch, "get_fiscal_year_reset_eligibility", calls, None)
    result = await fiscal_year_reset.get_fiscal_year_reset_eligibility(SESSION, COMPANY, str(PERIOD))
    assert result == fiscal_year_reset.FiscalYearResetEligibilityOutcome(ok=False, code="FISCAL_YEAR_RESET_FAILED")


class TestResetFiscalYear:
  async def test_executes_with_an_explicit_user_id(self, monkeypatch: pytest.MonkeyPatch, calls: list[Any]) -> None:
    _fake(monkeypatch, "reset_fiscal_year", calls, {"ok": True, "deleted": 7, "detached_documents": 2, "period_name": "2026"})
    result = await fiscal_year_reset.reset_fiscal_year(SESSION, COMPANY, str(PERIOD), USER, "2026")
    assert result == fiscal_year_reset.FiscalYearResetOutcome(ok=True, deleted=7, detached_documents=2, period_name="2026")
    assert calls == [("reset_fiscal_year", (COMPANY, PERIOD, "2026", USER))]

  async def test_passes_through_refusal_codes_and_blockers(self, monkeypatch: pytest.MonkeyPatch, calls: list[Any]) -> None:
    blockers = [{"code": "company_lock_date", "date": "2026-06-30"}]
    _fake(monkeypatch, "reset_fiscal_year", calls, {"ok": False, "code": "FISCAL_YEAR_RESET_INELIGIBLE", "blockers": blockers})
    result = await fiscal_year_reset.reset_fiscal_year(SESSION, COMPANY, str(PERIOD), USER, "2026")
    assert result == fiscal_year_reset.FiscalYearResetOutcome(ok=False, code="FISCAL_YEAR_RESET_INELIGIBLE", blockers=blockers)

  async def test_fails_closed_on_a_transport_error(self, monkeypatch: pytest.MonkeyPatch, calls: list[Any]) -> None:
    _fake(monkeypatch, "reset_fiscal_year", calls, _boom())
    result = await fiscal_year_reset.reset_fiscal_year(SESSION, COMPANY, str(PERIOD), USER, "2026")
    assert result == fiscal_year_reset.FiscalYearResetOutcome(ok=False, code="FISCAL_YEAR_RESET_FAILED")
