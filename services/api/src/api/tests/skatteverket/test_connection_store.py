"""Port of src/extensions/general/skatteverket/__tests__/connection-store.test.ts: a connection row is the opt-in for ONE org number,
a grant serves reads only while the company still answers for it, and among several live claimants only the one proven with BankID may
hold the ombud connection. The TS queued PostgREST answers; here the rows are real.

Not here: the proof read before auth_mode reaches the database. Fortknox migrates before it deploys, so the column is always there."""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.skatteverket.connection_store import (
  GrantProbe,
  OmbudClaim,
  VerifiedCompany,
  find_companies_with_ownership_proof,
  get_ombud_claim_standing,
  get_ombud_claim_standings,
  keep_rows_on_current_org_number,
  list_verified_companies,
  ombud_claim_standing,
  record_probe_result,
)
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.fixtures.pg import insert_user
from api.tests.skatteverket.world import World
from sqlalchemy import text

ORG, ORG12 = "5560000000", "165560000000"
OTHER_ORG, OTHER_ORG12 = "5599999999", "165599999999"
OPTED_IN = datetime(2026, 7, 1, 8, tzinfo=UTC)

GONE = GrantProbe("denied", "ombudsregister 2026-11-09: huvudman saknas")
GONE_STORED = {"status": "denied", "detail": GONE.detail}
WITHDRAWN = {**GONE_STORED, "reason": "withdrawn"}
PREDATES = GrantProbe("denied", "ombudsregister: moms_ombud signerad 2026-06-01, före kopplingen 2026-07-01", "predates_opt_in")
PREDATES_STORED = {"status": "denied", "detail": PREDATES.detail, "reason": "predates_opt_in"}


class Opted:
  """One company and its connection row."""

  def __init__(self, world: World, company_id: str) -> None:
    self.world = world
    self.company_id = company_id

  async def stored(self, org_number: str = ORG12, *, detail: dict[str, Any] | None = None, verified: bool = False, **grants: str) -> None:
    await self.world.connection(self.company_id, org_number, **grants)
    await self.world.session.execute(
      text("UPDATE skatteverket_company_connections SET last_probe_detail = CAST(:d AS jsonb), verified_at = :v WHERE company_id = :c"),
      {"d": json.dumps(detail), "v": datetime(2026, 8, 1, 10, tzinfo=UTC) if verified else None, "c": self.company_id},
    )

  async def record(self, **probe: Any) -> dict[str, Any]:
    """Record the probe; answers the row it left."""
    recorded = await record_probe_result(self.world.session, company_id=self.company_id, environment="test", org_number=ORG12, **probe)
    assert recorded is not None
    return await self.row()

  async def row(self) -> dict[str, Any]:
    return await self.world.connection_row(self.company_id)


@pytest_asyncio.fixture
async def opted(world: World) -> Opted:
  return Opted(world, await world.company(ORG))


DENIED = {"status": "pending", "lasombud": "denied", "moms": "denied"}


@pytest.mark.asyncio
class TestRecordProbeResult:
  async def test_a_transient_error_keeps_the_earlier_grant_and_the_opt_in_day(self, opted: Opted) -> None:
    await opted.stored(verified=True)
    row = await opted.record(lasombud=GrantProbe("error", "timeout"))
    assert (row["lasombud_status"], row["status"], row["created_at"]) == ("granted", "verified", OPTED_IN)
    assert row["verified_at"] == datetime(2026, 8, 1, 10, tzinfo=UTC)

  async def test_a_behorighet_not_asked_about_keeps_its_status_and_detail_and_losing_the_last_grant_is_pending(self, opted: Opted) -> None:
    await opted.stored(detail={"lasombud": None, "moms_ombud": PREDATES_STORED}, status="partial", moms="denied")
    row = await opted.record(lasombud=GrantProbe("denied", "ombudsregister: lasombud saknas"), error="OMBUD_GRANT_MISSING")
    assert (row["lasombud_status"], row["moms_ombud_status"], row["status"], row["last_error"]) == ("denied", "denied", "pending", "OMBUD_GRANT_MISSING")
    withdrawn = {"status": "denied", "detail": "ombudsregister: lasombud saknas", "reason": "withdrawn"}
    assert row["last_probe_detail"] == {"lasombud": withdrawn, "moms_ombud": PREDATES_STORED}
    assert row["lasombud_checked_at"] is not None
    assert row["moms_ombud_checked_at"] is None

  async def test_a_failed_connection_read_records_nothing_over_a_granted_row(self, opted: Opted) -> None:
    await opted.stored()
    before = await opted.row()
    async with failing_statement(opted.world.session, "FROM skatteverket_company_connections WHERE company_id = ", "timeout"):
      result = await record_probe_result(
        opted.world.session, company_id=opted.company_id, environment="test", org_number=ORG12, lasombud=GrantProbe("error", "timeout")
      )
    assert result is None
    assert await opted.row() == before

  async def test_a_changed_org_number_carries_no_grant_verification_or_creator_across(self, opted: Opted) -> None:
    await opted.stored(OTHER_ORG12, verified=True)
    creator = await insert_user(opted.world.session)
    row = await opted.record(created_by=str(creator), lasombud=GrantProbe("error", "timeout"))
    # The old number's grants are gone: 'error' cannot keep a grant it never had.
    assert (row["org_number"], row["lasombud_status"], row["moms_ombud_status"], row["verified_at"]) == (ORG12, "error", "unknown", None)
    assert row["created_by"] == creator
    assert row["created_at"] > OPTED_IN


