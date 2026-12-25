"""A company whose supplier invoices wait for an attest, and every door that attests, for the pg suites of the attest
levels, marker and steps.

The dashboard and the mail's link run through their routes. The v1 door is stood in for by the call its route makes
(public_api.api.08), and commit_pending_operation by a stand-in while it is agent's stub.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

import httpx
import structlog
from api.auth.schemas import UserInfo
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.db import DBContext, set_session_context
from api.common.route_context import request_user
from api.supplier_invoices import attest_service
from api.supplier_invoices.attest_links import mint_attest_link
from api.supplier_invoices.attest_policy_read import load_attest_blocked_invoice_ids
from api.supplier_invoices.attest_service import approve_supplier_invoice, personal_attest_cap
from api.tests.fixtures.pg import insert_company_member, insert_user, scalar, seed_company, set_active_company
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.si_fakes import rows
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger("test")


class AttestingCompany(Protocol):
  """What the helpers read of a suite's company."""

  @property
  def owner(self) -> str: ...
  @property
  def cilla(self) -> str: ...
  @property
  def company_id(self) -> UUID: ...
  @property
  def supplier_id(self) -> str: ...


@dataclass(frozen=True)
class World:
  """A company under faktureringsmetoden (or kontantmetoden) with the people of the issue: the owner (an admin of the
  books), Anna the controller, Bo the CEO, Cilla who registers the invoices, and Vera, a viewer (the external bookkeeper
  who only reads)."""

  owner: str
  anna: str
  bo: str
  cilla: str
  vera: str
  company_id: UUID
  supplier_id: str


async def seed_world(session: AsyncSession, *, accounting_method: str = "accrual") -> World:
  s = await seed_company(session)
  anna, bo, cilla, vera = [await insert_user(session) for _ in range(4)]
  for user_id in (anna, bo, cilla):
    await insert_company_member(session, s.company_id, user_id, "member")
  await insert_company_member(session, s.company_id, vera, "viewer")
  for user_id in (s.user_id, anna, bo, cilla, vera):
    await set_active_company(session, user_id, s.company_id)
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, entity_type, vat_registered, accounting_method) VALUES (:c, 'aktiebolag', true, :method)
      ON CONFLICT (company_id) DO UPDATE SET accounting_method = EXCLUDED.accounting_method
    """),
    {"c": s.company_id, "method": accounting_method},
  )
  supplier_id = await scalar(
    session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Kontorsvaror AB') RETURNING id", u=s.user_id, c=s.company_id
  )
  return World(str(s.user_id), str(anna), str(bo), str(cilla), str(vera), s.company_id, str(supplier_id))


async def registered_invoice(session: AsyncSession, w: AttestingCompany, total: Decimal | int, *, registrant: str | None = None, **columns: Any) -> str:
  """An unattested invoice Cilla registered, due well ahead."""
  invoice_id, amount = str(uuid4()), Decimal(total)
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
         subtotal, vat_amount, total, remaining_amount, currency, total_sek, exchange_rate)
      VALUES (:id, :u, :c, :s, floor(random() * 1000000)::int, :number, '2026-10-01', '2099-12-31',
              :subtotal, :vat, :total, :total, :currency, :total_sek, :exchange_rate)
    """),
    {
      "id": invoice_id,
      "u": registrant or w.cilla,
      "c": w.company_id,
      "s": w.supplier_id,
      "number": f"F-{invoice_id[:8]}",
      "subtotal": amount * Decimal("0.8"),
      "vat": amount * Decimal("0.2"),
      "total": amount,
      "currency": "SEK",
      "total_sek": None,
      "exchange_rate": None,
      **columns,
    },
  )
  return invoice_id


async def add_limit(session: AsyncSession, w: AttestingCompany, user_id: str, amount: int | None, scope: str = "supplier_invoice") -> None:
  await session.execute(
    text("INSERT INTO company_attest_limits (company_id, user_id, scope, max_amount_sek, updated_by) VALUES (:c, :u, :scope, :amount, :owner)"),
    {"c": w.company_id, "u": user_id, "scope": scope, "amount": amount, "owner": w.owner},
  )


