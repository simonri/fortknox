"""Port of tests/pg/supplier-invoice-attest-steps.pg.test.ts: ordered attest steps and substitutes (#192, migration
20261108180000), förattest per project first, then the attest, and a substitute attesting in an attester's place, applied
when an approval is recorded (attest_supplier_invoice).

  1. opt-in: for a company that names no förattestant, no project attester and no substitute, the rules answer exactly
     what Accounted's ruling of 20261102202100 answered, case by case (a pg_temp twin:
     accounted_attest_ruling_before_192.sql);
  2. Accounted's SQL rules (accounted_attest_ruling.sql) and the Python rules agree, case by case, with förattest groups,
     projects on lines, substitutes that run, ended or have not started, and trails with steps and substitutes;
  3. through the doors: the project leader förattests in the app, ekonomi is refused until then and attests after,
     payment holds the invoice until the attest, and the attesters are queued for the mail;
  4. a substitute named in Inställningar > Attest attests through the mail as the attester, with the attester's limit,
     recorded "B för A"; a member names only their own substitute, and every change is logged;
  5. the förattest is saved with the policy, a project must be one of the company's, and a save that does not touch it
     keeps it.

Accounted's new ruling is Python here, so 1 compares the old SQL with the Python rules themselves. The TS also called
add_company_attest_substitute and updated the table as a session: both are answered by the routes a session has and by the
table's writers in the source (table_writers).
"""

import json
import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.common.dates import today_iso_stockholm
from api.supplier_invoices import attest_service
from api.supplier_invoices.attest_policy import pre_attest_groups
from api.supplier_invoices.attest_policy_read import load_attest_policy
from api.tests.fixtures.pg import insert_company_member, insert_user, refused, scalar, seed_company, set_active_company
from api.tests.purchasing.attest_world import Doors, add_limit, answers, blocked, load_twins, marker, python_ruling, registered_invoice, shape, sql_ruling
from api.tests.purchasing.si_fakes import rows
from api.tests.purchasing.table_writers import table_writers
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

POLICY = "/supplier-invoices/attest-policy"
SUBSTITUTES = f"{POLICY}/substitutes"
OTHER_STEP = {"error": {"code": "ATTEST_NOT_ALLOWED", "details": {"reason": "other_step"}}}


@dataclass(frozen=True)
class World:
  """A construction company under faktureringsmetoden: the owner, Eva and Ville of ekonomi, Petra and Pål who lead
  projects P100 and P200, Bosse who stands in, Cilla who registers, and Vera, a viewer."""

  owner: str
  eva: str
  ville: str
  petra: str
  pal: str
  bosse: str
  cilla: str
  vera: str
  company_id: UUID
  supplier_id: str


