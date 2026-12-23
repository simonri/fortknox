"""Port of src/lib/core/bookkeeping/__tests__/fiscal-year-reopen.test.ts (15), ported early by bookkeeping.api.13 with the
service: the owner's reopen of a year closed with a bokslut. The database's half (api.common.fiscal_year_reopen) and
the engine are replaced as in the TS, the detach and the revaluation reads run on Postgres where a case is about them;
the last class runs the whole reopen against real rows (tests/integrity/test_pg_fiscal_year_reopen's closed year).
"""

from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import fiscal_year_reopen as service
from api.bookkeeping.fiscal_year_reopen import FiscalYearReopenOutcome, reopen_storno_business_event
from api.bookkeeping.service import CannotReverseNonPostedError
from api.common import fiscal_year_reopen as rpc
from api.models.user import User
from api.tests.bookkeeping.conftest import answers, insert_period, period_row, refuse_writes
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_posted_journal_entry
from api.tests.integrity.test_pg_fiscal_year_reopen import seed
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CLOSING = str(uuid4())
NEXT = str(uuid4())


def listed(kind: str, number: int, period_id: str, *, entry_id: str | None = None) -> dict[str, Any]:
  in_next_year = period_id == NEXT
  return {
    "id": entry_id or str(uuid4()),
    "kind": kind,
    "voucher_series": "A",
    "voucher_number": number,
    "entry_date": "2026-05-01" if in_next_year else "2026-04-30",
    "fiscal_period_id": period_id,
  }


ENTRIES = [listed("result_appropriation", 9, NEXT), listed("opening_balance", 8, NEXT), listed("closing_entry", 43, "fp-2025", entry_id=CLOSING)]


def eligible(**overrides: Any) -> dict[str, Any]:
  return {
    "ok": True,
    "eligible": True,
    "blockers": [],
    "resume": False,
    "period": {"id": "fp-2025", "name": "2025/2026"},
    "next_period": {"id": NEXT, "name": "2026/2027"},
    "entries": ENTRIES,
    "annual_report": {"versions_to_supersede": 1, "pending_signatures": 1, "agm_date": None},
    "registry": {"fetched_at": "2026-10-18T00:00:00Z", "reports": 2},
    **overrides,
  }


def reopened(**overrides: Any) -> dict[str, Any]:
  return {
    "ok": True,
    "period_name": "2025/2026",
    "resumed": False,
    "closing_entry_id": CLOSING,
    "entries": ENTRIES,
    "next_period_id": NEXT,
    "superseded_version_ids": ["v-1"],
    "voided_signature_request_ids": ["s-1"],
    **overrides,
  }


REGISTRY_BLOCKED = eligible(eligible=False, blockers=[{"code": "registry_unavailable"}])


class Registry:
  """The caller's refresh_registry."""

  def __init__(self, error: Exception | None = None) -> None:
    self.calls = 0
    self.error = error

  async def __call__(self) -> None:
    self.calls += 1
    if self.error:
      raise self.error


@pytest.fixture
def refused_read() -> Exception:
  from sqlalchemy.exc import DBAPIError

  return DBAPIError("SELECT", {}, Exception("boom"))


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  events: list[Any] = []

  async def emit(event: Any, **kwargs: Any) -> None:
    events.append(event)

  monkeypatch.setattr(service.event_bus, "emit", emit)
  return events


type Run = Callable[..., Awaitable[FiscalYearReopenOutcome]]


@pytest.fixture
def run(session: AsyncSession, user: User, company: UUID) -> Run:
  async def reopen(period_id: Any, registry: Registry | None = None, company_id: UUID = company) -> FiscalYearReopenOutcome:
    return await service.reopen_closed_fiscal_year(
      session, company_id, str(period_id), user.id, confirm_name="2025/2026", confirm_not_adopted=True, refresh_registry=registry or Registry()
    )

  return reopen


async def open_year(session: AsyncSession, company: UUID, user: User) -> UUID:
  """The year as the database's half leaves it: open, its name as confirmed."""
  return await insert_period(session, company, user.id, "2025-05-01", "2026-04-30", name="2025/2026")


