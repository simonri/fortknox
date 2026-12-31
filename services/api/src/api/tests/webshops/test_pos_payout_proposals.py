"""Port of src/lib/pos-sales/__tests__/payout-proposals.test.ts (12): the till's payouts as bank-row proposals. The connections and
days are real rows; the bank side's rows are a double, except in the last case, which runs the bank side for real."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.accounts.account_override import apply_account_override
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.proposal import categorize_args_for, categorize_body_for, why_key_for, why_text_sv
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.common.composition.clearing_proposals import CLEARING_PROPOSERS
from api.models.user import User
from api.tests.banking.conftest import insert_transaction
from api.tests.ledger.conftest import insert_account
from api.tests.webshops.pos_day_model import pos_day, tender
from api.tests.webshops.pos_rows import insert_pos_connection, insert_pos_day
from api.transactions.clearing_proposals import propose_clearings
from api.transactions.direct_booking import books_without_review
from api.webshop_orders.pos_payout_proposals import POS_PAYOUT_PROPOSER, names_counterparty, receipt_paid_on, says_swish
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def bank_row(id_: str, on: str, amount: Any, words: str = "", **over: Any) -> dict[str, Any]:
  return {"id": id_, "date": on, "amount": amount, "currency": "SEK", "text": words, "merchant_name": None, "transaction_method": None, **over}


SWISH_ROW = bank_row("tx-swish", "2026-10-06", 145.5, "+46700000000 1834 swish +")
PAYOUT = bank_row("tx-card", "2026-10-07", 9_910, "REF2610070AB1CD")


def swish_sale(number: str, paid_at: str, gross: float, tips: float = 0, method: str = "Swish") -> dict[str, Any]:
  return {"number": number, "kind": "sale", "paidAt": paid_at, "method": method, "gross": gross, "tips": tips}


SWISH_DAY = pos_day(
  businessDate="2026-10-06",
  tenders=[tender("swish", 145.5, method="Swish"), tender("card", 10_000, method="Kort")],
  receipts=[swish_sale("1834", "2026-10-06T12:14:00+02:00", 140, 5.5), swish_sale("1835", "2026-10-06T12:20:00+02:00", 10_000, method="Kort")],
)


class Bank:
  """The bank side's rows."""

  def __init__(self, open_: list[dict[str, Any]], cleared: list[dict[str, Any]]) -> None:
    self.open_rows, self.cleared_rows = open_, cleared
    self.asked_open: list[tuple[Any, ...]] = []
    self.asked_cleared: list[tuple[Any, ...]] = []

  async def open(self, *args: Any) -> list[dict[str, Any]]:
    self.asked_open.append(args)
    return self.open_rows

  async def cleared(self, *args: Any) -> list[dict[str, Any]]:
    self.asked_cleared.append(args)
    return self.cleared_rows


class Reads:
  """The session, counting its statements."""

  def __init__(self, session: AsyncSession) -> None:
    self._session = session
    self.statements: list[str] = []

  async def execute(self, statement: Any, *args: Any) -> Any:
    self.statements.append(str(statement))
    return await self._session.execute(statement, *args)


async def connected(session: AsyncSession, company: UUID, *days: dict[str, Any], tender_accounts: dict[str, str] | None = None) -> None:
  connection = await insert_pos_connection(session, company, settings={"tender_accounts": tender_accounts} if tender_accounts else {})
  for day in days or (SWISH_DAY,):
    await insert_pos_day(session, company, connection, day)


async def propose(session: Any, company: UUID, row: dict[str, Any], cleared: list[dict[str, Any]] | None = None) -> tuple[dict[str, Any], Bank]:
  bank = Bank([row], cleared or [])
  return await POS_PAYOUT_PROPOSER.propose(session, company, [row], bank), bank


