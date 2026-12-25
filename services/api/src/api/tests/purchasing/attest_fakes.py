"""A company whose supplier invoices are attested, for the attest suites: Anna (`user`, the owner), Bo (`other_user`) and
Cilla, who registers the invoices, as rows; the registrant's mail (notify_attest_decisions_safely) recorded, as the TS
mocked it."""

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.db import DBContext, set_session_context
from api.models.user import User
from api.supplier_invoices import attest_decision_notify, attest_service
from api.tests.banking.categorize_fakes import set_settings
from api.tests.fixtures.pg import insert_user
from api.tests.purchasing.si_fakes import add_attest_policy, add_member, insert_si, insert_supplier, put
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

FUTURE = "2999-01-01"


async def name_user(session: AsyncSession, user_id: UUID, name: str) -> None:
  await session.execute(
    text("""
      INSERT INTO profiles (id, email, full_name) SELECT id, email, :n FROM users WHERE id = :u
      ON CONFLICT (id) DO UPDATE SET full_name = excluded.full_name
    """),
    {"n": name, "u": user_id},
  )


class AttestCompany:
  def __init__(self, session: AsyncSession, company: UUID, anna: User, bo: User, cilla: UUID) -> None:
    self.session, self.id = session, company
    self.anna, self.bo, self.cilla = str(anna.id), str(bo.id), str(cilla)

  def ctx(self, user_id: str) -> OperationContext:
    return OperationContext(session=self.session, company_id=self.id, user_id=UUID(user_id), log=structlog.get_logger("test"))

  async def sign_in(self, user_id: str) -> None:
    """The session's user, for what asks the database who is an admin; a request sets it in the route's wrapper."""
    await set_session_context(self.session, DBContext(user_id=UUID(user_id), company_id=self.id))

  async def policy(self, attesters: list[str] | None = None, **columns: Any) -> None:
    people: list[Any] = [SimpleNamespace(id=user) for user in attesters or [self.anna, self.bo]]
    await self.session.execute(text("DELETE FROM company_attest_limits WHERE company_id = :c"), {"c": self.id})
    await self.session.execute(text("DELETE FROM company_attest_policies WHERE company_id = :c"), {"c": self.id})
    await add_attest_policy(self.session, self.id, people, **columns)

  async def limit(self, user_id: str, amount: Any) -> None:
    await put(self.session, "company_attest_limits", {"company_id": self.id, "user_id": user_id, "max_amount_sek": amount})

  async def member(self, role: str, *, name: str | None = None) -> str:
    user_id = await insert_user(self.session)
    person: Any = SimpleNamespace(id=user_id)
    await add_member(self.session, self.id, person, role)
    if name is not None:
      await name_user(self.session, user_id, name)
    return str(user_id)

  async def invoice(self, *, registrant: str | None = None, supplier: str | None = None, **columns: Any) -> str:
    """A registered invoice of 10 000 kr that Cilla registered, due far off."""
    if supplier is not None:
      columns["supplier_id"] = await insert_supplier(self.session, self.id, UUID(self.anna), supplier_id=str(uuid4()), name=supplier)
    values = {"due_date": FUTURE, "subtotal": 8000, "vat_amount": 2000, "total": 10000, "remaining_amount": 10000, **columns}
    return await insert_si(self.session, self.id, UUID(registrant or self.cilla), **values)

  async def link(self, invoice_id: str, attester: str) -> str:
    row = await put(
      self.session,
      "supplier_invoice_attest_links",
      {
        "company_id": self.id,
        "supplier_invoice_id": invoice_id,
        "attester_user_id": attester,
        "token_hash": uuid4().hex * 2,
        "expires_at": "2999-01-01T00:00:00Z",
      },
    )
    return str(row["id"])


async def make_attest_company(session: AsyncSession, company: UUID, user: User, other_user: User) -> AttestCompany:
  await add_member(session, company, other_user)
  cilla: Any = SimpleNamespace(id=await insert_user(session))
  await add_member(session, company, cilla)
  await set_settings(session, company, accounting_method="accrual")
  for user_id, name in ((user.id, "Anna"), (other_user.id, "Bo"), (cilla.id, "Cilla")):
    await name_user(session, user_id, name)
  return AttestCompany(session, company, user, other_user, cilla.id)


type Told = list[tuple[str, str, str, str | None]]
"""(attester, invoice, decision, comment) of every decision mailed."""


@contextmanager
def recorded_decisions(monkeypatch: pytest.MonkeyPatch, order: list[str] | None = None) -> Iterator[Told]:
  told: Told = []

  async def notify(_session: Any, _company_id: Any, attester: str, notices: Any) -> None:
    told.extend((attester, n.invoice_id, n.decision, n.comment) for n in notices)
    if order is not None:
      order.append("mail")

  monkeypatch.setattr(attest_service, "notify_attest_decisions_safely", notify)
  monkeypatch.setattr(attest_decision_notify, "notify_attest_decisions_safely", notify)
  yield told


def fail_reads(monkeypatch: pytest.MonkeyPatch, module: Any, needle: str) -> None:
  """Every read_rows of `module` whose SQL has `needle` fails, the TS's queued `{ error }`."""
  real = module.read_rows

  async def failing(session: AsyncSession, sql: str, params: Any = None) -> Any:
    if needle in sql:
      raise DBAPIError(sql, params, Exception("connection reset"))
    return await real(session, sql, params)

  monkeypatch.setattr(module, "read_rows", failing)
