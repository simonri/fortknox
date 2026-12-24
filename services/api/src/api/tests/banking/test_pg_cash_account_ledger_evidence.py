"""Port of tests/pg/cash-account-ledger-evidence.pg.test.ts (23 cases), against api.cash_accounts.ledger_suggestions:
what the books say about which 19xx ledger account a connected bank account belongs on (crm#1066).
cash_account_ledger_evidence answers two kinds of row: 'transactions' (unbooked bank rows matching a posted line by date
and signed amount) and 'balance' (the rolled-back bank balance equals a ledger balance to the öre).
cash_account_booked_rows counts the rows already linked on the current ledger account. Both only read.

The TS read them as a member and as an outsider through RLS, and refused `anon` by grant. The Python functions take the
company their caller was let into (RequestContext), so those halves are the route's: test_ledger_suggestions_route.py has
its 401. What stays here is that neither function reads past the company it is given.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.cash_accounts.ledger_suggestions import cash_account_booked_rows, cash_account_ledger_evidence
from api.tests.banking.pg_world import insert_cash_account, insert_transaction, scalar
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_fiscal_period, insert_posted_journal_entry, post, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SUMMARIES_BUILT = "SELECT EXISTS (SELECT 1 FROM ledger_account_days_companies WHERE company_id = :c)"

type Evidence = list[dict[str, Any]]


def of(evidence: Evidence, account: str, kind: str) -> dict[str, Any]:
  """The account's evidence of one kind: ledger account to hits, or to the balance's day."""
  value = "balance_date" if kind == "balance" else "hits"
  return {r["ledger_account"]: r[value] for r in evidence if str(r["cash_account_id"]) == account and r["kind"] == kind}


@dataclass(frozen=True, slots=True)
class Books:
  """A company with an open 2026, its bank accounts, bank rows and verifikat."""

  session: AsyncSession
  owner: Seeded
  numbers: count = field(default_factory=lambda: count(1))  # type: ignore[type-arg]

  async def evidence(self) -> Evidence:
    """The evidence with the company's ledger summaries built (a new company starts built, so this is the path
    production takes) and again with them not built (the line read): every case expects one answer from both
    (20261031110900)."""
    company = {"c": self.owner.company_id}
    assert await scalar(self.session, SUMMARIES_BUILT, **company) is True
    summaries = await cash_account_ledger_evidence(self.session, self.owner.company_id)
    await self.session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), company)
    assert await scalar(self.session, SUMMARIES_BUILT, **company) is False
    assert await cash_account_ledger_evidence(self.session, self.owner.company_id) == summaries
    await self.session.execute(text("INSERT INTO ledger_account_days_companies (company_id) VALUES (:c)"), company)
    return summaries

  async def booked_rows(self, account: str) -> int:
    return await cash_account_booked_rows(self.session, self.owner.company_id, account)

  async def account(self, ledger_account: str, *, balance: str | None = None, currency: str = "SEK", enabled: bool = True, connected: bool = True) -> str:
    """An enabled cash account a bank connection syncs onto."""
    connection_id = None
    if connected:
      connection_id = uuid4()
      await self.session.execute(
        text("""INSERT INTO bank_connections (id, company_id, user_id, session_id, status, accounts_data)
                VALUES (:id, :c, :u, :s, 'active', '[]'::jsonb)"""),
        {"id": connection_id, "c": self.owner.company_id, "u": self.owner.user_id, "s": f"session-{connection_id}"},
      )
    account = await insert_cash_account(
      self.session,
      self.owner.company_id,
      ledger_account,
      currency=currency,
      enabled=enabled,
      source="enable_banking",
      external_uid=f"uid-{uuid4()}",
      bank_connection_id=connection_id,
    )
    if balance is not None:
      await self.session.execute(
        text("UPDATE cash_accounts SET balance = :b, balance_updated_at = now() WHERE id = :id"), {"id": account, "b": Decimal(balance)}
      )
    return account

  async def year(self, name: str) -> UUID:
    return await insert_fiscal_period(
      self.session, self.owner.user_id, self.owner.company_id, name=name, period_start=date(int(name), 1, 1), period_end=date(int(name), 12, 31)
    )

  async def voucher(self, ledger_account: str, amount: str | int, day: str, *, source_type: str = "manual", fiscal_period_id: UUID | None = None) -> UUID:
    """A posted verifikat with one line on a bank ledger account: money in is a debit there."""
    money, other = Decimal(amount), "2999"
    debit, credit = (ledger_account, other) if money > 0 else (other, ledger_account)
    return await insert_posted_journal_entry(
      self.session,
      self.owner,
      voucher_number=next(self.numbers),
      entry_date=date.fromisoformat(day),
      source_type=source_type,
      fiscal_period_id=fiscal_period_id,
      lines=[Line(debit, debit_amount=abs(money)), Line(credit, credit_amount=abs(money))],
    )

  async def foreign_voucher(self, ledger_account: str, *, sek: int, foreign: int, currency: str, day: str) -> None:
    """Money in on a foreign bank ledger account: the debit column holds SEK and the line carries the foreign amount."""
    entry = await insert_draft_journal_entry(self.session, self.owner, voucher_number=next(self.numbers), entry_date=date.fromisoformat(day))
    await self.session.execute(
      text("""INSERT INTO journal_entry_lines
                (journal_entry_id, account_number, debit_amount, credit_amount, currency, amount_in_currency, sort_order)
              VALUES (:e, :l, :sek, 0, :cur, :foreign, 0), (:e, '2999', 0, :sek, 'SEK', NULL, 1)"""),
      {"e": entry, "l": ledger_account, "sek": sek, "cur": currency, "foreign": foreign},
    )
    await post(self.session, entry)

  async def row(self, account: str | None, amount: str | int, day: str, **extra: Any) -> str:
    return await insert_transaction(
      self.session,
      self.owner.company_id,
      self.owner.user_id,
      cash_account_id=account,
      amount=str(amount),
      transaction_date=date.fromisoformat(day),
      **extra,
    )

  async def slice(self, transaction_id: str, journal_entry_id: UUID, amount: int) -> None:
    """The 1:N door: the booked row's own pointer stays empty."""
    await self.session.execute(
      text("""INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
              VALUES (:u, :c, :t, :e, :a, 'bank_line')"""),
      {"u": self.owner.user_id, "c": self.owner.company_id, "t": transaction_id, "e": journal_entry_id, "a": amount},
    )


