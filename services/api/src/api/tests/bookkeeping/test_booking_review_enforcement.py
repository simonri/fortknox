"""Port of src/lib/booking-review/__tests__/enforcement.test.ts: hard blocks at the doors (accounted#130 step 2), the
approval gate's matching and limit check, and the engine's reviewed commit, against real rows. The reviewed commit
itself, in the database, is tests/integrity/test_pg_booking_review_rules.py. With the cases of check.ts, which the TS left
to its callers' tests, and the rules' reads."""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import booking_review_rpc, booking_review_rules
from api.bookkeeping.actor_context import CommitActor
from api.bookkeeping.booking_review_check import is_person_review, match_booking_of_rows, unattended_settlement_may_match
from api.bookkeeping.booking_review_commit import booking_review_limit_error, commit_as_reviewed, is_booking_review_refusal, is_reviewed_commit
from api.bookkeeping.booking_review_operation_gate import booking_review_limit_covers, operation_booking_review
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.service import BookingReviewLimitError, BookingReviewRequiredError
from api.common.errors import extract_bookkeeping_details, get_structured_error
from api.models.user import User
from api.tests.bookkeeping.booking_review_rows import clear_rules, insert_bank_row, insert_rule
from api.tests.bookkeeping.conftest import answers
from api.tests.fixtures.pg import insert_company_member, insert_user
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LINES = [
  {"account_number": "6540", "debit_amount": 95.2, "credit_amount": 0},
  {"account_number": "2641", "debit_amount": 23.8, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 119},
]


def operation(tx_id: str, **overrides: Any) -> dict[str, Any]:
  return {
    "operation_type": "categorize_transaction",
    "params": {"transaction_id": tx_id, "category": "expense_software", "vat_treatment": "standard_25"},
    "preview_data": {"debit_account": "6540", "credit_account": "1930", "lines": LINES},
    **overrides,
  }


async def missing_table(*_args: Any, **_kwargs: Any) -> Any:
  orig = Exception("relation does not exist")
  orig.sqlstate = "42P01"  # type: ignore[attr-defined]
  raise ProgrammingError("SELECT", {}, orig)


@pytest_asyncio.fixture
async def spotify(session: AsyncSession, user: User, company: UUID) -> dict[str, Any]:
  return await insert_rule(session, company, user.id, counterparty_key="spotify")


