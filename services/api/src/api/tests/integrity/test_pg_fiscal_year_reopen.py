"""Port of tests/pg/fiscal-year-reopen.pg.test.ts: the owner's reopen of a year closed with a year-end run (migration
20261018120000, crm#1290). reopen_closed_fiscal_year is the gate and the state change, the engine then reverses the
bokslut by storno and detaches closing_entry_id. Every step runs as the owner (as_user), as in the TS.

The three functions are python_service, ported by this chunk into api.common.fiscal_year_reopen; each answers the
function's jsonb as a dict. The TS's postStorno wrote the storno "as reverseEntry does it": here it is
api.bookkeeping.engine.reverse_entry itself, and the correction entry is committed by commit_entry. reverse_entry checks
the lines' accounts against the chart, which the TS's raw storno never read, so the seed gives the company the AB chart
plus the two accounts the scenario books outside it (2098, 2898). Dropped under
PLAN 4.1 step 4: the has_function_privilege('anon', ...) half of 'refuses everyone but the owner' (no roles).
"""

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts.chart_seed import seed_chart_of_accounts
from api.bookkeeping.engine import commit_entry, reverse_entry
from api.common.fiscal_year_reopen import get_fiscal_year_reopen_eligibility, reopen_closed_fiscal_year
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_lines,
  insert_posted_journal_entry,
  insert_user,
  refused,
  scalar,
  set_active_company,
  step,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORG = "5560125790"


@dataclass(frozen=True, slots=True)
class Seed:
  owner_id: UUID
  company_id: UUID
  closed_id: UUID
  next_id: UUID
  closing_id: UUID
  ib_id: UUID
  appropriation_id: UUID
  version_id: UUID
  signature_id: UUID

  def seeded(self, period_id: UUID) -> Seeded:
    return Seeded(self.owner_id, self.company_id, period_id)


