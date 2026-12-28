"""Port of src/lib/skatteverket/__tests__/skattekonto-account-service.test.ts. The TS mocked the chart, the balances and the engine; here
the choice is stored, the chart changed and the transfer drafted for real."""

from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
import structlog
from api.accounts.account_balance import account_balance_through
from api.accounts.ops import LedgerOperationContext, OperationOutcome
from api.skatteverket import skattekonto_account_service as service
from api.skatteverket.skattekonto_account_service import create_skattekonto_transfer_draft, get_skattekonto_account_state, set_skattekonto_account
from api.tests.fixtures.pg import scalar
from api.tests.skatteverket.skattekonto_books import Amount, SkattekontoBooks

pytestmark = pytest.mark.asyncio

DAY = "2026-10-14"


class Choice:
  """An enskild firma, unless it becomes something else, choosing its skattekonto's account."""

  def __init__(self, books: SkattekontoBooks) -> None:
    self.books = books
    self.ctx = LedgerOperationContext(books.session, books.seeded.company_id, structlog.get_logger("test"), books.seeded.user_id)

  async def carries(self, account: str, amount: Amount) -> None:
    """The balance on the account, debit positive, against the bank."""
    value = Decimal(amount)
    lines = [(account, value, 0), ("1930", 0, value)] if value > 0 else [("1930", -value, 0), (account, 0, -value)]
    await self.books.verifikat(*lines)

  async def stored(self) -> str | None:
    return await scalar(self.books.session, "SELECT skattekonto_account FROM company_settings WHERE company_id = :c", c=self.books.seeded.company_id)

  async def chart(self, account: str) -> dict[str, Any] | None:
    sql = "SELECT to_jsonb(a) FROM chart_of_accounts a WHERE company_id = :c AND account_number = :a"
    return await scalar(self.books.session, sql, c=self.books.seeded.company_id, a=account)

  async def draft(self, day: str = DAY) -> OperationOutcome:
    return await create_skattekonto_transfer_draft(self.ctx, entry_date=day)


@pytest_asyncio.fixture
async def choice(books: SkattekontoBooks) -> Choice:
  await books.become("enskild_firma")
  return Choice(books)