async def seed_world(session: AsyncSession) -> World:
  s = await seed_company(session)
  people = [await insert_user(session) for _ in range(7)]
  for user_id in people[:6]:
    await insert_company_member(session, s.company_id, user_id, "member")
  await insert_company_member(session, s.company_id, people[6], "viewer")
  for user_id in (s.user_id, *people):
    await set_active_company(session, user_id, s.company_id)
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, entity_type, vat_registered, accounting_method) VALUES (:c, 'aktiebolag', true, 'accrual')
      ON CONFLICT (company_id) DO UPDATE SET accounting_method = EXCLUDED.accounting_method
    """),
    {"c": s.company_id},
  )
  supplier_id = await scalar(
    session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Byggvaror AB') RETURNING id", u=s.user_id, c=s.company_id
  )
  # The projects (dimension 6, seeded with the company where the trigger does it).
  await session.execute(
    text("INSERT INTO dimensions (company_id, sie_dim_no, name, is_system) VALUES (:c, 6, 'Projekt', true) ON CONFLICT (company_id, sie_dim_no) DO NOTHING"),
    {"c": s.company_id},
  )
  await session.execute(
    text("""
      INSERT INTO dimension_values (company_id, dimension_id, code, name)
      SELECT :c, d.id, v.code, v.name FROM dimensions d, (VALUES ('P100', 'Kv. Eken'), ('P200', 'Kv. Linden')) AS v(code, name)
       WHERE d.company_id = :c AND d.sie_dim_no = 6
    """),
    {"c": s.company_id},
  )
  eva, ville, petra, pal, bosse, cilla, vera = (str(user_id) for user_id in people)
  return World(str(s.user_id), eva, ville, petra, pal, bosse, cilla, vera, s.company_id, str(supplier_id))


def project_dimensions(project: str | None) -> str:
  return json.dumps({} if project is None else {"6": project})


async def project_invoice(
  session: AsyncSession, w: World, total: int, *, own: str | None = None, lines: Sequence[str | None] = (), registrant: str | None = None
) -> str:
  """An unattested invoice Cilla registered: its own project (or none) and lines with theirs."""
  invoice_id = await registered_invoice(session, w, total, registrant=registrant)
  await session.execute(
    text("UPDATE supplier_invoices SET default_dimensions = CAST(:d AS jsonb) WHERE id = :id"), {"id": invoice_id, "d": project_dimensions(own)}
  )
  for project in lines:
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_items
          (supplier_invoice_id, description, quantity, unit_price, line_total, account_number, vat_rate, vat_amount, dimensions)
        VALUES (:id, 'Material', 1, :net, :net, '4010', 0.25, 0, CAST(:d AS jsonb))
      """),
      {"id": invoice_id, "net": total * 8 // 10, "d": project_dimensions(project)},
    )
  return invoice_id


async def add_policy(session: AsyncSession, w: World, **columns: Any) -> None:
  """The issue's policy: Eva and Ville attest, Petra förattests P100 and Pål P200."""
  values = {
    "enabled": True,
    "threshold_amount": None,
    "mode": "any",
    "attesters": [w.eva, w.ville],
    "preparer_may_attest": False,
    "two_step_from_sek": None,
    "pre_attesters": [],
    "project_attesters": {"P100": [w.petra], "P200": [w.pal]},
    **columns,
  }
  await session.execute(
    text("""
      INSERT INTO company_attest_policies
        (company_id, enabled, threshold_amount, mode, attesters, preparer_may_attest, two_step_from_sek, updated_by, pre_attesters, project_attesters)
      VALUES (:c, :enabled, :threshold_amount, :mode, CAST(:attesters AS uuid[]), :preparer_may_attest, :two_step_from_sek, :owner,
              CAST(:pre_attesters AS uuid[]), CAST(:project_attesters AS jsonb))
    """),
    {**values, "project_attesters": json.dumps(values["project_attesters"]), "c": w.company_id, "owner": w.owner},
  )


async def add_decision(
  session: AsyncSession, w: World, invoice_id: str, user_id: str, k: int, *, approved: bool, stage: str | None, on_behalf_of: str | None = None
) -> None:
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_attestations (company_id, supplier_invoice_id, user_id, decision, source, decided_at, stage, on_behalf_of)
      VALUES (:c, :id, :u, :decision, 'app', :at, :stage, :behalf)
    """),
    {
      "c": w.company_id,
      "id": invoice_id,
      "u": user_id,
      "decision": "approved" if approved else "rejected",
      "at": datetime(2026, 10, 1, 9, 10 - k, tzinfo=UTC),
      "stage": stage,
      "behalf": on_behalf_of,
    },
  )


type TrailRow = tuple[str, str, str, int | None, str | None, str | None, str | None]


async def trail(session: AsyncSession, invoice_id: str) -> list[TrailRow]:
  """(user, decision, source, step, stage, on behalf of, limit in SEK) of every decision, oldest first."""
  found = await rows(
    session,
    """SELECT user_id::text, decision, source, step, stage, on_behalf_of::text, limit_sek::text
         FROM supplier_invoice_attestations WHERE supplier_invoice_id = :id ORDER BY decided_at""",
    id=invoice_id,
  )
  return [(r["user_id"], r["decision"], r["source"], r["step"], r["stage"], r["on_behalf_of"], r["limit_sek"]) for r in found]


async def facts_of(session: AsyncSession, w: World, invoice_id: str) -> Any:
  invoice = await attest_service._load_invoice(session, w.company_id, invoice_id)
  assert invoice is not None
  return await attest_service._load_facts(session, w.company_id, invoice)


def step_shape(ruling: dict[str, Any]) -> tuple[Any, ...]:
  """`shape`, and of a recorded approval its step's name and whom it is given for."""
  recorded = ruling["kind"] == "record"
  return (*shape(ruling), (ruling.get("stage") or "final") if recorded else None, ruling.get("on_behalf_of") if recorded else None)