def snapshot(reports: list[dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
  return {"orgNumber": ORG, "financialReports": reports or [], "financialReportsComplete": True, **extra}


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


async def set_registry(session: AsyncSession, company_id: UUID, value: dict[str, Any] | None, fetched_at: str | None = "now") -> None:
  await run(
    session,
    """
    UPDATE companies
       SET tic_snapshot = CAST(:v AS jsonb),
           tic_snapshot_fetched_at = CASE WHEN CAST(:f AS text) = 'now' THEN now() ELSE CAST(:f AS timestamptz) END
     WHERE id = :c
    """,
    c=company_id,
    v=None if value is None else json.dumps(value),
    f=fetched_at,
  )


async def seed(session: AsyncSession, owner_id: UUID | None = None) -> Seed:
  """A company whose 2025 is closed with a bokslut, 2026 holds the IB and the 2099 -> 2098 omföring, and an unsigned
  årsredovisning for 2025 waits for one signature. Bolagsverket (TIC) has nothing registered."""
  owner_id = owner_id or await insert_user(session)
  company_id = await insert_company(session, owner_id)
  await insert_company_member(session, company_id, owner_id, "owner")
  await set_active_company(session, owner_id, company_id)
  await run(session, "UPDATE companies SET org_number = :o WHERE id = :c", c=company_id, o=ORG)
  await set_registry(session, company_id, snapshot())
  await seed_chart_of_accounts(session, company_id, "aktiebolag")
  await run(
    session,
    """
    INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type,
                                   normal_balance, plan_type, is_system_account)
    VALUES (:u, :c, '2098', 'Vinst eller förlust från föregående år', 2, '20', 'equity', 'credit', 'k1', false),
           (:u, :c, '2898', 'Outtagen vinstutdelning', 2, '28', 'liability', 'credit', 'k1', false)
    """,
    u=owner_id,
    c=company_id,
  )

  closed_id = await insert_fiscal_period(session, owner_id, company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  next_id = await insert_fiscal_period(session, owner_id, company_id, name="2026", period_start=date(2026, 1, 1), period_end=date(2026, 12, 31))
  await run(session, "UPDATE fiscal_periods SET previous_period_id = :prev WHERE id = :id", id=next_id, prev=closed_id)

  closing_id = await insert_posted_journal_entry(
    session,
    Seeded(owner_id, company_id, closed_id),
    fiscal_period_id=closed_id,
    entry_date=date(2025, 12, 31),
    description="Årsbokslut 2025",
    source_type="year_end",
    voucher_number=9001,
    lines=(Line("3001", debit_amount=1000), Line("2099", credit_amount=1000)),
  )
  await run(
    session,
    "UPDATE fiscal_periods SET closing_entry_id = :e, locked_at = now(), is_closed = true, closed_at = now() WHERE id = :id",
    id=closed_id,
    e=closing_id,
  )

  ib_id = await insert_posted_journal_entry(
    session,
    Seeded(owner_id, company_id, next_id),
    fiscal_period_id=next_id,
    entry_date=date(2026, 1, 1),
    description="Ingående balans 2026",
    source_type="opening_balance",
    voucher_number=9001,
    lines=(Line("1930", debit_amount=1000), Line("2099", credit_amount=1000)),
  )
  await run(
    session,
    "UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true, continuity_verified = true WHERE id = :id",
    id=next_id,
    e=ib_id,
  )
  appropriation_id = await insert_posted_journal_entry(
    session,
    Seeded(owner_id, company_id, next_id),
    fiscal_period_id=next_id,
    entry_date=date(2026, 1, 1),
    description="Omföring av föregående års resultat",
    source_type="result_appropriation",
    voucher_number=9002,
    lines=(Line("2099", debit_amount=1000), Line("2098", credit_amount=1000)),
  )

  version_id = uuid4()
  await run(
    session,
    """
    INSERT INTO annual_report_versions
      (id, company_id, fiscal_period_id, user_id, version_number, schema_version, framework,
       status, report_data, content_hash, validation_summary, finalized_at, finalized_by)
    VALUES (:id, :c, :p, :u, 1, '1.0', 'k2', 'ready_for_signature', '{}'::jsonb, :h, '{}'::jsonb, now(), :u)
    """,
    id=version_id,
    c=company_id,
    p=closed_id,
    u=owner_id,
    h="a" * 64,
  )
  signature_id = uuid4()
  await run(
    session,
    """
    INSERT INTO arsredovisning_signature_requests
      (id, user_id, company_id, fiscal_period_id, role, signer_name, annual_report_version_id)
    VALUES (:id, :u, :c, :p, 'Styrelseledamot', 'Anna Andersson', :v)
    """,
    id=signature_id,
    u=owner_id,
    c=company_id,
    p=closed_id,
    v=version_id,
  )
  return Seed(owner_id, company_id, closed_id, next_id, closing_id, ib_id, appropriation_id, version_id, signature_id)


async def eligibility(session: AsyncSession, s: Seed, user_id: UUID | None = None, period_id: UUID | None = None) -> dict[str, Any]:
  return await get_fiscal_year_reopen_eligibility(session, s.company_id, period_id or s.closed_id, user_id or s.owner_id)


async def reopen(session: AsyncSession, s: Seed, name: str = "2025", confirmed: bool = True, user_id: UUID | None = None) -> dict[str, Any]:
  async with session.begin_nested():
    return await reopen_closed_fiscal_year(session, s.company_id, s.closed_id, name, confirmed, user_id or s.owner_id)


async def blocker_codes(session: AsyncSession, s: Seed) -> list[str]:
  async with as_user(session, s.owner_id, s.company_id):
    result = await eligibility(session, s)
  return [b["code"] for b in result.get("blockers", [])]


async def post_storno(session: AsyncSession, s: Seed, original_id: UUID, on: str) -> str:
  async with session.begin_nested():
    storno = await reverse_entry(session, s.company_id, s.owner_id, str(original_id), on)
  return storno["id"]


def kinds(result: dict[str, Any]) -> list[str]:
  return [entry["kind"] for entry in result.get("entries") or []]


class TestOwnerReopensAYearClosedWithABokslut:
  async def test_reopens_then_the_bokslut_is_reversed_by_storno_and_detached_all_as_the_owner(self, session: AsyncSession) -> None:
    s = await seed(session)
    async with as_user(session, s.owner_id, s.company_id):
      preview = await eligibility(session, s)
      assert preview["ok"] is True
      assert preview["eligible"] is True
      assert preview["blockers"] == []
      assert kinds(preview) == ["result_appropriation", "opening_balance", "closing_entry"]
      assert preview["annual_report"]["versions_to_supersede"] == 1
      assert preview["annual_report"]["pending_signatures"] == 1

      # Closed: nothing can be booked in 2025 yet.
      with pytest.raises(Exception):  # noqa: B017 - the TS asserted only that it throws
        await post_storno(session, s, s.closing_id, "2025-12-31")

      result = await reopen(session, s)
      assert result["ok"] is True
      assert result["resumed"] is False

      period = (
        await session.execute(text("SELECT is_closed, closed_at, locked_at, closing_entry_id FROM fiscal_periods WHERE id = :id"), {"id": s.closed_id})
      ).one()
      assert tuple(period) == (False, None, None, s.closing_id)
      assert await scalar(session, "SELECT status FROM annual_report_versions WHERE id = :id", id=s.version_id) == "superseded"
      assert await scalar(session, "SELECT continuity_verified FROM fiscal_periods WHERE id = :id", id=s.next_id) is None

      audit = (
        await session.execute(
          text("""
            SELECT new_state FROM audit_log
             WHERE company_id = :c AND table_name = 'fiscal_periods' AND record_id = :p
               AND description LIKE 'Fiscal year reopened by the owner%'
          """),
          {"c": s.company_id, "p": s.closed_id},
        )
      ).all()
      assert len(audit) == 1
      new_state = audit[0].new_state
      assert new_state["confirmation"] == {"confirmed_name": "2025", "annual_report_not_signed_adopted_or_filed": True}
      assert new_state["superseded_annual_report_version_ids"] == [str(s.version_id)]
      assert new_state["voided_signature_request_ids"] == [str(s.signature_id)]

      # The closing entry stays attached until its storno is posted.
      async with refused(session, "year-end closing is immutable"):
        await session.execute(text("UPDATE fiscal_periods SET closing_entry_id = NULL WHERE id = :id"), {"id": s.closed_id})

      # The engine's half, in the same order: omföring, IB, closing entry.
      await post_storno(session, s, s.appropriation_id, "2026-01-01")
      await post_storno(session, s, s.ib_id, "2026-01-01")
      await run(session, "UPDATE fiscal_periods SET opening_balances_set = false WHERE id = :id AND opening_balance_entry_id = :e", id=s.next_id, e=s.ib_id)
      await run(session, "UPDATE fiscal_periods SET opening_balance_entry_id = NULL WHERE id = :id AND opening_balance_entry_id = :e", id=s.next_id, e=s.ib_id)
      await post_storno(session, s, s.closing_id, "2025-12-31")
      async with session.begin_nested():
        detached = await session.execute(
          text("UPDATE fiscal_periods SET closing_entry_id = NULL WHERE id = :id AND closing_entry_id = :e"), {"id": s.closed_id, "e": s.closing_id}
        )
      assert detached.rowcount == 1  # type: ignore[attr-defined]

      # Nothing was deleted: the bokslut and its storno both stand.
      closing = (await session.execute(text("SELECT status, reversed_by_id FROM journal_entries WHERE id = :id"), {"id": s.closing_id})).one()
      assert closing.status == "reversed"
      assert closing.reversed_by_id is not None

      # And the year takes the missing booking.
      correction_id = await insert_draft_journal_entry(
        session, s.seeded(s.closed_id), fiscal_period_id=s.closed_id, entry_date=date(2025, 6, 30), description="Utdelning beslutad"
      )
      await insert_lines(session, correction_id, (Line("2091", debit_amount=500), Line("2898", credit_amount=500)))
      async with session.begin_nested():
        committed = await commit_entry(session, s.company_id, s.owner_id, str(correction_id))
      assert committed["voucher_number"] > 0

  async def test_resumes_a_reopen_that_stopped_before_the_stornos(self, session: AsyncSession) -> None:
    s = await seed(session)
    async with as_user(session, s.owner_id, s.company_id):
      first = await reopen(session, s)
      assert (first["ok"], first["resumed"]) == (True, False)
      again = await reopen(session, s)
      assert (again["ok"], again["resumed"]) == (True, True)
      assert kinds(again) == ["result_appropriation", "opening_balance", "closing_entry"]

  async def test_refuses_everyone_but_the_owner(self, session: AsyncSession) -> None:
    s = await seed(session)
    for role in ("admin", "member"):
      user_id = await insert_user(session)
      await insert_company_member(session, s.company_id, user_id, role)
      await set_active_company(session, user_id, s.company_id)
      async with as_user(session, user_id, s.company_id):
        assert await eligibility(session, s, user_id) == {"ok": False, "code": "FISCAL_YEAR_REOPEN_FORBIDDEN"}
        assert await reopen(session, s, user_id=user_id) == {"ok": False, "code": "FISCAL_YEAR_REOPEN_FORBIDDEN"}

  async def test_requires_the_typed_confirmation_and_changes_nothing_without_it(self, session: AsyncSession) -> None:
    s = await seed(session)
    async with as_user(session, s.owner_id, s.company_id):
      assert await reopen(session, s, "2025", False) == {"ok": False, "code": "FISCAL_YEAR_REOPEN_CONFIRMATION_REQUIRED"}
      assert await reopen(session, s, "2024", True) == {"ok": False, "code": "FISCAL_YEAR_REOPEN_CONFIRMATION_MISMATCH"}
      assert await scalar(session, "SELECT is_closed FROM fiscal_periods WHERE id = :id", id=s.closed_id) is True

  async def test_refuses_a_year_klarmarkerad_as_closed_in_a_previous_system_and_an_open_year(self, session: AsyncSession) -> None:
    s = await seed(session)
    external_id = await insert_fiscal_period(session, s.owner_id, s.company_id, name="2024", period_start=date(2024, 1, 1), period_end=date(2024, 12, 31))
    await run(
      session,
      "UPDATE fiscal_periods SET is_closed = true, closed_at = now(), locked_at = now(), closed_externally = true WHERE id = :id",
      id=external_id,
    )
    async with as_user(session, s.owner_id, s.company_id):
      external = await eligibility(session, s, period_id=external_id)
      assert "closed_externally" in [b["code"] for b in external["blockers"]]
      open_ = await eligibility(session, s, period_id=s.next_id)
      assert "not_closed_with_bokslut" in [b["code"] for b in open_["blockers"]]


class TestTheArsredovisningAndTheBooksBuiltOnTheYear:
  async def test_refuses_once_a_signature_is_recorded(self, session: AsyncSession) -> None:
    s = await seed(session)
    await run(
      session,
      """
      UPDATE arsredovisning_signature_requests
         SET status = 'signed', signed_at = now(), signing_method = 'paper_original',
             evidence_reference = 'document:signed-original', evidence_recorded_at = now(),
             evidence_recorded_by = :u
       WHERE id = :id
      """,
      id=s.signature_id,
      u=s.owner_id,
    )
    assert "annual_report_signed" in await blocker_codes(session, s)

  async def test_refuses_a_filed_version(self, session: AsyncSession) -> None:
    s = await seed(session)
    await run(
      session,
      """
      INSERT INTO annual_report_versions
        (company_id, fiscal_period_id, user_id, version_number, schema_version, framework,
         status, report_data, content_hash, validation_summary, finalized_at, finalized_by)
      VALUES (:c, :p, :u, 2, '1.0', 'k2', 'filed', '{}'::jsonb, :h, '{}'::jsonb, now(), :u)
      """,
      c=s.company_id,
      p=s.closed_id,
      u=s.owner_id,
      h="b" * 64,
    )
    assert "annual_report_submitted" in await blocker_codes(session, s)

  async def test_refuses_when_a_later_year_is_closed(self, session: AsyncSession) -> None:
    s = await seed(session)
    await run(session, "UPDATE fiscal_periods SET locked_at = now(), is_closed = true, closed_at = now() WHERE id = :id", id=s.next_id)
    assert "later_year_closed" in await blocker_codes(session, s)

  async def test_refuses_when_the_next_year_is_locked_naming_it(self, session: AsyncSession) -> None:
    s = await seed(session)
    await run(session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :id", id=s.next_id)
    async with as_user(session, s.owner_id, s.company_id):
      result = await eligibility(session, s)
    assert {"code": "next_year_locked", "name": "2026"} in result["blockers"]

  async def test_refuses_when_the_company_lock_date_covers_the_year_end(self, session: AsyncSession) -> None:
    s = await seed(session)
    await run(
      session,
      """
      INSERT INTO company_settings (company_id, bookkeeping_locked_through) VALUES (:c, '2025-12-31')
      ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
      """,
      c=s.company_id,
    )
    assert "company_lock_date" in await blocker_codes(session, s)


class TestBolagsverketReadFromTheTicSnapshot:
  async def test_refuses_when_an_annual_report_for_the_year_or_a_later_one_is_registered(self, session: AsyncSession) -> None:
    s = await seed(session)
    report = {"title": "Årsredovisning", "periodStart": "2025-01-01T00:00:00", "periodEnd": "2025-12-31T00:00:00", "isInterimReport": False}
    await set_registry(session, s.company_id, snapshot([report]))
    assert "annual_report_registered" in await blocker_codes(session, s)

    later = {"title": "Årsredovisning", "periodStart": "2026-01-01T00:00:00", "periodEnd": "2026-12-31T00:00:00", "isInterimReport": False}
    await set_registry(session, s.company_id, snapshot([later]))
    assert "annual_report_registered" in await blocker_codes(session, s)

  async def test_does_not_count_an_earlier_year_or_an_interim_report(self, session: AsyncSession) -> None:
    s = await seed(session)
    await set_registry(
      session,
      s.company_id,
      snapshot(
        [
          {"title": "Årsredovisning", "periodStart": "2024-01-01T00:00:00", "periodEnd": "2024-12-31T00:00:00", "isInterimReport": False},
          {"title": "Delårsrapport", "periodStart": "2025-01-01T00:00:00", "periodEnd": "2025-12-31T00:00:00", "isInterimReport": True},
        ]
      ),
    )
    assert await blocker_codes(session, s) == []

  @pytest.mark.parametrize(
    ("label", "value", "fetched_at"),
    [
      ("no snapshot", None, None),
      ("stale snapshot", snapshot(), "stale"),
      ("reports list not known to be complete", snapshot([], financialReportsComplete=False), "now"),
      ("snapshot without the completeness mark", {"orgNumber": ORG, "financialReports": []}, "now"),
      ("another org number", snapshot([], orgNumber="5561234567"), "now"),
      ("unreadable report date", snapshot([{"periodEnd": "okänt", "isInterimReport": False}]), "now"),
    ],
  )
  async def test_fails_closed_when_the_registry_state_cannot_be_read_with_confidence(
    self, session: AsyncSession, label: str, value: dict[str, Any] | None, fetched_at: str | None
  ) -> None:
    s = await seed(session)
    if fetched_at == "stale":
      fetched_at = (datetime.now().astimezone() - timedelta(days=8)).isoformat()
    await set_registry(session, s.company_id, value, fetched_at)
    assert "registry_unavailable" in await blocker_codes(session, s), label