async def open_books(session: AsyncSession) -> Books:
  return Books(session, await seed_company(session))


class TestBankRowsAgainstPostedLines:
  async def test_counts_the_rows_booked_on_another_19xx_account_and_none_on_the_mapped_one(self, session: AsyncSession) -> None:
    books = await open_books(session)
    account = await books.account("1940")
    # Money out and in: both directions count.
    for i, amount in enumerate((-100, 201, -102, 203, -104)):
      await books.voucher("1920", amount, f"2026-02-0{i + 2}")
      await books.row(account, amount, f"2026-02-0{i + 2}")

    assert of(await books.evidence(), account, "transactions") == {"1920": 5}
    assert await books.booked_rows(account) == 0

  async def test_matches_on_date_and_signed_amount_only_and_counts_a_row_once_per_ledger_account(self, session: AsyncSession) -> None:
    books = await open_books(session)
    account = await books.account("1930")
    # Two verifikat that both fit the same row: one hit.
    await books.voucher("1920", -250, "2026-03-02")
    await books.voucher("1920", -250, "2026-03-02")
    await books.row(account, -250, "2026-03-02")
    # Two rows that fit the same verifikat: each row has its bookkeeping, two hits.
    await books.voucher("1921", 15, "2026-03-02")
    await books.row(account, 15, "2026-03-02")
    await books.row(account, 15, "2026-03-02")
    # Same amount, other direction: money in on the bank is not a credit on the ledger.
    await books.voucher("1920", -75, "2026-03-03")
    await books.row(account, 75, "2026-03-03")
    # Same amount, another day.
    await books.voucher("1920", -60, "2026-03-04")
    await books.row(account, -60, "2026-03-05")
    # One öre apart.
    await books.voucher("1920", "-40.01", "2026-03-06")
    await books.row(account, -40, "2026-03-06")
    # A line outside 19xx never counts, whatever it matches.
    await books.voucher("1510", 900, "2026-03-09")
    await books.row(account, 900, "2026-03-09")
    # The mapped account is reported like any other.
    await books.voucher("1930", -33, "2026-03-10")
    await books.row(account, -33, "2026-03-10")

    assert of(await books.evidence(), account, "transactions") == {"1920": 1, "1921": 2, "1930": 1}

  async def test_reads_1900_to_1999_and_nothing_either_side(self, session: AsyncSession) -> None:
    books = await open_books(session)
    account = await books.account("1930", balance="500")
    for i, ledger in enumerate(("1899", "1900", "1999", "2000")):
      await books.voucher(ledger, -(10 + i), f"2026-05-0{i + 1}")
      await books.row(account, -(10 + i), f"2026-05-0{i + 1}")
    # The balance kind reads the same lines. Rolled back over the four rows (-46,00), the bank stood at 546,00 the day
    # before the feed: 1999 holds that, and so does 2000, which is no bank account.
    await books.voucher("1999", 546, "2026-04-30")
    await books.voucher("2000", 546, "2026-04-30")

    evidence = await books.evidence()
    assert of(evidence, account, "transactions") == {"1900": 1, "1999": 1}
    assert of(evidence, account, "balance") == {"1999": "2026-04-30"}

  async def test_leaves_out_booked_and_ignored_rows_and_verifikat_the_matcher_never_links(self, session: AsyncSession) -> None:
    books = await open_books(session)
    account = await books.account("1940")
    await books.voucher("1920", -10, "2026-04-01")
    await books.row(account, -10, "2026-04-01", is_ignored=True)
    # An opening balance and a storno are not candidates for a link.
    await books.voucher("1920", 20, "2026-01-01", source_type="opening_balance")
    await books.row(account, 20, "2026-01-01")
    await books.voucher("1920", -30, "2026-04-02", source_type="storno")
    await books.row(account, -30, "2026-04-02")
    # A booked row: linked on the account's own ledger account, while an identical line sits on 1920.
    own = await books.voucher("1940", -50, "2026-04-03")
    await books.voucher("1920", -50, "2026-04-03")
    await books.row(account, -50, "2026-04-03", journal_entry_id=own)
    # The one row that counts.
    await books.voucher("1920", -70, "2026-04-06")
    await books.row(account, -70, "2026-04-06")

    assert of(await books.evidence(), account, "transactions") == {"1920": 1}

  async def test_leaves_out_a_verifikat_line_a_booked_bank_row_already_carries(self, session: AsyncSession) -> None:
    """An account that booked on 1931 for a while and was then moved to 1930 on purpose. Each bank row arrived twice:
    one copy booked on 1931, the other still open. The open copies fit only verifikat that are taken, so they say
    nothing about where the account belongs."""
    books = await open_books(session)
    account = await books.account("1931")
    for i in range(5):
      amount, day = -(120 + i), f"2026-05-0{i + 4}"
      await books.row(account, amount, day, journal_entry_id=await books.voucher("1931", amount, day))
      await books.row(account, amount, day)
    # Taken through the 1:N door.
    sliced = await books.voucher("1931", -400, "2026-05-11")
    await books.slice(await books.row(account, -400, "2026-05-11"), sliced, -400)
    await books.row(account, -400, "2026-05-11")
    # The booked copy on no cash account (rows left on the primary account), and on another cash account row of the same
    # bank account (a broken reconnect): the amount, not the account, says the line is taken.
    await books.row(None, -130, "2026-05-13", journal_entry_id=await books.voucher("1931", -130, "2026-05-13"))
    await books.row(account, -130, "2026-05-13")
    previous = await books.account("1939", connected=False)
    await books.row(previous, -140, "2026-05-14", journal_entry_id=await books.voucher("1939", -140, "2026-05-14"))
    await books.row(account, -140, "2026-05-14")
    await session.execute(text("UPDATE cash_accounts SET ledger_account = '1930' WHERE id = :id"), {"id": account})
    # A verifikat nothing is linked to still counts.
    await books.voucher("1931", -90, "2026-05-12")
    await books.row(account, -90, "2026-05-12")
    # So does a free one on the day and amount of a taken one: the exclusion is per verifikat, not per day.
    await books.voucher("1931", -122, "2026-05-06")

    assert of(await books.evidence(), account, "transactions") == {"1931": 2}

  async def test_still_counts_the_leg_of_a_transfer_another_bank_account_booked(self, session: AsyncSession) -> None:
    """Each transfer was booked from the 1930 side, by the pointer once and through transaction_voucher_links once; the
    1940 side's rows are still open. The 1940 leg is that account's own movement, so it belongs on 1940."""
    books = await open_books(session)
    sender = await books.account("1930")
    receiver = await books.account("1940")

    async def transfer(amount: int, day: str) -> UUID:
      lines = [Line("1940", debit_amount=amount), Line("1930", credit_amount=amount)]
      return await insert_posted_journal_entry(session, books.owner, voucher_number=next(books.numbers), entry_date=date.fromisoformat(day), lines=lines)

    await books.row(sender, -500, "2026-06-02", journal_entry_id=await transfer(500, "2026-06-02"))
    await books.row(receiver, 500, "2026-06-02")
    by_link = await transfer(300, "2026-06-03")
    await books.slice(await books.row(sender, -300, "2026-06-03"), by_link, -300)
    await books.row(receiver, 300, "2026-06-03")

    evidence = await books.evidence()
    assert of(evidence, receiver, "transactions") == {"1940": 2}
    # The sender's link-booked row has no pointer, and its own verifikat is taken by that same row.
    assert of(evidence, sender, "transactions") == {}

  async def test_reads_only_enabled_cash_accounts_a_bank_connection_syncs_onto(self, session: AsyncSession) -> None:
    books = await open_books(session)
    disabled = await books.account("1940", enabled=False)
    manual = await books.account("1941", connected=False)
    live = await books.account("1942")
    for account in (disabled, manual, live):
      await books.row(account, -80, "2026-05-04")
    await books.voucher("1920", -80, "2026-05-04")

    evidence = await books.evidence()
    assert {str(r["cash_account_id"]) for r in evidence} == {live}
    assert of(evidence, live, "transactions") == {"1920": 1}

  async def test_compares_a_foreign_account_in_its_own_currency_never_against_the_sek_columns(self, session: AsyncSession) -> None:
    books = await open_books(session)
    account = await books.account("1932", currency="EUR")
    await books.row(account, 100, "2026-06-01", currency="EUR")
    # 100 EUR in, booked as 1 150 SEK on 1933 with the foreign amount on the line.
    await books.foreign_voucher("1933", sek=1150, foreign=100, currency="EUR", day="2026-06-01")
    # A SEK line of the same number is not 100 EUR, and neither is a USD line.
    await books.voucher("1934", 100, "2026-06-01")
    await books.foreign_voucher("1935", sek=1050, foreign=100, currency="USD", day="2026-06-01")

    assert of(await books.evidence(), account, "transactions") == {"1933": 1}

  async def test_is_scoped_to_the_company_no_other_tenant_is_read(self, session: AsyncSession) -> None:
    a, b = await open_books(session), await open_books(session)
    account = await a.account("1940")
    await a.row(account, -90, "2026-07-01")
    await a.voucher("1920", -90, "2026-07-01")
    # The same day and amount in another company's books is not evidence here.
    await a.row(account, -91, "2026-07-02")
    await b.voucher("1921", -91, "2026-07-02")

    assert of(await a.evidence(), account, "transactions") == {"1920": 1}
    assert await b.evidence() == []


