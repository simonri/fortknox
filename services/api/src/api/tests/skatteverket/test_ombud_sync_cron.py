"""Port of src/app/api/extensions/skatteverket/ombud/sync/cron/__tests__/route.test.ts (23 cases) against the real
connection store: the register is Skatteverket's answer, the claims and the BankID proofs are company_settings and
audit rows. The 401 case has no counterpart (a cron is an actor, there is no CRON_SECRET)."""

from datetime import datetime
from typing import Any
from uuid import UUID

import pytest
from api.integrations.registry import extension_registry
from api.skatteverket import connection_store, jobs, ombud_sync
from api.skatteverket.ombud_sync import OmbudRegisterLookupError
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.salary.conftest import refuse, rename_table
from api.tests.skatteverket.world import World, answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

REGISTER = "/ombud/autentisieratOmbud"


def skol(huvudman: str, signed: str = "2026-07-19") -> dict[str, str]:
  return {"huvudman": huvudman, "roll": "skol", "rollbeskrivning": "Skattekonto, bara läsbehörighet", "giltigFrom": signed}


def moms(huvudman: str) -> dict[str, str]:
  return {"huvudman": huvudman, "roll": "momsdeklaration_ombud", "rollbeskrivning": "Momsdeklaration, ombud", "giltigFrom": "2026-07-19"}


@pytest.fixture(autouse=True)
def _shadow(world: World) -> None:
  world.system_auth("shadow")
  world.skv.on(REGISTER, answer([]))


async def opted_in(world: World, org10: str, *state: str, created_at: str = "2026-07-01T08:00:00+00:00", entity_type: str = "aktiebolag") -> str:
  """A company on the org number with its connection row (granted, granted, verified unless `state` says otherwise)."""
  company_id = await world.company(org10, entity_type=entity_type)
  await world.connection(company_id, f"{'19' if entity_type == 'enskild_firma' else '16'}{org10}", *state, created_at=created_at)
  return company_id


PENDING = ("unknown", "unknown", "pending")
DENIED = ("denied", "denied", "pending")


async def statuses(world: World, company_id: str) -> tuple[str, str]:
  row = await world.connection_row(company_id)
  return row["lasombud_status"], row["moms_ombud_status"]


async def untouched(world: World, company_id: str) -> bool:
  return (await world.connection_row(company_id))["last_probe_at"] is None


