"""Port of src/lib/bokslut/forenklat-arsbokslut/__tests__/inputs-service.test.ts (6 cases), against the stored row; and the
insert and update policies' `updated_by = auth.uid()`, which the service carries."""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_code
from api.closing.forenklat_arsbokslut import update_forenklat_arsbokslut_inputs
from api.closing.forenklat_arsbokslut.inputs_service import get_forenklat_arsbokslut_inputs, save_forenklat_arsbokslut_inputs
from api.parties.rpc import RpcError
from api.tests.closing.dispositions_books import books_company
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONFIRMED_AT = "2027-03-01T10:00:00+00:00"


class Year:
  def __init__(self, session: AsyncSession, founder: UUID, company_id: UUID, period_id: UUID) -> None:
    self.session, self.founder, self.company_id, self.period_id = session, founder, company_id, period_id

  async def stored(self) -> dict[str, Any] | None:
    rows = await self.session.execute(
      text("""
        SELECT eligibility_confirmed_at IS NOT NULL AS confirmed, eligibility_confirmed_at = CAST(:at AS timestamptz) AS original,
               eligibility_confirmed_by, notes, signatories, updated_by
        FROM forenklat_arsbokslut_inputs WHERE company_id = :c AND fiscal_period_id = :p
      """).bindparams(at=CONFIRMED_AT),
      {"c": self.company_id, "p": self.period_id},
    )
    row = rows.mappings().one_or_none()
    return dict(row) if row else None

  async def save(self, user_id: UUID, **update: Any) -> Any:
    return await save_forenklat_arsbokslut_inputs(self.session, self.company_id, user_id, self.period_id, update)

  async def update(self, period_id: Any = None, **update: Any) -> OperationOutcome:
    ctx = OperationContext(self.session, self.company_id, self.founder, structlog.get_logger("test"))
    return await update_forenklat_arsbokslut_inputs(ctx, str(period_id or self.period_id), update)

  async def forget(self) -> None:
    await self.session.execute(text("DELETE FROM forenklat_arsbokslut_inputs WHERE company_id = :c"), {"c": self.company_id})


@pytest_asyncio.fixture
async def year(session: AsyncSession) -> Year:
  """An ideell förening whose founder confirmed 2026 and left a note, a signatory and a nameless one."""
  founder, company_id, period_id = await books_company(session, "2026-01-01", "2026-12-31", "ideell_forening")
  await session.execute(
    text("""
      INSERT INTO forenklat_arsbokslut_inputs (company_id, fiscal_period_id, eligibility_confirmed_at, eligibility_confirmed_by, notes, signatories, updated_by)
      VALUES (:c, :p, CAST(:at AS timestamptz), :u, 'Not 1', '[{"name": "Ledamot A", "role": "ordförande"}, {"name": "  ", "role": null}]', :u)
    """).bindparams(at=CONFIRMED_AT),
    {"c": company_id, "p": UUID(period_id), "u": founder},
  )
  return Year(session, founder, company_id, UUID(period_id))


@pytest_asyncio.fixture
async def member(session: AsyncSession, year: Year) -> UUID:
  user_id = await insert_user(session)
  await insert_company_member(session, year.company_id, user_id, "member")
  return user_id


