"""The personnummer repair: src/lib/customers/__tests__/org-number-repair.test.ts (13 cases, on real Postgres with the
real cipher) and the command of scripts/repair-customer-personal-number-in-org-number.ts, which has no upstream test.
"""

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import pytest
from api.cli import parties as cli
from api.customers.org_number_repair import (
  OrgNumberRepairRun,
  count_org_number_repair_actions,
  is_writing_action,
  plan_org_number_repair,
  repair_individual_org_numbers,
)
from api.salary import service as salary
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner

# Synthetic personnummer only.
PNR = "19900101-1234"
SAME = "199001011234"
OTHER = "19850505-5555"
BROKEN = "00" * 41  # hex, but no ciphertext of any key
ORG = "556677-8899"

VAULT = {"ct-same": SAME, "ct-other": OTHER}


def _decrypt(stored: str) -> str:
  if stored not in VAULT:
    raise ValueError("bad tag")
  return VAULT[stored]


def _plan(**overrides: Any) -> str | None:
  row = {"customer_type": "individual", "org_number": PNR, "personal_number": None, **overrides}
  return plan_org_number_repair(**row, decrypt=_decrypt)


class TestPlanOrgNumberRepair:
  def test_moves_the_personnummer_when_personal_number_is_empty(self) -> None:
    assert _plan() == "move"

  def test_only_clears_when_personal_number_holds_the_same_number_in_another_written_form(self) -> None:
    assert _plan(personal_number="ct-same") == "clear_same"

  def test_clears_but_reports_when_personal_number_holds_a_different_number(self) -> None:
    assert _plan(personal_number="ct-other") == "clear_differ"

  def test_leaves_a_row_alone_when_the_stored_value_cannot_be_decrypted(self) -> None:
    assert _plan(personal_number="garbage") == "skip_unreadable"

  def test_leaves_an_org_number_that_is_not_a_personnummer_for_a_manual_decision(self) -> None:
    assert _plan(org_number=ORG) == "skip_not_personal_number"

  def test_ignores_business_rows_and_individuals_without_an_org_number(self) -> None:
    assert _plan(customer_type="swedish_business") is None
    assert _plan(org_number=None) is None
    assert _plan(org_number="") is None
    assert _plan(org_number="   ") is None


class TestActions:
  def test_counts_every_action_zero_when_unused(self) -> None:
    assert count_org_number_repair_actions(["move", "move", "clear_differ"]) == {
      "move": 2,
      "clear_same": 0,
      "clear_differ": 1,
      "skip_unreadable": 0,
      "skip_not_personal_number": 0,
    }

  def test_writes_only_for_the_move_and_clear_actions(self) -> None:
    assert is_writing_action("move")
    assert is_writing_action("clear_same")
    assert is_writing_action("clear_differ")
    assert not is_writing_action("skip_unreadable")
    assert not is_writing_action("skip_not_personal_number")