class TestOmbudSync:
  async def test_skipped_when_the_extension_is_not_in_the_registry(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extension_registry, "get", lambda _id: None)
    assert await jobs.run_ombud_sync_cron() == {"skipped": True, "reason": "extension_disabled", "processed": 0}
    assert world.skv.calls == []

  async def test_no_op_when_disabled_or_system_auth_is_off_or_unconfigured(self, world: World) -> None:
    world.configure(SKATTEVERKET_ENABLED="false")
    assert (await jobs.run_ombud_sync_cron())["processed"] == 0
    world.configure(SKATTEVERKET_ENABLED="true")
    world.system_auth("off")
    assert (await jobs.run_ombud_sync_cron())["message"] == "System auth not active"
    # 'on' with mTLS, but no certificate and no token URL.
    world.configure(SKATTEVERKET_SYSTEM_AUTH_MODE="on", SKATTEVERKET_SYSTEM_AUTH_MECHANISM="mtls")
    assert (await jobs.run_ombud_sync_cron())["message"] == "System auth not active"
    assert world.skv.calls == []

  async def test_fails_when_the_register_cannot_be_read_without_touching_any_row(self, world: World) -> None:
    company = await opted_in(world, "5560000000", *PENDING)
    world.skv.on(REGISTER, answer("down", 500))
    with pytest.raises(OmbudRegisterLookupError):
      await jobs.run_ombud_sync_cron()
    assert await untouched(world, company)
    assert [event for event, _ in world.log.of("error")] == ["ombudsregister lookup failed"]

  async def test_asks_for_the_whole_register_unaudited_and_reads_a_404_as_empty(self, world: World) -> None:
    company = await opted_in(world, "5560000000", *PENDING)
    world.skv.on(REGISTER, answer("", 404))
    assert (await jobs.run_ombud_sync_cron())["guardReason"] == "empty_register"
    [call] = world.skv.calls
    assert (call.query, call.headers["Accept"], call.headers["Content-Type"]) == ({}, "application/json", "application/json")
    assert call.headers["Authorization"] == "Bearer stub-system-token"
    # The platform's own call as ombud: not written in the per-company table.
    assert await world.audit(company) == []

  async def test_reads_the_register_on_the_swedish_day(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await opted_in(world, "5560000000", *PENDING)
    world.skv.on(REGISTER, answer([skol("165560000000", "2027-01-01")]))
    real, new_years_night = ombud_sync.today_iso_stockholm, datetime.fromisoformat("2026-12-31T23:30:00+00:00")
    monkeypatch.setattr(ombud_sync, "today_iso_stockholm", lambda now=None: real(now or new_years_night))
    await jobs.run_ombud_sync_cron()
    assert (await statuses(world, company))[0] == "granted"

  async def test_records_only_on_rows_that_exist(self, world: World) -> None:
    pending = await opted_in(world, "5560000000", *PENDING)
    partial = await opted_in(world, "5001011234", *DENIED, entity_type="enskild_firma")
    register = [skol("165560000000"), moms("165560000000"), {**skol("195001011234"), "roll": "DEKL"}, moms("195001011234"), skol("165550000000")]
    world.skv.on(REGISTER, answer(register))
    result = await jobs.run_ombud_sync_cron()
    assert (result["registryHuvudman"], result["rows"], result["granted"], result["denied"], result["revoked"], result["guardTripped"]) == (
      3,
      2,
      2,
      0,
      0,
      False,
    )
    assert await statuses(world, pending) == ("granted", "granted")
    assert await statuses(world, partial) == ("denied", "granted")
    assert (await world.session.execute(text("SELECT count(*) FROM skatteverket_company_connections"))).scalar_one() == 2

  async def test_a_grant_signed_before_the_opt_in_is_not_granted_and_says_why(self, world: World) -> None:
    late = await opted_in(world, "5560000000", *PENDING, created_at="2026-08-01T09:00:00+00:00")
    same_day = await opted_in(world, "5001011234", *PENDING, created_at="2026-07-19T06:00:00+00:00", entity_type="enskild_firma")
    world.skv.on(REGISTER, answer([skol("165560000000"), moms("165560000000"), skol("195001011234")]))
    result = await jobs.run_ombud_sync_cron()
    assert (result["granted"], result["denied"]) == (1, 1)
    assert await statuses(world, late) == ("denied", "denied")
    detail = (await world.connection_row(late))["last_probe_detail"]
    assert (detail["lasombud"]["reason"], detail["moms_ombud"]["reason"]) == ("predates_opt_in", "predates_opt_in")
    assert "signerad före kopplingen 2026-08-01, inget BankID-bevis sedan dess" in detail["lasombud"]["detail"]
    assert await statuses(world, same_day) == ("granted", "denied")
    assert "reason" not in (await world.connection_row(same_day))["last_probe_detail"]["moms_ombud"]

  async def test_a_grant_signed_before_the_row_counts_for_a_company_proven_with_bankid(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    created = "2026-11-09T14:43:38+00:00"
    proven = await opted_in(world, "5560000000", *DENIED, created_at=created)
    typed = await opted_in(world, "5570000000", *DENIED, created_at=created)
    fresh = await opted_in(world, "5580000000", *PENDING)
    for company, number in ((proven, "165560000000"), (fresh, "165580000000")):
      await world.own_read(company, number)
    await world.own_read(proven, "165560000000", "inlamnat")
    # Proof of another number says nothing about the typed one.
    await world.own_read(typed, "165560000000")
    register = [skol("165560000000"), moms("165560000000"), skol("165570000000"), moms("165570000000"), skol("165580000000")]
    world.skv.on(REGISTER, answer(register))
    reads: list[tuple[set[str], str]] = []
    real = ombud_sync.find_companies_with_ownership_proof

    async def spy(session: Any, claims: Any, key: Any) -> Any:
      reads.append(({claim.company_id for claim in claims}, key))
      return await real(session, claims, key)

    monkeypatch.setattr(ombud_sync, "find_companies_with_ownership_proof", spy)
    result = await jobs.run_ombud_sync_cron()
    assert reads == [({proven, typed}, "lasombud"), ({proven, typed}, "moms_ombud")]
    assert await statuses(world, proven) == ("granted", "granted")
    assert "reason" not in (await world.connection_row(proven))["last_probe_detail"]["lasombud"]
    assert await untouched(world, typed)
    assert (result["granted"], result["unchanged"]) == (2, 1)

  async def test_a_held_back_claim_stays_frozen_proof_or_not(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    held = await opted_in(world, "5560000000", *DENIED, created_at="2026-11-09T14:43:38+00:00")
    twin = await world.company("556000-0000", name="Twin AB")
    # Both claimants have proven the number, so neither may hold the connection.
    await world.own_read(held, "165560000000")
    await world.own_read(twin, "165560000000")
    world.skv.on(REGISTER, answer([skol("165560000000"), moms("165560000000")]))
    asked: list[Any] = []

    async def no_proof(_session: Any, claims: Any, key: Any) -> dict[str, str]:
      asked.append((claims, key))
      return {}

    monkeypatch.setattr(ombud_sync, "find_companies_with_ownership_proof", no_proof)
    result = await jobs.run_ombud_sync_cron()
    assert asked == [([], "lasombud"), ([], "moms_ombud")]
    assert await untouched(world, held)
    assert (result["contested"], result["granted"]) == (1, 0)

  async def test_an_unreadable_ownership_proof_fails_the_run_before_any_row_is_written(self, world: World) -> None:
    company = await opted_in(world, "5560000000", created_at="2026-11-09T14:43:38+00:00")
    world.skv.on(REGISTER, answer([skol("165560000000"), moms("165560000000")]))
    async with world.session.begin_nested() as savepoint:
      await rename_table(world.session, "skatteverket_api_audit_log")
      inner = await world.session.begin_nested()
      with pytest.raises(Exception, match="skatteverket_api_audit_log"):
        await jobs.run_ombud_sync_cron()
      await inner.rollback()
      await savepoint.rollback()
    assert await untouched(world, company)

  async def test_skips_rows_the_tenant_revoked(self, world: World) -> None:
    company = await opted_in(world, "5560000000", "unknown", "unknown", "revoked")
    world.skv.on(REGISTER, answer([skol("165560000000"), moms("165560000000")]))
    assert (await jobs.run_ombud_sync_cron())["rows"] == 0
    assert await untouched(world, company)

  async def test_unchanged_rows_a_first_denial_and_one_downgrade(self, world: World) -> None:
    kept = [await opted_in(world, org) for org in ("5560000000", "5570000000", "5580000000")]
    gone = await opted_in(world, "5590000000")
    never = await opted_in(world, "5630000000", *DENIED)
    fresh = await opted_in(world, "5620000000", *PENDING)
    listed = [post(f"16{org}") for org in ("5560000000", "5570000000", "5580000000") for post in (skol, moms)]
    world.skv.on(REGISTER, answer(listed))
    result = await jobs.run_ombud_sync_cron()
    assert (result["unchanged"], result["revoked"], result["denied"], result["granted"], result["guardTripped"]) == (4, 1, 1, 0, False)
    for company in (*kept, never):
      assert await untouched(world, company)
    row = await world.connection_row(gone)
    assert (row["lasombud_status"], row["moms_ombud_status"], row["status"]) == ("denied", "denied", "pending")
    assert "huvudman saknas" in row["last_probe_detail"]["lasombud"]["detail"]
    assert row["last_probe_detail"]["lasombud"]["reason"] == "withdrawn"
    assert await statuses(world, fresh) == ("denied", "denied")

  async def test_a_failed_write_is_counted_once_and_never_a_downgrade(self, world: World) -> None:
    company = await opted_in(world, "5560000000", *PENDING)
    world.skv.on(REGISTER, answer([skol("165560000000")]))
    await refuse(world.session, "skatteverket_company_connections", when="BEFORE INSERT OR UPDATE")
    result = await jobs.run_ombud_sync_cron()
    assert (result["failed"], result["revoked"], result["granted"]) == (1, 0, 0)
    assert await untouched(world, company)

  async def test_empty_register_guard(self, world: World) -> None:
    company = await opted_in(world, "5560000000")
    result = await jobs.run_ombud_sync_cron()
    assert (result["registryHuvudman"], result["revoked"], result["skipped"]) == (0, 0, 1)
    assert (result["guardTripped"], result["guardReason"]) == (True, "empty_register")
    assert await untouched(world, company)

  async def test_mass_downgrade_guard_still_records_upgrades(self, world: World) -> None:
    granted = [await opted_in(world, org) for org in ("5620000000", "5520000000", "5530000000", "5540000000")]
    new = await opted_in(world, "5550000000", *PENDING)
    world.skv.on(REGISTER, answer([skol("165620000000"), moms("165620000000"), skol("165550000000"), moms("165550000000")]))
    result = await jobs.run_ombud_sync_cron()
    assert (result["guardTripped"], result["guardReason"]) == (True, "mass_downgrade")
    assert (result["revoked"], result["skipped"], result["granted"], result["unchanged"]) == (0, 3, 1, 1)
    for company in granted:
      assert await statuses(world, company) == ("granted", "granted")
    assert await statuses(world, new) == ("granted", "granted")

  async def test_a_contested_claim_is_never_granted_and_its_grant_is_withdrawn(self, world: World) -> None:
    victim = await opted_in(world, "5560000000")
    twin = await opted_in(world, "5560000000", *PENDING)
    clear = await opted_in(world, "5570000000", *PENDING)
    world.skv.on(REGISTER, answer([skol("165560000000"), moms("165560000000"), skol("165570000000")]))
    result = await jobs.run_ombud_sync_cron()
    assert (result["contested"], result["revoked"], result["granted"], result["guardTripped"]) == (2, 1, 1, False)
    assert await statuses(world, clear) == ("granted", "denied")
    assert await statuses(world, victim) == ("denied", "denied")
    assert "fler än ett företag" in (await world.connection_row(victim))["last_probe_detail"]["lasombud"]["detail"]
    assert await untouched(world, twin)

  async def test_the_one_claimant_proven_with_bankid_is_reconciled(self, world: World) -> None:
    owner = await opted_in(world, "5560000000", *PENDING)
    stranger = await opted_in(world, "5560000000", *PENDING)
    await world.own_read(owner, "165560000000")
    # A read by someone who has left the company proves nothing.
    await _former_member(world, stranger)
    world.skv.on(REGISTER, answer([skol("165560000000"), moms("165560000000")]))
    result = await jobs.run_ombud_sync_cron()
    assert (result["contested"], result["granted"], result["revoked"]) == (1, 1, 0)
    assert await statuses(world, owner) == ("granted", "granted")
    assert await untouched(world, stranger)

  async def test_two_claimants_proven_on_one_number_are_both_held_back(self, world: World) -> None:
    real = await opted_in(world, "5560000000")
    copy = await opted_in(world, "5560000000", *PENDING)
    for company in (real, copy):
      await world.own_read(company, "165560000000")
    world.skv.on(REGISTER, answer([skol("165560000000"), moms("165560000000")]))
    result = await jobs.run_ombud_sync_cron()
    assert (result["contested"], result["revoked"], result["granted"]) == (2, 1, 0)
    assert await statuses(world, real) == ("denied", "denied")
    assert await untouched(world, copy)

  async def test_unrecognised_role_codes_neither_grant_nor_deny(self, world: World) -> None:
    company = await opted_in(world, "5560000000")
    world.skv.on(REGISTER, answer([{"huvudman": "165560000000", "roll": "ZZ9", "rollbeskrivning": "Läsombud, juridisk person", "giltigFrom": "2026-07-19"}]))
    result = await jobs.run_ombud_sync_cron()
    assert (result["unrecognized"], result["revoked"], result["denied"], result["guardTripped"]) == (1, 0, 0, False)
    assert await untouched(world, company)

  async def test_the_mass_guard_needs_three_planned_downgrades(self, world: World) -> None:
    await opted_in(world, "5620000000")
    await opted_in(world, "5520000000")
    world.skv.on(REGISTER, answer([skol("165620000000"), moms("165620000000")]))
    result = await jobs.run_ombud_sync_cron()
    assert (result["guardTripped"], result["revoked"]) == (False, 1)


async def _former_member(world: World, company_id: str) -> UUID:
  """A person who read for the company and then left it."""
  user_id = await insert_user(world.session)
  await insert_company_member(world.session, UUID(company_id), user_id, "member")
  await world.own_read(company_id, "165560000000", user_id=user_id)
  await world.session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})
  return user_id


class TestOwnershipProof:
  async def test_only_a_current_members_own_answered_read_of_the_number_proves_it(self, world: World) -> None:
    company = await world.company("5560000000")
    claim = [connection_store.OmbudClaim(company, "165560000000")]

    async def insert(auth_mode: str, outcome: str, status: int, endpoint: str) -> None:
      await world.session.execute(
        text("""
          INSERT INTO skatteverket_api_audit_log (company_id, user_id, endpoint, ag_registered_id, outcome, response_status, auth_mode)
          VALUES (:c, :u, :e, '165560000000', :o, :s, :m)
        """),
        {"c": company, "u": world.user.id, "e": endpoint, "o": outcome, "s": status, "m": auth_mode},
      )

    await insert("system", "ok", 200, "skattekonto/saldo")
    await insert("user", "skv_error", 500, "skattekonto/saldo")
    await insert("user", "ok", 404, "skattekonto/saldo")
    await insert("user", "ok", 200, "inlamnat")
    await _former_member(world, company)
    assert await connection_store.find_companies_with_ownership_proof(world.session, claim) == {}
    await world.own_read(company, "165560000000", on="2026-11-09T23:30:00+00:00")
    assert await connection_store.find_companies_with_ownership_proof(world.session, claim) == {company: "2026-11-10"}
