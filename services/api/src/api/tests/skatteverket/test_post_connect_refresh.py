"""Port of src/extensions/general/skatteverket/__tests__/post-connect-refresh.test.ts. The TS mocked the sync and the reconciler; here
both run on real rows with Skatteverket faked at the HTTP call, so the refresh is judged by what it left in the database."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from api.common import logger
from api.skatteverket import post_connect_refresh
from api.skatteverket.post_connect_refresh import run_post_connect_refresh
from api.tests.banking.ingest_world import failing_statement
from api.tests.skatteverket.agi_run import insert_agi_declaration
from api.tests.skatteverket.doors import Doors
from api.tests.skatteverket.world import Call, answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

SALDO = "/saldo"
KVITTENSER = "/kvittenser"
LAST_SYNCED = "skattekonto_last_synced_at"
CLIENT_REFUSED = answer({"error": "Invalid client id or secret"}, 401)


def kvittens(number: str) -> dict[str, Any]:
  return {"kvittenser": [{"uuidKvittens": number, "signeradAv": "191212121212", "signeradTid": "2026-06-01T10:00:00Z"}]}


class Connect:
  """A member whose BankID consent just succeeded."""

  def __init__(self, doors: Doors) -> None:
    self.doors = doors
    self.world = doors.world

  async def pending(self, month: int) -> str:
    """A declaration awaiting signature; January's is the oldest."""
    created_at = datetime(2026, 7, 1, tzinfo=UTC) + timedelta(days=month)
    return await insert_agi_declaration(self.doors, month=month, status="pending_signature", created_at=created_at)

  def replies(self, **by_period: Any) -> None:
    """Skatteverket's kvittens answers by period (p202605=...); any other period has none."""

    def reply(call: Call) -> Any:
      return next((r for period, r in by_period.items() if period[1:] in call.path), answer({"kvittenser": []}))

    self.world.skv.on(KVITTENSER, reply)

  async def refresh(self) -> dict[str, bool | int]:
    return await run_post_connect_refresh(self.doors.session, self.doors.user_id, self.doors.company_id)

  async def status(self, declaration_id: str) -> str:
    result = await self.doors.session.execute(text("SELECT status FROM agi_declarations WHERE id = :id"), {"id": declaration_id})
    return str(result.scalar_one())

  async def token(self) -> tuple[str, str | None]:
    row = await self.world.token_row(self.doors.company_id)
    assert row is not None
    return row["status"], row["last_error_code"]

  def asked(self) -> int:
    return len(self.world.skv.to(KVITTENSER))

  def warnings(self, words: str) -> list[tuple[str, dict[str, Any]]]:
    return [line for line in self.world.log.of("warning") if words in line[0]]


@pytest_asyncio.fixture
async def connect(doors: Doors, monkeypatch: pytest.MonkeyPatch) -> Connect:
  # Tests log errors only.
  monkeypatch.setattr(logger, "_should_log", lambda _level: True)
  doors.skv.on(SALDO, answer({"saldoSkatteverket": 100, "saldoKronofogden": 0}))
  doors.skv.on("/transaktioner", answer({"tidigareTransaktioner": [], "kommandeTransaktioner": []}))
  connect = Connect(doors)
  connect.replies()
  return connect


def capability(monkeypatch: pytest.MonkeyPatch, answered: bool | Exception) -> None:
  async def has_capability(*_: Any) -> bool:
    if isinstance(answered, Exception):
      raise answered
    return answered

  monkeypatch.setattr(post_connect_refresh, "has_capability", has_capability)