@pytest.mark.asyncio
class TestWithdrawnGrants:
  """The register answers a grant it has not registered yet and one that was withdrawn the same way, so only the row knows which:
  the write marks a grant that was there and is gone."""

  async def test_a_granted_behorighet_the_register_no_longer_lists_is_marked(self, opted: Opted) -> None:
    await opted.stored()
    row = await opted.record(lasombud=GONE, moms_ombud=GONE)
    assert (row["lasombud_status"], row["moms_ombud_status"], row["status"]) == ("denied", "denied", "pending")
    assert row["last_probe_detail"] == {"lasombud": WITHDRAWN, "moms_ombud": WITHDRAWN}

  async def test_a_behorighet_never_granted_on_this_opt_in_is_not_marked(self, opted: Opted) -> None:
    await opted.stored(status="pending", lasombud="unknown", moms="unknown")
    not_listed = GrantProbe("denied", "OMBUD_GRANT_MISSING (ombudsregister otillgängligt: OBR_HTTP_ERROR: 404)")
    row = await opted.record(lasombud=not_listed, moms_ombud=not_listed)
    assert row["last_probe_detail"] == {name: {"status": "denied", "detail": not_listed.detail} for name in ("lasombud", "moms_ombud")}

  async def test_the_mark_stays_through_later_checks_and_a_grant_clears_it(self, opted: Opted) -> None:
    await opted.stored(detail={"lasombud": WITHDRAWN, "moms_ombud": WITHDRAWN}, **DENIED)
    row = await opted.record(lasombud=GrantProbe("denied", "again"), moms_ombud=GrantProbe("error", "timeout"))
    timed_out = {"status": "error", "detail": "timeout", "reason": "withdrawn"}
    assert row["last_probe_detail"] == {"lasombud": {"status": "denied", "detail": "again", "reason": "withdrawn"}, "moms_ombud": timed_out}

    active = "ombudsregister: lasombud aktiv 2026-11-10"
    row = await opted.record(lasombud=GrantProbe("granted", active))
    assert (row["lasombud_status"], row["status"]) == ("granted", "partial")
    assert row["last_probe_detail"] == {"lasombud": {"status": "granted", "detail": active}, "moms_ombud": timed_out}

  async def test_a_new_deep_link_clears_the_mark_and_leaves_the_statuses(self, opted: Opted) -> None:
    await opted.stored(detail={"lasombud": WITHDRAWN, "moms_ombud": WITHDRAWN}, **DENIED)
    row = await opted.record(created_by=str(opted.world.user.id), reopened=True)
    assert (row["lasombud_status"], row["moms_ombud_status"], row["status"]) == ("denied", "denied", "pending")
    assert row["last_probe_detail"] == {"lasombud": GONE_STORED, "moms_ombud": GONE_STORED}

  async def test_the_probes_own_reason_wins(self, opted: Opted) -> None:
    await opted.stored()
    assert (await opted.record(lasombud=PREDATES))["last_probe_detail"]["lasombud"] == PREDATES_STORED

  async def test_nothing_granted_on_the_old_org_number_is_withdrawn_on_the_new_one(self, opted: Opted) -> None:
    await opted.stored(OTHER_ORG12)
    row = await opted.record(lasombud=GONE, moms_ombud=GONE)
    assert row["last_probe_detail"] == {"lasombud": GONE_STORED, "moms_ombud": GONE_STORED}


