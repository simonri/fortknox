"""Port of src/app/api/reconciliation/bank/unmatched-entries/__tests__/route.test.ts (15 cases).

As in the TS, the route runs through the real wrapper and the REAL matcher (try_reconcile_transaction,
ledger_line_amount_in); only the RPC-backed candidate fetch and the read of the lines' own currency are replaced. The cash_accounts and transactions rows the TS
queued are real rows. describeCashAccountSiblings is banking's stub: each sibling case fakes it with what the TS body
computed from the queued rows (the live / released flags per row and connection status), and shouldRepointToSibling
and normalizeIban run their TS bodies (tests/reconciliation/fakes.py)."""

import math
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import entry_lines, fx_settlement
from api.money import round_ore
from api.reconciliation import bank_reconciliation as bank
from api.tests.fixtures.pg import Seeded
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.reconciliation.conftest import anonymous
from api.tests.reconciliation.fakes import install_fakes
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/reconciliation/bank/unmatched-entries"
IBAN = "SE4550000000058398257466"


def gl_line(**overrides: Any) -> dict[str, Any]:
  return {
    "line_id": "line-1",
    "journal_entry_id": "je-1",
    "debit_amount": 0,
    "credit_amount": 1150,
    "line_description": None,
    "entry_date": "2026-03-10",
    "voucher_number": 42,
    "voucher_series": "A",
    "entry_description": "Leverantörsbetalning",
    "source_type": "manual",
    "linked_transaction_count": 0,
    **overrides,
  }


class Candidates:
  """fetchGLLinesForMatching's mock: per-account answers (or one answer for all), recording the account asked."""

  def __init__(self) -> None:
    self.answer: Any = []
    self.accounts: list[str] = []

  async def __call__(self, session: Any, company_id: Any, account_number: str, *args: Any) -> list[dict[str, Any]]:
    self.accounts.append(account_number)
    if callable(self.answer):
      return self.answer(account_number)
    return [dict(line) for line in self.answer]


@pytest.fixture
def candidates(monkeypatch: pytest.MonkeyPatch) -> Candidates:
  c = Candidates()
  monkeypatch.setattr(bank, "fetch_gl_lines_for_matching", c)
  return c


async def cash_account(session: AsyncSession, s: Seeded, ledger: str, currency: str = "SEK", iban: str | None = None) -> UUID:
  cid = uuid4()
  await session.execute(
    text("""
      INSERT INTO cash_accounts (id, company_id, ledger_account, currency, iban, is_primary, enabled, source)
      VALUES (:id, :c, :l, :cur, :iban, false, true, 'manual')
    """),
    {"id": cid, "c": s.company_id, "l": ledger, "cur": currency, "iban": iban},
  )
  return cid


async def transaction(
  session: AsyncSession, s: Seeded, *, amount: float, currency: str = "SEK", on: date = date(2026, 3, 10), amount_sek: float | None = None
) -> str:
  tid = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, company_id, user_id, currency, amount, date, description, is_ignored, category, amount_sek)
      VALUES (:id, :c, :u, :cur, :a, :d, 'Bank', false, 'uncategorized', :sek)
    """),
    {"id": tid, "c": s.company_id, "u": s.user_id, "cur": currency, "a": amount, "d": on, "sek": amount_sek},
  )
  return str(tid)


def line_currency(monkeypatch: pytest.MonkeyPatch, *stated: tuple[str, str, float | None]) -> list[list[str]]:
  """The lines' own (id, currency, amount_in_currency), as fetchLinesByEntryIds answers them; returns the ids asked."""
  asked: list[list[str]] = []

  async def fetch(session: Any, entry_ids: list[str], columns: str, filter_lines: Any = None) -> list[dict[str, Any]]:
    asked.append(entry_ids)
    return [{"id": i, "currency": currency, "amount_in_currency": amount} for i, currency, amount in stated]

  monkeypatch.setattr(entry_lines, "fetch_lines_by_entry_ids", fetch)
  return asked


def fx_deviation_too_large(sek: Any, booked_sek: Any) -> bool:
  """fx-settlement.ts fxDeviationTooLarge, while it is bookkeeping's stub."""

  def ore(value: float) -> int:
    return math.floor(float(round_ore(value)) * 100 + 0.5)

  return ore(abs(float(sek) - float(booked_sek))) > abs(ore(float(booked_sek))) * 0.1


def sibling(row_id: str, ledger: str, *, live: bool, released: bool = False) -> dict[str, Any]:
  return {"id": row_id, "ledger_account": ledger, "currency": "SEK", "live": live, "released": released}


