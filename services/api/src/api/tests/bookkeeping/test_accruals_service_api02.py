"""The rest of lib/bookkeeping/accruals/__tests__/service.test.ts (bookkeeping.api.02's fix round) and
lib/bookkeeping/accruals/__tests__/dissolution-dimension-exemption.test.ts (2), against the real database through the
ported engine.

service.test.ts: the expense and revenue line shapes, the dimensions bag on both dissolution lines (and none when the
bag is empty), the three CAS-claim loss cases, the closed-period clamp, the last_error when no open period exists, and
dissolveScheduleNow's incomplete claim. A concurrent runner is a wrapper around the real createJournalEntry that
claims the month first; a claim UPDATE that errors is a trigger raising on it; a failing storno replaces reverseEntry
as the TS mocked it.

dissolution-dimension-exemption.test.ts: ledger's validateEntryDimensions (a stub) is faked strictly here, refusing
a tag whose value is archived or gone from the registry, so the cases fail if the engine's accrual exemption goes.
"""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import accruals_service, engine
from api.dimensions import service as dimensions
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.bookkeeping.journal_fixtures import replace
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


async def seeded(session: AsyncSession, *, is_closed: bool = False) -> Seeded:
  s = await seed_company(session, is_closed=is_closed)
  await insert_accounts(session, s.company_id, s.user_id, "1730", "1930", "2970", "3001", "6310")
  # An expense schedule names its supplier invoice (CHECK); the invoice itself is not what these cases read.
  await session.execute(text("ALTER TABLE accrual_schedules DROP CONSTRAINT IF EXISTS accrual_schedules_supplier_invoice_id_fkey"))
  await session.execute(text("ALTER TABLE accrual_schedules DROP CONSTRAINT IF EXISTS accrual_schedules_invoice_id_fkey"))
  return s


async def schedule(
  session: AsyncSession,
  s: Seeded,
  months: list[tuple[str, Any]],
  *,
  direction: str = "expense",
  bag: dict[str, str] | None = None,
  floor: str = "2026-01-15",
) -> UUID:
  """makeSchedule: an active 6310/1730 expense schedule (or a 3001/2970 revenue one) with its pending months."""
  expense = direction == "expense"
  schedule_id = await scalar(
    session,
    """INSERT INTO accrual_schedules (user_id, company_id, direction, supplier_invoice_id, invoice_id, balance_account, target_account, total_amount,
                                      period_start, period_end, months, posting_floor_date, status, description, dimensions)
       VALUES (:u, :c, :dir, :si, :inv, :bal, :target, :total, :start, :end, :n, :floor, 'active', 'Försäkring 2026', CAST(:bag AS jsonb)) RETURNING id""",
    u=s.user_id,
    c=s.company_id,
    dir=direction,
    si=uuid4() if expense else None,
    inv=None if expense else uuid4(),
    bal="1730" if expense else "2970",
    target="6310" if expense else "3001",
    total=sum(a for _, a in months),
    start=date.fromisoformat(months[0][0]),
    end=date.fromisoformat(months[-1][0]),
    n=len(months),
    floor=date.fromisoformat(floor),
    bag=json.dumps(bag or {}),
  )
  for month, amount in months:
    await session.execute(
      text("INSERT INTO accrual_schedule_installments (user_id, company_id, schedule_id, period_month, amount) VALUES (:u, :c, :s, :m, :a)"),
      {"u": s.user_id, "c": s.company_id, "s": schedule_id, "m": date.fromisoformat(month), "a": amount},
    )
  return schedule_id


async def entry_lines(session: AsyncSession, s: Seeded) -> list[tuple[str, Decimal, Decimal, dict[str, str]]]:
  rows = await session.execute(
    text("""
      SELECT l.account_number, l.debit_amount, l.credit_amount, l.dimensions
        FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
       WHERE e.company_id = :c AND e.source_type = 'accrual' ORDER BY e.voucher_number, l.sort_order
    """),
    {"c": s.company_id},
  )
  return [tuple(r) for r in rows]  # type: ignore[misc]