@pytest.mark.asyncio
class TestCurrentOrgNumber:
  async def test_keeps_only_rows_whose_company_still_answers_for_the_recorded_number(self, world: World) -> None:
    same, moved, cleared = await world.company("556000-0000"), await world.company("559999-9999"), await world.company(ORG)
    await world.session.execute(text("UPDATE company_settings SET org_number = NULL WHERE company_id = :c"), {"c": cleared})
    rows = [VerifiedCompany(company_id, ORG12, None) for company_id in (same, moved, cleared, str(uuid4()))]
    assert [row.company_id for row in await keep_rows_on_current_org_number(world.session, rows)] == [same]

  async def test_a_settings_read_error_keeps_nothing(self, world: World) -> None:
    same = VerifiedCompany(await world.company(ORG), ORG12, None)
    assert await keep_rows_on_current_org_number(world.session, [same]) == [same]
    async with failing_statement(world.session, "FROM company_settings"):
      assert await keep_rows_on_current_org_number(world.session, [same]) == []

  async def test_an_empty_list_asks_nothing(self, world: World) -> None:
    async with statements(world.session) as ran:
      assert await keep_rows_on_current_org_number(world.session, []) == []
    assert ran == []

  async def test_list_verified_companies_answers_granted_rows_on_the_current_number_only(self, world: World) -> None:
    same, moved, moms_only = await world.company("556000-0000"), await world.company("559999-9999"), await world.company(ORG)
    await world.connection(same, ORG12)
    await world.connection(moved, ORG12)
    await world.connection(moms_only, ORG12, lasombud="denied", status="partial")
    await world.session.execute(text("UPDATE skatteverket_company_connections SET created_by = :u"), {"u": world.user.id})
    assert await list_verified_companies(world.session, "test", "lasombud") == [VerifiedCompany(same, ORG12, str(world.user.id))]
    assert {row.company_id for row in await list_verified_companies(world.session, "test", "moms_ombud")} == {same, moms_only}


class TestOmbudClaimStanding:
  """Who may hold the ombud connection on an org number."""

  def test_a_sole_claimant_is_clear_without_proof(self) -> None:
    assert ombud_claim_standing("a", ["a"], set()) == "clear"

  def test_among_several_only_the_one_proven_company_is_clear(self) -> None:
    assert ombud_claim_standing("a", ["a", "b", "c"], {"a"}) == "clear"
    assert ombud_claim_standing("b", ["a", "b", "c"], {"a"}) == "unproven"

  def test_nobody_proven_holds_every_claimant_back(self) -> None:
    assert ombud_claim_standing("a", ["a", "b"], set()) == "unproven"

  def test_two_proven_claimants_are_both_held_back(self) -> None:
    proven = {"a", "b"}
    assert [ombud_claim_standing(c, ["a", "b", "c"], proven) for c in "abc"] == ["proven_twice", "proven_twice", "unproven"]

  def test_proof_held_for_some_other_number_does_not_count(self) -> None:
    assert ombud_claim_standing("x", ["a", "b"], {"x"}) == "unproven"

  def test_a_company_that_no_longer_claims_the_number_is_held_back(self) -> None:
    # A row left on the number before the company moved: the sole claimant now is someone else, whose grant it must not pick up.
    assert ombud_claim_standing("left", ["owner"], set()) == "unproven"
    assert ombud_claim_standing("left", [], set()) == "unproven"


