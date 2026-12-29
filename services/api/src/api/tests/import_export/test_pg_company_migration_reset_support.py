"""Port of tests/pg/company-migration-reset-support.pg.test.ts (migration 20261104012126): support runs the migration
reset past the owner's window (api.migration_providers.company_reset support_reset_company_for_migration), and the
command that runs it (`api.cli migration-providers support-reset-company`).

- dropped: 'is callable by the service role only' asserts EXECUTE grants (PLAN 4.1 step 4). No route reaches the
  function; the command is its only caller.
- 'lifts nothing beyond its one company and its one call': the transaction-local setting is an argument here, so the
  case holds what the call leaves behind in the same transaction: the caller's session context, and another company's
  snapshot without the lift.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.cli import _register_groups
from api.cli import app as cli
from api.cli import migration_providers as command
from api.common.db import DBContext, current_db_context, set_session_context
from api.migration_providers.company_reset import company_migration_reset_snapshot, reset_company_for_migration, support_reset_company_for_migration
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner

REASON = "The re-import shifted every voucher number, the customer starts over."


async def old_closed_company(session: AsyncSession) -> Seeded:
  s = await seed_company(session, is_closed=True)
  await session.execute(text("UPDATE companies SET created_at = now() - interval '100 days' WHERE id = :c"), {"c": s.company_id})
  return s


async def support_reset(session: AsyncSession, s: Seeded, *, owner: UUID | None = None, case: str = "PH 242", actor: str = "anna") -> dict[str, Any]:
  return await support_reset_company_for_migration(
    session, s.company_id, owner or s.user_id, confirmed_name="Test AB", case_ref=case, support_actor=actor, reason=REASON
  )


def codes(snapshot: dict[str, Any]) -> list[str]:
  return [blocker["code"] for blocker in snapshot["blockers"]]


async def archived(session: AsyncSession, company_id: UUID) -> bool:
  return await scalar(session, "SELECT archived_at IS NOT NULL FROM companies WHERE id = :c", c=company_id)


async def reasons(session: AsyncSession, company_id: UUID) -> list[tuple[str, UUID]]:
  found = await session.execute(text("SELECT reason, replacement_company_id FROM company_migration_resets WHERE source_company_id = :c"), {"c": company_id})
  return [(row.reason, row.replacement_company_id) for row in found]


@pytest.mark.asyncio
class TestSupportMigrationReset:
  async def test_resets_an_old_company_with_a_closed_year_that_the_owner_cannot_reset(self, session: AsyncSession) -> None:
    s = await old_closed_company(session)
    async with as_user(session, s.user_id):
      own = await reset_company_for_migration(
        session,
        s.company_id,
        confirmed_name="Test AB",
        reason="The first migration used the wrong fiscal periods.",
        confirm_no_filed_declarations=True,
        confirm_retained_archive=True,
      )
    assert own["ok"] is False
    assert {"migration_window_expired", "locked_or_closed_periods"} <= set(codes(own["details"]))

    result = await support_reset(session, s)
    assert (result["ok"], result["support_case"]) == (True, "PH 242")
    assert await archived(session, s.company_id)
    assert await scalar(session, "SELECT archived_by FROM companies WHERE id = :c", c=s.company_id) == s.user_id
    [(reason, replacement)] = await reasons(session, s.company_id)
    assert reason == f"Support (PH 242, anna): {REASON}"
    assert str(replacement) == str(result["replacement_company_id"])

  async def test_keeps_every_other_blocker_a_live_bank_connection_still_refuses(self, session: AsyncSession) -> None:
    s = await old_closed_company(session)
    await session.execute(
      text("INSERT INTO bank_connections (company_id, user_id, provider, bank_name, status) VALUES (:c, :u, 'enable_banking', 'Test Bank', 'active')"),
      {"c": s.company_id, "u": s.user_id},
    )
    result = await support_reset(session, s)
    assert (result["ok"], result["code"]) == (False, "COMPANY_RESET_INELIGIBLE")
    assert codes(result["details"]) == ["live_bank_connections"]
    assert await archived(session, s.company_id) is False

  async def test_needs_the_real_owner_and_a_case_reference(self, session: AsyncSession) -> None:
    s = await old_closed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")

    assert await support_reset(session, s, owner=member) == {"ok": False, "code": "COMPANY_RESET_FORBIDDEN"}
    assert await support_reset(session, s, case=" ") == {"ok": False, "code": "COMPANY_RESET_SUPPORT_CASE_REQUIRED"}
    assert await support_reset(session, s, actor="") == {"ok": False, "code": "COMPANY_RESET_SUPPORT_CASE_REQUIRED"}
    assert await archived(session, s.company_id) is False

  async def test_lifts_nothing_beyond_its_one_company_and_its_one_call(self, session: AsyncSession) -> None:
    target, other = await old_closed_company(session), await old_closed_company(session)
    caller = DBContext(actor_type="system", actor_label="support")
    await set_session_context(session, caller)
    assert (await support_reset(session, target, case="PH 248"))["ok"] is True

    assert current_db_context(session) == caller
    assert await scalar(session, "SELECT app.current_user_id()") is None
    assert await scalar(session, "SELECT current_setting('app.actor_label', true)") == "support"
    snapshot = await company_migration_reset_snapshot(session, other.company_id)
    assert snapshot["support_override"] is False
    assert {"migration_window_expired", "locked_or_closed_periods"} <= set(codes(snapshot))


async def run_command(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, s: Seeded, *, name: str = "Test AB", commit: bool) -> int:
  """The command's run in a savepoint that stands for its own transaction, which it ends exactly once."""
  transaction = await session.begin_nested()
  with monkeypatch.context() as patch:
    patch.setattr(session, "commit", transaction.commit)
    patch.setattr(session, "rollback", transaction.rollback)
    code = await command.reset(session, s.company_id, s.user_id, name=name, case="PH 242", actor="anna", reason=REASON, commit=commit)
  assert not transaction.is_active
  return code


