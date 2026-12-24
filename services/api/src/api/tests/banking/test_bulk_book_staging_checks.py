"""Port of src/lib/transactions/__tests__/bulk-book-staging-checks.test.ts (22): what bulk_book_transactions refuses at
commit is refused by the dry run that staging runs (crm#1501).

The TS mocked detectBookingDuplicate and ledgerCoverage: replaced the same way here. The answers it queued are database
rows. "No verifikat is asked about" is no source_id read by is_booked's gate.
"""

import re
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping import ledger_coverage
from api.bookkeeping.ledger_coverage import LedgerCoverage
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account, insert_transaction, replica
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from api.transactions import booking_duplicate, is_booked
from api.transactions.bulk_book import bank_net_mismatch, bulk_book_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DAY = date(2026, 10, 20)


def line(account_number: str, debit_amount: Any, credit_amount: Any) -> dict[str, Any]:
  return {"account_number": account_number, "debit_amount": debit_amount, "credit_amount": credit_amount, "currency": "SEK"}


class TestBankNetMismatchTheRpcBankNet:
  def test_passes_lines_that_move_the_row_s_account_by_its_amount(self) -> None:
    assert bank_net_mismatch([{"ledger": "1930", "amount": -5000}], [line("6570", 5000, 0), line("1930", 0, 5000)]) is None

  def test_names_a_transfer_between_own_cash_accounts(self) -> None:
    transfer = [line("1931", 5000, 0), line("1930", 0, 5000)]
    assert bank_net_mismatch([{"ledger": "1930", "amount": -5000}], transfer) == {"tx_sum": -5000, "lines_bank_net": 0, "transfer_accounts": ["1931"]}
    assert bank_net_mismatch([{"ledger": "1931", "amount": 5000}], transfer) == {"tx_sum": 5000, "lines_bank_net": 0, "transfer_accounts": ["1930"]}

  def test_reports_the_rows_sum_against_what_the_lines_move_on_their_ledger(self) -> None:
    assert bank_net_mismatch([{"ledger": "1930", "amount": -5000}], [line("6570", 4000, 0), line("1930", 0, 4000)]) == {
      "tx_sum": -5000,
      "lines_bank_net": -4000,
      "account": "1930",
      "account_tx_sum": -5000,
      "account_net": -4000,
    }

  def test_names_the_ledger_when_the_total_is_right_but_split_over_the_wrong_ledgers(self) -> None:
    rows = [{"ledger": "1930", "amount": 100}, {"ledger": "1686", "amount": 25}]
    assert bank_net_mismatch(rows, [line("1930", 25, 0), line("1686", 100, 0), line("3001", 0, 125)]) == {
      "tx_sum": 125,
      "lines_bank_net": 125,
      "account": "1686",
      "account_tx_sum": 25,
      "account_net": 100,
    }

  def test_measures_a_stripe_balance_on_1686_alone_its_payout_to_1930_passes(self) -> None:
    assert bank_net_mismatch([{"ledger": "1686", "amount": -1000}], [line("1930", 1000, 0), line("1686", 0, 1000)]) is None

  def test_reads_the_string_amounts_postgrest_returns_for_numeric_columns(self) -> None:
    assert bank_net_mismatch([{"ledger": "1930", "amount": -12.34}], [line("1930", "0", "12.34"), line("6570", "12.34", "0")]) is None


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.period: UUID
    self.bank: UUID
    self.coverage: LedgerCoverage | None = None
    self.coverage_reads: list[tuple[Any, ...]] = []
    self.source_reads: list[Any] = []

  async def tx(self, amount: Any = -5000, **columns: Any) -> str:
    columns = {"description": "Överföring sparkonto", "tx_date": DAY, "cash_account_id": self.bank, **columns}
    async with replica(self.session):
      return str(await insert_transaction(self.session, self.company, self.user.id, amount=Decimal(str(amount)), **columns))

  async def stripe_fee(self, **columns: Any) -> str:
    return await self.tx(-37.5, **{"description": "Stripe-avgift", "import_source": "stripe", **columns})

  async def accounts(self, *numbers: str) -> None:
    for number in numbers:
      await insert_account(self.session, self.company, self.user.id, number)

  async def entry(self, lines: list[tuple[str, Any, Any]], source_type: str = "manual") -> str:
    je, _ = await insert_entry(self.session, self.company, self.user.id, self.period, lines, entry_date=DAY, voucher_number=31, source_type=source_type)
    return str(je)

  async def booked_from(self, tx_id: str) -> str:
    """A posted verifikat booked from the row, whose claim on it never landed."""
    je = await self.entry([("6570", 5000, 0), ("1930", 0, 5000)], "manual")
    async with replica(self.session):
      await self.session.execute(text("UPDATE journal_entries SET source_type = 'bank_transaction', source_id = :t WHERE id = :id"), {"t": tx_id, "id": je})
    return je

  async def run(self, tx_ids: list[str], *, dry_run: bool = True, **body: Any) -> OperationOutcome:
    log = structlog.get_logger("test")
    return await bulk_book_transactions(self.session, self.company, self.user.id, log, {"tx_ids": tx_ids, **body}, dry_run=dry_run)

  async def state(self) -> tuple[int, int]:
    counts = await self.session.execute(
      text("""
        SELECT (SELECT count(*) FROM journal_entries WHERE company_id = :c), (SELECT count(*) FROM transaction_voucher_links WHERE company_id = :c)
      """),
      {"c": self.company},
    )
    return tuple(counts.one())  # type: ignore[return-value]


