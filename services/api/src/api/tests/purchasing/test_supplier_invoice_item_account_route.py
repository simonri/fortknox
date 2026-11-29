"""Port of src/app/api/supplier-invoices/[id]/items/[itemId]/__tests__/route.test.ts (10): plan_account_move and PATCH
/supplier-invoices/{id}/items/{item_id}.

The invoice, its item and its registration verifikat are rows. The TS mocked the correct_entry_lines_inline RPC and
the BAS backfill; `inline` stands in for engine.correct_entry_lines_inline (answering, or raising the RPC's P0001) and
records the call.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.accounts import account_backfill
from api.bookkeeping import engine
from api.models.user import User
from api.supplier_invoices.item_account import plan_account_move
from api.supplier_invoices.rpc_common import RpcRaise
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.purchasing.si_fakes import insert_si, put, rows
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


# ── plan_account_move ───────────────────────────────────────────────────────────────────────────────────────────────


async def test_replaces_an_exact_line_one_for_one() -> None:
  plan = plan_account_move(
    [
      {"id": "l1", "account_number": "6580", "debit_amount": 43640, "credit_amount": 0, "line_description": "Juridiskt biträde"},
      {"id": "l2", "account_number": "2641", "debit_amount": 10910, "credit_amount": 0, "line_description": None},
    ],
    "6580",
    "6550",
    43640,
    "Juridiskt biträde",
  )
  assert plan == {"strike": ["l1"], "add": [{"account_number": "6550", "debit_amount": 43640, "credit_amount": 0, "line_description": "Juridiskt biträde"}]}


async def test_splits_an_aggregate_line_so_the_old_account_keeps_the_rest() -> None:
  plan = plan_account_move(
    [{"id": "l1", "account_number": "6580", "debit_amount": 30548, "credit_amount": 0, "line_description": "RosholmDell"}],
    "6580",
    "6550",
    43640,
    "Juridiskt biträde",
  )
  assert plan == {
    "strike": ["l1"],
    "add": [
      {"account_number": "6580", "debit_amount": 0, "credit_amount": 13092, "line_description": "RosholmDell"},
      {"account_number": "6550", "debit_amount": 43640, "credit_amount": 0, "line_description": "Juridiskt biträde"},
    ],
  }


async def test_moves_a_negative_line_a_discount_on_the_credit_side() -> None:
  plan = plan_account_move(
    [{"id": "l1", "account_number": "6580", "debit_amount": 0, "credit_amount": 13092, "line_description": "Rabatt"}], "6580", "6550", -13092, "Rabatt"
  )
  assert plan == {"strike": ["l1"], "add": [{"account_number": "6550", "debit_amount": 0, "credit_amount": 13092, "line_description": "Rabatt"}]}


async def test_gives_up_when_the_entry_holds_nothing_on_the_old_account() -> None:
  assert (
    plan_account_move([{"id": "l1", "account_number": "5420", "debit_amount": 100, "credit_amount": 0, "line_description": None}], "6580", "6550", 100, "x")
    is None
  )


# ── PATCH ───────────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class Inline:
  calls: list[tuple[Any, ...]] = field(default_factory=list)
  error: Exception | None = None


@pytest.fixture
def inline(monkeypatch: pytest.MonkeyPatch) -> Inline:
  i = Inline()

  async def correct(*args: Any, **kwargs: Any) -> dict[str, Any]:
    i.calls.append(args)
    if i.error is not None:
      raise i.error
    return {"ok": True}

  async def backfill(*args: Any, **kwargs: Any) -> list[str]:
    return []

  monkeypatch.setattr(engine, "correct_entry_lines_inline", correct)
  monkeypatch.setattr(account_backfill, "backfill_standard_bas_accounts", backfill)
  return i


async def booked_item(
  session: AsyncSession, company: UUID, user: User, *, account: str = "6580", amount: int = 43640, description: str = "Juridiskt biträde"
) -> tuple[str, str, str]:
  """An unsettled invoice whose registration verifikat books the item on `account`."""
  entry = str(await posted_entry(session, company, user, [(account, amount, 0), ("2440", 0, amount)]))
  invoice = await insert_si(session, company, user.id, registration_journal_entry_id=entry)
  item = await put(
    session, "supplier_invoice_items", {"supplier_invoice_id": invoice, "description": description, "account_number": account, "line_total": amount}
  )
  return invoice, str(item["id"]), entry


def url(invoice_id: str, item_id: str) -> str:
  return f"/supplier-invoices/{invoice_id}/items/{item_id}"


async def test_validates_the_account_number(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.patch(url(str(uuid4()), str(uuid4())), json={"account_number": "65"})).status_code == 400


async def test_is_404_for_an_invoice_outside_the_company(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  from api.tests.tenancy.conftest import make_company

  other = await make_company(session, user, name="Annat AB", active=False)
  foreign = await insert_si(session, other, user.id)
  assert (await client.patch(url(foreign, str(uuid4())), json={"account_number": "6550"})).status_code == 404


async def test_refuses_a_settled_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice = await insert_si(session, company, user.id, status="paid", remaining_amount=0, paid_amount=12500)
  assert (await client.patch(url(invoice, str(uuid4())), json={"account_number": "6550"})).status_code == 409


async def test_updates_the_item_and_corrects_the_registration_verifikat_inline(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, inline: Inline
) -> None:
  invoice, item, entry = await booked_item(session, company, user)
  line = (await rows(session, "SELECT id::text FROM journal_entry_lines WHERE journal_entry_id = :e AND account_number = '6580'", e=entry))[0]["id"]
  res = await client.patch(url(invoice, item), json={"account_number": "6550"})
  assert res.status_code == 200
  assert res.json()["data"] == {"changed": True, "corrected": True}
  assert (await rows(session, "SELECT account_number FROM supplier_invoice_items WHERE id = :id", id=item))[0]["account_number"] == "6550"
  _, company_arg, entry_arg, strike, new_lines, user_arg = inline.calls[0]
  assert (str(company_arg), entry_arg, strike, str(user_arg)) == (str(company), entry, [line], str(user.id))
  assert new_lines == [{"account_number": "6550", "debit_amount": 43640, "credit_amount": 0, "line_description": "Juridiskt biträde", "dimensions": {}}]


async def test_reverts_the_item_when_the_correction_is_refused(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, inline: Inline
) -> None:
  invoice, item, _ = await booked_item(session, company, user, amount=100, description="x")
  inline.error = RpcRaise("Perioden är låst", "P0001")
  res = await client.patch(url(invoice, item), json={"account_number": "6550"})
  assert res.status_code == 409
  assert (await rows(session, "SELECT account_number FROM supplier_invoice_items WHERE id = :id", id=item))[0]["account_number"] == "6580"


async def test_is_a_no_op_when_the_account_is_unchanged(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, inline: Inline) -> None:
  invoice, item, _ = await booked_item(session, company, user, account="6550", amount=100, description="x")
  res = await client.patch(url(invoice, item), json={"account_number": "6550"})
  assert res.json()["data"]["changed"] is False
  assert inline.calls == []
