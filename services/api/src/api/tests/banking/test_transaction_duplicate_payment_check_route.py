"""Port of src/app/api/transactions/[id]/duplicate-payment-check/__tests__/route.test.ts (6): GET
/transactions/{id}/duplicate-payment-check.

The TS mocked both detectors (lib/invoices/duplicate-payment-detection.ts); they are replaced the same way here
(`Detectors`), and the fetched transaction is an inserted row.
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
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass
class Detectors:
  one: Any = None
  set_: Any = None
  one_calls: list[Any] = field(default_factory=list)
  one_opts: list[Any] = field(default_factory=list)
  set_calls: list[Any] = field(default_factory=list)


@pytest.fixture
def detectors(monkeypatch: pytest.MonkeyPatch) -> Detectors:
  d = Detectors()

  async def detect_one(session: Any, args: Any, opts: Any = None) -> Any:
    d.one_calls.append(args)
    d.one_opts.append(opts)
    if isinstance(d.one, Exception):
      raise d.one
    return d.one

  async def detect_set(session: Any, company_id: Any, transaction: Any) -> Any:
    d.set_calls.append((company_id, transaction))
    if isinstance(d.set_, Exception):
      raise d.set_
    return d.set_

  monkeypatch.setattr(invoices, "detect_duplicate_payment_voucher", detect_one)
  monkeypatch.setattr(invoices, "detect_explaining_voucher_set_for_transaction", detect_set)
  return d


def check(client: httpx.AsyncClient, tx_id: Any, query: str = "") -> Any:
  return client.get(f"/transactions/{tx_id}/duplicate-payment-check{query}")


class TestDuplicatePaymentCheck:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"/transactions/{uuid4()}/duplicate-payment-check")).status_code == 401

  async def test_returns_404_when_the_transaction_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID, detectors: Detectors) -> None:
    assert (await check(client, uuid4())).status_code == 404

  async def test_returns_both_nulls_for_a_row_that_is_already_linked_without_detecting(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, detectors: Detectors
  ) -> None:
    async with replica(session):
      t = await insert_transaction(session, company, user.id, amount=100, tx_date=date(2026, 7, 31), journal_entry_id=uuid4())
    res = await check(client, t)
    assert res.status_code == 200
    assert res.json() == {"candidate": None, "candidate_set": None}
    assert detectors.one_calls == []
    assert detectors.set_calls == []

  async def test_returns_the_1_1_candidate_and_the_explaining_set_side_by_side(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, detectors: Detectors
  ) -> None:
    ca = await insert_cash_account(session, company)
    t = await insert_transaction(session, company, user.id, amount=88250, tx_date=date(2026, 7, 31), cash_account_id=ca)
    found = {
      "vouchers": [
        {
          "journal_entry_id": "je-a",
          "voucher_label": "A57",
          "entry_date": "2026-07-31",
          "description": None,
          "source_type": "invoice_paid",
          "amount": 62500,
          "bank_account_number": "1930",
        }
      ],
      "total": 62500,
      "bank_account_number": "1930",
      "same_date": True,
    }
    detectors.set_ = found
    res = await check(client, t)
    assert res.status_code == 200
    assert res.json()["candidate"] is None
    assert res.json()["candidate_set"] == found
    # The row the route already holds is handed over: no second transactions fetch.
    company_arg, row = detectors.set_calls[0]
    assert company_arg == str(company)
    assert (row["id"], row["amount"], row["cash_account_id"], row["journal_entry_id"]) == (str(t), 88250, str(ca), None)

    # The 1:1 detector is scoped to the account the money landed on too.
    assert detectors.one_calls[0]["cashAccountId"] == str(ca)

  async def test_asks_for_the_supplier_match_reading_with_side_supplier_and_the_customer_one_without(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, detectors: Detectors
  ) -> None:
    t = await insert_transaction(session, company, user.id, amount=-1500, tx_date=date(2026, 4, 21))
    assert (await check(client, t, "?side=supplier")).status_code == 200
    assert (await check(client, t)).status_code == 200
    assert [args["transactionAmount"] for args in detectors.one_calls] == [-1500, -1500]
    assert detectors.one_opts == [{"skipClaimed": True}, {"skipClaimed": False}]

  async def test_fails_open_per_detector_a_throwing_set_detector_still_returns_the_1_1_candidate(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, detectors: Detectors
  ) -> None:
    t = await insert_transaction(session, company, user.id, amount=100, tx_date=date(2026, 7, 31))
    candidate = {
      "journal_entry_id": "je-1",
      "voucher_label": "A1",
      "entry_date": "2026-07-31",
      "description": None,
      "amount": 100,
      "bank_account_number": "1930",
      "reason": "exact_amount_same_date",
      "amount_verified": True,
      "unverified_reason": None,
    }
    detectors.one = candidate
    detectors.set_ = RuntimeError("boom")
    res = await check(client, t)
    assert res.status_code == 200
    assert res.json()["candidate"] == candidate
    assert res.json()["candidate_set"] is None