class TestEligibility:
  async def preview(self, session: AsyncSession, company: UUID, user: User, registry: Registry | None = None) -> Any:
    return await service.get_fiscal_year_reopen_eligibility(session, company, str(uuid4()), user.id, registry or Registry())

  async def test_passes_the_database_gate_through_when_the_registry_is_usable_without_a_tic_fetch(
    self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    gate = answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", eligible())
    registry = Registry()
    result = await self.preview(session, company, user, registry)
    assert result.ok
    assert (result.eligibility["eligible"], result.eligibility["entries"]) == (True, ENTRIES)
    assert registry.calls == 0
    assert [(c[0], c[2]) for c in gate] == [(company, user.id)]

  async def test_refreshes_the_tic_snapshot_when_the_registry_is_the_blocker_and_reads_the_gate_again(
    self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    gate = answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", REGISTRY_BLOCKED, eligible())
    registry = Registry()
    result = await self.preview(session, company, user, registry)
    assert registry.calls == 1
    assert result.eligibility["eligible"] is True
    assert len(gate) == 2

  async def test_stays_closed_when_the_refresh_fails(self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", REGISTRY_BLOCKED, eligible())
    result = await self.preview(session, company, user, Registry(RuntimeError("Lens quota")))
    assert result.ok
    assert (result.eligibility["eligible"], result.eligibility["blockers"]) == (False, [{"code": "registry_unavailable"}])

  async def test_adds_form_not_supported_for_a_form_without_an_arsredovisning(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await make_company(session, user, entity_type="enskild_firma")
    answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", eligible())
    result = await self.preview(session, company, user)
    assert result.ok
    assert (result.eligibility["eligible"], result.eligibility["blockers"]) == (False, [{"code": "form_not_supported"}])

  async def test_maps_the_database_refusals_and_a_failed_call(
    self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch, refused_read: Exception
  ) -> None:
    answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", {"ok": False, "code": "FISCAL_YEAR_REOPEN_FORBIDDEN"}, refused_read)
    codes = [(await self.preview(session, company, user)).code for _ in range(2)]
    assert codes == ["FISCAL_YEAR_REOPEN_FORBIDDEN", "FISCAL_YEAR_REOPEN_FAILED"]


class TestReopen:
  async def test_reopens_the_rpc_the_stornos_in_order_the_detach_the_event(
    self, session: AsyncSession, user: User, company: UUID, run: Run, emitted: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await open_year(session, company, user)
    answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", eligible())
    state_change = answers(monkeypatch, rpc, "reopen_closed_fiscal_year", reopened())
    stornos = answers(monkeypatch, service, "reverse_through_port", {"id": "storno"})
    detached = answers(monkeypatch, service, "_detach_closing_entry")

    result = await run(period)

    assert result == FiscalYearReopenOutcome(ok=True, period_name="2025/2026", reversed=ENTRIES, superseded_versions=1)
    assert state_change == [(company, period, "2025/2026", True, user.id)]
    assert [call[:3] for call in stornos] == [(str(company), str(user.id), e["id"]) for e in ENTRIES]
    assert detached == [(company, str(period), CLOSING)]
    assert [e.type for e in emitted] == ["period.unlocked"]

  async def test_reverses_the_revaluations_aterforing_in_the_next_year_and_leaves_the_previous_years_standing(
    self, session: AsyncSession, user: User, company: UUID, run: Run, emitted: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """accounted#58, on real verifikat: the återföring names the revaluation in source_id."""
    period = await open_year(session, company, user)
    next_period = await insert_period(session, company, user.id, "2026-05-01", "2027-04-30", name="2026/2027")

    async def revaluation(number: int, period_id: UUID, day: date, source_id: UUID | None) -> UUID:
      return await insert_posted_journal_entry(
        session,
        Seeded(user.id, company, period_id),
        fiscal_period_id=period_id,
        entry_date=day,
        source_type="currency_revaluation",
        source_id=source_id,
        voucher_number=number,
        lines=(Line("1510", debit_amount=100), Line("3960", credit_amount=100)),
      )

    # The återföring the previous year's close posted into this year.
    previous = await revaluation(1, period, date(2025, 5, 1), uuid4())
    own = await revaluation(42, period, date(2026, 4, 30), None)
    returned = await revaluation(10, next_period, date(2026, 5, 1), own)
    entries = [
      *ENTRIES,
      listed("currency_revaluation", 1, str(period), entry_id=str(previous)),
      listed("currency_revaluation", 42, str(period), entry_id=str(own)),
    ]
    answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", eligible())
    answers(monkeypatch, rpc, "reopen_closed_fiscal_year", reopened(entries=entries))
    stornos = answers(monkeypatch, service, "reverse_through_port", {"id": "storno"})

    result = await run(period)

    assert result.ok
    assert [s[2] for s in stornos] == [ENTRIES[0]["id"], ENTRIES[1]["id"], str(returned), CLOSING, str(own)]

  async def test_refuses_a_form_without_an_arsredovisning_before_touching_the_database(
    self, session: AsyncSession, user: User, run: Run, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company = await make_company(session, user, entity_type="enskild_firma")
    calls = [answers(monkeypatch, rpc, name) for name in ("get_fiscal_year_reopen_eligibility", "reopen_closed_fiscal_year")]
    stornos = answers(monkeypatch, service, "reverse_through_port")
    result = await run(uuid4(), company_id=company)
    assert result == FiscalYearReopenOutcome(ok=False, code="FISCAL_YEAR_REOPEN_INELIGIBLE", blockers=[{"code": "form_not_supported"}])
    assert [*calls, stornos] == [[], [], []]

  @pytest.mark.parametrize(
    "refusal",
    [
      {"ok": False, "code": "FISCAL_YEAR_REOPEN_INELIGIBLE", "blockers": [{"code": "annual_report_signed"}]},
      {"ok": False, "code": "FISCAL_YEAR_REOPEN_CONFIRMATION_REQUIRED"},
      {"ok": False, "code": "FISCAL_YEAR_REOPEN_CONFIRMATION_MISMATCH"},
      {"ok": False, "code": "FISCAL_YEAR_REOPEN_FORBIDDEN"},
    ],
  )
  async def test_passes_the_database_refusals_through_and_posts_nothing(self, run: Run, monkeypatch: pytest.MonkeyPatch, refusal: dict[str, Any]) -> None:
    answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", eligible())
    answers(monkeypatch, rpc, "reopen_closed_fiscal_year", refusal)
    stornos = answers(monkeypatch, service, "reverse_through_port")
    result = await run(uuid4())
    assert result == FiscalYearReopenOutcome(ok=False, code=refusal["code"], blockers=refusal.get("blockers"))
    assert stornos == []

  async def test_answers_failed_for_an_unknown_refusal_or_a_failed_call(self, run: Run, monkeypatch: pytest.MonkeyPatch, refused_read: Exception) -> None:
    answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", eligible())
    answers(monkeypatch, rpc, "reopen_closed_fiscal_year", {"ok": False, "code": "SOMETHING_ELSE"}, refused_read)
    assert [(await run(uuid4())).code for _ in range(2)] == ["FISCAL_YEAR_REOPEN_FAILED"] * 2

  async def test_refreshes_the_registry_before_the_reopen_when_it_is_the_blocker(
    self, session: AsyncSession, user: User, company: UUID, run: Run, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await open_year(session, company, user)
    answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", REGISTRY_BLOCKED, eligible())
    answers(monkeypatch, rpc, "reopen_closed_fiscal_year", reopened())
    answers(monkeypatch, service, "reverse_through_port", {"id": "storno"})
    registry = Registry()
    assert (await run(period, registry)).ok
    assert registry.calls == 1

  async def test_resumes_a_verifikat_already_reversed_is_skipped_the_rest_go_on(
    self, session: AsyncSession, user: User, company: UUID, run: Run, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await open_year(session, company, user)
    answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", eligible())
    answers(monkeypatch, rpc, "reopen_closed_fiscal_year", reopened(resumed=True))
    answers(monkeypatch, service, "reverse_through_port", CannotReverseNonPostedError("reversed"), {"id": "storno"})
    result = await run(period)
    assert (result.ok, result.resumed) == (True, True)
    assert result.reversed == ENTRIES[1:]

  async def test_stops_as_incomplete_when_a_storno_fails_and_does_not_detach(
    self, session: AsyncSession, user: User, company: UUID, run: Run, emitted: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await open_year(session, company, user)
    answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", eligible())
    answers(monkeypatch, rpc, "reopen_closed_fiscal_year", reopened())
    answers(monkeypatch, service, "reverse_through_port", {"id": "storno-1"}, RuntimeError("accounts missing"))
    detached = answers(monkeypatch, service, "_detach_closing_entry")
    assert await run(period) == FiscalYearReopenOutcome(ok=False, code="FISCAL_YEAR_REOPEN_INCOMPLETE", stopped_at="A8")
    assert detached == []
    assert emitted == []

  async def test_stops_as_incomplete_when_the_detach_is_refused(
    self, session: AsyncSession, user: User, company: UUID, run: Run, monkeypatch: pytest.MonkeyPatch, refused_read: Exception
  ) -> None:
    period = await open_year(session, company, user)
    answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", eligible())
    answers(monkeypatch, rpc, "reopen_closed_fiscal_year", reopened())
    answers(monkeypatch, service, "reverse_through_port", {"id": "storno"})
    answers(monkeypatch, service, "_detach_closing_entry", refused_read)
    assert await run(period) == FiscalYearReopenOutcome(ok=False, code="FISCAL_YEAR_REOPEN_INCOMPLETE", stopped_at="closing_entry_id")

  async def test_stops_as_incomplete_when_the_year_does_not_read_as_open_afterwards(
    self, session: AsyncSession, user: User, company: UUID, run: Run, emitted: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await insert_period(session, company, user.id, "2025-05-01", "2026-04-30", name="2025/2026", is_closed=True)
    answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", eligible())
    answers(monkeypatch, rpc, "reopen_closed_fiscal_year", reopened())
    answers(monkeypatch, service, "reverse_through_port", {"id": "storno"})
    assert await run(period) == FiscalYearReopenOutcome(ok=False, code="FISCAL_YEAR_REOPEN_INCOMPLETE", stopped_at="verify")
    assert emitted == []


class TestReopenOnPostgres:
  """Not in the TS: the database's half and the engine together, and a run that stops and resumes."""

  async def reopen(self, session: AsyncSession, s: Any) -> FiscalYearReopenOutcome:
    async with as_user(session, s.owner_id):
      return await service.reopen_closed_fiscal_year(
        session, s.company_id, str(s.closed_id), s.owner_id, confirm_name="2025", confirm_not_adopted=True, refresh_registry=Registry()
      )

  async def statuses(self, session: AsyncSession, s: Any) -> dict[UUID, str]:
    rows = await session.execute(text("SELECT id, status FROM journal_entries WHERE id = ANY(:ids)"), {"ids": [s.appropriation_id, s.ib_id, s.closing_id]})
    return {row.id: row.status for row in rows}

  async def test_the_bokslut_is_reversed_by_storno_and_the_year_is_open(self, session: AsyncSession) -> None:
    s = await seed(session)
    result = await self.reopen(session, s)
    assert (result.ok, result.resumed, result.superseded_versions) == (True, False, 1)
    assert [e["id"] for e in result.reversed] == [str(s.appropriation_id), str(s.ib_id), str(s.closing_id)]
    assert set((await self.statuses(session, s)).values()) == {"reversed"}
    period = await period_row(session, s.closed_id)
    assert (period["is_closed"], period["locked_at"], period["closing_entry_id"]) == (False, None, None)

  async def test_a_run_that_stops_leaves_the_year_open_and_the_next_one_resumes(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)
    reverse = service.reverse_through_port

    async def refuse_the_closing_entry(session: AsyncSession, company_id: str, user_id: str, entry_id: str, **event: Any) -> Any:
      if entry_id == str(s.closing_id):
        await refuse_writes(session, "journal_entries")
      return await reverse(session, company_id, user_id, entry_id, **event)

    with monkeypatch.context() as stopped:
      stopped.setattr(service, "reverse_through_port", refuse_the_closing_entry)
      first = await self.reopen(session, s)
    assert (first.ok, first.code, first.stopped_at) == (False, "FISCAL_YEAR_REOPEN_INCOMPLETE", "A9001")
    assert await self.statuses(session, s) == {s.appropriation_id: "reversed", s.ib_id: "reversed", s.closing_id: "posted"}
    period = await period_row(session, s.closed_id)
    assert (period["is_closed"], period["closing_entry_id"]) == (False, s.closing_id)

    second = await self.reopen(session, s)
    assert (second.ok, second.resumed, [e["id"] for e in second.reversed]) == (True, True, [str(s.closing_id)])
    assert (await period_row(session, s.closed_id))["closing_entry_id"] is None


async def test_the_event_of_one_storno() -> None:
  """reopenStornoBusinessEvent: the year reopened as the subject, the link basis and its evidence as given."""
  evidence = {"pending_operation_id": "po-1"}
  event = reopen_storno_business_event(period_id="fp", occurred_on="2026-10-18", link_basis={"link_basis": "user_created", "link_evidence": evidence})
  assert (event["kind"], event["subject"], event["occurredOn"]) == ("ledger.storno", {"type": "fiscal_period", "id": "fp"}, "2026-10-18")
  assert event["evidence"] == {"link_basis": "user_created", "link_evidence": evidence}
  assert event["pendingOperationId"] == "po-1"
  assert reopen_storno_business_event(period_id="fp", occurred_on="2026-10-18")["pendingOperationId"] is None
