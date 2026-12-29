"""Port of src/lib/bolaget/__tests__/briefing.test.ts (4, one over three legal forms): the Bolaget block of the agent briefing.
The registers themselves are corporate.api.05's and are replaced; the rollout and the legal form are real."""

from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.companies import entity_type as entity_type_module
from api.corporate import service, share_register
from api.corporate.briefing import brief_bolaget
from api.models.user import User
from api.settings import settings
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REGISTER = {
  "summary": {"total_shares": 500, "holders": [{"party_id": "p1", "capital_pct": 100, "votes_pct": 100}]},
  "parties": {"p1": {"name": "Anna Ek"}},
}
ROLES = {
  "roles": [{}],
  "board": [{"party": {"name": "Anna Ek"}, "label_sv": "Styrelseledamot"}],
  "ceo": None,
  "signatory_rule": "Firman tecknas av styrelsen",
}


class Registers:
  def __init__(self) -> None:
    self.reads: list[str] = []
    self.roles_fail = False


@pytest.fixture(autouse=True)
def registers(rollout: None, monkeypatch: pytest.MonkeyPatch) -> Registers:
  state = Registers()

  async def load_share_register_data(_ctx: OperationContext, _as_of: str | None = None) -> Any:
    state.reads.append("register")
    return REGISTER

  async def load_roles(ctx: OperationContext, _as_of: str | None = None) -> Any:
    state.reads.append("roles")
    if state.roles_fail:
      await ctx.session.execute(text("SELECT * FROM a_table_not_yet_migrated"))
    return ROLES

  monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "")
  monkeypatch.setattr(settings, "BOLAGET_REGISTERS_COMPANY_IDS", "*")
  monkeypatch.setattr(share_register, "load_share_register_data", load_share_register_data)
  monkeypatch.setattr(service, "load_roles", load_roles)
  return state


def context(session: AsyncSession, company_id: UUID, user: User) -> OperationContext:
  return OperationContext(session=session, company_id=company_id, user_id=user.id, log=structlog.get_logger())


async def test_answers_the_owners_and_the_board_of_an_aktiebolag_in_the_rollout(session: AsyncSession, company: UUID, user: User) -> None:
  briefing = await brief_bolaget(context(session, company, user))
  assert briefing is not None
  how = briefing["how"]
  assert briefing == {
    "total_shares": 500,
    "owners": [{"name": "Anna Ek", "capital_pct": 100, "votes_pct": 100}],
    "board": [{"name": "Anna Ek", "role": "Styrelseledamot"}],
    "ceo": None,
    "signatory_rule": "Firman tecknas av styrelsen",
    "how": how,
  }
  assert how.startswith("Aktieboken: gnubok_get_share_register (as_of) and gnubok_list_share_events; ")
  assert how.endswith("Personnummer are collected in Fortknox only, never in a call.")


@pytest.mark.parametrize("entity_type", ["enskild_firma", "ideell_forening", "ekonomisk_forening"])
async def test_answers_nothing_for_another_legal_form_and_reads_no_register_and_seeds_no_roles_for_it(
  session: AsyncSession, user: User, registers: Registers, entity_type: str
) -> None:
  company_id = await make_company(session, user, entity_type=entity_type)
  assert await brief_bolaget(context(session, company_id, user)) is None
  # The first read of the roles seeds them from the registry snapshot: it must not run.
  assert registers.reads == []


async def test_answers_nothing_outside_the_rollout_without_asking_for_the_legal_form(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setattr(settings, "BOLAGET_REGISTERS_COMPANY_IDS", "")
  monkeypatch.setattr(entity_type_module, "resolve_company_entity_type", None)
  with structlog.testing.capture_logs() as logs:
    assert await brief_bolaget(context(session, company, user)) is None
  assert logs == []


async def test_answers_nothing_and_breaks_nothing_when_a_read_fails(session: AsyncSession, company: UUID, user: User, registers: Registers) -> None:
  registers.roles_fail = True
  with structlog.testing.capture_logs() as logs:
    assert await brief_bolaget(context(session, company, user)) is None
  assert [log["event"] for log in logs if log["log_level"] == "warning"] == ["[bolaget] briefing block failed"]
  assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