class TestGetSkattekontoAccountState:
  async def test_shows_an_enskild_firma_both_accounts_what_the_books_say_and_what_sits_on_each(self, choice: Choice) -> None:
    await choice.carries("2012", "1234.50")
    await choice.books.verifikat(("2012", 99, 0), ("1930", 0, 99), on="2026-10-15")
    outcome = await get_skattekonto_account_state(choice.ctx, as_of=DAY)
    assert outcome == OperationOutcome(
      ok=True,
      data={
        "entity_type": "enskild_firma",
        "account": "1630",
        "chosen": None,
        "choices": ["1630", "2012"],
        "books_suggest": "2012",
        "as_of": DAY,
        "balances": [{"account": "1630", "balance": 0}, {"account": "2012", "balance": 1234.5}],
      },
    )

  async def test_offers_an_aktiebolag_1630_only(self, choice: Choice) -> None:
    await choice.books.become("aktiebolag")
    assert (await get_skattekonto_account_state(choice.ctx)).data["choices"] == ["1630"]

  async def test_fails_rather_than_show_a_balance_it_could_not_read(self, choice: Choice, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreadable(session: Any, company_id: Any, account: str, day: str) -> Decimal | None:
      return None if account == "2012" else await account_balance_through(session, company_id, account, day)

    monkeypatch.setattr(service, "account_balance_through", unreadable)
    outcome = await get_skattekonto_account_state(choice.ctx)
    assert (outcome.ok, outcome.code, outcome.message_sv) == (False, "UNKNOWN_ERROR", "Kunde inte läsa saldot på konto 2012.")


class TestSetSkattekontoAccount:
  async def test_stores_2012_adds_it_to_the_chart_and_says_what_stays_on_1630(self, choice: Choice) -> None:
    await choice.carries("1630", 500)
    entries = await choice.books.entry_count()
    outcome = await set_skattekonto_account(choice.ctx, "2012")
    assert outcome.ok, outcome
    assert (outcome.data["previous_account"], outcome.data["left_on_previous"]) == ("1630", 500)
    assert (outcome.data["state"]["account"], outcome.data["state"]["chosen"]) == ("2012", "2012")
    assert await choice.stored() == "2012"
    added = await choice.chart("2012")
    assert added is not None
    assert {key: added[key] for key in ("account_name", "account_type", "normal_balance", "plan_type", "sru_code", "is_active")} == {
      "account_name": "Avräkning för skatter och avgifter (skattekonto)",
      "account_type": "equity",
      "normal_balance": "debit",
      "plan_type": "k1",
      "sru_code": "7301",
      "is_active": True,
    }
    assert await choice.books.entry_count() == entries

  async def test_refuses_2012_for_an_aktiebolag_with_the_accounts_it_allows(self, choice: Choice) -> None:
    await choice.books.become("aktiebolag")
    outcome = await set_skattekonto_account(choice.ctx, "2012")
    assert (outcome.ok, outcome.code) == (False, "SKATTEKONTO_ACCOUNT_NOT_ALLOWED")
    assert outcome.details == {"account": "2012", "allowed": ["1630"], "entity_type": "aktiebolag"}
    assert await choice.stored() is None

  async def test_refuses_any_other_account_before_reading_the_books(self, choice: Choice) -> None:
    async with choice.books.reads("company_settings") as reads:
      outcome = await set_skattekonto_account(choice.ctx, "1930")
    assert (outcome.ok, outcome.code) == (False, "SKATTEKONTO_ACCOUNT_NOT_ALLOWED")
    assert outcome.details == {"account": "1930", "allowed": ["1630", "2012"]}
    assert reads == []

  async def test_is_for_owners_and_admins_only(self, choice: Choice) -> None:
    await choice.books.doors.set_role("member")
    outcome = await set_skattekonto_account(choice.ctx, "2012")
    assert (outcome.ok, outcome.code) == (False, "FORBIDDEN")
    assert outcome.message_sv == "Bara företagets ägare eller en administratör kan ändra skattekontots konto."
    assert (await choice.stored(), await choice.chart("2012")) == (None, None)

  async def test_a_dry_run_writes_nothing(self, choice: Choice) -> None:
    outcome = await set_skattekonto_account(choice.ctx, "2012", dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview == {"account": "2012", "previous_account": "1630", "left_on_previous": None}
    assert (await choice.stored(), await choice.chart("2012")) == (None, None)


class TestCreateSkattekontoTransferDraft:
  @pytest.mark.parametrize(
    ("now", "old", "balance", "lines"),
    [
      pytest.param("2012", "1630", "1234.50", [("2012", Decimal("1234.50"), 0), ("1630", 0, Decimal("1234.50"))], id="a debit balance on 1630 to 2012"),
      pytest.param("1630", "2012", -800, [("2012", 800, 0), ("1630", 0, 800)], id="a credit balance the other way round"),
    ],
  )
  async def test_drafts_never_posts_one_verifikat_moving_what_is_left(
    self, choice: Choice, now: str, old: str, balance: Amount, lines: list[tuple[str, Any, Any]]
  ) -> None:
    await set_skattekonto_account(choice.ctx, "2012")
    await set_skattekonto_account(choice.ctx, "1630")
    await choice.books.settings(skattekonto_account=now)
    await choice.carries(old, balance)
    outcome = await choice.draft()
    assert (outcome.ok, outcome.created) == (True, True), outcome
    entry_id = outcome.data["journal_entry_id"]
    amount = abs(Decimal(balance))
    assert outcome.data == {"journal_entry_id": entry_id, "entry_date": DAY, "from_account": old, "to_account": now, "amount": amount}
    entry = await choice.books.entry(entry_id)
    assert (entry["status"], entry["voucher_number"], entry["source_type"], str(entry["entry_date"])) == ("draft", 0, "manual", DAY)
    assert entry["lines"] == lines

  async def test_refuses_when_nothing_is_left_on_the_old_account(self, choice: Choice) -> None:
    await choice.books.settings(skattekonto_account="2012")
    outcome = await choice.draft()
    assert (outcome.ok, outcome.code) == (False, "SKATTEKONTO_TRANSFER_NOTHING_TO_MOVE")
    assert outcome.details == {"from_account": "1630", "to_account": "2012", "entry_date": DAY}

  async def test_says_the_year_is_missing_when_no_open_period_covers_the_date(self, choice: Choice) -> None:
    """Early January, before the new räkenskapsår is created: never that the books are locked."""
    await choice.books.settings(skattekonto_account="2012")
    await choice.carries("1630", 10)
    entries = await choice.books.entry_count()
    assert await choice.draft("2027-01-05") == OperationOutcome(ok=False, code="NO_OPEN_PERIOD_FOR_DATE", details={"entry_date": "2027-01-05"})
    assert await choice.books.entry_count() == entries

  async def test_has_nothing_to_move_for_an_aktiebolag(self, choice: Choice) -> None:
    await choice.books.become("aktiebolag")
    outcome = await choice.draft()
    assert (outcome.code, outcome.details["from_account"]) == ("SKATTEKONTO_TRANSFER_NOTHING_TO_MOVE", None)