def day(offset: int) -> date:
  return date.fromisoformat(today_iso_stockholm()) + timedelta(days=offset)


class TestOptInACompanyThatNamesNoneOfItIsRuledExactlyAsBefore:
  async def test_answers_what_the_ruling_of_20261102202100_answered_case_by_case_but_for_the_step_it_now_names(self, session: AsyncSession) -> None:
    await load_twins(session, "accounted_attest_ruling_before_192.sql")
    w = await seed_world(session)
    people = [w.owner, w.eva, w.ville, w.petra, w.cilla, w.vera, str(await insert_user(session))]
    rng = random.Random(1192)
    mismatches: list[Any] = []
    outcomes: set[str] = set()

    for case in range(160):
      savepoint = await session.begin_nested()
      await session.execute(
        text("UPDATE company_settings SET accounting_method = :m WHERE company_id = :c"), {"m": rng.choice(["accrual", "accrual", "cash"]), "c": w.company_id}
      )
      attesters = [person for person in people if rng.random() < 0.55]
      enabled = bool(attesters) and rng.random() < 0.9
      await add_policy(
        session,
        w,
        enabled=enabled,
        threshold_amount=rng.choice([None, None, 1000, 50000]),
        mode=rng.choice(["any", "any", "all"]),
        attesters=attesters,
        preparer_may_attest=rng.random() < 0.3,
        two_step_from_sek=rng.choice([0, 20000, 80000]) if enabled and len(attesters) >= 2 and rng.random() < 0.5 else None,
        project_attesters={},
      )
      for person in people:
        if rng.random() >= 0.5:
          await add_limit(session, w, person, rng.choice([None, 1, 10000, 60000, 100000]))
      # Invoices carry projects all the same: with nobody named for one, they change nothing.
      invoice_id = await project_invoice(
        session,
        w,
        rng.choice([500, 10000, 60000, 80000, 120000]),
        own=rng.choice([None, "P100"]),
        lines=rng.choice([[], ["P200"], [None, "P100"]]),
        registrant=rng.choice([w.owner, w.eva, w.ville, w.cilla]),
      )
      for k in range(rng.randrange(4), 0, -1):
        # New rows name their step 'final'; rows from before have none.
        await add_decision(session, w, invoice_id, rng.choice(people), k, approved=rng.random() < 0.8, stage=rng.choice([None, "final"]))

      facts = await facts_of(session, w, invoice_id)
      for actor in people:
        for via_key in (False, True):
          ceiling = rng.choice([None, 30000, 70000]) if via_key else None
          before = await sql_ruling(session, "attest_ruling_before_192", w, invoice_id, actor, via_key=via_key, ceiling=ceiling)
          after = await python_ruling(facts, actor, via_key=via_key, ceiling=ceiling)
          outcomes.add("/".join(str(before[key]) for key in ("kind", "code", "reason") if before.get(key)))
          if step_shape(before) != step_shape(after):
            mismatches.append({"case": case, "actor": people.index(actor), "via_key": via_key, "ceiling": ceiling, "before": before, "after": after})
      await savepoint.rollback()

    assert mismatches[:5] == []
    assert outcomes == {
      "record",
      "refused/ATTEST_ALREADY_GIVEN",
      "refused/ATTEST_LIMIT_EXCEEDED/key_limit",
      "refused/ATTEST_LIMIT_EXCEEDED/limit",
      "refused/ATTEST_NOT_ALLOWED/not_attester",
      "refused/ATTEST_NOT_ALLOWED/registrant",
      "refused/FORBIDDEN/not_member",
      "refused/FORBIDDEN/read_only",
      "unrestricted",
    }


