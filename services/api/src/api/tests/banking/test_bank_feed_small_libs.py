"""Ports of the small bank feed and Enable Banking library tests of banking.api.10:

  src/lib/bank-feed/__tests__/bank-coverage.test.ts                              (9)
  src/lib/bank-feed/__tests__/bank-match.test.ts                                 (4)
  src/extensions/general/enable-banking/lib/__tests__/open-payments-sibling.test.ts  (7)
  src/extensions/general/enable-banking/lib/__tests__/psu-headers.test.ts        (4)

and of accountDedupScope, which has no test of its own. The sibling reads run against real rows."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.open_banking.open_payments_sibling import find_open_payments_sibling, open_payments_sibling_message
from api.open_banking.psu_headers import is_psu_header_refusal, psu_headers_of
from api.tests.tenancy.conftest import make_company
from api.transactions.bank_feed_account_scope import account_dedup_scope
from api.transactions.bank_feed_coverage import bank_covered_by_open_payments, bank_reached, enable_banking_offers, enable_banking_way_on
from api.transactions.bank_feed_match import match_bank_by_name
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

UNREACHED = ("Wise", "PayPal", "Bank Norwegian", "Nordea First Card", "Juni", "Wamo", "Pleo")


class TestBankCoveredByOpenPayments:
  def test_holds_back_only_the_banks_missing_from_the_open_payments_list_in_every_country(self) -> None:
    assert [name for name in UNREACHED if bank_covered_by_open_payments(name)] == []

  def test_counts_svea_bank_as_reached(self) -> None:
    assert bank_covered_by_open_payments("Svea Bank") is True

  def test_reaches_the_banks_and_savings_banks_on_its_list(self) -> None:
    names = ("SEB", "Swedbank", "Nordea", "Handelsbanken", "Lunar", "Revolut", "Sparbanken i Karlshamn", "Skandia")
    assert [name for name in names if not bank_covered_by_open_payments(name)] == []


class TestEnableBankingOffers:
  def test_offers_every_bank_while_open_payments_is_closed_to_the_company(self) -> None:
    assert enable_banking_offers(False) is None

  def test_offers_only_the_banks_open_payments_does_not_reach_once_it_is_open(self) -> None:
    offered = enable_banking_offers(True)
    assert offered is not None
    # A Swedbank customer on Open Payments connects through Koppla bank, never the earlier provider's list.
    assert [n for n in ("Swedbank", "Handelsbanken", "Nordea", "SEB", "Danske Bank", "Svea Bank") if offered({"name": n})] == []
    # The banks its "not reached" line sends to this list stay in it.
    assert [n for n in UNREACHED if not offered({"name": n})] == []


def test_bank_reached_takes_the_servers_answer_for_the_company_when_the_list_carried_one_else_the_coverage_list() -> None:
  # A pilot company may go on with a bank the list holds back.
  assert bank_reached("Wise", True) is True
  assert bank_reached("Wise") is False
  assert bank_reached("Wise", None) is False
  assert bank_reached("Swedbank", False) is False
  assert bank_reached("Swedbank") is True


@pytest.mark.parametrize(
  ("bank", "applies", "way"),
  [
    # The switch where the campaign applies and the new provider reaches the bank.
    ("Swedbank", True, "switch"),
    ("Svea Bank", True, "switch"),
    # The bank file import where it does not reach the bank, or the campaign does not apply, whatever the bank.
    ("Wise", True, "import"),
    ("Nordea First Card", True, "import"),
    ("Swedbank", False, "import"),
    ("Wise", False, "import"),
  ],
)
def test_the_way_on_from_an_enable_banking_connection(bank: str, applies: bool, way: str) -> None:
  assert enable_banking_way_on(bank, applies) == way


BANKS = [
  {"bic": "SWEDSESS", "name": "Swedbank"},
  {"bic": "ESSESESS", "name": "SEB"},
  {"bic": "NDEASESS", "name": "Nordea"},
  {"bic": "ELLFSESS", "name": "Länsförsäkringar"},
]


def bic(name: str | None, banks: Any = BANKS) -> str | None:
  match = match_bank_by_name(name, banks)
  return match["bic"] if match else None


class TestMatchBankByName:
  def test_matches_the_exact_name_case_and_surrounding_space_aside(self) -> None:
    assert (bic("swedbank"), bic("  SEB ")) == ("SWEDSESS", "ESSESESS")

  def test_falls_back_to_containment_either_way(self) -> None:
    assert (bic("Länsförsäkringar Bank"), bic("Nordea Bank Abp"), bic("Swed")) == ("ELLFSESS", "NDEASESS", "SWEDSESS")

  def test_prefers_the_exact_name_over_a_containing_one(self) -> None:
    assert bic("Svea", [{"bic": "A", "name": "Svea Bank"}, {"bic": "B", "name": "Svea"}]) == "B"

  def test_answers_none_for_an_unknown_bank_an_empty_name_or_no_list(self) -> None:
    assert [bic("Wise"), bic(""), bic(None), bic("SEB", None), bic("SEB", [])] == [None] * 5


async def add_connection(session: AsyncSession, company: UUID, user: User, bank_name: str, *, status: str = "active", aggregator: str = "open_payments") -> str:
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO bank_connections (id, company_id, user_id, bank_name, bic, status, session_id, aggregator, provider)
      VALUES (:id, :c, :u, :bank, CASE WHEN :agg = 'open_payments' THEN 'ELLFSESS' END, :s, :sid, :agg, :agg)
    """),
    {"id": row_id, "c": company, "u": user.id, "bank": bank_name, "s": status, "sid": str(row_id), "agg": aggregator},
  )
  return str(row_id)