async def add_policy(
  session: AsyncSession,
  w: World,
  *,
  anna_limit: int | None = None,
  two_step: int | None = None,
  mode: str = "any",
  attesters: list[str] | None = None,
  threshold: int | None = None,
) -> None:
  """The policy of the levels issue, as an owner saves it: Anna and Bo attest from `threshold` kr, Anna up to
  `anna_limit` kr, Bo without a limit, and two attesters from `two_step` kr."""
  await session.execute(
    text("""
      INSERT INTO company_attest_policies (company_id, enabled, threshold_amount, mode, attesters, preparer_may_attest, two_step_from_sek, updated_by)
      VALUES (:c, true, :threshold, :mode, CAST(:attesters AS uuid[]), false, :two_step, :owner)
    """),
    {"c": w.company_id, "threshold": threshold, "mode": mode, "attesters": attesters or [w.anna, w.bo], "two_step": two_step, "owner": w.owner},
  )
  if anna_limit is not None:
    await add_limit(session, w, w.anna, anna_limit)


async def set_policy(session: AsyncSession, w: AttestingCompany, column: str, value: Any) -> None:
  value_sql = "CAST(:v AS uuid[])" if column == "attesters" else ":v"
  await session.execute(text(f"UPDATE company_attest_policies SET {column} = {value_sql} WHERE company_id = :c"), {"c": w.company_id, "v": value})


async def marker(session: AsyncSession, invoice_id: str) -> tuple[str, bool, str | None]:
  """The invoice's status, whether approved_at is set, and approved_by."""
  [row] = await rows(session, "SELECT status, approved_at, approved_by FROM supplier_invoices WHERE id = :id", id=invoice_id)
  return row["status"], row["approved_at"] is not None, str(row["approved_by"]) if row["approved_by"] else None


type TrailRow = tuple[str, str, str, int | None, str | None, str | None]


async def trail(session: AsyncSession, invoice_id: str) -> list[TrailRow]:
  """(user, decision, source, step, limit in SEK, amount in SEK) of every decision, oldest first."""
  found = await rows(
    session,
    """SELECT user_id::text, decision, source, step, limit_sek::text, amount_sek::text
         FROM supplier_invoice_attestations WHERE supplier_invoice_id = :id ORDER BY decided_at, step NULLS LAST""",
    id=invoice_id,
  )
  return [(r["user_id"], r["decision"], r["source"], r["step"], r["limit_sek"], r["amount_sek"]) for r in found]


async def blocked(session: AsyncSession, w: AttestingCompany, invoice_id: str) -> bool:
  return invoice_id in await load_attest_blocked_invoice_ids(session, w.company_id, [invoice_id])


def has(actual: Any, expected: Any) -> bool:
  """toMatchObject."""
  if isinstance(expected, dict):
    return isinstance(actual, dict) and all(key in actual and has(actual[key], value) for key, value in expected.items())
  return bool(actual == expected)


def answers(response: httpx.Response, status: int, body: dict[str, Any]) -> bool:
  assert response.status_code == status, response.text
  assert has(response.json(), body), response.text
  return True


@dataclass(frozen=True)
class Doors:
  """The signed-in doors, as any member, and the mail's link."""

  app: FastAPI
  client: httpx.AsyncClient
  session: AsyncSession

  async def request(self, user_id: str, method: str, url: str, **kwargs: Any) -> httpx.Response:
    override = self.app.dependency_overrides[request_user]
    signed_in = UserInfo(sub=f"auth0|{user_id}", email=f"pg-real-{user_id}@test.invalid", name=None, picture=None)
    self.app.dependency_overrides[request_user] = lambda: signed_in
    try:
      return await self.client.request(method, url, **kwargs)
    finally:
      self.app.dependency_overrides[request_user] = override
      # The request's session is the test's: what the test writes next is not the signed-in member's.
      await set_session_context(self.session, DBContext())

  async def approve(self, user_id: str, invoice_id: str, **kwargs: Any) -> httpx.Response:
    """The dashboard's Attestera."""
    return await self.request(user_id, "POST", f"/supplier-invoices/{invoice_id}/approve", **kwargs)

  async def reject(self, user_id: str, invoice_id: str) -> httpx.Response:
    """The dashboard's Neka."""
    return await self.request(user_id, "POST", f"/supplier-invoices/{invoice_id}/reject", json={"comment": "Fel belopp"})

  async def approve_by_link(self, w: AttestingCompany, user_id: str, invoice_id: str) -> httpx.Response:
    """The attester's Godkänn from the mail."""
    link = await mint_attest_link(self.session, w.company_id, invoice_id, user_id)
    return await anonymous(self.app, "POST", f"/attest/{link.token}/decision", json={"decision": "approve"})


