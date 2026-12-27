"""Port of src/extensions/general/skatteverket/__tests__/agi-correction-flow.test.ts: a corrected salary run's AGI end to end, generate ->
submit -> kvittens, on the real tables with the real generator; only Skatteverket is faked.

agi_declarations holds one row per redovisningsperiod. A correction's generation takes over the original's filed row; it used to keep the
status 'submitted' and the original's kvittens, so nobody asked for the correction's own. A correction is a complete replacement
declaration with its own kvittens."""

import re
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.skatteverket import agi_kvittens_reconcile
from api.skatteverket.agi_kvittens_reconcile import PendingAgiDeclaration, reconcile_agi_declaration
from api.skatteverket.agi_submit import AgiSentForSigning, submit_agi_chain
from api.tests.salary.conftest import insert_employee, insert_run, insert_run_employee
from api.tests.salary.test_agi_generate_declaration import Roster, franvaro_dates
from api.tests.salary.test_run_agi_xml_route import employer
from api.tests.skatteverket.agi_run import SIGNING
from api.tests.skatteverket.doors import Doors
from api.tests.skatteverket.world import answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

ORIGINAL: dict[str, Any] = {
  "arbetsgivare": "165561234567",
  "period": "202605",
  "uuidKvittens": "k-original",
  "signeradAv": "191212121212",
  "signeradTid": "2026-06-10T09:00:00Z",
}
CORRECTION = {**ORIGINAL, "uuidKvittens": "k-correction", "signeradTid": "2026-06-20T14:00:00Z"}


def at(kvittens: dict[str, Any]) -> datetime:
  return datetime.fromisoformat(kvittens["signeradTid"])