class TestWhatAChangeOfLedgerAccountLeavesBehind:
  async def test_counts_the_rows_linked_to_a_verifikat_on_the_current_ledger_account_and_only_those(self, session: AsyncSession) -> None:
    a, b = await open_books(session), await open_books(session)
    account = await a.account("1940")
    other = await a.account("1941")
    # Linked on the mapped account: these stay there after a change.
    for amount, day in ((-50, "2026-04-03"), (120, "2026-04-06")):
      await a.row(account, amount, day, journal_entry_id=await a.voucher("1940", amount, day))
    # Unbooked rows and another account's rows are not this account's booked rows.
    await a.row(account, -70, "2026-04-07")
    await a.row(other, -80, "2026-04-08", journal_entry_id=await a.voucher("1941", -80, "2026-04-08"))

    assert await a.booked_rows(account) == 2
    assert await a.booked_rows(other) == 1
    # The company in the call must own the account.
    assert await b.booked_rows(account) == 0
    # After the change, none of them is booked on the account's ledger account.
    await session.execute(text("UPDATE cash_accounts SET ledger_account = '1950' WHERE id = :id"), {"id": account})
    assert await a.booked_rows(account) == 0


class TestTheBankBalanceAgainstLedgerBalances:
  async def migrated_company(self, session: AsyncSession) -> tuple[Books, Mapping[str, UUID]]:
    """Books for 2025 that end on the year's last day, and a feed that starts in 2026: 1920 closes 2025 at
    1 000,00 + 3 210,25 = 4 210,25 and 1940 at 250,00."""
    books = await open_books(session)
    in_2025 = {"fiscal_period_id": await books.year("2025")}
    await books.voucher("1920", 1000, "2025-01-01", source_type="opening_balance", **in_2025)
    await books.voucher("1920", "3210.25", "2025-12-31", **in_2025)
    await books.voucher("1940", 250, "2025-12-30", **in_2025)
    return books, in_2025

  async def test_finds_the_ledger_account_whose_balance_the_rolled_back_bank_balance_equals(self, session: AsyncSession) -> None:
    books, _ = await self.migrated_company(session)
    # 4 210,25 at the end of 2025, then -100,00, +300,45 and +50,00 in January: 4 460,70.
    account = await books.account("1940", balance="4460.70")
    await books.row(account, -100, "2026-01-02")
    # Ignored and booked rows moved the bank balance too.
    await books.row(account, "300.45", "2026-01-05", is_ignored=True)
    await books.row(account, 50, "2026-01-07", journal_entry_id=await books.voucher("1940", 50, "2026-01-07"))

    evidence = await books.evidence()
    # The last booked day, not the day before the first bank row.
    assert of(evidence, account, "balance") == {"1920": "2025-12-31"}
    assert of(evidence, account, "transactions") == {}

  async def test_reads_several_imported_years_from_their_one_opening_balance(self, session: AsyncSession) -> None:
    """Three years imported at once: an opening balance on the first day of the earliest one, none in the years after
    it. The balance just accumulates."""
    books = await open_books(session)
    y2023, y2024, y2025 = [await books.year(name) for name in ("2023", "2024", "2025")]
    # 1920: 500,00 + 100,00 + 200,00 + 300,25 = 1 100,25 at the end of 2025.
    await books.voucher("1920", 500, "2023-01-01", source_type="opening_balance", fiscal_period_id=y2023)
    await books.voucher("1920", 100, "2023-06-15", fiscal_period_id=y2023)
    await books.voucher("1920", 200, "2024-03-10", fiscal_period_id=y2024)
    await books.voucher("1920", "300.25", "2025-12-31", fiscal_period_id=y2025)
    # 1940: 80,00 + 20,00 - 10,00 = 90,00 from 2025-11-28 on.
    await books.voucher("1940", 80, "2023-01-01", source_type="opening_balance", fiscal_period_id=y2023)
    await books.voucher("1940", 20, "2024-09-01", fiscal_period_id=y2024)
    await books.voucher("1940", -10, "2025-11-28", fiscal_period_id=y2025)

    # The two bank accounts landed on each other's ledger account, and their feeds start in the newest year.
    on_wrong_1940 = await books.account("1940", balance="1000.25")
    await books.row(on_wrong_1940, -100, "2026-01-02")
    on_wrong_1920 = await books.account("1920", balance="140")
    await books.row(on_wrong_1920, 50, "2026-01-05")

    evidence = await books.evidence()
    # 2025 alone moved 300,25 on 1920 and -10,00 on 1940: a read from the first day of the year holding the day finds
    # neither balance.
    assert of(evidence, on_wrong_1940, "balance") == {"1920": "2025-12-31"}
    assert of(evidence, on_wrong_1920, "balance") == {"1940": "2025-11-28"}

  async def test_reads_from_the_latest_opening_balance_when_every_year_has_one_never_across_it(self, session: AsyncSession) -> None:
    books, _ = await self.migrated_company(session)
    # The 2026 opening balance restates 2025: 4 210,25 on 1920.
    await books.voucher("1920", "4210.25", "2026-01-01", source_type="opening_balance")
    account = await books.account("1940", balance="4110.25")
    await books.row(account, -100, "2026-01-02")

    # On 2026-01-01 the ledger holds 4 210,25, the opening balance alone. A sum over all history would read 8 420,50.
    assert of(await books.evidence(), account, "balance") == {"1920": "2026-01-01"}

  async def test_treats_an_opening_balance_verifikat_dated_inside_a_year_as_an_ordinary_entry_not_a_floor(self, session: AsyncSession) -> None:
    books = await open_books(session)
    await books.voucher("1920", 700, "2026-01-10")
    # An import labelled a mid-year payment as an opening balance.
    await books.voucher("1920", 50, "2026-03-15", source_type="opening_balance")
    account = await books.account("1940", balance="720")
    await books.row(account, -30, "2026-04-01")

    # 700,00 + 50,00 = 750,00. Floored at the mislabelled entry it would be 50,00.
    assert of(await books.evidence(), account, "balance") == {"1920": "2026-03-15"}

  async def test_does_not_floor_at_opening_balances_that_cancel_on_the_account(self, session: AsyncSession) -> None:
    books, _ = await self.migrated_company(session)
    # A duplicated opening balance for 2026 and the entry that undoes it: zero together on 1920.
    await books.voucher("1920", 900, "2026-01-01", source_type="opening_balance")
    await books.voucher("1920", -900, "2026-01-01", source_type="opening_balance")
    account = await books.account("1940", balance="4185.25")
    await books.row(account, -25, "2026-01-02")

    # Nothing restates 2025, so on 2026-01-01 the balance still runs from the 2025 opening balance: 4 210,25. Floored at
    # the pair it would be 0,00 and never match.
    assert of(await books.evidence(), account, "balance") == {"1920": "2026-01-01"}

  async def test_reads_an_account_with_no_opening_balance_over_its_whole_history(self, session: AsyncSession) -> None:
    books, in_2025 = await self.migrated_company(session)
    # 1950 was opened during 2025 and never appears in an opening balance.
    await books.voucher("1950", 640, "2025-08-20", **in_2025)
    await books.voucher("1950", "-15.5", "2026-01-01")
    account = await books.account("1940", balance="604.5")
    await books.row(account, -20, "2026-01-02")

    assert of(await books.evidence(), account, "balance") == {"1950": "2026-01-01"}

  async def test_finds_nothing_when_the_balance_is_one_ore_off(self, session: AsyncSession) -> None:
    books, _ = await self.migrated_company(session)
    account = await books.account("1940", balance="4110.26")
    await books.row(account, -100, "2026-01-02")

    assert of(await books.evidence(), account, "balance") == {}

  async def test_reports_a_match_on_the_mapped_account_like_any_other(self, session: AsyncSession) -> None:
    books, _ = await self.migrated_company(session)
    account = await books.account("1940", balance="150")
    await books.row(account, -100, "2026-01-02")

    # 250,00 on 1940 at its last booked day, 2025-12-30.
    assert of(await books.evidence(), account, "balance") == {"1940": "2025-12-30"}

  async def test_finds_the_latest_booked_day_when_the_books_start_after_the_bank_feed(self, session: AsyncSession) -> None:
    books = await open_books(session)
    # Books from 2026-01-01: 1 000,00 in, then -200,00 on the 15th.
    await books.voucher("1920", 1000, "2026-01-01", source_type="opening_balance")
    await books.voucher("1920", -200, "2026-01-15")
    # The feed reaches back into December, before the first fiscal year.
    account = await books.account("1940", balance="750")
    await books.row(account, 300, "2025-12-20")
    await books.row(account, -200, "2026-01-15")
    await books.row(account, -50, "2026-02-01")

    # 750,00 + 50,00 = 800,00 at the end of 2026-01-15, the ledger's 800,00. The rows of that day stay unbooked here on
    # purpose: 1920 is not the mapped account, so nothing has linked them.
    evidence = await books.evidence()
    assert of(evidence, account, "balance") == {"1920": "2026-01-15"}
    assert of(evidence, account, "transactions") == {"1920": 1}

  async def test_reads_the_latest_day_a_posted_line_moved_the_account_past_a_day_only_a_stornerad_verifikat_moved(self, session: AsyncSession) -> None:
    books = await open_books(session)
    await books.voucher("1920", 1000, "2026-01-10")
    # 500,00 booked on 2026-01-20 and stornerad on 2026-02-01, after the last bank row: up to the feed, 2026-01-20 holds
    # only reversed lines. The summaries sum posted and reversed lines alike, so the day is asked of the journal.
    stornerad = await books.voucher("1920", 500, "2026-01-20")
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": stornerad})
    await books.voucher("1920", -500, "2026-02-01", source_type="storno")
    account = await books.account("1940", balance="900")
    await books.row(account, -50, "2026-01-05")
    await books.row(account, -100, "2026-01-21")

    # 900,00 + 100,00 = 1 000,00 at the end of 2026-01-10, the ledger's 1 000,00. Taken as booked, 2026-01-20 would read
    # 1 500,00 and the match would be lost.
    assert of(await books.evidence(), account, "balance") == {"1920": "2026-01-10"}

  async def test_never_matches_a_zero_balance(self, session: AsyncSession) -> None:
    books = await open_books(session)
    # 1950 nets to zero, and so does the bank account before its first row.
    await books.voucher("1950", 400, "2026-02-02")
    await books.voucher("1950", -400, "2026-02-03")
    account = await books.account("1940", balance="75")
    await books.row(account, 75, "2026-02-10")

    assert of(await books.evidence(), account, "balance") == {}

  async def test_needs_a_stored_balance_and_bank_rows_in_the_account_currency_only(self, session: AsyncSession) -> None:
    books, _ = await self.migrated_company(session)
    no_balance = await books.account("1941")
    await books.row(no_balance, -100, "2026-01-02")
    mixed = await books.account("1942", balance="4110.25")
    await books.row(mixed, -100, "2026-01-02")
    await books.row(mixed, 0, "2026-01-03", currency="EUR")

    evidence = await books.evidence()
    assert of(evidence, no_balance, "balance") == {}
    assert of(evidence, mixed, "balance") == {}
