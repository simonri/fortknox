"""Port of src/lib/transactions/__tests__/booking-precedent.test.ts (25).

The company's own earlier booking of a counterparty as a proposal: which rows look for one, the one read that fetches them,
what an earlier booking says, and the proposal built from them. The RPC the TS mocked is booking_precedents, faked here the
same way; its own answer is tests/integrity/test_pg_booking_precedents.py. What the log records waits for agent.api.26.
"""

from collections.abc import Sequence
from datetime import date
from itertools import count
from typing import Any
from uuid import uuid4

import pytest
from api.agent.suggestion_log.classify import offered_suggestions
from api.bookkeeping.proposal import categorize_body_for, why_key_for, why_text_sv
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.port_manifest import behind_pin
from api.transactions import booking_precedent
from api.transactions.booking_precedent import (
  PRECEDENT_BOOKINGS_READ,
  PRECEDENT_WINDOW_DAYS,
  BookedAs,
  booked_as,
  load_booking_precedents,
  precedent_proposal,
  precedent_text,
)
from api.transactions.direct_booking import DIRECT_BOOKING_ON, review_reason
from sqlalchemy.ext.asyncio import AsyncSession

type Line = tuple[str, float, float]
type Booking = dict[str, Any]

PROPOSAL = behind_pin("files", "src/lib/bookkeeping/proposal.ts", "the why of an earlier booking, and the proposal a booking names")

COMPANY = uuid4()
_seq = count(1)


def booking(*lines: Line, **over: Any) -> Booking:
  n = next(_seq)
  return {
    "transaction_id": f"earlier-{n}",
    "date": "2026-06-01",
    "amount": -500,
    "journal_entry_id": f"entry-{n}",
    "settlement_ledger": None,
    "lines": [{"account": account, "debit": debit, "credit": credit} for account, debit, credit in lines],
    **over,
  }


BANK: Line = ("1930", 0, 500)
BANK_IN: Line = ("1930", 500, 0)
SPLIT: Sequence[Line] = (("5420", 300, 0), ("6110", 200, 0), BANK)
SALE: Sequence[Line] = (BANK_IN, ("3001", 0, 400), ("2611", 0, 100))


def purchase25(account: str = "5420") -> Sequence[Line]:
  return (account, 400, 0), ("2641", 100, 0), BANK


def no_moms(account: str = "6570") -> Sequence[Line]:
  return (account, 500, 0), BANK


def named(name: str, **over: Any) -> dict[str, Any]:
  return make_transaction(**{"merchant_name": name, "description": name, "original_description": name, **over})


ROW = named("Nordverk AB", id="tx-open", amount=-500)
MONEY_IN = make_transaction(id="tx-in", amount=500)


def proposed(row: dict[str, Any], *bookings: Booking) -> dict[str, Any]:
  p = precedent_proposal(row, bookings, "aktiebolag")
  assert p is not None
  return p


class TestPrecedentText:
  def test_reads_the_merchant_name_else_the_original_description_else_the_description(self) -> None:
    assert precedent_text(make_transaction(merchant_name="Nordverk AB", original_description="X", description="Y")) == "Nordverk AB"
    assert precedent_text(make_transaction(merchant_name=None, original_description="Sydkraft", description="Y")) == "Sydkraft"
    assert precedent_text(make_transaction(merchant_name=None, original_description=None, description="Vattenverket")) == "Vattenverket"

  def test_has_none_for_a_text_that_names_no_one_a_key_under_two_characters_or_a_payment_to_skatteverket(self) -> None:
    assert precedent_text(named("INTERNET BET 4", merchant_name=None)) is None
    assert precedent_text(named("A")) is None
    assert precedent_text(named("Skatteverket", amount=-1000)) is None


class Rpc:
  """The booking_precedents RPC of the TS's mock."""

  def __init__(self, answer: dict[str, Any] | Exception) -> None:
    self.answer = answer
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, _session: Any, *args: Any) -> dict[str, Any]:
    self.calls.append(args)
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer


@pytest.fixture
def rpc(monkeypatch: pytest.MonkeyPatch) -> Rpc:
  fake = Rpc({"names": {}, "bookings": {}})
  monkeypatch.setattr(booking_precedent, "booking_precedents", fake)
  return fake


@pytest.mark.asyncio
class TestLoadBookingPrecedents:
  OTHER = named("Nordverk AB", id="tx-other", amount=-90)
  SECOND = named("Sydkraft", id="tx-second", amount=-90)
  NAMELESS = named("Överföring", id="tx-nameless", merchant_name=None)

  async def test_asks_once_for_all_rows_with_each_text_once_the_company_and_the_window(self, session: AsyncSession, rpc: Rpc) -> None:
    await load_booking_precedents(session, COMPANY, [ROW, self.OTHER, self.SECOND, self.NAMELESS], "2026-11-23")
    assert rpc.calls == [(COMPANY, ["Nordverk AB", "Sydkraft"], date(2025, 11, 23), PRECEDENT_BOOKINGS_READ)]
    assert PRECEDENT_WINDOW_DAYS == 365

  async def test_asks_nothing_when_no_row_has_a_text_to_look_for(self, session: AsyncSession, rpc: Rpc) -> None:
    assert await load_booking_precedents(session, COMPANY, [self.NAMELESS]) == {}
    assert rpc.calls == []

  async def test_hands_each_row_the_bookings_of_its_key_never_the_row_itself(self, session: AsyncSession, rpc: Rpc) -> None:
    own, earlier = booking(*no_moms(), transaction_id="tx-open"), booking(*no_moms())
    rpc.answer = {"names": {"Nordverk AB": "nordverk", "Sydkraft": "sydkraft"}, "bookings": {"nordverk": [own, earlier]}}
    out = await load_booking_precedents(session, COMPANY, [ROW, self.OTHER, self.SECOND])
    # Another open row of the same counterparty may take the booked one as its precedent.
    assert out == {"tx-open": [earlier], "tx-other": [own, earlier]}

  async def test_a_row_whose_only_booking_in_the_window_is_itself_has_none(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.answer = {"names": {"Nordverk AB": "nordverk"}, "bookings": {"nordverk": [booking(*no_moms(), transaction_id="tx-open")]}}
    assert await load_booking_precedents(session, COMPANY, [ROW]) == {}

  async def test_fails_loud_on_a_failed_read_the_caller_decides_what_the_list_does_without_it(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.answer = RuntimeError("timeout")
    with pytest.raises(RuntimeError, match="timeout"):
      await load_booking_precedents(session, COMPANY, [ROW])


class TestBookedAs:
  def test_reads_the_one_business_account_and_no_moms_from_a_verifikat_without_a_moms_line(self) -> None:
    assert booked_as(booking(*no_moms("6570"))) == BookedAs("6570", "exempt", None)
    # A balance account that is no receivable or payable is a single account like any other.
    assert booked_as(booking(*no_moms("2893"))) == BookedAs("2893", "exempt", None)

  def test_passes_over_a_verifikat_that_settles_an_invoice_whatever_stands_beside_the_debt(self) -> None:
    # A supplier invoice paid from the bank.
    assert booked_as(booking(*no_moms("2440"))) is None
    assert booked_as(booking(*no_moms("2441"))) is None
    # A customer invoice paid into the bank.
    assert booked_as(booking(BANK_IN, ("1510", 0, 500), amount=500)) is None
    # The payment with a bank fee beside it still clears the debt.
    assert booked_as(booking(("2440", 480, 0), ("6570", 20, 0), BANK)) is None

  def test_reads_the_rate_of_ingaende_moms_off_the_amounts(self) -> None:
    assert booked_as(booking(*purchase25())) == BookedAs("5420", "standard_25", "expense")
    assert booked_as(booking(("5800", 446.43, 0), ("2641", 53.57, 0), BANK)) == BookedAs("5800", "reduced_12", "expense")

  def test_reads_the_rate_of_utgaende_moms_off_its_account(self) -> None:
    assert booked_as(booking(*SALE, amount=500)) == BookedAs("3001", "standard_25", "income")

  def test_reads_reverse_charge_from_the_fiktiv_moms_pair_beside_a_single_cost_account(self) -> None:
    lines: Sequence[Line] = (("5420", 500, 0), ("2645", 125, 0), ("2614", 0, 125), BANK)
    assert booked_as(booking(*lines)) == BookedAs("5420", "reverse_charge", "expense")

  def test_leaves_the_rows_own_settlement_ledger_out_a_cards_as_a_bank_ledgers(self) -> None:
    on_card: Sequence[Line] = (("5420", 400, 0), ("2641", 100, 0), ("2899", 0, 500))
    assert booked_as(booking(*on_card, settlement_ledger="2899")) == BookedAs("5420", "standard_25", "expense")
    # Without it the card's ledger is a second account.
    assert booked_as(booking(*on_card)) is None

  def test_passes_over_a_verifikat_with_several_business_accounts_or_none(self) -> None:
    assert booked_as(booking(*SPLIT)) is None
    # A reverse-charge purchase booked with its basis pair carries three.
    assert booked_as(booking(("5420", 500, 0), ("2645", 125, 0), ("2614", 0, 125), ("4535", 500, 0), ("4598", 0, 500), BANK)) is None
    # A transfer between two bank ledgers carries none.
    assert booked_as(booking(("1940", 500, 0), BANK)) is None

  def test_passes_over_moms_it_cannot_state_as_one_treatment(self) -> None:
    # Ingående moms at no legal rate of the amount (about 10 %).
    assert booked_as(booking(("6071", 455, 0), ("2641", 45, 0), BANK)) is None
    # A moms account outside the booked rates.
    assert booked_as(booking(("5420", 400, 0), ("2650", 100, 0), BANK)) is None
    # Import moms beside a cost account: a replay would book another ruta.
    assert booked_as(booking(("4010", 500, 0), ("2645", 125, 0), ("2615", 0, 125), BANK)) is None


class TestPrecedentProposal:
  def test_proposes_the_most_recent_booking_as_one_account_against_the_bank_with_its_moms_and_the_count_that_agree(self) -> None:
    p = proposed(ROW, booking(*purchase25()), booking(*purchase25()), booking(*no_moms("6110")))
    expected = {
      "template_id": "precedent:5420",
      "source": "precedent",
      "booking": {"kind": "account", "account": "5420", "vat_treatment": "standard_25", "category": "expense_software"},
      "debit_account": "5420",
      "credit_account": "1930",
      "vat_treatment": "standard_25",
      "requires_review": True,
      "seen_count": 2,
      "description_sv": "Som förra gången: bokförd så 2 gånger tidigare",
    }
    assert {k: p[k] for k in expected} == expected

  @PROPOSAL
  def test_books_through_the_categorize_door_on_the_account_with_its_moms(self) -> None:
    p = proposed(ROW, booking(*purchase25()))
    assert categorize_body_for(p) == {
      "is_business": True,
      "category": "expense_software",
      "account_override": "5420",
      "vat_treatment": "standard_25",
      "proposal_id": "precedent:5420",
    }

  @PROPOSAL
  def test_its_why_is_the_count(self) -> None:
    p = proposed(ROW, booking(*purchase25()), booking(*purchase25()))
    assert why_key_for(p) == {"key": "rec_why_precedent", "values": {"count": 2}}
    assert "Som förra gången" in why_text_sv(p)

  def test_never_books_without_a_review_whatever_the_count(self) -> None:
    p = proposed(ROW, *(booking(*purchase25()) for _ in range(20)))
    assert p["seen_count"] == 20
    assert review_reason(p, DIRECT_BOOKING_ON) == "evidence"

  @pytest.mark.needs_stub("api.agent.suggestion_log.classify.offered_suggestions")
  def test_logs_the_count(self) -> None:
    (offered,) = offered_suggestions([proposed(ROW, *(booking(*purchase25()) for _ in range(20)))])["suggestions"]
    assert (offered["source"], offered["source_id"], offered["rank"], offered["evidence"]) == ("precedent", "precedent:5420", 0, {"seen_count": 20})
    legs = {"debit_account": "5420", "credit_account": "1930", "vat_treatment": "standard_25"}
    assert {k: offered["proposal"][k] for k in legs} == legs

  def test_passes_over_a_booking_with_several_business_accounts_for_the_next_most_recent_one(self) -> None:
    p = proposed(ROW, booking(*SPLIT), booking(*no_moms("6110")), booking(*purchase25()))
    assert (p["booking"]["account"], p["booking"]["vat_treatment"], p["seen_count"]) == ("6110", "exempt", 1)

  def test_passes_over_a_payment_that_settled_a_supplier_invoice_for_the_next_older_ordinary_booking(self) -> None:
    paid_invoice = booking(*no_moms("2440"))
    p = proposed(ROW, paid_invoice, booking(*purchase25()), booking(*no_moms("2440")))
    # The settlements are no bookings of the counterparty: they agree with nothing.
    assert (p["booking"]["account"], p["booking"]["vat_treatment"], p["seen_count"]) == ("5420", "standard_25", 1)
    assert precedent_proposal(ROW, [paid_invoice], "aktiebolag") is None

  def test_passes_over_a_payment_that_settled_a_customer_invoice_for_the_next_older_ordinary_booking(self) -> None:
    paid_invoice = booking(BANK_IN, ("1510", 0, 500), amount=500)
    p = proposed(MONEY_IN, paid_invoice, booking(*SALE, amount=500))
    assert (p["booking"]["account"], p["booking"]["vat_treatment"], p["seen_count"]) == ("3001", "standard_25", 1)
    assert precedent_proposal(MONEY_IN, [paid_invoice], "aktiebolag") is None

  def test_proposes_nothing_when_no_earlier_booking_says_one_account_or_there_is_none(self) -> None:
    assert precedent_proposal(ROW, [], "aktiebolag") is None
    assert precedent_proposal(ROW, [booking(*SPLIT)], "aktiebolag") is None

  def test_never_takes_the_row_itself_as_its_precedent(self) -> None:
    assert precedent_proposal(ROW, [booking(*purchase25(), transaction_id="tx-open")], "aktiebolag") is None

  def test_counts_only_bookings_where_the_money_moved_the_same_way_as_on_the_row(self) -> None:
    refund = booking(BANK_IN, ("5420", 0, 400), ("2641", 0, 100), amount=500)
    assert precedent_proposal(ROW, [refund], "aktiebolag") is None

    p = proposed(MONEY_IN, booking(*purchase25()), refund)
    # The earlier refund, booked back on the cost account with its moms: an expense category on money in.
    assert p["booking"] == {"kind": "account", "account": "5420", "vat_treatment": "standard_25", "category": "expense_software"}
    assert (p["debit_account"], p["credit_account"], p["seen_count"]) == ("1930", "5420", 1)

  def test_books_a_sale_as_a_sale_and_money_in_without_moms_under_an_income_category(self) -> None:
    sale = proposed(MONEY_IN, booking(*SALE, amount=500))["booking"]
    assert (sale["account"], sale["vat_treatment"]) == ("3001", "standard_25")
    assert sale["category"].startswith("income_")
    lent = proposed(MONEY_IN, booking(BANK_IN, ("2893", 0, 500), amount=500))["booking"]
    assert (lent["account"], lent["vat_treatment"], lent["category"]) == ("2893", "exempt", "income_other")

  def test_never_proposes_reverse_charge_on_money_in(self) -> None:
    odd = booking(BANK_IN, ("5420", 0, 500), ("2645", 0, 125), ("2614", 125, 0), amount=500)
    assert precedent_proposal(MONEY_IN, [odd], "aktiebolag") is None