class TestTheSqlRulesAndThePythonRulesAgree:
  async def test_rule_alike_with_forattest_projects_on_lines_substitutes_and_trails_with_steps(self, session: AsyncSession) -> None:
    await load_twins(session, "accounted_attest_ruling.sql")
    w = await seed_world(session)
    people = [w.owner, w.eva, w.ville, w.petra, w.pal, w.bosse, w.cilla, w.vera, str(await insert_user(session))]
    rng = random.Random(192)
    mismatches: list[Any] = []
    outcomes: set[str] = set()

    for case in range(260):
      savepoint = await session.begin_nested()
      invoice_id = await self._generate(session, w, people, rng)
      facts = await facts_of(session, w, invoice_id)

      # The groups themselves agree.
      sql_groups = await scalar(
        session,
        "SELECT pg_temp.supplier_invoice_pre_attest_groups(CAST(:c AS uuid), CAST(:id AS uuid))",
        c=str(w.company_id),
        id=invoice_id,
      )
      theirs_groups = [{"project": g["project"], "attesters": list(dict.fromkeys(g["attesters"]))} for g in sql_groups]
      ours_groups = pre_attest_groups(facts.policy, facts.invoice)
      if theirs_groups != ours_groups:
        mismatches.append({"case": case, "sql_groups": theirs_groups, "python_groups": ours_groups})

      for actor in people:
        for via_key in (False, True):
          ceiling = rng.choice([None, 30000]) if via_key else None
          theirs = step_shape(await sql_ruling(session, "supplier_invoice_attest_ruling", w, invoice_id, actor, via_key=via_key, ceiling=ceiling))
          ours = step_shape(await python_ruling(facts, actor, via_key=via_key, ceiling=ceiling))
          stage, on_behalf_of = theirs[-2:]
          outcomes.add("/".join(part for part in (*theirs[:3], stage, "for" if on_behalf_of else None) if part))
          if ours != theirs:
            mismatches.append({"case": case, "actor": people.index(actor), "via_key": via_key, "sql": theirs, "python": ours})
      await savepoint.rollback()

    assert mismatches[:5] == []
    # The cases reach the new outcomes, so agreement is not agreement on a few.
    assert outcomes >= {
      "record/pre",
      "record/final",
      "record/pre/for",
      "record/final/for",
      "refused/ATTEST_NOT_ALLOWED/other_step",
      "refused/ATTEST_ALREADY_GIVEN",
    }

  async def _generate(self, session: AsyncSession, w: World, people: list[str], rng: random.Random) -> str:
    """One company's policy, limits and substitutes, and one invoice with its projects and decisions. Answers the
    invoice."""

    def some(probability: float) -> list[str]:
      return [person for person in people if rng.random() < probability]

    attesters = some(0.5)
    enabled = bool(attesters) and rng.random() < 0.92
    project_attesters = {code: named for code in ("P100", "P200") if (named := some(0.3)) and rng.random() < 0.75}
    await add_policy(
      session,
      w,
      enabled=enabled,
      threshold_amount=rng.choice([None, None, 1000]),
      mode=rng.choice(["any", "any", "all"]),
      attesters=attesters,
      preparer_may_attest=rng.random() < 0.25,
      two_step_from_sek=rng.choice([0, 50000]) if enabled and len(attesters) >= 2 and rng.random() < 0.4 else None,
      pre_attesters=some(0.3) if rng.random() < 0.5 else [],
      project_attesters=project_attesters,
    )
    for person in people:
      if rng.random() >= 0.6:
        await add_limit(session, w, person, rng.choice([None, 1000, 60000]))

    # Substitutes: running today, ended, or not started yet.
    running: list[tuple[str, str]] = []
    for _ in range(rng.randrange(3)):
      principal = rng.choice(people[:8])
      substitute = rng.choice([person for person in people if person != principal])
      starts, ends = rng.choice([(-1, 0), (-1, 0), (-9, -1), (1, 5)])
      await session.execute(
        text("""
          INSERT INTO company_attest_substitutes (company_id, user_id, substitute_user_id, starts_on, ends_on, created_by)
          VALUES (:c, :u, :s, :starts, :ends, :owner)
        """),
        {"c": w.company_id, "u": principal, "s": substitute, "starts": day(starts), "ends": day(ends), "owner": w.owner},
      )
      if ends == 0:
        running.append((principal, substitute))

    invoice_id = await project_invoice(
      session,
      w,
      rng.choice([500, 10000, 60000]),
      own=rng.choice([None, "P100", "P200", "P900"]),
      # '' on a line clears the invoice's project, as the verifikat books it.
      lines=rng.choice([[], ["P100"], [None], ["P200", None], ["P100", "P200"], ["P900"], [""], ["", "P200"]]),
      registrant=rng.choice([w.owner, w.eva, w.petra, w.cilla]),
    )
    for k in range(rng.randrange(4), 0, -1):
      stands_for, giver = rng.choice(running) if running and rng.random() < 0.3 else (None, rng.choice(people))
      approved = rng.random() < 0.85
      stage = rng.choice(["pre", "final", None]) if approved else None
      await add_decision(session, w, invoice_id, giver, k, approved=approved, stage=stage, on_behalf_of=stands_for)
    return invoice_id


