"""A reviewed salary run with its stored AGI XML, and the generator's answer handed in: what the AGI filing tests send."""

from datetime import date
from typing import Any

import pytest
from api.salary.agi import generate_declaration
from api.salary.agi.generate_declaration import AgiDeclarationResult
from api.tests.skatteverket.doors import Doors
from api.tests.skatteverket.world import answer
from sqlalchemy import text

SIGNING = {"tillstand": "LOCKED_FOR_SIGNING", "link": "https://skatteverket.se/sign", "meddelande": None}

KONTROLL_WITH_WARNING: dict[str, Any] = {
  "status": "DONE_SUCCESS",
  "kontrollrapport": {
    "status": "OK",
    "antalFel": 0,
    "antalVarningar": 1,
    "redovisningsperioder": [
      {
        "perioder": [
          {
            "period": "202606",
            "antalFel": 0,
            "antalVarningar": 1,
            "kontrollfel": [
              {
                "felkategori": "K",
                "uppgiftsTyp": "IU",
                "textNyckel": "IU_VARNING",
                "specifikationsnummer": 1,
                "identifierare": "199001011234",
                "felmeddelande": "Kontrollera beloppet för 199001011234.",
                "felstatus": "ARENDE",
              }
            ],
          }
        ]
      }
    ],
  },
}


class AgiRun:
  """One reviewed run for June 2026. The generator is replaced: `xml` is what it makes of today's data."""

  def __init__(self, doors: Doors, monkeypatch: pytest.MonkeyPatch, run_id: str, declaration_id: str) -> None:
    self.doors = doors
    self.run_id = run_id
    self.declaration_id = declaration_id
    self.xml = "<Skatteverket/>"
    self.refusal: AgiDeclarationResult | None = None
    self.generated = 0
    self.calls_at_generation: list[int] = []
    self.waits: list[float] = []
    monkeypatch.setattr(generate_declaration, "generate_agi_declaration", self._generate)
    monkeypatch.setattr("api.skatteverket.agi_submit.asyncio.sleep", self._sleep)
    doors.skv.on("/underlag", answer({"inlamningId": 42}))
    doors.skv.on("/kontrollresultat", answer(KONTROLL_WITH_WARNING))
    doors.skv.on("/skapaGranskningsunderlag", answer(SIGNING))

  async def _sleep(self, seconds: float) -> None:
    self.waits.append(seconds)

  async def _generate(self, session: Any, *, salary_run_id: str, write_only_if_changed: bool, **_: Any) -> AgiDeclarationResult:
    assert (salary_run_id, write_only_if_changed) == (self.run_id, True)
    self.generated += 1
    self.calls_at_generation.append(len(self.doors.skv.calls))
    if self.refusal:
      return self.refusal
    result = await session.execute(
      text("UPDATE agi_declarations SET xml_content = :xml WHERE id = :id AND xml_content <> :xml RETURNING id"), {"xml": self.xml, "id": self.declaration_id}
    )
    return AgiDeclarationResult(ok=True, xml=self.xml, agi_declaration_id=self.declaration_id, unchanged=result.first() is None)

  async def status(self) -> str:
    result = await self.doors.session.execute(text("SELECT status FROM agi_declarations WHERE id = :id"), {"id": self.declaration_id})
    return str(result.scalar_one())

  def posted(self) -> list[Any]:
    return [call.body for call in self.doors.skv.calls if call.path.endswith("/underlag")]

  def signing_calls(self) -> list[Any]:
    return self.doors.skv.to("/skapaGranskningsunderlag")


async def insert_agi_declaration(doors: Doors, *, month: int = 6, run_id: str | None = None, status: str = "generated", **values: Any) -> str:
  return await doors.world.insert(
    "agi_declarations",
    company_id=doors.company_id,
    user_id=doors.world.user.id,
    salary_run_id=run_id,
    period_year=2026,
    period_month=month,
    xml_content="<Skatteverket/>",
    individuppgifter="[]",
    status=status,
    **values,
  )


async def insert_salary_run(doors: Doors, *, month: int = 6, status: str = "approved") -> str:
  return await doors.world.insert(
    "salary_runs",
    company_id=doors.company_id,
    user_id=doors.world.user.id,
    period_year=2026,
    period_month=month,
    payment_date=date(2026, month, 25),
    status=status,
  )


async def open_agi_run(doors: Doors, monkeypatch: pytest.MonkeyPatch) -> AgiRun:
  run_id = await insert_salary_run(doors)
  return AgiRun(doors, monkeypatch, run_id, await insert_agi_declaration(doors, run_id=run_id))
