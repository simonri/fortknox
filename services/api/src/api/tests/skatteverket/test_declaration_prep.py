"""Port of src/extensions/general/skatteverket/__tests__/declaration-prep.test.ts: the one place that decides what is filed. The
company, the salary run and its declaration are real rows; the VAT figures and the AGI generator's answer are handed in."""

import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest
import pytest_asyncio
from api.reports import service as reports_service
from api.reports import vat_declaration
from api.salary.agi import generate_declaration
from api.salary.agi.generate_declaration import AgiDeclarationResult
from api.skatteverket.declaration_prep import (
  AgiRefreshed,
  AgiRefreshFailure,
  AgiUnderlagPrep,
  DeclarationPrepError,
  VatPeriodInput,
  build_agi_underlag,
  build_momsuppgift,
  refresh_agi_underlag,
  resolve_redovisare,
  resolve_redovisningsperiod,
)
from api.skatteverket.mappers import rutor_to_momsuppgift
from api.tests.skatteverket.agi_run import AgiRun
from api.tests.skatteverket.doors import REDOVISARE, Doors, rutor
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


async def forget_org_number(doors: Doors) -> None:
  await doors.session.execute(text("UPDATE company_settings SET org_number = NULL WHERE company_id = :c"), {"c": doors.company_id})
  await doors.session.execute(text("UPDATE companies SET org_number = NULL WHERE id = :c"), {"c": doors.company_id})


class TestRedovisare:
  async def test_answers_the_12_digits_of_an_aktiebolag(self, doors: Doors) -> None:
    assert await resolve_redovisare(doors.session, doors.company_id) == REDOVISARE

  async def test_refuses_a_company_without_a_number(self, doors: Doors) -> None:
    await forget_org_number(doors)
    with pytest.raises(DeclarationPrepError, match="Organisationsnummer saknas"):
      await resolve_redovisare(doors.session, doors.company_id)


class TestRedovisningsperiod:
  async def test_a_quarter_is_its_last_month(self, doors: Doors) -> None:
    assert await resolve_redovisningsperiod(doors.session, doors.company_id, VatPeriodInput("quarterly", 2026, 1)) == "202603"

  @pytest.mark.parametrize(
    ("period_type", "year", "period"),
    [("monthly", None, None), ("weekly", 2026, 1), ("monthly", 2026, None), ("quarterly", 2026, 5)],
  )
  async def test_never_makes_a_period_skatteverket_cannot_read(self, doors: Doors, period_type: Any, year: Any, period: Any) -> None:
    """Seven requests reached Skatteverket as "undefinedundefined"."""
    with pytest.raises(DeclarationPrepError) as refused:
      await resolve_redovisningsperiod(doors.session, doors.company_id, VatPeriodInput(period_type, year, period))
    assert refused.value.code == "VALIDATION_ERROR"


type Calls = list[tuple[Any, ...]]