@pytest.mark.asyncio
class TestPosPayoutProposer:
  async def test_reads_one_table_and_nothing_else_for_a_company_without_an_active_till(self, session: AsyncSession, company: UUID) -> None:
    await insert_pos_connection(session, company, status="disconnected")
    reads = Reads(session)
    out, bank = await propose(reads, company, SWISH_ROW)
    assert (out, bank.asked_open, bank.asked_cleared) == ({}, [], [])
    assert ["pos_connections" in s for s in reads.statements] == [True]

  async def test_proposes_the_swish_row_against_1686_as_a_review_with_the_receipt_as_the_reason(self, session: AsyncSession, company: UUID) -> None:
    await connected(session, company)
    out, _ = await propose(session, company, SWISH_ROW)
    p = out["tx-swish"]
    assert (p["template_id"], p["source"], p["debit_account"], p["credit_account"]) == ("clearing:pos:swish", "clearing", "1930", "1686")
    assert p["booking"] == {"kind": "account", "account": "1686", "vat_treatment": "exempt", "category": "income_other"}
    assert (p["requires_review"], p["confidence"], p["name_sv"], p["name_en"]) == (True, 0.9, "Swish från kassan", "Swish from the till")
    assert p["clearing"] == {
      "channel": "pos",
      "kind": "swish",
      "fit": "receipt",
      "account": "1686",
      "business_dates": ["2026-10-06"],
      "receipt_number": "1834",
      "expected_amount": 145.5,
    }
    assert books_without_review(p) is False
    assert why_key_for(p) == {"key": "rec_why_clearing_receipt", "values": {"receipt": "1834", "date": "2026-10-06", "account": "1686"}}
    assert "två gånger" in why_text_sv(p)
    assert "kvitto 1834" in p["description_sv"]
    assert categorize_args_for(p) == {
      "category": "income_other",
      "account_override": "1686",
      "vat_treatment": "exempt",
      "proposal_id": "clearing:pos:swish",
    }

  async def test_books_as_the_categorize_path_builds_it_bank_against_1686_with_no_moms_and_no_revenue(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await connected(session, company)
    await insert_account(session, company, user.id, "1686")
    out, _ = await propose(session, company, SWISH_ROW)
    body = categorize_body_for(out["tx-swish"])
    tx = {"id": "tx-swish", "company_id": str(company), "date": "2026-10-06", "amount": Decimal("145.5"), "currency": "SEK", "description": SWISH_ROW["text"]}
    mapping: Any = build_mapping_result_from_category(body["category"], tx, True, "aktiebolag", body["vat_treatment"])
    mapping = await apply_account_override(session, company, body["account_override"], tx["amount"], mapping, True)
    lines = [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in build_transaction_entry_lines(tx, mapping)]
    assert lines == [("1930", Decimal("145.5"), 0), ("1686", 0, Decimal("145.5"))]

  async def test_proposes_a_card_payout_without_a_name_against_the_card_account(self, session: AsyncSession, company: UUID) -> None:
    await connected(session, company)
    out, _ = await propose(session, company, PAYOUT)
    p = out["tx-card"]
    assert (p["template_id"], p["credit_account"], p["confidence"]) == ("clearing:pos:card", "1686", 0.7)
    assert p["clearing"] == {"channel": "pos", "kind": "card", "fit": "days", "account": "1686", "business_dates": ["2026-10-06"], "expected_amount": 10_000}

  async def test_offers_nothing_for_a_payout_sized_row_that_names_a_counterparty(self, session: AsyncSession, company: UUID) -> None:
    await connected(session, company)
    out, _ = await propose(session, company, {**PAYOUT, "text": "Exempelföretaget AB catering"})
    assert out == {}

  async def test_lets_a_row_already_booked_against_1686_keep_its_receipt(self, session: AsyncSession, company: UUID) -> None:
    await connected(session, company)
    out, bank = await propose(session, company, SWISH_ROW, [{**SWISH_ROW, "id": "tx-booked"}])
    assert out == {}
    assert bank.asked_cleared == [(["1686"], "2026-09-15", "2026-10-11")]

  async def test_reads_the_receipts_of_the_booked_rows_after_the_asked_one_so_they_never_take_its_receipt(self, session: AsyncSession, company: UUID) -> None:
    later = pos_day(
      businessDate="2026-10-08", tenders=[tender("swish", 145.5, method="Swish")], receipts=[swish_sale("1900", "2026-10-08T11:02:00+02:00", 145.5)]
    )
    await connected(session, company, SWISH_DAY, later)
    booked = bank_row("tx-booked-later", "2026-10-08", 145.5, "+46700000001 1900 swish +")
    out, _ = await propose(session, company, SWISH_ROW, [booked])
    assert out["tx-swish"]["clearing"]["receipt_number"] == "1834"

  async def test_proposes_nothing_for_a_kind_whose_tender_account_is_a_cash_ledger(self, session: AsyncSession, company: UUID) -> None:
    await connected(session, company, tender_accounts={"swish": "1930"})
    assert (await propose(session, company, SWISH_ROW))[0] == {}

  async def test_proposes_nothing_for_a_row_in_another_currency(self, session: AsyncSession, company: UUID) -> None:
    await connected(session, company)
    assert (await propose(session, company, {**SWISH_ROW, "currency": "EUR"}))[0] == {}

  async def test_uses_the_connections_own_tender_account(self, session: AsyncSession, company: UUID) -> None:
    await connected(session, company, tender_accounts={"card": "1580"})
    out, _ = await propose(session, company, PAYOUT)
    assert out["tx-card"]["booking"]["account"] == "1580"

  async def test_rows_more_than_a_month_apart_are_matched_in_windows_of_their_own(self, session: AsyncSession, company: UUID) -> None:
    december = pos_day(businessDate="2026-12-01", tenders=[tender("card", 5_000)])
    await connected(session, company, SWISH_DAY, december)
    asked = [bank_row("tx-december", "2026-12-02", 4_955, "REF2612020AB1CD"), PAYOUT]
    bank = Bank([], [])
    out = await POS_PAYOUT_PROPOSER.propose(session, company, asked, bank)
    assert {id_: p["clearing"]["business_dates"] for id_, p in out.items()} == {"tx-card": ["2026-10-06"], "tx-december": ["2026-12-01"]}
    assert bank.asked_open == [("2026-09-16", "2026-10-12"), ("2026-11-11", "2026-12-07")]

  async def test_the_bank_rows_own_proposals_carry_it(self, session: AsyncSession, company: UUID, user: User) -> None:
    await connected(session, company)
    tx_id = await insert_transaction(session, company, user.id, amount=Decimal("145.5"), date=date(2026, 10, 6), description=SWISH_ROW["text"])
    [tx] = (await session.execute(text("SELECT * FROM transactions WHERE id = :id"), {"id": tx_id})).mappings().all()
    out = await propose_clearings(session, company, [tx], CLEARING_PROPOSERS)
    assert out[str(tx_id)]["template_id"] == "clearing:pos:swish"


class TestTheRowShape:
  def test_tells_a_name_from_a_reference(self) -> None:
    said = {words: names_counterparty({"text": words, "merchant_name": None}) for words in ("SWED2610020YC3IQ", "Insättning 4455-1234", SWISH_ROW["text"])}
    assert not any(said.values()), said
    assert names_counterparty({"text": "Kalle Exempelsson", "merchant_name": None})
    assert names_counterparty({"text": "REF123", "merchant_name": "Café Exempel"})

  def test_reads_swish_off_the_rail_or_the_word(self) -> None:
    assert says_swish({"text": SWISH_ROW["text"], "transaction_method": "transfer"})
    assert says_swish({"text": "REF123", "transaction_method": "swish"})
    assert not says_swish({"text": "REF123", "transaction_method": "transfer"})

  @pytest.mark.parametrize(
    ("paid_at", "paid_on"),
    [
      ("2026-10-06T23:30:00Z", "2026-10-07"),
      ("2026-10-07T00:40:00", "2026-10-07"),
      (None, "2026-10-06"),
      ("2026-11-30T12:00:00", "2026-10-06"),
    ],
  )
  def test_dates_a_receipt_in_swedish_time_local_time_as_given_the_business_day_when_missing_or_far_off(self, paid_at: str | None, paid_on: str) -> None:
    assert receipt_paid_on(paid_at, "2026-10-06") == paid_on