ATTESTED = {"data": {"status": "approved", "attest": {"approved": True, "required": True, "satisfied": True}}}


async def commit_pending_operation(
  session: AsyncSession, user_id: UUID | str, company_id: UUID | str, operation: Mapping[str, Any], *, commit_method: str, actor: Mapping[str, Any]
) -> dict[str, Any]:
  """commit.ts commitPendingOperation in brief, for an approve_supplier_invoice: a key's approval over the lower of the
  key's ceiling and the person's attest limit leaves the operation pending; any other attests as the approver."""
  assert operation["operation_type"] == "approve_supplier_invoice"
  invoice_id, by_key = operation["params"]["supplier_invoice_id"], actor["type"] in ("api_key", "mcp_oauth", "service_account")
  if by_key:
    caps = [actor["unattendedCommitLimit"], await personal_attest_cap(session, company_id, str(user_id), invoice_id)]
    limit = min((cap for cap in caps if cap), default=None)
    attempted = operation["preview_data"]["total_sek"]
    if limit is not None and attempted > limit:
      refusal = {"code": "UNATTENDED_COMMIT_LIMIT_EXCEEDED", "operation_status": "pending"}
      return {"status": "failed", **refusal, "unattended_limit": {"attempted": attempted, "limit": limit}}
  ctx = OperationContext(session, UUID(str(company_id)), UUID(str(user_id)), log)
  outcome = await run_with_actor(CommitActor(type=actor["type"]), lambda: approve_supplier_invoice(ctx, invoice_id, source="mcp"))
  assert outcome.ok, outcome
  await session.execute(text("UPDATE pending_operations SET status = 'committed' WHERE id = :id"), {"id": operation["id"]})
  return {"status": "committed", "data": {"supplier_invoice_id": invoice_id, "status": outcome.data["invoice"]["status"]}}


async def approve_by_v1(session: AsyncSession, w: AttestingCompany, user_id: str, ceiling: int | None, invoice_id: str) -> OperationOutcome:
  """POST /api/v1/companies/{companyId}/supplier-invoices/{id}/approve with a key of `user_id`."""
  key = CommitActor(type="api_key", label="Attestnyckel", unattended_commit_limit=None if ceiling is None else Decimal(ceiling), user_id=UUID(user_id))
  ctx = OperationContext(session, w.company_id, UUID(user_id), log)
  return await run_with_actor(key, lambda: approve_supplier_invoice(ctx, invoice_id, source="api"))


async def load_twins(session: AsyncSession, file: str) -> None:
  """Accounted's SQL functions as pg_temp twins (docs/port/tools/parity/extract_attest_ruling_sql.py)."""
  connection = await session.connection()
  for statement in (Path(__file__).parent / file).read_text().split("-- @@statement"):
    await connection.exec_driver_sql(statement)


async def sql_ruling(
  session: AsyncSession, function: str, w: AttestingCompany, invoice_id: str, actor: str, *, via_key: bool, ceiling: int | None
) -> dict[str, Any]:
  """The twin's answer to `actor` attesting the invoice, by a key with that unattended ceiling when `via_key`."""
  call = f"SELECT pg_temp.{function}(CAST(:c AS uuid), CAST(:id AS uuid), CAST(:u AS uuid), :via_key, CAST(:ceiling AS numeric))"
  ruling: dict[str, Any] = await scalar(session, call, c=str(w.company_id), id=invoice_id, u=actor, via_key=via_key, ceiling=ceiling)
  return ruling


async def python_ruling(facts: Any, actor: str, *, via_key: bool, ceiling: int | None) -> dict[str, Any]:
  """The attest service's answer to the same."""

  async def rule() -> dict[str, Any]:
    return attest_service._rule(facts, actor)

  limit = None if ceiling is None else Decimal(ceiling)
  return await run_with_actor(CommitActor(type="api_key", unattended_commit_limit=limit) if via_key else CommitActor(type="user"), rule)


def shape(ruling: Mapping[str, Any]) -> tuple[Any, ...]:
  """What both sides say of an approval: the kind, code and reason, whether it completes the policy, its step, the limit
  that applied and, over it, the invoice's amount."""

  def number(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))

  return (
    ruling["kind"],
    ruling.get("code"),
    ruling.get("reason"),
    ruling.get("satisfies"),
    ruling.get("step"),
    number(ruling.get("limit_sek")),
    number(ruling.get("amount_sek")) if ruling.get("code") == "ATTEST_LIMIT_EXCEEDED" else None,
  )