@pytest.mark.asyncio
class TestOmbudClaimStandings:
  async def rival(self, world: World) -> tuple[str, UUID]:
    """Another live company on the number, and its member."""
    stranger = await insert_user(world.session)
    return await world.company(ORG, user_id=stranger), stranger

  async def test_a_sole_claimant_needs_no_proof_read(self, world: World) -> None:
    mine = await world.company("556000-0000")
    await world.company(OTHER_ORG)
    async with statements(world.session) as ran:
      assert await get_ombud_claim_standing(world.session, mine, ORG12) == "clear"
    assert ran
    assert not [statement for statement in ran if "skatteverket_api_audit_log" in statement or "company_members" in statement]

  async def test_an_archived_copy_does_not_contest_the_number(self, world: World) -> None:
    mine, (copy, _) = await world.company(ORG), await self.rival(world)
    assert await get_ombud_claim_standing(world.session, mine, ORG12) == "unproven"
    await world.session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": copy})
    assert await get_ombud_claim_standing(world.session, mine, ORG12) == "clear"

  async def test_only_the_company_a_member_proved_with_bankid_is_clear(self, world: World) -> None:
    mine, (theirs, _) = await world.company(ORG), await self.rival(world)
    await world.own_read(mine, ORG12)
    assert await get_ombud_claim_standings(world.session, [OmbudClaim(mine, ORG12), OmbudClaim(theirs, ORG12)]) == {mine: "clear", theirs: "unproven"}

  @pytest.mark.parametrize(
    "not_proof",
    [
      pytest.param({"auth_mode": "system"}, id="on the platform's certificate"),
      pytest.param({"auth_mode": None}, id="before auth_mode was recorded"),
      pytest.param({"outcome": "skv_error"}, id="refused"),
      pytest.param({"response_status": 404}, id="no skattekonto"),
      pytest.param({"response_status": 199}, id="below 2xx"),
      pytest.param({"endpoint": "inlamnat"}, id="another behörighet's data"),
      pytest.param({"ag_registered_id": OTHER_ORG12}, id="another number"),
      pytest.param({"stranger": True}, id="by someone who is no member"),
    ],
  )
  async def test_a_read_that_proves_nothing(self, world: World, not_proof: dict[str, Any]) -> None:
    mine, (_, stranger) = await world.company(ORG), await self.rival(world)
    read = {"user_id": world.user.id, "ag_registered_id": ORG12, "endpoint": "skattekonto/transaktioner"}
    read |= {"outcome": "ok", "response_status": 200, "auth_mode": "user", **not_proof}
    if read.pop("stranger", False):
      read["user_id"] = stranger
    await world.insert("skatteverket_api_audit_log", company_id=mine, **read)
    assert await get_ombud_claim_standing(world.session, mine, ORG12) == "unproven"

  async def test_own_bankid_vat_reads_prove_the_vat_behorighet(self, world: World) -> None:
    mine = await world.company(ORG)
    await world.own_read(mine, ORG12, on="2026-11-10T10:00:00+00:00")
    claims = [OmbudClaim(mine, ORG12)]
    assert await find_companies_with_ownership_proof(world.session, claims, "moms_ombud") == {}
    for day, endpoint in enumerate(("inlamnat", "beslutat", "declaration/draft"), start=7):
      await world.own_read(mine, ORG12, endpoint, on=f"2026-11-0{day}T10:00:00+00:00")
      assert await find_companies_with_ownership_proof(world.session, claims, "moms_ombud") == {mine: f"2026-11-0{day}"}

  async def test_gives_each_proven_company_the_swedish_day_of_its_latest_proof(self, world: World) -> None:
    mine, (theirs, _) = await world.company(ORG), await self.rival(world)
    # 23:30 UTC on 8 November is already 9 November in Sweden.
    await world.own_read(mine, ORG12, on="2026-11-08T23:30:00+00:00")
    await world.own_read(mine, ORG12, on="2026-11-02T10:00:00+00:00")
    proofs = await find_companies_with_ownership_proof(world.session, [OmbudClaim(mine, ORG12), OmbudClaim(theirs, ORG12)])
    assert proofs == {mine: "2026-11-09"}

  async def test_a_claimant_without_members_is_never_proven(self, world: World) -> None:
    mine, (theirs, stranger) = await world.company(ORG), await self.rival(world)
    await world.own_read(mine, ORG12)
    await world.own_read(theirs, ORG12, user_id=stranger)
    assert await get_ombud_claim_standing(world.session, mine, ORG12) == "proven_twice"
    await world.session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": theirs})
    assert await get_ombud_claim_standing(world.session, mine, ORG12) == "clear"

  async def test_a_failed_proof_read_raises_and_never_reads_as_clear(self, world: World) -> None:
    mine = await world.company(ORG)
    await self.rival(world)
    async with failing_statement(world.session, "FROM skatteverket_api_audit_log", "timeout"):
      with pytest.raises(Exception, match="timeout"):
        async with world.session.begin_nested():
          await get_ombud_claim_standing(world.session, mine, ORG12)

  async def test_no_claims_read_nothing(self, world: World) -> None:
    async with statements(world.session) as ran:
      assert await get_ombud_claim_standings(world.session, []) == {}
    assert ran == []
