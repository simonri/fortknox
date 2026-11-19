"""Port of src/app/api/transactions/[id]/match-rot-rut-payout/__tests__/route.test.ts (13): POST
/transactions/{id}/match-rot-rut-payout.

The route delegates to invoicing's matchTransactionToRotRutPayout, an owner stub until invoicing lands: its TS
behavior is installed here (`ts_match_transaction_to_rot_rut_payout`) over the seams the TS test mocked
(settleRotRutPayoutRequest/Set, resolveSettlementAccount, hasLiveJournalEntryLink), recorded by `Seams`. The
fetched transaction is an inserted row.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.invoices import service as invoices
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account, insert_transaction, replica
from api.tests.ledger.conftest import anonymous
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.transactions.is_booked import has_bank_line_junction_row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TVL_SQL = """
  INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
  VALUES (:u, :c, :t, :je, :amount, 'bank_line')
"""

REQUEST_ID = "22222222-2222-4222-8222-222222222222"
REQUEST_ID_2 = "33333333-3333-4333-8333-333333333333"


@dataclass
class Seams:
  settlement_account: str = "1930"
  live_link: bool = False
  settle_answer: Any = None
  settle_set_answer: Any = None
  settle_calls: list[Any] = field(default_factory=list)
  settle_set_calls: list[Any] = field(default_factory=list)
  resolve_calls: list[Any] = field(default_factory=list)


def ts_match_transaction_to_rot_rut_payout(seams: Seams) -> Any:
  """src/lib/invoices/rot-rut-match-transaction.ts matchTransactionToRotRutPayout over the mocked seams."""

  async def match(session: AsyncSession, user_id: Any, company_id: Any, params: dict[str, Any], log: Any) -> dict[str, Any]:
    ids = list(dict.fromkeys(params["requestIds"]))
    if not ids:
      return {"ok": False, "kind": "code", "code": "ROT_RUT_REQUEST_NOT_FOUND"}
    try:
      async with session.begin_nested():
        row = (
          (
            await session.execute(
              text("""
                SELECT t.id, t.date, t.amount, t.currency, t.journal_entry_id, t.cash_account_id,
                       COALESCE((SELECT json_agg(json_build_object('journal_entry_id', l.journal_entry_id, 'role', l.role))
                                 FROM transaction_voucher_links l WHERE l.transaction_id = t.id), '[]'::json) AS links
                FROM transactions t WHERE t.id = CAST(:id AS uuid) AND t.company_id = :c
              """),
              {"id": params["transactionId"], "c": company_id},
            )
          )
          .mappings()
          .one_or_none()
        )
    except Exception:
      row = None
    if row is None:
      return {"ok": False, "kind": "code", "code": "TX_CATEGORIZE_TX_NOT_FOUND"}
    amount = float(row["amount"])
    if not amount > 0:
      return {"ok": False, "kind": "code", "code": "ROT_RUT_MATCH_NOT_INCOME", "details": {"amount": amount}}
    if (row["currency"] or "SEK").upper() != "SEK":
      return {"ok": False, "kind": "code", "code": "ROT_RUT_MATCH_CURRENCY", "details": {"currency": row["currency"]}}
    pointer = str(row["journal_entry_id"]) if row["journal_entry_id"] else None
    if has_bank_line_junction_row(row["links"]) or (pointer and seams.live_link):
      return {"ok": False, "kind": "code", "code": "ROT_RUT_MATCH_TX_ALREADY_LINKED", "details": {"existingJournalEntryId": pointer}}
    seams.resolve_calls.append((str(company_id), str(row["cash_account_id"]) if row["cash_account_id"] else None))
    settle_params = {
      "paymentDate": row["date"].isoformat(),
      "amount": amount,
      "bankAccount": seams.settlement_account,
      "transactionId": params["transactionId"],
      "previousJournalEntryId": pointer,
    }
    if len(ids) == 1:
      seams.settle_calls.append((str(user_id), str(company_id), {"requestId": ids[0], **settle_params}))
      outcome = seams.settle_answer
      if not outcome["ok"]:
        return outcome
      return {
        "ok": True,
        "journalEntryId": outcome["journalEntryId"],
        "amount": outcome["amount"],
        "fullyPaid": outcome["fullyPaid"],
        "requests": [outcome["request"]],
        "request": outcome["request"],
      }
    seams.settle_set_calls.append((str(user_id), str(company_id), {"requestIds": ids, **settle_params}))
    outcome = seams.settle_set_answer
    if not outcome["ok"]:
      return outcome
    return {"ok": True, "journalEntryId": outcome["journalEntryId"], "amount": outcome["amount"], "fullyPaid": True, "requests": outcome["requests"]}

  return match


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Seams:
  s = Seams(
    settle_answer={
      "ok": True,
      "journalEntryId": "je-1",
      "amount": 3000,
      "fullyPaid": True,
      "request": {"id": REQUEST_ID, "name": "ROT 2026-07", "status": "paid"},
    }
  )
  fake_if_stubbed(monkeypatch, invoices, "match_transaction_to_rot_rut_payout", ts_match_transaction_to_rot_rut_payout(s))
  return s


async def tx(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  existing = (await session.execute(text("SELECT id FROM cash_accounts WHERE company_id = :c"), {"c": company})).scalar()
  ca = existing or await insert_cash_account(session, company)
  async with replica(session):
    return await insert_transaction(session, company, user.id, amount=columns.pop("amount", 3000), tx_date=date(2026, 7, 10), cash_account_id=ca, **columns)


def post(client: httpx.AsyncClient, tx_id: Any, body: Any = None) -> Any:
  return client.post(f"/transactions/{tx_id}/match-rot-rut-payout", json={"request_id": REQUEST_ID} if body is None else body)


class TestMatchRotRutPayout:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, seams: Seams) -> None:
    assert (await anonymous(app, "POST", f"/transactions/{uuid4()}/match-rot-rut-payout", json={"request_id": REQUEST_ID})).status_code == 401
    assert seams.settle_calls == []

  async def test_returns_400_on_an_invalid_body(self, client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
    assert (await post(client, uuid4(), {"request_id": "not-a-uuid"})).status_code == 400
    assert seams.settle_calls == []

  async def test_returns_404_when_the_transaction_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
    res = await post(client, uuid4())
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_TX_NOT_FOUND"

  async def test_refuses_an_expense_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    t = await tx(session, company, user, amount=-3000)
    res = await post(client, t)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ROT_RUT_MATCH_NOT_INCOME"
    assert seams.settle_calls == []

  async def test_refuses_a_non_sek_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    t = await tx(session, company, user, currency="EUR")
    assert (await post(client, t)).json()["error"]["code"] == "ROT_RUT_MATCH_CURRENCY"

  async def test_refuses_a_row_that_is_already_booked(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    t = await tx(session, company, user, journal_entry_id=uuid4())
    seams.live_link = True
    res = await post(client, t)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ROT_RUT_MATCH_TX_ALREADY_LINKED"

    seams.live_link = False
    bulk = await tx(session, company, user)
    async with replica(session):
      await session.execute(
        text(TVL_SQL.replace(":amount", "3000")),
        {"u": user.id, "c": company, "t": bulk, "je": uuid4()},
      )
    assert (await post(client, bulk)).json()["error"]["code"] == "ROT_RUT_MATCH_TX_ALREADY_LINKED"
    assert seams.settle_calls == []

  async def test_settles_the_request_with_the_transaction_amount_date_and_cash_account_linking_the_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await tx(session, company, user)
    seams.settlement_account = "1920"
    res = await post(client, t)
    assert res.status_code == 200
    body = res.json()
    assert (body["success"], body["journal_entry_id"], body["request"]["status"], body["category"]) == (True, "je-1", "paid", "income_other")
    ca = (await session.execute(text("SELECT cash_account_id FROM transactions WHERE id = :id"), {"id": t})).scalar_one()
    assert seams.resolve_calls == [(str(company), str(ca))]
    assert seams.settle_calls == [
      (
        str(user.id),
        str(company),
        {"requestId": REQUEST_ID, "paymentDate": "2026-07-10", "amount": 3000, "bankAccount": "1920", "transactionId": str(t), "previousJournalEntryId": None},
      )
    ]

  async def test_forwards_a_stale_non_live_pointer_so_the_link_cas_locks_on_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    stale = uuid4()
    t = await tx(session, company, user, journal_entry_id=stale)
    res = await post(client, t)
    assert res.status_code == 200
    assert seams.settle_calls[0][2]["previousJournalEntryId"] == str(stale)

  async def test_maps_service_error_codes_onto_the_canonical_envelope(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await tx(session, company, user)
    seams.settle_answer = {"ok": False, "kind": "code", "code": "ROT_RUT_SETTLE_INVALID_STATE", "details": {"status": "submitted", "reason": "beslut saknas"}}
    res = await post(client, t)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ROT_RUT_SETTLE_INVALID_STATE"

    seams.settle_answer = {
      "ok": False,
      "kind": "code",
      "code": "ROT_RUT_MATCH_TX_LINK_FAILED",
      "details": {"journal_entry_id": "je-1", "request_id": REQUEST_ID},
    }
    assert (await post(client, t)).status_code == 409

  async def test_returns_400_when_neither_or_both_of_request_id_and_request_ids_are_given(self, client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
    assert (await post(client, uuid4(), {})).status_code == 400
    assert (await post(client, uuid4(), {"request_id": REQUEST_ID, "request_ids": [REQUEST_ID, REQUEST_ID_2]})).status_code == 400
    assert seams.settle_calls == []
    assert seams.settle_set_calls == []

  async def test_settles_a_bundle_through_the_set_writer_with_the_row_amount_date_and_cash_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await tx(session, company, user, amount=5250)
    seams.settle_set_answer = {
      "ok": True,
      "journalEntryId": "je-set",
      "amount": 5250,
      "requests": [{"id": REQUEST_ID, "name": "ROT 2026-07", "status": "paid"}, {"id": REQUEST_ID_2, "name": "RUT 2026-07", "status": "paid"}],
    }
    res = await post(client, t, {"request_ids": [REQUEST_ID, REQUEST_ID_2]})
    assert res.status_code == 200
    body = res.json()
    assert (body["success"], body["journal_entry_id"], body["category"]) == (True, "je-set", "income_other")
    assert [r["id"] for r in body["requests"]] == [REQUEST_ID, REQUEST_ID_2]
    assert seams.settle_set_calls == [
      (
        str(user.id),
        str(company),
        {
          "requestIds": [REQUEST_ID, REQUEST_ID_2],
          "paymentDate": "2026-07-10",
          "amount": 5250,
          "bankAccount": "1930",
          "transactionId": str(t),
          "previousJournalEntryId": None,
        },
      )
    ]
    assert seams.settle_calls == []

  async def test_routes_a_one_element_or_duplicated_request_ids_through_the_single_writer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await tx(session, company, user)
    res = await post(client, t, {"request_ids": [REQUEST_ID, REQUEST_ID]})
    assert res.status_code == 200
    assert seams.settle_calls[0][2]["requestId"] == REQUEST_ID
    assert seams.settle_set_calls == []

  async def test_maps_the_set_writers_amount_refusal_onto_the_canonical_envelope(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await tx(session, company, user, amount=5000)
    seams.settle_set_answer = {
      "ok": False,
      "kind": "code",
      "code": "ROT_RUT_SETTLE_SET_AMOUNT",
      "details": {"amount": 5000, "expected_total": 5250, "request_ids": [REQUEST_ID, REQUEST_ID_2]},
    }
    res = await post(client, t, {"request_ids": [REQUEST_ID, REQUEST_ID_2]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ROT_RUT_SETTLE_SET_AMOUNT"