@pytest.mark.asyncio
class TestFindOpenPaymentsSibling:
  async def test_finds_the_open_payments_connection_to_the_bank_enable_banking_names_differently(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    row_id = await add_connection(session, company, user, "Länsförsäkringar")
    assert await find_open_payments_sibling(session, str(company), "Länsförsäkringar Bank") == {"id": row_id, "bank_name": "Länsförsäkringar"}

  @pytest.mark.parametrize("status", ["active", "pending_selection", "expired", "error"])
  async def test_reads_only_this_companys_open_payments_rows_in_a_live_state_a_failed_sync_included(
    self, session: AsyncSession, company: UUID, user: User, status: str
  ) -> None:
    other = await make_company(session, user)
    await add_connection(session, other, user, "Swedbank")
    await add_connection(session, company, user, "Swedbank", aggregator="enable_banking")
    await add_connection(session, company, user, "Swedbank", status="revoked")
    assert await find_open_payments_sibling(session, str(company), "Swedbank") is None
    row_id = await add_connection(session, company, user, "Swedbank", status=status)
    assert await find_open_payments_sibling(session, str(company), "Swedbank") == {"id": row_id, "bank_name": "Swedbank"}

  async def test_is_none_for_another_bank(self, session: AsyncSession, company: UUID, user: User) -> None:
    await add_connection(session, company, user, "Länsförsäkringar")
    assert await find_open_payments_sibling(session, str(company), "Handelsbanken") is None

  async def test_never_counts_a_bank_open_payments_does_not_reach(self, session: AsyncSession, company: UUID, user: User) -> None:
    await add_connection(session, company, user, "Nordea")
    assert await find_open_payments_sibling(session, str(company), "Nordea First Card") is None

  async def test_skips_a_row_without_a_bank_name(self, session: AsyncSession, company: UUID, user: User) -> None:
    """bank_name is NOT NULL here as there: an empty one is what a row without a name can be."""
    await add_connection(session, company, user, "")
    assert await find_open_payments_sibling(session, str(company), "SEB") is None

  async def test_raises_a_read_error_rather_than_letting_the_login_start(self, session: AsyncSession) -> None:
    with pytest.raises(DBAPIError):
      await find_open_payments_sibling(session, "not-a-uuid", "SEB")


def test_the_sibling_message_names_the_bank_and_the_way_out() -> None:
  message = open_payments_sibling_message({"id": "op-1", "bank_name": "Länsförsäkringar"})
  assert "Länsförsäkringar" in message
  assert "Koppla bort" in message


class TestPsuHeaders:
  def test_names_the_person_by_ip_address_and_user_agent(self) -> None:
    headers = {"Psu-Ip-Address": "203.0.113.7", "Psu-User-Agent": "Mozilla/5.0"}
    assert psu_headers_of({"ipAddress": " 203.0.113.7 ", "userAgent": "Mozilla/5.0"}) == headers

  def test_sends_nothing_unless_both_are_known(self) -> None:
    for person in (
      {"ipAddress": "203.0.113.7", "userAgent": None},
      {"ipAddress": None, "userAgent": "Mozilla/5.0"},
      {"ipAddress": " ", "userAgent": "M"},
      None,
    ):
      assert psu_headers_of(person) is None

  def test_reads_both_psu_header_refusals(self) -> None:
    assert is_psu_header_refusal('{"code":422,"message":"PSU header psuIpAddress is not provided","error":"PSU_HEADER_NOT_PROVIDED"}')
    assert is_psu_header_refusal('{"code":422,"error":"PSU_HEADER_INVALID"}')

  def test_leaves_every_other_refusal_to_its_own_handling(self) -> None:
    assert not is_psu_header_refusal('{"code":429,"error":"ASPSP_RATE_LIMIT_EXCEEDED"}')
    assert not is_psu_header_refusal('{"code":400,"error":"ASPSP_ERROR"}')


def test_an_accounts_dedup_scope_is_the_pinned_one_else_the_iban_else_the_provider_uid() -> None:
  assert account_dedup_scope({"dedup_scope": "first", "iban": "SE45 5000", "uid": "u"}) == "first"
  assert account_dedup_scope({"dedup_scope": None, "iban": "se45 5000", "uid": "u"}) == "SE455000"
  assert account_dedup_scope({"iban": " ", "uid": "u"}) == "u"