def spied(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> Calls:
  """What `module.name` is called with, less the session and the company."""
  calls: Calls = []
  real: Callable[..., Any] = getattr(module, name)

  async def spy(session: Any, company_id: Any, *args: Any, **options: Any) -> Any:
    calls.append((*args, options) if options else args)
    return await real(session, company_id, *args, **options)

  monkeypatch.setattr(module, name, spy)
  return calls


class TestMomsuppgift:
  @pytest.fixture
  def declared(self, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> Calls:
    return spied(monkeypatch, vat_declaration, "calculate_vat_declaration")

  @pytest.fixture
  def dated(self, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> Calls:
    return spied(monkeypatch, reports_service, "resolve_period_dates")

  async def test_is_the_ledgers_rutor_through_the_one_mapper(self, doors: Doors, declared: Calls, dated: Calls) -> None:
    doors.reports.rutor = rutor(ruta10=250, ruta48=100)
    prep = await build_momsuppgift(doors.session, doors.company_id, VatPeriodInput("monthly", 2025, 3))
    assert (prep.redovisare, prep.redovisningsperiod) == (REDOVISARE, "202503")
    assert prep.momsuppgift == rutor_to_momsuppgift(doors.reports.rutor)
    assert prep.momsuppgift == {"momsForsaljningUtgaendeHog": 250, "ingaendeMomsAvdrag": 100, "summaMoms": 150}
    assert prep.declaration["rutor"] == doors.reports.rutor
    assert declared == [("monthly", 2025, 3, {"fiscal_period_id": None})]
    # Months and quarters are calendar periods: no fiscal year is read.
    assert dated == []

  async def test_a_broken_year_files_under_the_month_it_ends(self, doors: Doors, declared: Calls, dated: Calls) -> None:
    """SFL 26 kap 10-11 §§: the räkenskapsår to 30 June 2026 is 202606, and the figures are the same year's."""
    doors.reports.year_end = "2026-06-30"
    prep = await build_momsuppgift(doors.session, doors.company_id, VatPeriodInput("yearly", 2026, 1, "fp-1"))
    assert prep.redovisningsperiod == "202606"
    assert dated == [("yearly", 2026, 1, "fp-1")]
    assert declared == [("yearly", 2026, 1, {"fiscal_period_id": "fp-1"})]

  async def test_a_year_without_a_fiscal_period_is_the_calendar_year(self, doors: Doors) -> None:
    doors.reports.year_end = "2025-12-31"
    prep = await build_momsuppgift(doors.session, doors.company_id, VatPeriodInput("yearly", 2025, 1))
    assert prep.redovisningsperiod == "202512"


async def update_run(agi: AgiRun, **values: Any) -> None:
  await update(agi, "salary_runs", agi.run_id, values)


async def update_declaration(agi: AgiRun, **values: Any) -> None:
  await update(agi, "agi_declarations", agi.declaration_id, values)


async def update(agi: AgiRun, table: str, row_id: str, values: dict[str, Any]) -> None:
  columns = ", ".join(f"{name} = :{name}" for name in values)
  await agi.doors.session.execute(text(f"UPDATE {table} SET {columns} WHERE id = :id"), {**values, "id": row_id})


class TestAgiUnderlag:
  async def test_loads_the_stored_xml_with_its_arbetsgivare_and_period(self, agi: AgiRun) -> None:
    await update_declaration(agi, xml_content="<agi/>")
    prep = await build_agi_underlag(agi.doors.session, agi.doors.company_id, agi.run_id)
    assert prep == AgiUnderlagPrep(REDOVISARE, "202606", agi.run_id, "<agi/>", 2026, 6)

  async def test_refuses_a_run_that_is_still_a_draft(self, agi: AgiRun) -> None:
    await update_run(agi, status="draft")
    with pytest.raises(DeclarationPrepError, match="efter granskning"):
      await build_agi_underlag(agi.doors.session, agi.doors.company_id, agi.run_id)

  async def test_refuses_a_call_without_a_run(self, agi: AgiRun) -> None:
    with pytest.raises(DeclarationPrepError, match="salaryRunId"):
      await build_agi_underlag(agi.doors.session, agi.doors.company_id, "")

  async def test_refuses_a_run_without_xml(self, agi: AgiRun) -> None:
    await update_declaration(agi, xml_content="")
    with pytest.raises(DeclarationPrepError, match="AGI-XML saknas"):
      await build_agi_underlag(agi.doors.session, agi.doors.company_id, agi.run_id)


GENERATED_AT = datetime.fromisoformat("2026-10-10T10:00:00+00:00")


class TestAgiRefresh:
  """Issue #69: a submit regenerates an underlag that is not filed."""

  @pytest_asyncio.fixture(autouse=True)
  async def generated_run(self, agi: AgiRun) -> None:
    await update_run(agi, agi_generated_at=GENERATED_AT)
    agi.xml = "<fresh/>"

  @staticmethod
  async def refresh(agi: AgiRun) -> AgiRefreshed | AgiRefreshFailure:
    return await refresh_agi_underlag(agi.doors.session, agi.doors.company_id, agi.doors.user_id, agi.run_id)

  async def test_regenerates_through_the_one_generator_comparing_before_it_writes(self, agi: AgiRun, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[dict[str, Any]] = []
    generate = generate_declaration.generate_agi_declaration

    async def spy(session: Any, **options: Any) -> AgiDeclarationResult:
      asked.append(options)
      return await generate(session, **options)

    monkeypatch.setattr(generate_declaration, "generate_agi_declaration", spy)
    assert await self.refresh(agi) == AgiRefreshed("replaced")
    [options] = asked
    assert (str(options["company_id"]), str(options["user_id"])) == (agi.doors.company_id, agi.doors.user_id)
    assert (options["salary_run_id"], options["write_only_if_changed"]) == (agi.run_id, True)

  async def test_unchanged_when_the_stored_underlag_already_matches(self, agi: AgiRun) -> None:
    await update_declaration(agi, status="pending_signature", xml_content="<fresh/>")
    assert await self.refresh(agi) == AgiRefreshed("unchanged")

  async def test_filed_when_the_generator_finds_it_filed_meanwhile(self, agi: AgiRun) -> None:
    await update_declaration(agi, status="pending_signature")
    agi.refusal = AgiDeclarationResult(ok=True, xml="<fresh/>", agi_declaration_id=agi.declaration_id, unchanged=True, filed=True)
    assert await self.refresh(agi) == AgiRefreshed("filed")

  async def test_regenerates_one_skatteverket_refused_at_kontroll(self, agi: AgiRun) -> None:
    """crm#1265."""
    await update_declaration(agi, status="rejected")
    assert await self.refresh(agi) == AgiRefreshed("replaced")

  async def test_generates_for_a_run_without_a_declaration(self, agi: AgiRun) -> None:
    await update_run(agi, agi_generated_at=None)
    await agi.doors.session.execute(text("DELETE FROM agi_declarations WHERE id = :id"), {"id": agi.declaration_id})
    agi.refusal = AgiDeclarationResult(ok=True, xml="<fresh/>", agi_declaration_id=agi.declaration_id)
    assert await self.refresh(agi) == AgiRefreshed("replaced")

  async def test_never_touches_a_run_with_its_own_kvittens_stamp(self, agi: AgiRun) -> None:
    await update_run(agi, agi_submitted_at=datetime.fromisoformat("2026-10-11T09:00:00+00:00"))
    assert await self.refresh(agi) == AgiRefreshed("filed")
    assert agi.generated == 0

  @pytest.mark.parametrize(
    ("submitted_at", "outcome", "generated"),
    [
      pytest.param("2026-10-11T09:00:00+00:00", "filed", 0, id="a receipt that covers the run's XML"),
      # A correction run regenerated over the original's filed row.
      pytest.param("2026-09-29T18:00:00+00:00", "replaced", 1, id="the original's older receipt"),
    ],
  )
  async def test_reads_a_receipt_against_the_runs_xml(self, agi: AgiRun, submitted_at: str, outcome: Any, generated: int) -> None:
    await update_declaration(agi, status="submitted", submitted_at=datetime.fromisoformat(submitted_at))
    assert await self.refresh(agi) == AgiRefreshed(outcome)
    assert agi.generated == generated

  async def test_leaves_a_draft_to_build_agi_underlags_refusal(self, agi: AgiRun) -> None:
    await update_run(agi, status="draft")
    assert await self.refresh(agi) == AgiRefreshed("skipped")
    assert agi.generated == 0

  async def test_refuses_in_the_generators_own_words(self, agi: AgiRun) -> None:
    details = {"missing_fields": ["telefon"], "message": "AGI kräver telefon."}
    agi.refusal = AgiDeclarationResult(ok=False, code="AGI_INCOMPLETE_DATA", details=details)
    assert await self.refresh(agi) == AgiRefreshFailure("AGI_INCOMPLETE_DATA", 400, "AGI kräver telefon.", details)

  async def test_a_refusal_without_a_message_says_the_registrys(self, agi: AgiRun) -> None:
    details = {"period": "2026-09", "other_salary_run_id": "sr-0", "other_run_period": "2026-08"}
    agi.refusal = AgiDeclarationResult(ok=False, code="AGI_PERIOD_CONFLICT", details=details)
    failure = await self.refresh(agi)
    assert isinstance(failure, AgiRefreshFailure)
    assert (failure.code, failure.http_status) == ("AGI_PERIOD_CONFLICT", 409)
    assert re.search("redovisningsperiod", failure.error)