class TestOperationBookingReview:
  async def test_names_the_rules_a_staged_booking_of_a_bank_row_matches_and_the_amount_a_limit_is_judged_on(
    self, session: AsyncSession, user: User, company: UUID, spotify: dict[str, Any]
  ) -> None:
    review = await operation_booking_review(session, company, operation(await insert_bank_row(session, company, user.id)))
    assert review is not None
    assert (review.matched, review.amount_sek) == ([spotify], 119)

  async def test_is_none_for_another_counterparty_another_operation_type_or_no_rules(
    self, session: AsyncSession, user: User, company: UUID, spotify: dict[str, Any]
  ) -> None:
    telia = operation(await insert_bank_row(session, company, user.id, "Telia"))
    matched = operation(await insert_bank_row(session, company, user.id))
    assert await operation_booking_review(session, company, telia) is None
    assert await operation_booking_review(session, company, {**matched, "operation_type": "create_customer"}) is None
    # Added in the port: a row that is not the company's, and one no uuid names.
    for tx_id in (str(uuid4()), "tx-1", None):
      assert await operation_booking_review(session, company, operation(tx_id)) is None  # type: ignore[arg-type]
    await clear_rules(session, company, user.id)
    assert await operation_booking_review(session, company, matched) is None

  async def test_judges_a_preview_without_lines_on_its_two_accounts_and_the_staged_vat_treatment(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_rule(session, company, user.id, accounts=["6540"], vat_treatment="standard_25")
    op = operation(await insert_bank_row(session, company, user.id), preview_data={"debit_account": "6540", "credit_account": "1930"})
    review = await operation_booking_review(session, company, op)
    assert review is not None and len(review.matched) == 1
    reduced = {**op, "params": {**op["params"], "vat_treatment": "reduced_12"}}
    assert await operation_booking_review(session, company, reduced) is None

  async def test_judges_a_staged_utlagg_on_its_seller_lines_and_gross(self, session: AsyncSession, user: User, company: UUID, spotify: dict[str, Any]) -> None:
    item_id = (
      await session.execute(
        text("""
          INSERT INTO invoice_inbox_items (company_id, user_id, status, source, extracted_data)
          VALUES (:c, :u, 'received', 'upload', '{"supplier": {"name": "Spotify AB"}}') RETURNING id
        """),
        {"c": company, "u": user.id},
      )
    ).scalar_one()
    preview = {"amount_sek": 119, "inbox_item_id": str(item_id), "verifikat": {"lines": LINES}}
    claim = {"operation_type": "create_expense_claim", "params": {}, "preview_data": preview}
    review = await operation_booking_review(session, company, claim)
    assert review is not None
    assert (review.matched, review.amount_sek) == ([spotify], 119)
    # Added in the port: without the reading there is no seller, and without lines nothing to judge.
    assert await operation_booking_review(session, company, {**claim, "preview_data": {**preview, "inbox_item_id": None}}) is None
    assert await operation_booking_review(session, company, {**claim, "preview_data": {**preview, "verifikat": {}}}) is None

  async def test_reads_no_rules_table_that_is_not_there_yet_as_no_rules(
    self, session: AsyncSession, user: User, company: UUID, spotify: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(booking_review_rules, "active_booking_review_rules", missing_table)
    assert await operation_booking_review(session, company, operation(await insert_bank_row(session, company, user.id))) is None


async def set_limit(session: AsyncSession, company: UUID, user_id: UUID, max_amount: int | None) -> None:
  await session.execute(
    text("""
      INSERT INTO company_attest_limits (company_id, user_id, scope, max_amount_sek, updated_by) VALUES (:c, :u, 'booking_review', :m, :u)
      ON CONFLICT (company_id, user_id, scope) DO UPDATE SET max_amount_sek = EXCLUDED.max_amount_sek
    """),
    {"c": company, "u": user_id, "m": max_amount},
  )


class TestBookingReviewLimitCovers:
  async def test_covers_when_the_company_set_no_booking_review_limits(self, session: AsyncSession, user: User, company: UUID) -> None:
    cover = await booking_review_limit_covers(session, company, user.id, Decimal(5000))
    assert (cover.covered, cover.limit_sek) == (True, None)

  async def test_refuses_a_person_without_a_limit_when_the_company_set_some_and_one_whose_limit_is_below_the_amount(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    async def cover(amount: int) -> tuple[bool, Decimal | None]:
      answer = await booking_review_limit_covers(session, company, user.id, Decimal(amount))
      return answer.covered, answer.limit_sek

    colleague = await insert_user(session)
    await insert_company_member(session, company, colleague, "admin")
    await set_limit(session, company, colleague, None)
    assert await cover(5000) == (False, None)
    await set_limit(session, company, user.id, 1000)
    assert await cover(5000) == (False, 1000)
    assert await cover(1000) == (True, 1000)
    await set_limit(session, company, user.id, None)
    assert await cover(5000) == (True, None)


class TestTheEnginesReviewedCommit:
  BASE: dict[str, Any] = {"company_id": "c-1", "entry_id": "je-1", "user_id": "u-1", "rubric_version": None}

  async def test_recognises_the_database_refusal_and_the_limit_refusal(self) -> None:
    assert is_booking_review_refusal(RpcError("BOOKING_REVIEW_REQUIRED: a booking review rule matches"))
    assert not is_booking_review_refusal(RpcError("Draft journal entry not found"))
    assert not is_booking_review_refusal(None)
    limit = booking_review_limit_error(RpcError("BOOKING_REVIEW_LIMIT: 1250 SEK, limit 1000", details='{"amount_sek": 1250, "limit_sek": 1000}'))
    assert isinstance(limit, BookingReviewLimitError)
    assert (limit.amountSek, limit.limitSek) == (1250, 1000)
    assert booking_review_limit_error(RpcError("other")) is None

  async def test_is_a_persons_review_only_for_a_person_one_at_a_time_who_saw_the_review(self) -> None:
    assert is_reviewed_commit(CommitActor(type="user"), "user_accept")
    assert not is_reviewed_commit(CommitActor(type="user", without_review=True), "user_accept")
    assert not is_reviewed_commit(CommitActor(type="user"), "bulk_accept")
    assert not is_reviewed_commit(CommitActor(type="api_key"), "api_key")
    assert not is_reviewed_commit(CommitActor(type="cron"), None)
    assert not is_reviewed_commit(None, None)

  async def test_refuses_a_key_an_agent_and_a_one_click_and_calls_nothing(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = answers(monkeypatch, booking_review_rpc, "commit_reviewed_journal_entry", {"voucher_number": 7})
    for actor in (CommitActor(type="api_key"), CommitActor(type="agent_chat"), CommitActor(type="user", without_review=True)):
      with pytest.raises(BookingReviewRequiredError):
        await commit_as_reviewed(session, **self.BASE, actor=actor, commit_method="user_accept")
    assert calls == []

  async def test_commits_a_persons_review_through_the_rpc_naming_the_reviewer(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = answers(monkeypatch, booking_review_rpc, "commit_reviewed_journal_entry", {"voucher_number": 7})
    assert await commit_as_reviewed(session, **self.BASE, actor=CommitActor(type="user", label="a@b.se"), commit_method="user_accept") is None
    assert calls == [("c-1", "je-1", "u-1", None, "a@b.se")]

  async def test_raises_the_limit_refusal_as_booking_review_limit_with_its_numbers(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = RpcError("BOOKING_REVIEW_LIMIT: 1250 SEK, limit 1000", "42501", details='{"amount_sek": 1250, "limit_sek": 1000}')
    answers(monkeypatch, booking_review_rpc, "commit_reviewed_journal_entry", refusal)
    with pytest.raises(BookingReviewLimitError) as raised:
      await commit_as_reviewed(session, **self.BASE, actor=CommitActor(type="user"), commit_method="user_accept")
    assert get_structured_error(raised.value).code == "BOOKING_REVIEW_LIMIT"
    assert extract_bookkeeping_details(raised.value) == {"code": "BOOKING_REVIEW_LIMIT", "details": {"amount_sek": 1250, "limit_sek": 1000}}


class TestTheDoorsQuestion:
  """check.ts: no test of its own in the TS."""

  ROW = {"merchant_name": "Spotify AB", "description": "KORTKÖP", "amount": -119, "amount_sek": None}

  async def test_names_the_rules_a_booking_of_rows_matches(self, session: AsyncSession, company: UUID, spotify: dict[str, Any]) -> None:
    telia = {**self.ROW, "merchant_name": "Telia"}
    assert await match_booking_of_rows(session, company, [telia, self.ROW], LINES) == [spotify]
    assert await match_booking_of_rows(session, company, [telia], LINES) == []
    assert await match_booking_of_rows(session, company, [self.ROW], LINES, rules=[]) == []

  async def test_a_persons_review_is_a_user_who_saw_it(self) -> None:
    assert is_person_review(CommitActor(type="user"))
    assert not is_person_review(CommitActor(type="user", without_review=True))
    assert not is_person_review(CommitActor(type="api_key"))
    assert not is_person_review(None)

  async def test_an_unattended_settlement_asks_only_when_it_books_the_purchase_itself(self, session: AsyncSession, user: User, company: UUID) -> None:
    row = {"merchant_name": "BG 123-4567", "description": "Betalning", "amount": -1150, "amount_sek": None}
    invoice = {
      "registration_journal_entry_id": None,
      "total": Decimal(100),
      "total_sek": None,
      "exchange_rate": Decimal("11.5"),
      "supplier": {"name": "Spotify AB"},
      "items": [{"account_number": "6540", "accrual_balance_account": "1710"}, {"account_number": None}],
    }

    async def asks(**criteria: Any) -> bool:
      await clear_rules(session, company, user.id)
      await insert_rule(session, company, user.id, **criteria)
      return await unattended_settlement_may_match(session, company, invoice, row)

    assert not await unattended_settlement_may_match(session, company, invoice, row)
    assert await asks(counterparty_key="spotify", amount_from_sek=1150)
    assert not await asks(counterparty_key="spotify", amount_from_sek=1151)
    assert await asks(accounts=["1710"])
    assert not await asks(accounts=["5410"])
    # Its VAT is unknown, so any VAT criterion counts as met.
    assert await asks(vat_treatment="reduced_6")
    # Registered already: the purchase was judged then.
    assert not await unattended_settlement_may_match(session, company, {**invoice, "registration_journal_entry_id": str(uuid4())}, row)
