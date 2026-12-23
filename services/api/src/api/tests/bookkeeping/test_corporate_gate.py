"""src/lib/bolaget/gate.ts bolagetGate, ported ahead by bookkeeping.api.13 (no TS test of its own): the rollout, the
registers scope's two extra ways in, and the legal form."""

from uuid import UUID

import pytest
from api.corporate.gate import bolaget_gate
from api.models.user import User
from api.settings import settings
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "")
  monkeypatch.setattr(settings, "BOLAGET_REGISTERS_COMPANY_IDS", "")


class TestBolagetGate:
  async def test_the_rollout_opens_both_scopes(self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    assert await bolaget_gate(session, company) == "BOLAGET_DISABLED"
    assert await bolaget_gate(session, company, "registers") == "BOLAGET_DISABLED"
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", str(company))
    assert await bolaget_gate(session, company) is None
    assert await bolaget_gate(session, company, "registers") is None

  async def test_the_registers_list_and_a_formations_setup_open_only_the_registers(
    self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    formed = await make_company(session, user, entity_type="aktiebolag")
    monkeypatch.setattr(settings, "BOLAGET_REGISTERS_COMPANY_IDS", str(company))
    await session.execute(text("UPDATE companies SET bolaget_registers_enabled = true WHERE id = :c"), {"c": formed})
    for opened in (company, formed):
      assert await bolaget_gate(session, opened, "registers") is None
      assert await bolaget_gate(session, opened) == "BOLAGET_DISABLED"

  async def test_refuses_a_form_without_an_aktiebok(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "*")
    firma = await make_company(session, user, entity_type="enskild_firma")
    assert await bolaget_gate(session, firma) == "BOLAGET_NOT_FOR_LEGAL_FORM"