class TestRunPostConnectRefresh:
  async def test_syncs_and_reconciles_pending_declarations(self, connect: Connect) -> None:
    may, june = await connect.pending(5), await connect.pending(6)
    connect.replies(p202605=answer(kvittens("uuid-1")))
    assert await connect.refresh() == {"synced": True, "reconciled": 1}
    assert await connect.world.extension_value(connect.doors.company_id, LAST_SYNCED) is not None
    assert connect.asked() == 2
    assert (await connect.status(may), await connect.status(june)) == ("submitted", "pending_signature")
    result = await connect.doors.session.execute(
      text("SELECT response_data->>'reconciledBy', submitted_by::text FROM agi_declarations WHERE id = :id"), {"id": may}
    )
    assert tuple(result.one()) == ("post-connect", connect.doors.user_id)

  async def test_does_nothing_without_the_capability(self, connect: Connect, monkeypatch: pytest.MonkeyPatch) -> None:
    capability(monkeypatch, False)
    await connect.pending(5)
    assert await connect.refresh() == {"synced": False, "reconciled": 0}
    assert connect.world.skv.calls == []

  async def test_still_reconciles_when_the_sync_fails(self, connect: Connect) -> None:
    connect.world.skv.on(SALDO, answer("down", 503))
    await connect.pending(5)
    connect.replies(p202605=answer(kvittens("uuid-1")))
    assert await connect.refresh() == {"synced": False, "reconciled": 1}
    # Transient: it must not flag the freshly granted token.
    assert await connect.token() == ("active", None)

  async def test_a_terminal_auth_error_flags_the_token(self, connect: Connect) -> None:
    connect.world.skv.on(SALDO, answer("nope", 401, {"WWW-Authenticate": 'Bearer error="insufficient_scope"'}))
    assert await connect.refresh() == {"synced": False, "reconciled": 0}
    assert await connect.token() == ("needs_reconsent", "MISSING_SCOPE")

  async def test_a_non_terminal_auth_error_flags_nothing(self, connect: Connect) -> None:
    connect.world.skv.on(SALDO, CLIENT_REFUSED)
    assert await connect.refresh() == {"synced": False, "reconciled": 0}
    assert await connect.token() == ("active", None)

  async def test_goes_on_when_one_reconcile_raises(self, connect: Connect) -> None:
    await connect.pending(5)
    june = await connect.pending(6)
    connect.replies(p202605=answer("Nekad", 403), p202606=answer(kvittens("uuid-2")))
    assert await connect.refresh() == {"synced": True, "reconciled": 1}
    assert connect.asked() == 2
    assert await connect.status(june) == "submitted"
    assert len(connect.warnings("kvittens reconcile failed")) == 1

  async def test_stops_at_the_first_gateway_refusal(self, connect: Connect) -> None:
    # The gateway decides before it reads the bearer: the fresh token changes nothing for the other two.
    for month in (5, 6, 7):
      await connect.pending(month)
    connect.world.skv.on(KVITTENSER, CLIENT_REFUSED)
    assert await connect.refresh() == {"synced": True, "reconciled": 0}
    assert connect.asked() == 1
    assert len(connect.warnings("gateway refuses the APIGW client")) == 1

  async def test_never_raises_when_the_capability_check_fails(self, connect: Connect, monkeypatch: pytest.MonkeyPatch) -> None:
    capability(monkeypatch, RuntimeError("db down"))
    assert await connect.refresh() == {"synced": False, "reconciled": 0}
    assert connect.world.skv.calls == []

  async def test_nothing_pending(self, connect: Connect) -> None:
    await insert_agi_declaration(connect.doors, month=5, status="generated")
    assert await connect.refresh() == {"synced": True, "reconciled": 0}
    assert connect.asked() == 0

  async def test_a_failed_lookup_is_logged_and_not_read_as_no_rows(self, connect: Connect) -> None:
    await connect.pending(5)
    async with failing_statement(connect.doors.session, "status = 'pending_signature' ORDER BY", "connection reset"):
      assert await connect.refresh() == {"synced": True, "reconciled": 0}
    assert connect.asked() == 0
    [(_, fields)] = connect.warnings("kvittens lookup failed")
    assert "connection reset" in str(fields)

  async def test_logs_an_error_outcome_and_goes_on(self, connect: Connect) -> None:
    may = await connect.pending(5)
    await connect.pending(6)
    connect.replies(p202605=answer("boom", 500), p202606=answer(kvittens("uuid-2")))
    assert await connect.refresh() == {"synced": True, "reconciled": 1}
    [(_, fields)] = connect.warnings("reconcile returned error")
    assert may in str(fields)
    assert "500" in str(fields)

  async def test_a_year_of_periods_is_the_most_it_checks_oldest_first(self, connect: Connect) -> None:
    newest = await connect.pending(1)
    await connect.doors.session.execute(
      text("UPDATE agi_declarations SET period_year = 2027, created_at = created_at + interval '1 year' WHERE id = :id"), {"id": newest}
    )
    for month in range(1, 13):
      await connect.pending(month)
    await connect.refresh()
    assert connect.asked() == 12
    assert not [call for call in connect.world.skv.to(KVITTENSER) if "202701" in call.path]