@pytest_asyncio.fixture
async def world(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> World:
  w = World(session, company, user)
  w.period = await insert_period(session, company, user.id)
  w.bank = await insert_cash_account(session, company, ledger_account="1930")

  async def detect(*_args: Any) -> None:
    return None

  async def coverage(_session: Any, company_id: Any, accounts: Any, from_day: str) -> LedgerCoverage | None:
    w.coverage_reads.append((company_id, list(accounts), from_day))
    return w.coverage

  real_read = is_booked._gate_read

  async def gate_read(s: Any, sql: Any, params: Any) -> Any:
    if "source_id = ANY" in str(sql):
      w.source_reads.append(params["ids"])
    return await real_read(s, sql, params)

  monkeypatch.setattr(booking_duplicate, "detect_booking_duplicate", detect)
  monkeypatch.setattr(ledger_coverage, "ledger_coverage", coverage)
  monkeypatch.setattr(is_booked, "_gate_read", gate_read)
  return w


FEE: dict[str, Any] = {"entry_description": "Bankavgift", "manual_lines": [line("6570", 5000, 0), line("1930", 0, 5000)]}


@pytest.mark.asyncio
class TestBulkBookingDryRunWhatStagingRuns:
  async def test_refuses_a_new_samlingsverifikat_over_a_row_a_posted_verifikat_names_naming_that_verifikat(self, world: World) -> None:
    # accounted#203: a verifikat posted from the row whose claim never landed books it already.
    t = await world.tx()
    je = await world.booked_from(t)
    outcome = await world.run([t], **FEE)
    assert (outcome.ok, outcome.code) == (False, "BULK_BOOK_TX_ALREADY_BOOKED")
    assert outcome.details == {"tx_id": t, "via": "named", "journal_entry_id": je, "voucher": "A31"}
    assert world.source_reads == [[t]]

  async def test_asks_no_verifikat_about_a_row_its_pointer_already_books_nor_when_linking_rows_to_an_existing_verifikat(self, world: World) -> None:
    je = await world.entry([("6570", 5000, 0), ("1930", 0, 5000)])
    booked = await world.tx(journal_entry_id=UUID(je))
    outcome = await world.run([booked], **FEE)
    assert (outcome.code, outcome.details) == ("BULK_BOOK_TX_ALREADY_BOOKED", {"tx_id": booked})
    # Linking the row to the verifikat that names it is the way on, never refused for it.
    assert (await world.run([await world.tx()], existing_journal_entry_id=je)).ok
    assert world.source_reads == []

  async def test_reads_the_booked_from_rows_by_their_stored_ids_however_the_caller_spelled_them(self, world: World) -> None:
    t = await world.tx()
    await world.booked_from(t)
    outcome = await world.run([t.upper()], **FEE)
    assert (outcome.code, outcome.details["tx_id"], outcome.details["via"]) == ("BULK_BOOK_TX_ALREADY_BOOKED", t, "named")
    assert world.source_reads == [[t]]

  async def test_fails_closed_when_the_booked_from_read_fails(self, world: World) -> None:
    t = await world.tx()
    await world.session.execute(text("ALTER TABLE journal_entries RENAME TO journal_entries_away"))
    outcome = await world.run([t], **FEE)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "BANK_ROW_READ_FAILED", None)

  async def test_refuses_manual_lines_that_balance_only_before_each_line_is_rounded(self, world: World) -> None:
    outcome = await world.run(
      [await world.tx()], entry_description="Tre decimaler", manual_lines=[line("6570", 100.004, 0), line("6571", 100.004, 0), line("1930", 0, 200.01)]
    )
    assert (outcome.code, outcome.details) == ("BULK_BOOK_UNBALANCED", {"total_debit": 200, "total_credit": Decimal("200.01")})

  async def test_refuses_the_crm_1501_transfer_at_staging_and_names_the_doors_that_book_it(self, world: World) -> None:
    await world.accounts("1930", "1931")
    outcome = await world.run([await world.tx()], entry_description="Överföring till sparkonto", manual_lines=[line("1931", 5000, 0), line("1930", 0, 5000)])
    assert outcome.code == "BULK_BOOK_AMOUNT_MISMATCH"
    assert outcome.details == {"tx_sum": -5000, "lines_bank_net": 0, "transfer_accounts": ["1931"], "bank_accounts": ["1930"]}
    message = outcome.message_sv or ""
    assert "överföring mellan egna konton (1930 och 1931)" in message
    assert "categorize_transaction med account_override 1931" in message
    assert "link_transaction_to_journal_entry" in message

  async def test_refuses_a_new_samlingsverifikat_over_stripe_rows_on_days_the_ledger_already_covers_with_one_read(self, world: World) -> None:
    world.coverage = LedgerCoverage("2026-10-20", "migrated_ledger")
    await world.accounts("1686", "6570")
    stripe = await insert_cash_account(world.session, world.company, ledger_account="1686")
    rows = [await world.stripe_fee(cash_account_id=stripe), await world.stripe_fee(cash_account_id=stripe)]
    outcome = await world.run(rows, entry_description="Stripeavgifter", manual_lines=[line("6570", 75, 0), line("1686", 0, 75)])
    assert outcome.code == "BULK_BOOK_LEDGER_DAY_COVERED"
    details = outcome.details
    # Every covered row, and what covers it (crm#1901).
    ids = details["transaction_ids"]
    assert sorted(ids) == sorted(rows)
    assert details == {
      "transaction_id": ids[0],
      "covered_through": "2026-10-20",
      "settlement_account": "1686",
      "transaction_ids": ids,
      "uncovered_transaction_ids": [],
      "coverage": [{"settlement_account": "1686", "covered_through": "2026-10-20", "covered_by": "migrated_ledger", "transaction_ids": ids}],
    }
    assert "når till och med 2026-10-20" in (outcome.message_sv or "")
    assert "Det gäller alla rader i urvalet." in (outcome.message_sv or "")
    # One read per settlement account, not one per row.
    assert world.coverage_reads == [(world.company, ["1686"], "2026-10-20")]

  async def test_refuses_the_whole_call_but_names_the_covered_stripe_row_and_the_bank_row_it_does_not_concern(self, world: World) -> None:
    # crm#1901: so one retry without the covered rows goes through.
    voucher: Any = {"journal_entry_id": str(uuid4()), "voucher_label": "A12"}
    world.coverage = LedgerCoverage("2026-10-20", "manual_voucher", voucher)
    await world.accounts("1686", "1930", "6570")
    stripe_account = await insert_cash_account(world.session, world.company, ledger_account="1686")
    stripe, bank = await world.stripe_fee(cash_account_id=stripe_account), await world.tx(-12.5)
    outcome = await world.run([stripe, bank], entry_description="Avgifter", manual_lines=[line("6570", 50, 0), line("1686", 0, 37.5), line("1930", 0, 12.5)])
    assert outcome.code == "BULK_BOOK_LEDGER_DAY_COVERED"
    assert (outcome.details["transaction_id"], outcome.details["transaction_ids"], outcome.details["uncovered_transaction_ids"]) == (stripe, [stripe], [bank])
    assert outcome.details["coverage"] == [
      {
        "settlement_account": "1686",
        "covered_through": "2026-10-20",
        "covered_by": "manual_voucher",
        "covering_voucher": voucher,
        "transaction_ids": [stripe],
      }
    ]
    message = outcome.message_sv or ""
    assert "Konto 1686 har ett manuellt verifikat daterat 2026-10-20 (A12)." in message
    assert "Det gäller 1 av 2 rader i urvalet." in message
    assert "De övriga 1 berörs inte och kan bokföras för sig." in message

  async def test_never_reads_coverage_for_bank_rows(self, world: World) -> None:
    world.coverage = LedgerCoverage("2026-12-31", "manual_voucher")
    await world.accounts("1930", "6570")
    before = await world.state()
    outcome = await world.run([await world.tx(description="Bankavgift Q3", merchant_name="Banken")], **FEE)
    assert world.coverage_reads == []
    # What the approver reads: the row's date, direction and title, and the lines with their account names.
    preview = outcome.preview
    assert (preview["tx_date"], preview["direction"], preview["lead_description"]) == ("2026-10-20", "expense", "Banken")
    assert [(row["account_number"], bool(row["account_name"])) for row in preview["lines"]] == [("6570", True), ("1930", True)]
    assert await world.state() == before

  async def test_refuses_a_bulk_link_of_a_transfer_s_row_to_its_verifikat_pointing_at_the_single_link(self, world: World) -> None:
    je = await world.entry([("1931", 5000, 0), ("1930", 0, 5000)])
    outcome = await world.run([await world.tx()], existing_journal_entry_id=je)
    assert (outcome.code, outcome.details["transfer_accounts"], outcome.details["link_existing"]) == ("BULK_BOOK_AMOUNT_MISMATCH", ["1931"], True)
    assert "Koppla raden till verifikationen en och en (link_transaction_to_journal_entry)" in (outcome.message_sv or "")

  async def test_refuses_at_staging_lines_that_do_not_move_the_row_s_account_by_its_amount_naming_both_amounts(self, world: World) -> None:
    await world.accounts("1930", "6570")
    outcome = await world.run([await world.tx()], entry_description="Bankavgift", manual_lines=[line("6570", 4000, 0), line("1930", 0, 4000)])
    assert (outcome.code, outcome.details["tx_sum"], outcome.details["lines_bank_net"]) == ("BULK_BOOK_AMOUNT_MISMATCH", -5000, -4000)
    assert re.search(r"konto 1930 med \S*5\s000\skr, men raderna rör det med \S*4\s000\skr", outcome.message_sv or "")

  @pytest.mark.parametrize("source_type", ["storno", "opening_balance"])
  async def test_refuses_at_staging_a_link_to_a_storno_or_an_opening_balance_as_the_other_link_doors_do(self, world: World, source_type: str) -> None:
    async with replica(world.session):
      je = await world.entry([("2440", 5000, 0), ("1930", 0, 5000)], source_type)
    outcome = await world.run([await world.tx()], existing_journal_entry_id=je)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "LINK_TX_JE_NOT_BANK_MOVEMENT", {"source_type": source_type})

  async def test_stages_a_link_whose_verifikat_moves_the_row_s_account_by_its_amount(self, world: World) -> None:
    je = await world.entry([("2440", 5000, 0), ("1930", 0, 5000)])
    outcome = await world.run([await world.tx()], existing_journal_entry_id=je)
    assert (outcome.ok, outcome.dry_run, outcome.preview["mode"], outcome.preview["tx_sum"]) == (True, True, "link_existing", -5000)
    assert outcome.preview["existing_entry_date"] == "2026-10-20"

  async def test_refuses_at_staging_an_account_that_is_deactivated_or_missing_from_the_chart_saying_which(self, world: World) -> None:
    await world.accounts("1930")
    await insert_account(world.session, world.company, world.user.id, "6570", is_active=False)
    lines = [line("6570", 4000, 0), line("2645", 1000, 0), line("1930", 0, 5000)]
    outcome = await world.run([await world.tx()], entry_description="Bankavgift", manual_lines=lines)
    assert outcome.code == "BULK_BOOK_INVALID_ACCOUNT"
    assert outcome.details == {"invalid_accounts": ["2645", "6570"], "inactive_accounts": ["6570"], "not_in_chart": ["2645"]}

  async def test_refuses_at_staging_a_row_booked_through_a_voucher_link_which_the_rpc_refuses_at_commit(self, world: World) -> None:
    je = await world.entry([("2440", 5000, 0), ("1930", 0, 5000)])
    t = await world.tx()
    async with replica(world.session):
      await world.session.execute(
        text("""
            INSERT INTO transaction_voucher_links (company_id, user_id, transaction_id, journal_entry_id, allocated_amount, role)
            VALUES (:c, :u, :t, :je, -5000, 'bank_line')
          """),
        {"c": world.company, "u": world.user.id, "t": t, "je": je},
      )
    outcome = await world.run([t], existing_journal_entry_id=je)
    assert (outcome.code, outcome.details) == ("BULK_BOOK_TX_ALREADY_BOOKED", {"tx_id": t, "via": "transaction_voucher_links"})

  async def test_refuses_an_ignored_row_on_a_dry_run_and_a_commit_alike(self, world: World) -> None:
    je = await world.entry([("2440", 5000, 0), ("1930", 0, 5000)])
    t = await world.tx(is_ignored=True)
    for dry_run in (True, False):
      outcome = await world.run([t], dry_run=dry_run, existing_journal_entry_id=je)
      assert (outcome.ok, outcome.code, outcome.details) == (False, "BANK_ROW_IGNORED", {"tx_id": t})