async def _legacy_cards(session: AsyncSession, seeded: Seeded, cards: list[tuple[str | None, str | None, str]]) -> list[UUID]:
  """Rows from before customers_individual_no_org_number (org_number, personal_number, customer_type), with the check
  back in place NOT VALID, as an upgraded database holds them. Returned in the order the repair visits them."""
  definition = await session.scalar(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'customers_individual_no_org_number'"))
  await session.execute(text("ALTER TABLE customers DROP CONSTRAINT customers_individual_no_org_number"))
  ids = []
  for n, (org_number, personal_number, customer_type) in enumerate(cards):
    # Ids ascending in the order given: the repair orders by id.
    ids.append(
      await session.scalar(
        text("""
          INSERT INTO customers (id, user_id, company_id, name, customer_type, org_number, personal_number)
          VALUES (CAST(lpad(to_hex(CAST(:n AS integer)), 8, '0') || substr(gen_random_uuid()::text, 9) AS uuid), :u, :c, 'Kund', :t, :o, :p) RETURNING id
        """),
        {"n": n, "u": seeded.user_id, "c": seeded.company_id, "t": customer_type, "o": org_number, "p": personal_number},
      )
    )
  await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
  await session.execute(text(f"ALTER TABLE customers ADD CONSTRAINT customers_individual_no_org_number {definition.removesuffix(' NOT VALID')} NOT VALID"))
  return ids


async def _card(session: AsyncSession, customer_id: UUID) -> tuple[str | None, str | None]:
  row = (await session.execute(text("SELECT org_number, personal_number FROM customers WHERE id = :id"), {"id": customer_id})).one()
  return row[0], row[1]


async def _audits(session: AsyncSession, ids: list[UUID]) -> list[Any]:
  """The repair's own audit rows of these customers (actor_label tells them from any trigger's)."""
  rows = await session.execute(
    text("SELECT * FROM audit_log WHERE table_name = 'customers' AND actor_label = 'test repair' AND record_id = ANY(:ids) ORDER BY record_id"), {"ids": ids}
  )
  return list(rows.mappings())


class _Interfering:
  """The session, with something happening just before the repair's write to one row (or to audit_log): another writer
  changing the row, or a statement the database refuses."""

  def __init__(self, session: AsyncSession, *, changed: UUID | None = None, refused: UUID | None = None, audit_refused: bool = False) -> None:
    self._session = session
    self._changed = changed
    self._refused = refused
    self._audit_refused = audit_refused

  def begin_nested(self) -> Any:
    return self._session.begin_nested()

  async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
    if getattr(statement, "is_update", False):
      target = statement.compile().params.get("id_1")
      if target == self._changed:
        await self._session.execute(text("UPDATE customers SET org_number = NULL WHERE id = :id"), {"id": target})
      if target == self._refused:
        await self._session.execute(text("DO $$ BEGIN RAISE EXCEPTION 'check violation' USING ERRCODE = '23514'; END $$"))
    if getattr(statement, "is_insert", False) and self._audit_refused:
      await self._session.execute(text("DO $$ BEGIN RAISE EXCEPTION 'permission denied' USING ERRCODE = '42501'; END $$"))
    return await self._session.execute(statement, *args, **kwargs)


@pytest.mark.asyncio
class TestRepairIndividualOrgNumbers:
  async def test_reads_decides_and_counts_in_a_dry_run_and_writes_nothing(self, session: AsyncSession) -> None:
    seeded, other = await seed_company(session), await seed_company(session)
    sealed = salary.encrypt_personnummer(SAME)
    ids = await _legacy_cards(session, seeded, [(PNR, None, "individual"), (PNR, sealed, "individual"), (PNR, None, "swedish_business")])
    ids += await _legacy_cards(session, other, [(ORG, None, "individual")])
    run = await repair_individual_org_numbers(session, apply=False, actor_label="test repair")
    assert (run.individuals, run.companies, run.written, run.stopped) == (3, 2, 0, None)
    assert run.counts == {"move": 1, "clear_same": 1, "clear_differ": 0, "skip_unreadable": 0, "skip_not_personal_number": 1}
    assert [await _card(session, i) for i in ids] == [(PNR, None), (PNR, sealed), (PNR, None), (ORG, None)]
    assert await _audits(session, ids) == []

  async def test_moves_the_personnummer_and_audits_without_the_value(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    sealed, sealed_other = salary.encrypt_personnummer(SAME), salary.encrypt_personnummer(OTHER)
    ids = await _legacy_cards(
      session,
      seeded,
      [
        (PNR, None, "individual"),
        (PNR, sealed, "individual"),
        (PNR, sealed_other, "individual"),
        ("19900101 1234", None, "individual"),
        (ORG, None, "individual"),
        (PNR, BROKEN, "individual"),
      ],
    )
    checkpoints: list[int] = []

    async def checkpoint() -> None:
      checkpoints.append(1)

    run = await repair_individual_org_numbers(session, apply=True, actor_label="test repair", checkpoint=checkpoint)
    assert (run.written, run.changed_underneath, run.failed, run.stopped) == (4, 0, {}, None)
    assert run.counts == {"move": 2, "clear_same": 1, "clear_differ": 1, "skip_unreadable": 1, "skip_not_personal_number": 1}
    # One commit per statement: the update, then its audit row.
    assert len(checkpoints) == 8

    moved = await _card(session, ids[0])
    assert moved[0] is None and moved[1] is not None and PNR not in moved[1]
    assert salary.decrypt_personnummer(moved[1]) == PNR
    assert await _card(session, ids[1]) == (None, sealed)
    assert await _card(session, ids[2]) == (None, sealed_other)
    spaced = await _card(session, ids[3])
    assert spaced[1] is not None and salary.decrypt_personnummer(spaced[1]) == SAME
    assert await _card(session, ids[4]) == (ORG, None)
    assert await _card(session, ids[5]) == (PNR, BROKEN)

    audits = await _audits(session, ids)
    assert [(a["record_id"], a["new_state"]["repair_action"]) for a in audits] == list(
      zip(ids[:4], ["move", "clear_same", "clear_differ", "move"], strict=True)
    )
    for audit in audits:
      assert (audit["action"], audit["actor_type"], audit["actor_id"]) == ("UPDATE", "system", None)
      assert (audit["user_id"], audit["company_id"]) == (seeded.user_id, seeded.company_id)
      assert audit["old_state"] == {"org_number_set": True}
      assert set(audit["new_state"]) == {"org_number", "personal_number_set", "repair_action"}
      assert "19900101" not in json.dumps([audit["old_state"], audit["new_state"], audit["description"]])

    again = await repair_individual_org_numbers(session, apply=True, actor_label="test repair")
    assert (again.individuals, again.written) == (2, 0)

  async def test_skips_a_changed_row_counts_a_failed_write_by_its_code_and_carries_on(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    ids = await _legacy_cards(session, seeded, [(PNR, None, "individual")] * 3)
    run = await repair_individual_org_numbers(
      _Interfering(session, changed=ids[0], refused=ids[1]),  # type: ignore[arg-type]
      apply=True,
      actor_label="test repair",
    )
    assert (run.written, run.changed_underneath, run.failed, run.stopped) == (1, 1, {"23514": 1}, None)
    assert await _card(session, ids[1]) == (PNR, None)
    assert [a["record_id"] for a in await _audits(session, ids)] == [ids[2]]

  async def test_stops_at_a_failed_audit_row(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    ids = await _legacy_cards(session, seeded, [(PNR, None, "individual")] * 2)
    run = await repair_individual_org_numbers(
      _Interfering(session, audit_refused=True),  # type: ignore[arg-type]
      apply=True,
      actor_label="test repair",
    )
    assert (run.written, run.stopped, run.audit_error) == (1, "audit_failed", "42501")
    assert (await _card(session, ids[0]))[0] is None
    assert await _card(session, ids[1]) == (PNR, None)

  async def test_writes_nothing_past_the_deadline_and_says_so(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    ids = await _legacy_cards(session, seeded, [(PNR, None, "individual")])
    run = await repair_individual_org_numbers(session, apply=True, actor_label="test repair", deadline=time.time() * 1000 - 1)
    assert (run.individuals, run.written, run.stopped) == (1, 0, "deadline")
    assert await _card(session, ids[0]) == (PNR, None)

  async def test_the_company_option_limits_the_run(self, session: AsyncSession) -> None:
    seeded, other = await seed_company(session), await seed_company(session)
    mine = await _legacy_cards(session, seeded, [(PNR, None, "individual")])
    theirs = await _legacy_cards(session, other, [(PNR, None, "individual")])
    run = await repair_individual_org_numbers(session, apply=True, actor_label="test repair", company_id=other.company_id)
    assert (run.individuals, run.written) == (1, 1)
    assert (await _card(session, theirs[0]))[0] is None
    assert await _card(session, mine[0]) == (PNR, None)


COMMAND = "repair-customer-personal-number-in-org-number"


def _run(**overrides: Any) -> OrgNumberRepairRun:
  return OrgNumberRepairRun(**{"individuals": 2, "companies": 1, "counts": count_org_number_repair_actions(["move", "clear_same"]), **overrides})


class TestRepairCommand:
  @pytest.fixture
  def repaired(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The run the command prints, and the options it was called with."""
    state: dict[str, Any] = {"run": _run(), "calls": []}

    @asynccontextmanager
    async def fake_session(_application: str) -> AsyncIterator[Any]:
      class Session:
        async def commit(self) -> None: ...
        async def rollback(self) -> None: ...

      yield Session()

    async def fake_repair(_session: Any, **options: Any) -> OrgNumberRepairRun:
      state["calls"].append(options)
      return state["run"]

    monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "k")
    monkeypatch.setattr(cli, "_session", fake_session)
    monkeypatch.setattr("api.customers.org_number_repair.repair_individual_org_numbers", fake_repair)
    return state

  def test_the_dry_run_prints_counts_and_does_not_apply(self, repaired: dict[str, Any]) -> None:
    result = CliRunner().invoke(cli.app, [COMMAND])
    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert lines[0].endswith("   mode: DRY RUN (read-only)   scope: all companies")
    assert lines[1:] == [
      "Individuals with a non-blank org_number: 2, in 1 companies.",
      "  move                       1",
      "  clear_same                 1",
      "  clear_differ               0",
      "  skip_unreadable            0",
      "  skip_not_personal_number   0",
      "Dry run: nothing written. Re-run with --apply to write.",
    ]
    assert repaired["calls"][0]["apply"] is False and repaired["calls"][0]["company_id"] is None

  def test_apply_prints_what_was_written_and_the_failures_by_code(self, repaired: dict[str, Any]) -> None:
    company = "0b0c0d0e-0000-4000-8000-000000000001"
    repaired["run"] = _run(written=1, changed_underneath=2, failed={"23514": 1})
    result = CliRunner().invoke(cli.app, [COMMAND, "--apply", "--company", company])
    assert result.exit_code == 0
    assert result.output.splitlines()[0].endswith("   mode: APPLY   scope: one company")
    assert result.output.splitlines()[-2:] == ["Done. written: 1, changed underneath (skipped): 2, failed: 1", "  failed with 23514: 1"]
    options = repaired["calls"][0]
    assert (options["apply"], options["company_id"]) == (True, UUID(company))
    assert options["actor_label"] == "script repair-customer-personal-number-in-org-number"

  def test_a_failed_audit_row_exits_with_an_error(self, repaired: dict[str, Any]) -> None:
    repaired["run"] = _run(written=1, stopped="audit_failed", audit_error="42501")
    result = CliRunner().invoke(cli.app, [COMMAND, "--apply"])
    assert result.exit_code == 1
    assert "Stopped: the audit_log row for the last repaired customer failed (42501). written so far: 1;" in result.output

  @pytest.mark.parametrize("args", [["--company", "nope"], ["--company", "--apply"], ["--company"]])
  def test_a_company_that_is_not_a_uuid_never_widens_the_run(self, repaired: dict[str, Any], args: list[str]) -> None:
    result = CliRunner().invoke(cli.app, [COMMAND, *args])
    assert result.exit_code != 0
    assert repaired["calls"] == []

  @pytest.mark.parametrize("args", [[], ["--apply"]])
  def test_both_modes_need_the_encryption_key(self, repaired: dict[str, Any], monkeypatch: pytest.MonkeyPatch, args: list[str]) -> None:
    monkeypatch.delenv("PERSONNUMMER_ENCRYPTION_KEY")
    monkeypatch.delenv("FORTKNOX_PERSONNUMMER_ENCRYPTION_KEY", raising=False)
    result = CliRunner().invoke(cli.app, [COMMAND, *args])
    assert result.exit_code == 1
    assert "Missing PERSONNUMMER_ENCRYPTION_KEY" in result.output
    assert repaired["calls"] == []