class TestInputs:
  async def test_reads_the_stored_row_dropping_a_nameless_signatory_and_defaults_when_there_is_none(self, session: AsyncSession, year: Year) -> None:
    inputs = await get_forenklat_arsbokslut_inputs(session, year.company_id, year.period_id)
    assert isinstance(inputs.pop("updated_at"), str)  # type: ignore[misc]
    assert inputs == {"eligibility_confirmed_at": CONFIRMED_AT, "notes": "Not 1", "signatories": [{"name": "Ledamot A", "role": "ordförande"}]}
    await year.forget()
    assert await get_forenklat_arsbokslut_inputs(session, year.company_id, year.period_id) == {
      "eligibility_confirmed_at": None,
      "notes": None,
      "signatories": [],
      "updated_at": None,
    }

  async def test_replaces_the_fields_given_trimmed_keeps_the_others_and_writes_in_the_callers_name(self, year: Year, member: UUID) -> None:
    saved = await year.save(member, notes="  ", signatories=[{"name": " Ledamot B ", "role": " "}])
    stored = {
      "confirmed": True,
      "original": True,
      "eligibility_confirmed_by": year.founder,
      "notes": None,
      "signatories": [{"name": "Ledamot B", "role": None}],
      "updated_by": member,
    }
    assert await year.stored() == stored
    assert (saved["notes"], saved["signatories"]) == (None, stored["signatories"])

    await year.save(year.founder, notes="Not 2")
    assert await year.stored() == {**stored, "notes": "Not 2", "updated_by": year.founder}

  async def test_keeps_an_existing_confirmations_who_and_when_records_a_new_one_and_withdraws_on_false(self, year: Year, member: UUID) -> None:
    await year.save(member, eligibility_confirmed=True)
    kept = await year.stored()
    assert kept
    assert (kept["original"], kept["eligibility_confirmed_by"]) == (True, year.founder)

    withdrawn = await year.save(member, eligibility_confirmed=False)
    assert withdrawn["eligibility_confirmed_at"] is None
    stored = await year.stored()
    assert stored
    assert (stored["confirmed"], stored["eligibility_confirmed_by"], stored["notes"]) == (False, None, "Not 1")

    await year.forget()
    recorded = await year.save(member, eligibility_confirmed=True)
    assert isinstance(recorded["eligibility_confirmed_at"], str)
    assert await year.stored() == {
      "confirmed": True,
      "original": False,
      "eligibility_confirmed_by": member,
      "notes": None,
      "signatories": [],
      "updated_by": member,
    }

  async def test_raises_a_database_error_untouched_so_the_route_keeps_its_sqlstate(self, session: AsyncSession, year: Year) -> None:
    with pytest.raises(DBAPIError) as raised:
      async with session.begin_nested():
        await year.save(year.founder, notes="x" * 10_001)
    assert pg_error_code(raised.value) == "23514"

  async def test_refuses_a_write_in_someone_elses_name(self, session: AsyncSession, year: Year, member: UUID) -> None:
    async with as_user(session, member, year.company_id):
      with pytest.raises(RpcError) as raised:
        await year.save(year.founder, notes="Not 2")
    assert raised.value.code == "42501"
    stored = await year.stored()
    assert stored
    assert stored["notes"] == "Not 1"


class TestUpdate:
  async def test_saves_for_an_ideell_forenings_own_period(self, year: Year) -> None:
    outcome = await year.update(notes="Not 2")
    assert outcome.ok
    assert outcome.data["notes"] == "Not 2"

  async def test_answers_404_for_a_foreign_period_and_refuses_another_form(self, session: AsyncSession, year: Year) -> None:
    _, _, foreign = await books_company(session, "2026-01-01", "2026-12-31", "ideell_forening")
    assert await year.update(foreign, notes="x") == OperationOutcome(ok=False, code="FISCAL_PERIOD_NOT_FOUND")
    await session.execute(text("UPDATE company_settings SET entity_type = 'aktiebolag' WHERE company_id = :c"), {"c": year.company_id})
    assert await year.update(notes="x") == OperationOutcome(ok=False, code="FORENKLAT_ARSBOKSLUT_WRONG_LEGAL_FORM")
    stored = await year.stored()
    assert stored
    assert stored["notes"] == "Not 1"

  async def test_a_refused_write_is_the_outcomes_error_and_the_session_goes_on(self, year: Year) -> None:
    outcome = await year.update(notes="x" * 10_001)
    assert (outcome.ok, outcome.code) == (False, "UNKNOWN_ERROR")
    assert isinstance(outcome.error, DBAPIError)
    assert pg_error_code(outcome.error) == "23514"
    assert await year.stored()
