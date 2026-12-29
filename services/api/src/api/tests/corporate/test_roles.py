"""Port of the roles cases of src/lib/bolaget/__tests__/services.test.ts (9), on real rows, with the reads and writes of roles.ts the TS
file left to the callers."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.corporate import repository
from api.corporate.roles import add_company_role, end_company_role, load_roles, seed_roles_from_snapshot, set_signatory_rule
from api.models.user import User
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, scalar
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RULE = "Firman tecknas av styrelsen"
SIGNATORY = [{"description": RULE}]
ANNA = {"name": "Anna Ek", "positionType": "boardMember", "positionDescription": "Styrelseledamot", "positionStart": "2020-01-10T00:00:00"}
UNKNOWN = "00000000-0000-4000-8000-000000000000"


@pytest.fixture
def ctx(session: AsyncSession, company: UUID, user: User) -> OperationContext:
  return OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger())


async def snapshot(ctx: OperationContext, value: dict[str, Any]) -> None:
  statement = text("UPDATE companies SET tic_snapshot = :s WHERE id = :c").bindparams(bindparam("s", type_=JSONB))
  await ctx.session.execute(statement, {"s": value, "c": ctx.company_id})


async def rows(ctx: OperationContext, sql: str) -> list[Any]:
  return list((await ctx.session.execute(text(sql), {"c": ctx.company_id})).all())


async def roles_of(ctx: OperationContext) -> list[tuple[str, str]]:
  sql = "SELECT p.display_name, r.role FROM company_roles r JOIN parties p ON p.id = r.party_id WHERE r.company_id = :c ORDER BY r.created_at"
  return [(name, role) for name, role in await rows(ctx, sql)]


async def rules_of(ctx: OperationContext) -> list[tuple[str, str]]:
  return [tuple(row) for row in await rows(ctx, "SELECT rule_text, source FROM company_signatory_rules WHERE company_id = :c ORDER BY created_at")]


async def claimed(ctx: OperationContext) -> bool:
  return bool(await rows(ctx, "SELECT 1 FROM share_register_settings WHERE company_id = :c AND roles_seeded_at IS NOT NULL"))


async def anna(ctx: OperationContext) -> str:
  sql = "INSERT INTO parties (company_id, user_id, display_name, kind, origin) VALUES (:c, :u, 'Anna Ek', 'person', 'bolaget') RETURNING id"
  return str(await scalar(ctx.session, sql, c=ctx.company_id, u=ctx.user_id))


class TestSeedRolesFromSnapshot:
  async def test_seeds_the_roles_once_from_the_registry_snapshot(self, ctx: OperationContext) -> None:
    await snapshot(ctx, {"representatives": [ANNA], "signatory": SIGNATORY})
    assert await seed_roles_from_snapshot(ctx) == 1
    ((name, kind, origin),) = await rows(ctx, "SELECT display_name, kind, origin FROM parties WHERE company_id = :c")
    assert (name, kind, origin) == ("Anna Ek", "person", "bolaget")
    ((role, valid_from, source, details),) = await rows(ctx, "SELECT role, valid_from, source, details FROM company_roles WHERE company_id = :c")
    assert (role, valid_from, source) == ("styrelseledamot", date(2020, 1, 10), "registry_tic")
    assert details == {"registry_position": "Styrelseledamot"}
    assert await rules_of(ctx) == [(RULE, "registry_tic")]
    assert await seed_roles_from_snapshot(ctx) == 0
    assert len(await roles_of(ctx)) == 1

  # A snapshot that names no representative says "could not ask", not "no board". Claiming on it would seed the firmateckning alone, and
  # never the board.
  @pytest.mark.parametrize(
    "tic_snapshot",
    [
      {"representatives": [], "board": None, "signatory": SIGNATORY, "incompleteSections": ["board", "representatives"]},
      {"representatives": [], "board": None, "signatory": SIGNATORY},
      {"signatory": SIGNATORY},
    ],
    ids=["the call failed", "the list is empty, unmarked", "no representatives at all"],
  )
  async def test_claims_nothing_while_the_snapshot_names_no_representative(self, ctx: OperationContext, tic_snapshot: dict[str, Any]) -> None:
    await snapshot(ctx, tic_snapshot)
    assert await seed_roles_from_snapshot(ctx) == 0
    assert not await claimed(ctx)
    assert await rules_of(ctx) == []

  async def test_seeds_the_firmateckning_when_the_named_representatives_hold_no_role_kept_here(self, ctx: OperationContext) -> None:
    await snapshot(ctx, {"representatives": [{"name": "Bo Lind", "positionDescription": "Lekmannarevisor"}], "signatory": SIGNATORY})
    assert await seed_roles_from_snapshot(ctx) == 0
    assert await claimed(ctx)
    assert await rules_of(ctx) == [(RULE, "registry_tic")]

  async def test_seeds_when_only_the_board_summary_could_not_be_fetched(self, ctx: OperationContext) -> None:
    await snapshot(ctx, {"representatives": [{"name": "Anna Ek", "positionDescription": "VD"}], "board": None, "incompleteSections": ["board"]})
    assert await seed_roles_from_snapshot(ctx) == 1
    assert await roles_of(ctx) == [("Anna Ek", "vd")]

  async def test_keeps_a_firmateckning_entered_by_hand_while_the_seed_waited(self, ctx: OperationContext) -> None:
    await set_signatory_rule(ctx, {"rule_text": "Firman tecknas av VD", "valid_from": "2026-01-01"}, dry_run=False)
    await snapshot(ctx, {"representatives": [{"name": "Anna Ek", "positionDescription": "VD"}], "signatory": SIGNATORY})
    assert await seed_roles_from_snapshot(ctx) == 1
    assert await roles_of(ctx) == [("Anna Ek", "vd")]
    assert await rules_of(ctx) == [("Firman tecknas av VD", "person")]

  async def test_does_not_seed_when_another_read_already_claimed_it(self, ctx: OperationContext) -> None:
    await snapshot(ctx, {"representatives": [{"name": "Anna", "positionDescription": "VD"}]})
    assert await repository.claim_roles_seed(ctx.session, ctx.company_id)
    assert await seed_roles_from_snapshot(ctx) == 0
    assert await rows(ctx, "SELECT 1 FROM parties WHERE company_id = :c") == []

  async def test_a_viewers_read_may_be_the_first_and_the_viewer_is_the_session_user_again_after_it(self, ctx: OperationContext) -> None:
    await snapshot(ctx, {"representatives": [{**ANNA, "positionEnd": "2019-01-01"}, {**ANNA, "positionDescription": "VD"}], "signatory": SIGNATORY})
    viewer = await insert_user(ctx.session)
    await insert_company_member(ctx.session, ctx.company_id, viewer, "viewer")
    async with as_user(ctx.session, viewer, ctx.company_id):
      view = await load_roles(OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=viewer, log=ctx.log), "2026-01-01")
      assert await scalar(ctx.session, "SELECT app.current_user_id()") == viewer
    # A role that ended before it started ends on its first day; both roles are the one person's.
    assert [(r["role"], r["valid_from"], r["valid_to"], r["active"]) for r in view["roles"]] == [
      ("styrelseledamot", "2020-01-10", "2020-01-10", False),
      ("vd", "2020-01-10", None, True),
    ]
    assert len({r["party_id"] for r in view["roles"]}) == 1

  async def test_a_failed_seed_leaves_the_company_unclaimed_and_the_read_answers(self, ctx: OperationContext) -> None:
    await snapshot(ctx, {"representatives": [ANNA], "signatory": SIGNATORY})
    async with ctx.session.begin_nested() as savepoint:
      await refuse_writes(ctx.session, "company_roles")
      with structlog.testing.capture_logs() as logs:
        assert (await load_roles(ctx))["roles"] == []
      assert [log["event"] for log in logs] == ["[bolaget] roles seed from snapshot failed"]
      assert not await claimed(ctx)
      await savepoint.rollback()
    assert [r["role"] for r in (await load_roles(ctx))["roles"]] == ["styrelseledamot"]


class TestTheRoles:
  async def test_refuses_the_same_role_twice_at_once(self, ctx: OperationContext) -> None:
    board = {"party": {"party_id": await anna(ctx)}, "role": "styrelseledamot"}
    first = await add_company_role(ctx, {**board, "valid_from": "2020-01-01"}, dry_run=False)
    assert first.created
    assert (await add_company_role(ctx, {**board, "valid_from": "2026-01-01"}, dry_run=True)).code == "COMPANY_ROLE_DUPLICATE"
    assert (await add_company_role(ctx, {**board, "role": "vd", "valid_from": "2026-01-01"}, dry_run=True)).ok
    await end_company_role(ctx, {"company_role_id": first.data["company_role_id"], "valid_to": "2025-12-31"}, dry_run=False)
    assert (await add_company_role(ctx, {**board, "valid_from": None}, dry_run=True)).code == "COMPANY_ROLE_DUPLICATE"
    assert (await add_company_role(ctx, {**board, "valid_from": "2026-01-01"}, dry_run=True)).ok

  async def test_adds_a_role_for_somebody_new_and_previews_it_first(self, ctx: OperationContext) -> None:
    input_ = {"party": {"name": "Revision AB", "kind": "company", "org_number": None}, "role": "revisor", "valid_from": "2026-01-01"}
    preview = (await add_company_role(ctx, input_, dry_run=True)).preview
    assert preview["party"] == {"name": "Revision AB", "kind": "company"}
    assert preview["role_label"] == "Revisor"
    assert await roles_of(ctx) == []
    added = await add_company_role(ctx, {**input_, "source": "decision", "decision_id": UNKNOWN, "details": {"meeting_id": "m1"}}, dry_run=False)
    ((source, decision_id, details, created_by),) = await rows(ctx, "SELECT source, decision_id, details, created_by FROM company_roles WHERE company_id = :c")
    assert (source, str(decision_id), details, created_by) == ("decision", UNKNOWN, {"meeting_id": "m1"}, ctx.user_id)
    assert added.data["valid_from"] == "2026-01-01"
    backwards = await add_company_role(ctx, {**input_, "valid_to": "2025-01-01"}, dry_run=True)
    assert backwards.code == "BOLAGET_DATES_INVALID"
    assert (await add_company_role(ctx, {**input_, "party": {"name": " "}}, dry_run=True)).code == "BOLAGET_PARTY_INVALID"

  async def test_ends_a_role_once_and_keeps_why(self, ctx: OperationContext) -> None:
    input_ = {"party": {"party_id": await anna(ctx)}, "role": "vd", "valid_from": "2026-01-01", "details": {"meeting_id": "m1"}}
    role_id = (await add_company_role(ctx, input_, dry_run=False)).data["company_role_id"]
    end = {"company_role_id": role_id, "valid_to": "2026-06-30"}
    assert (await end_company_role(ctx, {**end, "valid_to": "2025-12-31"}, dry_run=False)).code == "BOLAGET_DATES_INVALID"
    assert (await end_company_role(ctx, end, dry_run=True)).preview["role_label"] == "Verkställande direktör"
    ended = await end_company_role(ctx, {**end, "reason": "Årsstämma", "decision_id": "d1"}, dry_run=False)
    assert ended.data == end
    ((valid_to, details),) = await rows(ctx, "SELECT valid_to, details FROM company_roles WHERE company_id = :c")
    assert valid_to == date(2026, 6, 30)
    assert details == {"meeting_id": "m1", "end_reason": "Årsstämma", "ended_by_decision_id": "d1"}
    assert (await end_company_role(ctx, end, dry_run=False)).code == "COMPANY_ROLE_ALREADY_ENDED"
    for unknown in (UNKNOWN, "r1"):
      assert (await end_company_role(ctx, {**end, "company_role_id": unknown}, dry_run=False)).code == "COMPANY_ROLE_NOT_FOUND"

  async def test_a_new_firmateckning_ends_the_one_in_force_the_day_before(self, ctx: OperationContext) -> None:
    first = await set_signatory_rule(ctx, {"rule_text": RULE, "valid_from": "2020-01-01"}, dry_run=False)
    new = {"rule_text": " Firman tecknas av VD ", "valid_from": "2026-03-01"}
    preview = (await set_signatory_rule(ctx, new, dry_run=True)).preview
    assert preview == {"rule_text": "Firman tecknas av VD", "valid_from": "2026-03-01", "ends": [{"rule_text": RULE, "valid_to": "2026-02-28"}]}
    second = await set_signatory_rule(ctx, new, dry_run=False)
    assert second.data["ended_rule_ids"] == [first.data["signatory_rule_id"]]
    assert (await set_signatory_rule(ctx, {**new, "valid_from": "2026-03-01"}, dry_run=False)).code == "BOLAGET_DATES_INVALID"
    assert (await set_signatory_rule(ctx, {**new, "rule_text": "  "}, dry_run=False)).code == "VALIDATION_ERROR"
    assert (await load_roles(ctx, "2026-02-28"))["signatory_rule"] == RULE
    view = await load_roles(ctx, "2026-03-01")
    assert view["signatory_rule"] == "Firman tecknas av VD"
    assert [r["active"] for r in view["signatory_rules"]] == [False, True]

  async def test_answers_the_board_and_the_vd_of_the_day_with_the_people(self, ctx: OperationContext) -> None:
    party_id = await anna(ctx)
    for role, valid_from in (("styrelseordforande", None), ("vd", "2026-01-01"), ("styrelsesuppleant", "2025-01-01")):
      await add_company_role(ctx, {"party": {"party_id": party_id}, "role": role, "valid_from": valid_from}, dry_run=False)
    view = await load_roles(ctx, "2025-06-01")
    assert [r["role"] for r in view["roles"]] == ["styrelseordforande", "styrelsesuppleant", "vd"]
    # Added in one transaction, and still in their order.
    assert len({r["created_at"] for r in view["roles"]}) == 3
    assert [(r["role"], r["party"]["name"] if r["party"] else None, r["label_sv"]) for r in view["board"]] == [
      ("styrelseordforande", "Anna Ek", "Styrelseordförande")
    ]
    assert (view["ceo"], view["signatory_rule"], view["as_of"]) == (None, None, "2025-06-01")
    ceo = (await load_roles(ctx))["ceo"]
    assert ceo is not None
    assert ceo["party_id"] == party_id
