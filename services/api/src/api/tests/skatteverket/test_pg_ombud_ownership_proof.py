"""Port of tests/pg/skatteverket-ombud-ownership-proof.pg.test.ts (20261108074117_skatteverket_audit_auth_mode): the ombud
connection on a contested org number.

- A sole live claimant is clear without any proof, and a row a company left on a number it no longer claims is never clear.
- Among several claimants only the company where a current member's own BankID session read the skattekonto for that number is.
- No row a tenant could produce without Skatteverket accepting the person counts.
- Proof is per company: a member of two companies on one number proves only the one they connected, and two proven claimants are
  both held back.
- The audit writer records auth_mode, the column takes nothing else, and the row stays immutable."""

from typing import Any
from uuid import UUID

import pytest
from api.skatteverket.audit import SkvAuditActor, SkvAuthMode, write_skatteverket_audit
from api.skatteverket.connection_store import OmbudClaim, OmbudClaimStanding, get_ombud_claim_standings
from api.tests.fixtures.pg import insert_user, refused
from api.tests.skatteverket.world import World
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

ORG, ORG12 = "559000-0001", "165590000001"
OTHER_ORG, OTHER_ORG12 = "559000-0002", "165590000002"


async def standings(world: World, *companies: str, org_number: str = ORG12) -> list[OmbudClaimStanding]:
  """The companies' standing on the number, in the order given."""
  found = await get_ombud_claim_standings(world.session, [OmbudClaim(company_id, org_number) for company_id in companies])
  assert set(found) == set(companies)
  return [found[company_id] for company_id in companies]


async def claimant(world: World, org_number: str = ORG) -> tuple[str, UUID]:
  """A live company on the number, and the member who created it."""
  owner = await insert_user(world.session)
  return await world.company(org_number, user_id=owner), owner


async def audit_row(world: World, company_id: str, user_id: UUID, **values: Any) -> None:
  row = {"endpoint": "skattekonto/saldo", "ag_registered_id": ORG12, "outcome": "ok", "response_status": 200, "auth_mode": "user", **values}
  await world.insert("skatteverket_api_audit_log", company_id=company_id, user_id=user_id, **row)


class TestContestedOrgNumber:
  async def test_a_sole_live_claimant_is_clear_without_proof_and_an_archived_copy_does_not_contest_it(self, world: World) -> None:
    live, owner = await claimant(world)
    archived = await world.company(ORG, user_id=owner)
    await world.session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": archived})
    assert await standings(world, live) == ["clear"]

  async def test_the_company_whose_member_read_the_skattekonto_is_clear_and_the_stranger_who_typed_the_number_is_not(self, world: World) -> None:
    (real, owner), (typo, _) = await claimant(world), await claimant(world)
    await audit_row(world, real, owner)
    assert await standings(world, real, typo) == ["clear", "unproven"]

  async def test_nothing_a_tenant_can_produce_without_skatteverket_accepting_the_person_is_proof(self, world: World) -> None:
    await claimant(world)
    typo, stranger = await claimant(world)
    # Fortknox's own certificate answered: no person was asked.
    await audit_row(world, typo, stranger, auth_mode="system")
    # Skatteverket refused the stranger's own session.
    await audit_row(world, typo, stranger, outcome="auth_error", response_status=403)
    # No skattekonto for the identity: not a 2xx.
    await audit_row(world, typo, stranger, outcome="skv_error", response_status=404)
    # The stranger's own number, read in this company.
    await audit_row(world, typo, stranger, ag_registered_id=OTHER_ORG12)
    # A read that is not a skattekonto read.
    await audit_row(world, typo, stranger, endpoint="system-connection/deeplink")
    # Someone who is not (or no longer) a member.
    await audit_row(world, typo, await insert_user(world.session))
    # A row from before auth_mode was recorded.
    await audit_row(world, typo, stranger, auth_mode=None)
    assert await standings(world, typo) == ["unproven"]

  async def test_a_member_of_two_companies_on_one_number_proves_only_the_one_they_connected(self, world: World) -> None:
    copy_a, accountant = await claimant(world)
    copy_b = await world.company(ORG, user_id=accountant)
    await audit_row(world, copy_a, accountant)
    assert await standings(world, copy_a, copy_b) == ["clear", "unproven"]
    # Connecting the second company too proves it as well: the grant can then follow neither.
    await audit_row(world, copy_b, accountant, endpoint="skattekonto/transaktioner")
    assert await standings(world, copy_a, copy_b) == ["proven_twice", "proven_twice"]

  async def test_a_row_left_on_a_number_never_picks_up_the_sole_claimants_standing(self, world: World) -> None:
    # The tenant's connection row was made on the victim's number, then the tenant moved its settings to its own; the victim joined later.
    (moved, _), (real, _) = await claimant(world, OTHER_ORG), await claimant(world)
    assert await standings(world, moved, real) == ["unproven", "clear"]

  async def test_a_row_whose_company_now_answers_for_another_number_is_held_back_on_a_contested_old_number(self, world: World) -> None:
    a, owner = await claimant(world)
    await claimant(world)
    switched = await world.company(OTHER_ORG, user_id=owner)
    # `switched` holds a connection row recorded for ORG but no longer claims it.
    await audit_row(world, switched, owner)
    assert await standings(world, a, switched) == ["unproven", "unproven"]


class TestAuditAuthMode:
  async def test_the_audit_writer_records_which_credentials_the_call_ran_on(self, world: World) -> None:
    company_id, owner = await claimant(world)
    modes: tuple[SkvAuthMode, ...] = ("user", "system")
    for auth_mode in modes:
      await write_skatteverket_audit(
        world.session,
        SkvAuditActor(company_id, str(owner)),
        endpoint="skattekonto/saldo",
        auth_mode=auth_mode,
        ag_registrerad_id=ORG12,
        outcome="ok",
        response_status=200,
      )
    assert sorted(row["auth_mode"] for row in await world.audit(company_id)) == ["system", "user"]

  async def test_takes_user_system_or_nothing_and_the_row_stays_immutable(self, world: World) -> None:
    company_id, owner = await claimant(world)
    async with refused(world.session, "skatteverket_api_audit_log_auth_mode_check"):
      await audit_row(world, company_id, owner, auth_mode="robot")
    await audit_row(world, company_id, owner, auth_mode="system")
    async with refused(world.session, "cannot be modified or deleted"):
      await world.session.execute(text("UPDATE skatteverket_api_audit_log SET auth_mode = 'user' WHERE company_id = :c"), {"c": company_id})