async def installment(session: AsyncSession, schedule_id: UUID) -> tuple[str, str | None]:
  row = (
    await session.execute(
      text("SELECT status, last_error FROM accrual_schedule_installments WHERE schedule_id = :s ORDER BY period_month LIMIT 1"), {"s": schedule_id}
    )
  ).one()
  return row[0], row[1]


async def entry_statuses(session: AsyncSession, s: Seeded) -> list[tuple[str, str]]:
  rows = await session.execute(text("SELECT source_type, status FROM journal_entries WHERE company_id = :c ORDER BY voucher_number"), {"c": s.company_id})
  return [tuple(r) for r in rows]  # type: ignore[misc]


def claim_first(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, how_many: int = 1) -> None:
  """A concurrent runner: right after this run's entry is committed, `how_many` pending months are claimed by it."""
  real = engine.create_journal_entry

  async def racing(*args: Any, **kwargs: Any) -> Any:
    entry = await real(*args, **kwargs)
    await session.execute(
      text("""
        UPDATE accrual_schedule_installments SET status = 'posted', posted_at = now(), journal_entry_id = CAST(:je AS uuid)
         WHERE id IN (SELECT id FROM accrual_schedule_installments WHERE status = 'pending' ORDER BY period_month LIMIT :n)
      """),
      # The other runner's verifikat (any posted entry satisfies the row's consistency CHECK).
      {"n": how_many, "je": entry["id"]},
    )
    return entry

  monkeypatch.setattr(engine, "create_journal_entry", racing)


async def failing_claim(session: AsyncSession) -> None:
  """The claim UPDATE (pending → posted) itself errors."""
  await session.execute(
    text("""
      CREATE OR REPLACE FUNCTION pg_temp.refuse_claim() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF NEW.status = 'posted' THEN RAISE EXCEPTION 'connection reset'; END IF;
        RETURN NEW;
      END $$
    """)
  )
  await session.execute(text("CREATE TRIGGER refuse_claim BEFORE UPDATE ON accrual_schedule_installments FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_claim()"))