class TestUnmatchedEntriesRoute:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, tenant: Seeded, candidates: Candidates) -> None:
    res = await anonymous(app, "GET", URL, params={"account_number": "1930"})
    assert res.status_code == 401
    assert candidates.accounts == []

  async def test_rejects_an_account_the_company_has_not_registered(self, client: httpx.AsyncClient, tenant: Seeded, candidates: Candidates) -> None:
    res = await client.get(URL, params={"account_number": "1510"})
    assert res.status_code == 400
    assert candidates.accounts == []

  async def test_returns_no_candidates_when_transaction_id_does_not_resolve(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, candidates: Candidates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    install_fakes(monkeypatch)
    await cash_account(session, tenant, "1930")
    candidates.answer = [gl_line()]
    res = await client.get(URL, params={"account_number": "1930", "transaction_id": str(uuid4())})
    assert res.status_code == 200
    assert res.json()["data"] == []

  async def test_ranks_a_sek_bank_line_against_sek_vouchers(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, candidates: Candidates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    install_fakes(monkeypatch)
    await cash_account(session, tenant, "1930")
    tx = await transaction(session, tenant, amount=-1150)
    candidates.answer = [
      gl_line(line_id="line-far", journal_entry_id="je-far", entry_date="2026-02-01"),
      gl_line(line_id="line-hit", journal_entry_id="je-hit", entry_date="2026-03-10"),
    ]
    res = await client.get(URL, params={"account_number": "1930", "transaction_id": tx})
    body = res.json()
    assert res.status_code == 200
    assert len(body["data"]) == 2
    assert "not_rankable_reason" not in body
    assert body["data"][0]["journal_entry_id"] == "je-hit"
    assert body["data"][0]["confidence"] == 0.95
    assert body["data"][1]["confidence"] == 0

  async def test_leaves_the_unranked_list_untouched_without_transaction_id(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, candidates: Candidates
  ) -> None:
    await cash_account(session, tenant, "1930")
    candidates.answer = [gl_line()]
    res = await client.get(URL, params={"account_number": "1930"})
    assert res.status_code == 200
    assert len(res.json()["data"]) == 1
    assert "confidence" not in res.json()["data"][0]

  async def test_widens_ranked_candidates_to_sibling_ledgers_sharing_the_iban(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, candidates: Candidates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """The orphaned 1931 row's sibling is the live 1940 row (the EUR pocket and the other IBAN are no siblings)."""
    orphan = await cash_account(session, tenant, "1931", iban=IBAN)
    install_fakes(monkeypatch, siblings={"own": sibling(str(orphan), "1931", live=False, released=True), "siblings": [sibling("cash-live", "1940", live=True)]})
    tx = await transaction(session, tenant, amount=217.04)
    candidates.answer = lambda account: (
      [gl_line(line_id="line-live", journal_entry_id="je-live", debit_amount=217.04, credit_amount=0, entry_date="2026-03-10")] if account == "1940" else []
    )
    res = await client.get(URL, params={"account_number": "1931", "transaction_id": tx})
    body = res.json()
    assert res.status_code == 200
    assert len(body["data"]) == 1
    assert body["data"][0]["journal_entry_id"] == "je-live"
    assert body["data"][0]["confidence"] == 0.95
    assert candidates.accounts == ["1931", "1940"]

  async def test_does_not_offer_vouchers_on_a_dead_sibling_to_the_live_row(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, candidates: Candidates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """#1643 round 2: the 1931 sibling's connection is revoked."""
    live = await cash_account(session, tenant, "1940", iban=IBAN)
    install_fakes(monkeypatch, siblings={"own": sibling(str(live), "1940", live=True), "siblings": [sibling("cash-orphan", "1931", live=False, released=True)]})
    tx = await transaction(session, tenant, amount=217.04)
    res = await client.get(URL, params={"account_number": "1940", "transaction_id": tx})
    assert res.status_code == 200
    assert candidates.accounts == ["1940"]

  async def test_does_not_offer_a_demoted_twins_vouchers_to_a_row_on_an_expired_connection(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, candidates: Candidates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """#1643 round 3: the own row's connection is merely expired (renewable), so it is not released."""
    expired = await cash_account(session, tenant, "1930", iban=IBAN)
    install_fakes(
      monkeypatch, siblings={"own": sibling(str(expired), "1930", live=False), "siblings": [sibling("cash-demoted", "1931", live=False, released=True)]}
    )
    tx = await transaction(session, tenant, amount=217.04)
    res = await client.get(URL, params={"account_number": "1930", "transaction_id": tx})
    assert res.status_code == 200
    assert candidates.accounts == ["1930"]

  async def test_does_not_widen_the_unranked_path(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, candidates: Candidates) -> None:
    await cash_account(session, tenant, "1931", iban=IBAN)
    candidates.answer = [gl_line()]
    res = await client.get(URL, params={"account_number": "1931"})
    assert res.status_code == 200
    assert candidates.accounts == ["1931"]

  async def test_does_not_rank_a_foreign_bank_line_against_a_same_magnitude_sek_voucher(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, candidates: Candidates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    install_fakes(monkeypatch)
    await cash_account(session, tenant, "1932", currency="EUR")
    fake_if_stubbed(monkeypatch, fx_settlement, "fx_deviation_too_large", fx_deviation_too_large)
    tx = await transaction(session, tenant, amount=-1150, currency="EUR", amount_sek=-13225)
    candidates.answer = [gl_line(credit_amount=1150)]
    line_currency(monkeypatch, ("line-1", "SEK", None))
    res = await client.get(URL, params={"account_number": "1932", "transaction_id": tx})
    body = res.json()
    assert res.status_code == 200
    assert [line["journal_entry_id"] for line in body["data"]] == ["je-1"]
    assert "confidence" not in body["data"][0]
    assert body["not_rankable_reason"] == "gl_lines_missing_currency_amount"

  async def test_refuses_to_rank_a_bank_line_in_another_currency_than_the_account(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, candidates: Candidates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    install_fakes(monkeypatch)
    await cash_account(session, tenant, "1930")
    tx = await transaction(session, tenant, amount=-1150, currency="EUR")
    candidates.answer = [gl_line(credit_amount=1150)]
    res = await client.get(URL, params={"account_number": "1930", "transaction_id": tx})
    body = res.json()
    assert res.status_code == 200
    assert body["data"] == []
    assert body["not_rankable_reason"] == "transaction_currency_mismatch"

  async def test_ranks_a_foreign_bank_line_when_the_ledger_line_carries_a_foreign_amount(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, candidates: Candidates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    install_fakes(monkeypatch)
    await cash_account(session, tenant, "1932", currency="EUR")
    fake_if_stubbed(monkeypatch, fx_settlement, "fx_deviation_too_large", fx_deviation_too_large)
    tx = await transaction(session, tenant, amount=-100, currency="EUR", amount_sek=-1150)
    candidates.answer = [
      gl_line(line_id="line-kronor", journal_entry_id="je-kronor", credit_amount=1150),
      gl_line(line_id="line-eur", journal_entry_id="je-eur", credit_amount=1150),
    ]
    asked = line_currency(monkeypatch, ("line-eur", "EUR", 100), ("line-kronor", "SEK", None))
    res = await client.get(URL, params={"account_number": "1932", "transaction_id": tx})
    body = res.json()
    assert res.status_code == 200
    assert [line["journal_entry_id"] for line in body["data"]] == ["je-eur", "je-kronor"]
    assert body["data"][0]["confidence"] == 0.95
    assert "confidence" not in body["data"][1]
    assert asked == [["je-kronor", "je-eur"]]

  async def test_offers_no_verifikat_that_a_link_may_not_name(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, candidates: Candidates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    install_fakes(monkeypatch)
    await cash_account(session, tenant, "1930")
    tx = await transaction(session, tenant, amount=-1150)
    candidates.answer = [
      gl_line(line_id="line-label", journal_entry_id="je-label", source_type="opening_balance"),
      gl_line(line_id="line-storno", journal_entry_id="je-storno", source_type="storno"),
      gl_line(line_id="line-hit", journal_entry_id="je-hit"),
    ]
    for params in ({"account_number": "1930", "transaction_id": tx}, {"account_number": "1930"}):
      res = await client.get(URL, params=params)
      assert res.status_code == 200
      assert [line["journal_entry_id"] for line in res.json()["data"]] == ["je-hit"]

  async def test_offers_a_verifikat_booked_in_kronor_only_to_a_usd_row_unscored_the_rows_own_movement_first(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, candidates: Candidates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """An own transfer booked from the SEK row onto the USD account's ledger: 47 250 kr is 5 000 USD at another rate,
    300 kr nearer in date is not."""
    install_fakes(monkeypatch)
    fake_if_stubbed(monkeypatch, fx_settlement, "fx_deviation_too_large", fx_deviation_too_large)
    await cash_account(session, tenant, "1982", currency="USD")
    tx = await transaction(session, tenant, amount=-5000, currency="USD", on=date(2026, 11, 12), amount_sek=-48000)
    candidates.answer = [
      gl_line(line_id="line-fee", journal_entry_id="je-fee", credit_amount=300, entry_date="2026-11-12"),
      gl_line(line_id="line-transfer", journal_entry_id="je-transfer", credit_amount=47250, entry_date="2026-11-10"),
    ]
    line_currency(monkeypatch, ("line-fee", "SEK", None), ("line-transfer", "SEK", None))
    res = await client.get(URL, params={"account_number": "1982", "transaction_id": tx})
    body = res.json()
    assert res.status_code == 200
    assert [line["journal_entry_id"] for line in body["data"]] == ["je-transfer", "je-fee"]
    assert all("confidence" not in line for line in body["data"])
    assert body["not_rankable_reason"] == "gl_lines_missing_currency_amount"

  async def test_lists_the_candidates_unscored_when_their_currency_cannot_be_read(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, candidates: Candidates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """The real read, failing in the database: 'je-1' is no uuid."""
    install_fakes(monkeypatch)
    fake_if_stubbed(monkeypatch, fx_settlement, "fx_deviation_too_large", fx_deviation_too_large)
    await cash_account(session, tenant, "1982", currency="USD")
    tx = await transaction(session, tenant, amount=-5000, currency="USD", on=date(2026, 11, 12), amount_sek=-48000)
    candidates.answer = [gl_line(credit_amount=47250, entry_date="2026-11-12")]
    res = await client.get(URL, params={"account_number": "1982", "transaction_id": tx})
    body = res.json()
    assert res.status_code == 200
    assert [line["journal_entry_id"] for line in body["data"]] == ["je-1"]
    assert "confidence" not in body["data"][0]
    assert body["not_rankable_reason"] == "gl_lines_missing_currency_amount"