class TestThroughTheDoorsTheProjectLeaderFirstThenEkonomi:
  async def test_holds_ekonomi_until_the_forattest_records_each_step_and_pays_only_once_attested(self, doors: Doors, session: AsyncSession) -> None:
    w = await seed_world(session)
    await add_policy(session, w)
    invoice_id = await project_invoice(session, w, 30000, own="P100", lines=["P100"])

    assert answers(await doors.approve(w.eva, invoice_id), 403, OTHER_STEP)
    assert await trail(session, invoice_id) == []
    # Pål leads another project: not his to förattest.
    assert answers(await doors.approve(w.pal, invoice_id), 403, {"error": {"code": "ATTEST_NOT_ALLOWED", "details": {"reason": "not_attester"}}})

    waits = {"approved": False, "stage": "final", "remaining": [w.eva, w.ville]}
    assert answers(await doors.approve(w.petra, invoice_id), 200, {"data": {"status": "registered", "attest": waits}})
    assert await marker(session, invoice_id) == ("registered", False, None)
    assert await blocked(session, w, invoice_id)

    assert answers(await doors.approve_by_link(w, w.eva, invoice_id), 200, {"data": {"decision": "approved", "attested": True}})
    assert await marker(session, invoice_id) == ("approved", True, w.eva)
    assert not await blocked(session, w, invoice_id)
    assert await trail(session, invoice_id) == [
      (w.petra, "approved", "app", 1, "pre", None, None),
      (w.eva, "approved", "email_link", 2, "final", None, None),
    ]

  async def test_asks_each_project_its_own_forattest_and_queues_the_attesters_for_the_mail_once_the_last_is_given(
    self, doors: Doors, session: AsyncSession
  ) -> None:
    w = await seed_world(session)
    await add_policy(session, w)
    invoice_id = await project_invoice(session, w, 30000, lines=["P100", "P200"])
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_attest_mail_state (supplier_invoice_id, company_id, queued_at, asked_at)
        VALUES (:id, :c, now() - interval '1 day', now() - interval '1 day')
      """),
      {"id": invoice_id, "c": w.company_id},
    )

    async def mail_state() -> list[dict[str, Any]]:
      return await rows(
        session,
        """SELECT asked_at IS NOT NULL AS asked, queued_at > now() - interval '1 minute' AS fresh
             FROM supplier_invoice_attest_mail_state WHERE supplier_invoice_id = :id""",
        id=invoice_id,
      )

    assert answers(await doors.approve(w.petra, invoice_id), 200, {})
    assert await mail_state() == [{"asked": True, "fresh": False}]
    assert answers(await doors.approve(w.ville, invoice_id), 403, OTHER_STEP)

    assert answers(await doors.approve(w.pal, invoice_id), 200, {})
    # The förattest is complete: the attesters' round is queued, as for a new registration.
    assert await mail_state() == [{"asked": False, "fresh": True}]
    assert answers(await doors.approve(w.ville, invoice_id), 200, {})
    assert await marker(session, invoice_id) == ("approved", True, w.ville)

  async def test_never_lets_one_person_give_both_steps(self, doors: Doors, session: AsyncSession) -> None:
    w = await seed_world(session)
    # Eva leads P100 and attests: her förattest leaves the attest to Ville.
    await add_policy(session, w, project_attesters={"P100": [w.eva]})
    invoice_id = await project_invoice(session, w, 30000, own="P100")
    assert answers(await doors.approve(w.eva, invoice_id), 200, {})
    assert answers(await doors.approve(w.eva, invoice_id), 409, {"error": {"code": "ATTEST_ALREADY_GIVEN"}})
    assert answers(await doors.approve(w.ville, invoice_id), 200, {})
    assert await marker(session, invoice_id) == ("approved", True, w.ville)


class TestSubstitutes:
  async def _add(self, doors: Doors, actor: str, user_id: str, substitute: str, days: int = 0) -> httpx.Response:
    """`actor` names a substitute for `user_id`, from today and `days` on."""
    body = {"user_id": user_id, "substitute_user_id": substitute, "starts_on": day(0).isoformat(), "ends_on": day(days).isoformat()}
    return await doors.request(actor, "POST", SUBSTITUTES, json=body)

  async def _logged(self, session: AsyncSession, w: World) -> list[tuple[str, str]]:
    found = await rows(
      session,
      """SELECT action, user_id::text FROM audit_log WHERE company_id = :c AND table_name = 'company_attest_substitutes'
          ORDER BY created_at, xmin::text::bigint""",
      c=w.company_id,
    )
    return [(row["action"], row["user_id"]) for row in found]

  async def test_lets_the_substitute_attest_through_the_mail_as_the_attester_with_their_limit_recorded_for_them(
    self, doors: Doors, session: AsyncSession
  ) -> None:
    w = await seed_world(session)
    await add_policy(session, w, project_attesters={})
    await add_limit(session, w, w.eva, 50000)
    await add_limit(session, w, w.bosse, 1000)
    # Eva names Bosse for herself, as a member may.
    added = await self._add(doors, w.eva, w.eva, w.bosse, days=7)
    assert added.status_code == 200, added.text
    [named] = added.json()["data"]["substitutes"]
    assert (named["user_id"], named["substitute_user_id"], named["active"]) == (w.eva, w.bosse, True)

    # Bosse is no attester himself; as Eva's substitute he attests 30 000 kr under her limit.
    invoice_id = await project_invoice(session, w, 30000)
    assert answers(await doors.approve_by_link(w, w.bosse, invoice_id), 200, {})
    assert await marker(session, invoice_id) == ("approved", True, w.bosse)
    assert await trail(session, invoice_id) == [(w.bosse, "approved", "email_link", 1, "final", w.eva, "50000.00")]
    # The policy's one read carries him while the period runs.
    substitution = {"user_id": w.eva, "substitute_user_id": w.bosse}
    assert (await load_attest_policy(session, w.company_id)).get("substitutes") == [substitution]
    assert "substitutes" not in await load_attest_policy(session, w.company_id, day(8).isoformat())

    assert await self._logged(session, w) == [("INSERT", w.eva)]

  async def test_lets_a_member_name_only_their_own_substitute_an_owner_names_and_removes_anyones_logged_as_the_owner(
    self, doors: Doors, session: AsyncSession
  ) -> None:
    w = await seed_world(session)
    await add_policy(session, w, project_attesters={})
    assert (await self._add(doors, w.ville, w.eva, w.bosse)).status_code == 403
    assert await scalar(session, "SELECT count(*) FROM company_attest_substitutes WHERE company_id = :c", c=w.company_id) == 0

    by_owner = await self._add(doors, w.owner, w.eva, w.bosse)
    assert by_owner.status_code == 200, by_owner.text
    substitute_url = f"{SUBSTITUTES}/{by_owner.json()['data']['substitutes'][0]['id']}"

    # Ville cannot remove it, and nobody changes one in place: there is no such route, and no such statement.
    assert (await doors.request(w.ville, "DELETE", substitute_url)).status_code == 403
    for method in ("PUT", "PATCH"):
      assert (await doors.request(w.owner, method, substitute_url, json={"ends_on": day(30).isoformat()})).status_code == 405
    service = "supplier_invoices/attest_service.py"
    assert table_writers("company_attest_substitutes", "CompanyAttestSubstitute") == {(service, "INSERT INTO"), (service, "DELETE FROM")}

    assert answers(await doors.request(w.owner, "DELETE", substitute_url), 200, {"data": {"substitutes": []}})
    assert await self._logged(session, w) == [("INSERT", w.owner), ("DELETE", w.owner)]

    # A period over a year, or that ends before it starts, never reaches the table.
    for ends in (400, -1):
      async with refused(session) as refusal:
        await session.execute(
          text("INSERT INTO company_attest_substitutes (company_id, user_id, substitute_user_id, starts_on, ends_on) VALUES (:c, :u, :s, :starts, :ends)"),
          {"c": w.company_id, "u": w.eva, "s": w.bosse, "starts": day(0), "ends": day(ends)},
        )
      assert (refusal.sqlstate, refusal.constraint) == ("23514", "company_attest_substitutes_period")


class TestTheForattestIsSavedWithThePolicy:
  async def test_saves_the_forattest_refuses_a_project_the_company_does_not_have_and_keeps_it_on_a_save_that_leaves_it_out(
    self, doors: Doors, session: AsyncSession
  ) -> None:
    w = await seed_world(session)

    async def save(**body: Any) -> httpx.Response:
      policy = {"enabled": True, "threshold_amount": None, "mode": "any", "attesters": [w.eva, w.ville], "preparer_may_attest": False, **body}
      return await doors.request(w.owner, "PUT", POLICY, json=policy)

    unknown = await save(project_attesters=[{"project": "P999", "attesters": [w.petra]}])
    assert answers(unknown, 400, {"error": {"code": "ATTEST_PROJECT_NOT_FOUND"}})

    saved = await save(pre_attesters=[w.bosse], project_attesters=[{"project": "P100", "attesters": [w.petra]}])
    assert answers(saved, 200, {"data": {"policy": {"pre_attesters": [w.bosse], "project_attesters": {"P100": [w.petra]}}}})
    assert [project["code"] for project in saved.json()["data"]["projects"]] == ["P100", "P200"]
    # A save that does not touch the förattest (as before #192) keeps it.
    assert answers(await save(threshold_amount=1000), 200, {})
    kept = await rows(
      session,
      """SELECT pre_attesters::text[] AS pre, project_attesters AS projects, threshold_amount::text AS threshold
           FROM company_attest_policies WHERE company_id = :c""",
      c=w.company_id,
    )
    assert kept == [{"pre": [w.bosse], "projects": {"P100": [w.petra]}, "threshold": "1000.00"}]

    # The change is in the audit trail behandlingshistorik reads.
    logged = """SELECT count(*) FROM audit_log
                 WHERE company_id = :c AND table_name = 'company_attest_policies' AND jsonb_exists(new_state->'project_attesters', 'P100')"""
    assert await scalar(session, logged, c=w.company_id) >= 1

    # The shape is held by the database too.
    async with refused(session) as refusal:
      await session.execute(
        text("UPDATE company_attest_policies SET project_attesters = CAST(:p AS jsonb) WHERE company_id = :c"), {"c": w.company_id, "p": '{"P100": []}'}
      )
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "company_attest_policies_project_attesters_check")