class TestPostDueInstallments:
  async def test_posts_a_due_expense_installment_with_dr_target_cr_balance(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await schedule(session, s, [("2026-01-01", 1000)])
    result = await accruals_service.post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    assert (result.posted, result.failed) == (1, 0)
    assert await entry_lines(session, s) == [("6310", Decimal("1000.00"), Decimal("0.00"), {}), ("1730", Decimal("0.00"), Decimal("1000.00"), {})]
    # Dated the posting floor (the invoice date), never before it.
    assert await scalar(session, "SELECT to_char(entry_date, 'YYYY-MM-DD') FROM journal_entries WHERE company_id = :c", c=s.company_id) == "2026-01-15"

  async def test_flips_the_lines_for_revenue_schedules(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await schedule(session, s, [("2026-01-01", 1000), ("2026-02-01", 1000)], direction="revenue", floor="2026-01-01")
    await accruals_service.post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    assert await entry_lines(session, s) == [("2970", Decimal("1000.00"), Decimal("0.00"), {}), ("3001", Decimal("0.00"), Decimal("1000.00"), {})]

  async def test_carries_the_schedule_dimensions_bag_onto_both_dissolution_lines(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await schedule(session, s, [("2026-01-01", 1000)], bag={"1": "KS01", "6": "P001"})
    await accruals_service.post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    # Both lines: the origin entry tags its interim 17xx/29xx line too, so per-dimension views of it net to zero.
    assert [(a, bag) for a, _, _, bag in await entry_lines(session, s)] == [("6310", {"1": "KS01", "6": "P001"}), ("1730", {"1": "KS01", "6": "P001"})]

  async def test_adds_no_dimensions_key_when_the_schedule_bag_is_empty(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    await schedule(session, s, [("2026-01-01", 1000)])
    created: list[dict[str, Any]] = []
    real = engine.create_draft_entry

    async def spy(*args: Any, **kwargs: Any) -> Any:
      created.append(args[3])
      return await real(*args, **kwargs)

    monkeypatch.setattr(engine, "create_draft_entry", spy)
    await accruals_service.post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    assert len(created[0]["lines"]) == 2
    assert all("dimensions" not in line for line in created[0]["lines"])

  async def test_reverses_its_own_entry_when_the_cas_claim_is_lost(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    await schedule(session, s, [("2026-01-01", 1000)])
    claim_first(monkeypatch, session)
    result = await accruals_service.post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    assert (result.posted, result.skipped, result.failed) == (0, 1, 0)
    assert await entry_statuses(session, s) == [("accrual", "reversed"), ("storno", "posted")]

  async def test_reverses_its_own_entry_when_the_cas_claim_update_itself_errors(self, session: AsyncSession) -> None:
    s = await seeded(session)
    schedule_id = await schedule(session, s, [("2026-01-01", 1000)])
    await failing_claim(session)
    result = await accruals_service.post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    assert (result.posted, result.skipped, result.failed) == (0, 0, 1)
    assert result.errors[0]["message"].startswith("Failed to mark installment posted: ")
    assert "connection reset" in result.errors[0]["message"]
    # Without the storno the next cron run would double-book the month.
    assert await entry_statuses(session, s) == [("accrual", "reversed"), ("storno", "posted")]
    assert await installment(session, schedule_id) == ("pending", result.errors[0]["message"])

  async def test_records_the_reversal_failure_too_when_storno_after_claim_error_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    await schedule(session, s, [("2026-01-01", 1000)])
    await failing_claim(session)
    replace(monkeypatch, engine, "reverse_entry", raises=RuntimeError("Bokföringen är låst"))
    result = await accruals_service.post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    assert result.failed == 1
    assert "misslyckades också" in result.errors[0]["message"]
    assert "Bokföringen är låst" in result.errors[0]["message"]

  async def test_clamps_the_posting_date_to_the_next_open_fiscal_period_when_the_date_falls_in_a_closed_one(self, session: AsyncSession) -> None:
    s = await seeded(session, is_closed=True)
    next_period = await scalar(
      session,
      """INSERT INTO fiscal_periods (user_id, company_id, name, period_start, period_end) VALUES (:u, :c, '2027', '2027-01-01', '2027-12-31') RETURNING id""",
      u=s.user_id,
      c=s.company_id,
    )
    await schedule(session, s, [("2026-01-01", 1000)])
    result = await accruals_service.post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    assert (result.posted, result.failed) == (1, 0)
    row = (
      await session.execute(text("SELECT to_char(entry_date, 'YYYY-MM-DD'), fiscal_period_id FROM journal_entries WHERE company_id = :c"), {"c": s.company_id})
    ).one()
    assert tuple(row) == ("2027-01-01", next_period)

  async def test_records_an_actionable_last_error_when_no_open_period_exists_at_or_after_the_date(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session, is_closed=True)
    schedule_id = await schedule(session, s, [("2026-01-01", 1000)])
    created = replace(monkeypatch, engine, "create_journal_entry", returns={"id": str(uuid4())})
    result = await accruals_service.post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    assert (result.posted, result.failed) == (0, 1)
    message = result.errors[0]["message"]
    assert "eller senare" in message and "skapa nästa räkenskapsår" in message
    assert created.args == []
    assert await installment(session, schedule_id) == ("pending", message)


class TestDissolveScheduleNow:
  async def test_reverses_the_combined_entry_when_the_claim_is_incomplete(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    schedule_id = await schedule(session, s, [("2026-11-01", 1000), ("2026-12-01", 1000)])
    claim_first(monkeypatch, session)  # only one of the two months is still pending when the claim runs
    with pytest.raises(Exception, match="(?i)ändrades samtidigt"):
      await accruals_service.dissolve_schedule_now(session, s.company_id, s.user_id, str(schedule_id), today="2026-10-15")
    assert await entry_statuses(session, s) == [("accrual", "reversed"), ("storno", "posted")]


# ── dissolution-dimension-exemption.test.ts ──────────────────────────────────────────────────────────────────────


async def strict_validate_entry_dimensions(session: AsyncSession, company_id: Any, lines: list[Any]) -> None:
  """validateEntryDimensions with dimensions_enabled: every tag must be an ACTIVE value of the company's registry."""
  for line in lines:
    for dim_no, code in (line.get("dimensions") or {}).items():
      active = await scalar(
        session,
        """SELECT v.is_active FROM dimension_values v JOIN dimensions d ON d.id = v.dimension_id
            WHERE v.company_id = :c AND d.sie_dim_no = :n AND v.code = :code""",
        c=company_id,
        n=int(dim_no),
        code=code,
      )
      if not active:
        raise ValueError(f"Dimension {dim_no} value {code} is archived or unknown")


async def project_p001(session: AsyncSession, s: Seeded, *, archived: bool) -> None:
  dim = await scalar(session, "INSERT INTO dimensions (company_id, sie_dim_no, name) VALUES (:c, 6, 'Projekt') RETURNING id", c=s.company_id)
  if archived:
    await session.execute(
      text("INSERT INTO dimension_values (company_id, dimension_id, code, name, is_active) VALUES (:c, :d, 'P001', 'Projekt 1', false)"),
      {"c": s.company_id, "d": dim},
    )


class TestPostDueInstallmentsWithAnArchivedDimensionValue:
  @pytest.fixture(autouse=True)
  def _strict(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dimensions, "validate_entry_dimensions", strict_validate_entry_dimensions)

  async def test_posts_the_dissolution_and_keeps_the_tag(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await project_p001(session, s, archived=True)
    schedule_id = await schedule(session, s, [("2026-07-01", 1000)], bag={"6": "P001"})
    # The strict validator would refuse this bag on a manual entry.
    with pytest.raises(ValueError, match="archived or unknown"):
      await strict_validate_entry_dimensions(session, s.company_id, [{"dimensions": {"6": "P001"}}])
    result = await accruals_service.post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-07-20")
    assert (result.posted, result.failed, result.skipped, result.errors) == (1, 0, 0, [])
    # Both lines booked, both still tagged with the archived project.
    assert await entry_lines(session, s) == [
      ("6310", Decimal("1000.00"), Decimal("0.00"), {"6": "P001"}),
      ("1730", Decimal("0.00"), Decimal("1000.00"), {"6": "P001"}),
    ]
    # Claimed, not parked with a last_error for the cron to retry forever.
    assert await installment(session, schedule_id) == ("posted", None)

  @behind_pin("files", "src/lib/bookkeeping/accruals/service.ts", "postDueInstallments posts the month through commit_accrual_installment")
  async def test_posts_the_month_together_with_its_draft(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first case's head assertion: the month is posted in one step with its draft, not claimed after it."""
    s = await seeded(session)
    await project_p001(session, s, archived=True)
    schedule_id = await schedule(session, s, [("2026-07-01", 1000)], bag={"6": "P001"})
    month = await scalar(session, "SELECT id::text FROM accrual_schedule_installments WHERE schedule_id = :s", s=schedule_id)
    calls: list[tuple[Any, ...]] = []
    real = engine.commit_accrual_installment

    async def spy(*args: Any, **kwargs: Any) -> Any:
      calls.append((*args[1:], *kwargs.values()))
      return await real(*args, **kwargs)

    monkeypatch.setattr(engine, "commit_accrual_installment", spy)
    result = await accruals_service.post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-07-20")
    assert (result.posted, result.failed, result.skipped, result.errors) == (1, 0, 0, [])
    entry = await scalar(session, "SELECT journal_entry_id::text FROM accrual_schedule_installments WHERE id = CAST(:m AS uuid)", m=month)
    [(company, _, draft, installment_id)] = calls
    assert (str(company), draft["id"], installment_id) == (str(s.company_id), entry, month)
    assert await installment(session, schedule_id) == ("posted", None)

  async def test_posts_the_dissolution_when_the_tagged_value_is_gone_from_the_registry(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await project_p001(session, s, archived=False)
    await schedule(session, s, [("2026-07-01", 1000)], bag={"6": "P001"})
    result = await accruals_service.post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-07-20")
    assert (result.posted, result.failed) == (1, 0)
    assert (await entry_lines(session, s))[0][3] == {"6": "P001"}