class Month:
  """May 2026 of an employer with one employee: its runs, its one declaration row and the doors they go through."""

  def __init__(self, doors: Doors, employee_id: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    self.doors = doors
    self.session = doors.session
    self.roster = Roster(doors.session, doors.world.user, UUID(doors.company_id))
    self.roster.employees[1] = employee_id
    self.completed_deadlines = 0
    monkeypatch.setattr(agi_kvittens_reconcile, "complete_tax_deadline", self._complete)
    doors.skv.on("/underlag", answer({"inlamningId": 42}))
    doors.skv.on("/kontrollresultat", answer({"status": "DONE_SUCCESS"}))
    doors.skv.on("/skapaGranskningsunderlag", answer(SIGNING))

  async def _complete(self, *_: Any, **__: Any) -> None:
    self.completed_deadlines += 1

  async def run(self, gross: int, *, status: str = "booked", month: int = 5, **values: Any) -> UUID:
    user_id, company = self.doors.world.user.id, self.roster.company
    run_id = await insert_run(self.session, company, user_id, period_month=month, status=status, total_gross=gross, total_tax=12000, **values)
    pay = {"monthly_salary": gross, "gross_salary": gross, "avgifter_basis": gross, "avgifter_amount": gross * Decimal("0.3142")}
    rest = {"tax_withheld": 12000, "avgifter_rate": Decimal("0.3142"), "avgifter_category": "standard"}
    await insert_run_employee(self.session, company, run_id, self.roster.employees[1], **pay, **rest)
    return run_id

  async def corrected(self, *, filed: bool) -> tuple[UUID, UUID]:
    """The original run, its declaration filed or not, and the run that corrects it."""
    original = await self.run(40000, status="corrected", agi_submitted_at=at(ORIGINAL) if filed else None)
    filing = {
      "status": "submitted",
      "kvittensnummer": "k-original",
      "submitted_at": at(ORIGINAL),
      "submitted_by": self.doors.world.user.id,
      "response_data": '{"uuidKvittens": "k-original"}',
    }
    await self.doors.world.insert(
      "agi_declarations",
      company_id=self.roster.company,
      user_id=self.doors.world.user.id,
      salary_run_id=original,
      period_year=2026,
      period_month=5,
      xml_content="<original/>",
      individuppgifter="[]",
      total_gross=40000,
      **(filing if filed else {"status": "generated"}),
    )
    if filed:
      await agi_kvittens_reconcile.record_agi_kvittenser(self.session, self.doors.company_id, 2026, 5, [ORIGINAL], "cron")
    return original, await self.run(41000, is_correction=True, corrects_run_id=original)

  async def generate(self, run_id: UUID) -> bool | None:
    """Generate the run's AGI; answers whether it is a correction."""
    self.roster.run_id = run_id
    result = await self.roster.generate()
    assert (result.ok, result.period_year, result.period_month) == (True, 2026, 5), (result.code, result.details)
    return result.is_correction

  async def submit(self, run_id: UUID) -> str:
    """Send the run's AGI for signing; answers the XML Skatteverket got."""
    sent = await submit_agi_chain(self.doors.context(), str(run_id))
    assert isinstance(sent, AgiSentForSigning), sent
    assert sent.posted.target.period == "202605"
    return next(str(call.body) for call in self.doors.skv.calls if call.path.endswith("/underlag"))

  async def kvittens_pass(self, *listed: dict[str, Any]) -> list[tuple[str, str | None]]:
    """What the cron does while Skatteverket lists these: every declaration awaiting signature, reconciled."""
    self.doors.skv.on("/kvittenser", answer({"kvittenser": list(listed)}))
    sql = "SELECT * FROM agi_declarations WHERE company_id = :c AND status = 'pending_signature'"
    outcomes = []
    for row in (await self.session.execute(text(sql), {"c": self.roster.company})).mappings().all():
      pending = PendingAgiDeclaration(str(row["id"]), self.doors.company_id, str(row["salary_run_id"]), row["period_year"], row["period_month"])
      outcome = await reconcile_agi_declaration(self.session, pending, reconciled_by="cron")
      outcomes.append((outcome.status, getattr(outcome, "kvittensnummer", None)))
    return outcomes

  async def declaration(self) -> dict[str, Any]:
    """The month's one row."""
    sql = "SELECT * FROM agi_declarations WHERE company_id = :c AND period_month = 5"
    return dict((await self.session.execute(text(sql), {"c": self.roster.company})).mappings().one())

  async def stamp(self, run_id: UUID) -> datetime | None:
    return (await self.session.execute(text("SELECT agi_submitted_at FROM salary_runs WHERE id = :id"), {"id": run_id})).scalar_one()

  async def receipts(self) -> list[str]:
    sql = "SELECT uuid_kvittens FROM agi_kvittenser WHERE company_id = :c ORDER BY 1"
    return list((await self.session.execute(text(sql), {"c": self.roster.company})).scalars())


@pytest_asyncio.fixture
async def may(doors: Doors, monkeypatch: pytest.MonkeyPatch) -> Month:
  company, user = UUID(doors.company_id), doors.world.user
  await employer(doors.session, user, company)
  employee = await insert_employee(doors.session, company, user.id, specification_number=1, f_skatt_status="a_skatt")
  return Month(doors, employee, monkeypatch)


async def test_a_correction_starts_unfiled_waits_for_its_own_kvittens_and_is_promoted_on_it(may: Month) -> None:
  original, correction = await may.corrected(filed=True)

  # The correction's generation takes over the period's row, unfiled. The original filing stays on its run and its receipt.
  assert await may.generate(correction) is True
  row = await may.declaration()
  assert (row["salary_run_id"], row["status"], row["kvittensnummer"], row["submitted_at"], row["total_gross"]) == (correction, "generated", None, None, 41000)
  assert (await may.stamp(original), await may.receipts()) == (at(ORIGINAL), ["k-original"])

  posted = await may.submit(correction)
  row = await may.declaration()
  assert (row["xml_content"], row["status"]) == (posted, "pending_signature")

  # Before the correction is signed Skatteverket lists only the original's kvittens.
  assert await may.kvittens_pass(ORIGINAL) == [("still_pending", None)]
  assert (await may.declaration())["status"] == "pending_signature"
  assert (await may.stamp(correction), may.completed_deadlines) == (None, 0)

  assert await may.kvittens_pass(ORIGINAL, CORRECTION) == [("signed", "k-correction")]
  row = await may.declaration()
  assert (row["salary_run_id"], row["status"], row["kvittensnummer"], row["submitted_at"]) == (correction, "submitted", "k-correction", at(CORRECTION))
  assert (await may.stamp(correction), await may.stamp(original)) == (at(CORRECTION), at(ORIGINAL))
  assert await may.receipts() == ["k-correction", "k-original"]
  assert may.completed_deadlines == 1

  assert await may.kvittens_pass(ORIGINAL, CORRECTION) == []


async def test_a_run_with_no_earlier_filing_is_filed_on_the_newest_kvittens(may: Month) -> None:
  run_id = await may.run(40000)
  assert await may.generate(run_id) is False
  row = await may.declaration()
  assert (row["salary_run_id"], row["status"]) == (run_id, "generated")
  await may.submit(run_id)
  assert (await may.declaration())["status"] == "pending_signature"
  assert await may.kvittens_pass(ORIGINAL) == [("signed", "k-original")]
  row = await may.declaration()
  assert (row["status"], row["kvittensnummer"]) == ("submitted", "k-original")
  assert await may.stamp(run_id) == at(ORIGINAL)


def ba824(xml: str, *filed_periods: str) -> list[str]:
  """Skatteverket's Bearbetningskontroll ba_824 as the upload applies it, from Bilaga Kontroller 1.1.18.1: "Frånvarouppgifter får inte
  finnas för RedovisningsPeriod, FK006, där första deklaration redan har skickats in." Failing it stops the whole file (Teknisk
  beskrivning 1.1.18.2, 12.5.1). Answers the FK006 of every frånvarouppgift in the file it refuses, given the periods already filed."""
  blocks = re.findall(r"<gem:Franvarouppgift>(.*?)</gem:Franvarouppgift>", xml, re.DOTALL)
  periods = [found.group(1) if (found := re.search(r'<gem:RedovisningsPeriod faltkod="006">(\d{6})<', block)) else "" for block in blocks]
  return [period for period in periods if period in filed_periods]


class TestACorrectedMonthsParentalDayStaysWithItsFirstDeclaration:
  """Kontroller ba_824."""

  async def corrected(self, may: Month, *, filed: bool) -> tuple[UUID, UUID]:
    runs = await may.corrected(filed=filed)
    await may.roster.absence(1, "2026-05-12", kind="parental")
    return runs

  async def test_a_rattelse_of_a_filed_month_carries_the_corrected_iu_and_none_of_its_franvarouppgifter(self, may: Month) -> None:
    _, correction = await self.corrected(may, filed=True)
    assert await may.generate(correction) is True
    posted = await may.submit(correction)
    assert (ba824(posted, "202605"), franvaro_dates(posted)) == ([], [])
    assert '<gem:KontantErsattningUlagAG faltkod="011">41000</gem:KontantErsattningUlagAG>' in posted
    assert (await may.declaration())["xml_content"] == posted

  async def test_a_correction_of_a_month_not_filed_yet_keeps_the_day(self, may: Month) -> None:
    _, correction = await self.corrected(may, filed=False)
    assert await may.generate(correction) is True
    posted = await may.submit(correction)
    assert (ba824(posted), franvaro_dates(posted)) == ([], ["2026-05-12"])
    # The judge does refuse that file for a month already filed.
    assert ba824(posted, "202605") == ["202605"]

  async def test_reads_a_filing_from_the_filed_runs_stamp_alone_and_never_from_another_months(self, may: Month) -> None:
    original, correction = await self.corrected(may, filed=False)
    await may.run(40000, month=4, payment_date="2026-04-24", agi_submitted_at=datetime.fromisoformat("2026-05-08T09:00:00+00:00"))
    await may.generate(correction)
    assert franvaro_dates((await may.declaration())["xml_content"]) == ["2026-05-12"]

    # May's original is signed: only its run says so. No kvittens is recorded and the row already holds the unfiled correction.
    await may.session.execute(text("UPDATE salary_runs SET agi_submitted_at = :at WHERE id = :id"), {"at": at(ORIGINAL), "id": original})
    assert await may.receipts() == []
    await may.generate(correction)
    xml = (await may.declaration())["xml_content"]
    assert (franvaro_dates(xml), ba824(xml, "202605")) == ([], [])