@pytest.mark.asyncio
class TestTheRun:
  """Fortknox's own: what the command keeps."""

  @pytest.mark.parametrize("commit", [False, True])
  async def test_keeps_the_reset_only_under_commit(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], commit: bool
  ) -> None:
    s = await old_closed_company(session)
    assert await run_command(monkeypatch, session, s, commit=commit) == 0
    assert '"support_case": "PH 242"' in capsys.readouterr().out
    assert await archived(session, s.company_id) is commit
    assert len(await reasons(session, s.company_id)) == int(commit)

  async def test_answers_a_refusal_with_exit_code_1(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    s = await old_closed_company(session)
    assert await run_command(monkeypatch, session, s, name="Fel AB", commit=True) == 1
    assert "COMPANY_RESET_CONFIRMATION_MISMATCH" in capsys.readouterr().err
    assert await archived(session, s.company_id) is False


class TestTheCommand:
  def test_commit_needs_the_target_database_restated(self, monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[Any] = []

    async def run(*args: Any, **kwargs: Any) -> int:
      ran.append((args, kwargs))
      return 0

    monkeypatch.setattr(command, "_run", run)
    _register_groups()
    company, owner = uuid4(), uuid4()
    arguments = ["migration-providers", "support-reset-company", "--company-id", str(company), "--owner-id", str(owner)]
    arguments += ["--name", "Test AB", "--case", "PH 242", "--actor", "anna", "--reason", REASON]

    refused = CliRunner().invoke(cli, [*arguments, "--commit", "--confirm-url", "postgresql://someone@elsewhere:5432/other"])
    assert refused.exit_code == 1
    assert "--confirm-url" in refused.output
    assert ran == []

    assert CliRunner().invoke(cli, arguments).exit_code == 0
    assert ran == [((company, owner), {"name": "Test AB", "case": "PH 242", "actor": "anna", "reason": REASON, "commit": False})]
