"""Port of tests/pg/suggestions-exit-check.pg.test.ts: the exit check of the Profiles and Suggestions design's step 3,
one walk through production code (the suggestions and the commit executors) against the real schema:

  "Registering the first employee puts 'Slå på Lön?' in Att göra and in the customer's agent briefing; the user
   accepts it, which switches payroll on and writes a receipt and a dated line in behandlingshistorik."

  1. A company whose profile leaves Lön off (Aktiebolag utan anställda) registers an employee through create_employee,
     the one write every door uses; its employee.created event reaches the first-employee detector, which stages
     "Slå på Lön?" as the system, once.
  2. list_open_suggestions (what Att göra and the briefing read) shows it.
  3. The owner's agent approves it with a key (commit_pending_operation, as the MCP approve tool does):
     set_company_package_choice writes the choice with who decided, the resolved capabilities say payroll is on, the
     suggestion is accepted, and behandlingshistorik carries the dated "Paket påslaget" line naming the key.
  4. A second suggestion answered "Inte nu" through the shared reject write is snoozed, and the detector does not
     stage it again.

create_employee (api.salary.employee_commands), encrypt_personnummer and load_company_capabilities are ported. The
detectors (run_event_detectors, the function the bus subscription calls), list_open_suggestions,
commit_pending_operation and reject_pending_operations are agent's (agent.api.12/24/27), generate_behandlingshistorik
reports' (reports.api.03): the walk is written against their stubs and waits for them (needs_stub). The stub of
generate_behandlingshistorik takes no category filter, so the walk reads the whole period and picks the line by its
code, the line the TS's categories=['installningar'] narrowed to. The PostgREST shim the TS ran through has no
counterpart: the services take the session.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent.service import commit_pending_operation, list_open_suggestions, reject_pending_operations, run_event_detectors
from api.companies.modules.capabilities import load_company_capabilities
from api.reports.service import generate_behandlingshistorik
from api.salary.employee_commands import create_employee
from api.salary.personnummer import encrypt_personnummer
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.agent.service.run_event_detectors")]


async def company_without_payroll(session: AsyncSession) -> Seeded:
  seeded = await seed_company(session)
  await session.execute(text("UPDATE companies SET profile_id = 'limited-company-no-employees', profile_version = 1 WHERE id = :id"), {"id": seeded.company_id})
  return seeded


async def register_employee(session: AsyncSession, company_id: UUID, user_id: UUID) -> str:
  result = await create_employee(
    session,
    company_id=company_id,
    user_id=user_id,
    staged={
      "first_name": "Anna",
      "last_name": "Andersson",
      "employment_start": "2026-10-01",
      "personnummer_encrypted": encrypt_personnummer("190001010000"),
      "personnummer_last4": "0000",
    },
  )
  if not result["ok"]:
    raise AssertionError(f"create_employee refused: {result['code']}")
  return str(result["data"]["employee_id"])


async def payroll_availability(session: AsyncSession, company_id: UUID) -> str:
  capabilities = await load_company_capabilities(session, company_id)
  assert capabilities is not None
  return next(p for p in capabilities["packages"] if p["id"] == "payroll")["availability"]


async def pending_operation(session: AsyncSession, operation_id: Any) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM pending_operations WHERE id = :id"), {"id": operation_id})).mappings().one())


class TestSuggestionsExitCheck:
  async def test_stages_it_once_shows_it_and_an_approval_switches_payroll_on_with_a_receipt_and_a_dated_line(self, session: AsyncSession) -> None:
    s = await company_without_payroll(session)
    assert await payroll_availability(session, s.company_id) == "off"

    # 1. The event wakes the detector; a second employee does not stage it again.
    for i in range(2):
      employee_id = await register_employee(session, s.company_id, s.user_id) if i == 0 else str(uuid4())
      await run_event_detectors(
        session, {"type": "employee.created", "payload": {"employeeId": employee_id, "userId": str(s.user_id), "companyId": str(s.company_id)}}
      )
    staged = (
      (
        await session.execute(
          text("""
            SELECT id, operation_type, actor_type, actor_label, title, risk_level, params, status
              FROM pending_operations WHERE company_id = :c
          """),
          {"c": s.company_id},
        )
      )
      .mappings()
      .all()
    )
    assert len(staged) == 1
    op = staged[0]
    assert {k: op[k] for k in ("operation_type", "actor_type", "actor_label", "title", "risk_level", "status")} == {
      "operation_type": "enable_package",
      "actor_type": "system",
      "actor_label": "Accounted",
      "title": "Slå på Lön?",
      "risk_level": "low",
      "status": "pending",
    }
    assert {k: op["params"].get(k) for k in ("package_id", "source", "suggestion_key")} == {
      "package_id": "payroll",
      "source": "suggestion",
      "suggestion_key": "enable_package:payroll",
    }

    # 2. What Att göra and the agent briefing read.
    open_suggestions = await list_open_suggestions(session, s.company_id)
    assert len(open_suggestions) == 1
    shown = open_suggestions[0]
    assert {k: str(shown[k]) for k in ("pending_operation_id", "detector", "package_id", "title")} == {
      "pending_operation_id": str(op["id"]),
      "detector": "first-employee",
      "package_id": "payroll",
      "title": "Slå på Lön?",
    }
    assert shown["reason"].startswith("Du har registrerat en anställd.")

    # 3. The owner's agent relays the yes with the owner's key.
    result = await commit_pending_operation(
      session,
      s.user_id,
      s.company_id,
      await pending_operation(session, op["id"]),
      commit_method="api_key",
      actor={"type": "api_key", "label": "Claude"},
    )
    assert result["status"] == "committed"
    assert {k: result["data"][k] for k in ("package_id", "enabled", "changed")} == {"package_id": "payroll", "enabled": True, "changed": True}

    choice = (
      (
        await session.execute(
          text("""
            SELECT enabled, source, decided_by, decided_actor_type, decided_actor_label, pending_operation_id
              FROM company_capability_config WHERE company_id = :c AND capability_key = 'package:payroll'
          """),
          {"c": s.company_id},
        )
      )
      .mappings()
      .all()
    )
    assert [dict(r) for r in choice] == [
      {
        "enabled": True,
        "source": "suggestion",
        "decided_by": s.user_id,
        "decided_actor_type": "api_key",
        "decided_actor_label": "Claude",
        "pending_operation_id": op["id"],
      }
    ]
    assert await payroll_availability(session, s.company_id) == "on"
    suggestion = (
      await session.execute(
        text("SELECT state FROM company_suggestions WHERE company_id = :c AND suggestion_key = 'enable_package:payroll'"), {"c": s.company_id}
      )
    ).all()
    assert [r.state for r in suggestion] == ["accepted"]
    assert await list_open_suggestions(session, s.company_id) == []
    assert (await pending_operation(session, op["id"]))["status"] == "committed"

    # The dated line in behandlingshistorik, naming the key that relayed it.
    report = await generate_behandlingshistorik(session, s.company_id, period_id=s.fiscal_period_id)
    assert report is not None
    line = next(e for e in report["events"] if e["code"] == "package.switched_on")
    assert {k: line[k] for k in ("category", "event", "object", "details", "source")} == {
      "category": "installningar",
      "event": "Paket påslaget",
      "object": "Lön",
      "details": ["Källa: godkänt förslag"],
      "source": "audit_log",
    }
    assert line["actor"]["type"] == "api_key"
    assert len(str(line["occurred_at"])[:10].split("-")) == 3

  async def test_inte_nu_through_the_shared_reject_write_snoozes_it_and_the_detector_leaves_it_alone(self, session: AsyncSession) -> None:
    s = await company_without_payroll(session)
    event = {
      "type": "pos.connected",
      "payload": {"connectionId": str(uuid4()), "provider": "heynow", "userId": str(s.user_id), "companyId": str(s.company_id)},
    }
    await run_event_detectors(session, event)
    shown = (await list_open_suggestions(session, s.company_id))[0]
    assert (shown["suggestion_key"], shown["title"]) == ("enable_package:pos-and-webshop", "Slå på Kassa och webbshop?")

    rejected = await reject_pending_operations(
      session,
      {
        "companyId": str(s.company_id),
        "ids": [str(shown["pending_operation_id"])],
        "category": "other",
        "reason": "Inte nu",
        "actor": {"userId": str(s.user_id), "type": "user"},
        "channel": "app",
      },
    )
    assert rejected["ok"] is True
    assert [o["outcome"] for o in rejected["outcomes"]] == ["rejected"]
    rows = (
      await session.execute(
        text("SELECT state, snoozed_until > now() + interval '29 days' AS a_month_out FROM company_suggestions WHERE company_id = :c"),
        {"c": s.company_id},
      )
    ).all()
    assert [(r.state, r.a_month_out) for r in rows] == [("snoozed", True)]

    await run_event_detectors(session, event)
    assert (await session.execute(text("SELECT count(*) FROM pending_operations WHERE company_id = :c"), {"c": s.company_id})).scalar_one() == 1
    assert await list_open_suggestions(session, s.company_id) == []
