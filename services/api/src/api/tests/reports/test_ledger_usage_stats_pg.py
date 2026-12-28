"""Port of tests/pg/ledger-usage-stats-rpc.pg.test.ts: get_ledger_usage_stats, the windowed aggregates behind the agent's ledger
context, and the helpers it keys with.

- account_usage counts posted lines in the window, stornos left out;
- counterparty_patterns key on the text the counterparty templates learn from (merchant name, else original_description, else
  description), so splintered labels merge and a feed without merchant names still gets patterns;
- supplier_patterns leave out credit notes and reversed invoices, and never name a moms, öresavrundning, skuld or bank account;
- imported_counterparty_patterns read imported verifikat settled through money or reskontra, not both: a payment teaches nothing.
"""

import re
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.agent.ledger_context import get_ledger_usage_stats, imported_voucher_counterparty_sql
from api.bookkeeping.counterparty_templates import names_counterparty, normalize_counterparty_name
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  commit_checks,
  insert_draft_journal_entry,
  insert_lines,
  insert_posted_journal_entry,
  scalar,
  seed_company,
)
from api.tests.reports.stored_vouchers import book_bank_row, credit, debit, insert_bank_row, insert_stored_entry, insert_supplier, insert_supplier_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

WINDOW = date(2026, 4, 1)
EMPTY: dict[str, Any] = {
  "account_usage": [],
  "counterparty_patterns": [],
  "supplier_patterns": [],
  "imported_counterparty_patterns": [],
  "vat_treatments_used": [],
  "median_booking_lag_days": None,
}
# ASCII only: the key must not depend on the database's case folding.
LONG_TEXT = f"Butik Med Ett Mycket Langt Namn {'Stockholm ' * 8}".strip()


def days_after(day: date, days: int) -> datetime:
  return datetime.combine(day, time(), UTC) + timedelta(days=days)


async def book_merchant(
  session: AsyncSession, s: Seeded, voucher_number: int, merchant: str | None, category: str, day: date, account: str, **columns: Any
) -> None:
  """A 500 kr card purchase, posted three days after the bank row."""
  row = await insert_bank_row(session, s, day, merchant_name=merchant, category=category, **columns)
  await book_bank_row(session, s, row, voucher_number, [debit(account, 500), credit("1930", 500)], entry_date=day, committed_at=days_after(day, 3))


def pattern(stats: dict[str, Any], key: str) -> dict[str, Any]:
  [found] = [p for p in stats["counterparty_patterns"] if p["counterparty_key"] == key]
  return found


def keys_of(stats: dict[str, Any], section: str = "counterparty_patterns") -> list[str]:
  return [p["counterparty_key"] for p in stats[section]]


class TestNormalizeCounterpartyKey:
  @pytest.mark.parametrize(
    ("raw", "key"),
    [
      ("KLARNA AB 2026-07-01", "klarna"),
      ("KLARNA AB", "klarna"),
      ("SWISH KLARNA AB", "klarna"),
      ("KORTKÖP KLARNA AB", "klarna"),
      # Only KORTKÖP is a payment-rail prefix, as in normalize_counterparty_name.
      ("KORT KLARNA AB", "kort klarna"),
      ("Telia Sverige AB", "telia sverige"),
      ("ngrok JW", "ngrok"),
      ("Ngrok Mars", "ngrok"),
      ("Acme INV-123", "acme"),
      ("ANTHROPIC* CLAUDE SUB SAN FRANCISCO", "anthropic"),
      ("ANTHROPIC*CLAUDE SUB +14155551234", "anthropic"),
      ("PAYPAL *SPOTIFY", "spotify"),
      ("SQ *BLUE BOTTLE COFFEE", "blue bottle coffee"),
      ("AMZN MKTP SE*A12B34CD5", "amzn mktp"),
      ("SEB", "seb"),
      (None, ""),
    ],
  )
  async def test_mirrors_the_templates_key_for_the_splinter_cases(self, session: AsyncSession, raw: str | None, key: str) -> None:
    assert await scalar(session, "SELECT public.normalize_counterparty_key(CAST(:raw AS text))", raw=raw) == key
    if raw is not None:
      assert normalize_counterparty_name(raw) == key


async def insert_supplier_with_invoices(
  session: AsyncSession, s: Seeded, name: str, first_arrival: int, *invoices: tuple[date, list[str], dict[str, Any]]
) -> None:
  supplier_id = await insert_supplier(session, s, name)
  for number, (day, accounts, columns) in enumerate(invoices, first_arrival):
    await insert_supplier_invoice(session, s, supplier_id, number, day, [(account, 1000) for account in accounts], **columns)


@pytest_asyncio.fixture
async def ledger(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await book_merchant(session, s, 1, "KLARNA AB", "expense_bank_fees", date(2026, 5, 1), "6570")
  await book_merchant(session, s, 2, "KORTKÖP KLARNA AB 2026-05-15", "expense_bank_fees", date(2026, 5, 15), "6570")
  await book_merchant(session, s, 3, "Klarna AB", "expense_bank_fees", date(2026, 6, 1), "6570")
  await book_merchant(session, s, 4, "SWISH KLARNA AB", "expense_other", date(2026, 6, 10), "6570")
  await book_merchant(session, s, 5, "SL", "expense_travel", date(2026, 6, 5), "5810")
  await book_merchant(session, s, 6, "SL", "expense_travel", date(2026, 6, 20), "5810")

  # A storno pair on 4010, and a bank row still linked to the storno: the pointer guard refuses that write today, so the row
  # goes on before the entry is a storno.
  await insert_stored_entry(session, s, 8, date(2026, 6, 15), debit("4010", 300), credit("1930", 300), status="reversed", source_type="bank_transaction")
  storno = await insert_draft_journal_entry(session, s, entry_date=date(2026, 6, 15), voucher_number=9)
  await insert_lines(session, storno, [debit("1930", 300), credit("4010", 300)])
  await insert_bank_row(session, s, date(2026, 6, 15), merchant_name="STORNO VENDOR", category="expense_other", amount=300, journal_entry_id=storno)
  await session.execute(text("UPDATE journal_entries SET source_type = 'storno', status = 'posted' WHERE id = :id"), {"id": storno})

  draft = await insert_draft_journal_entry(session, s, entry_date=date(2026, 6, 25))
  await insert_lines(session, draft, [debit("9999", 100), credit("1930", 100)])
  await book_merchant(session, s, 7, "OLD VENDOR", "expense_other", date(2026, 1, 5), "4010")

  # Reverse charge: the expense and both moms lines tie on count.
  for number, day in ((20, date(2026, 5, 20)), (21, date(2026, 6, 18))):
    row = await insert_bank_row(session, s, day, merchant_name="GOOGLE WO", category="expense_software")
    lines = [debit("5420", 500), debit("2645", 125), credit("2614", 125), credit("1930", 500)]
    await book_bank_row(session, s, row, number, lines, entry_date=day, committed_at=days_after(day, 3))

  await insert_supplier_with_invoices(
    session,
    s,
    "Telia Sverige AB",
    1,
    (date(2026, 5, 5), ["6212"], {}),
    (date(2026, 6, 5), ["6212", "6212", "6212"], {}),
    (date(2026, 6, 25), ["6212"], {}),
    (date(2026, 6, 26), ["6212"], {"is_credit_note": True, "status": "credited"}),
    (date(2026, 6, 27), ["6212"], {"status": "reversed"}),
  )
  await insert_supplier_with_invoices(
    session, s, "Blandat AB", 10, (date(2026, 6, 1), ["4010"], {}), (date(2026, 6, 2), ["5460"], {}), (date(2026, 1, 2), ["4010"], {})
  )
  # The moms and an öresavrundning as rows of their own: 2641 is on every invoice, the cost account on two of three.
  await insert_supplier_with_invoices(
    session,
    s,
    "Programvara AB",
    20,
    (date(2026, 5, 3), ["5420", "2641", "3740"], {}),
    (date(2026, 6, 3), ["5420", "2641"], {}),
    (date(2026, 6, 13), ["6540", "2641"], {}),
  )
  await insert_supplier_with_invoices(session, s, "Momsrad AB", 30, (date(2026, 6, 14), ["2641", "5420"], {}))
  await insert_supplier_with_invoices(session, s, "Bara Moms AB", 40, (date(2026, 6, 15), ["2641"], {}))
  await session.execute(
    text("""
      INSERT INTO invoices (company_id, user_id, invoice_number, invoice_date, due_date, vat_treatment)
      VALUES (:c, :u, 'INV-1', '2026-06-01', '2026-06-30', 'standard_25'), (:c, :u, 'INV-2', '2026-01-02', '2026-01-31', 'reverse_charge_eu')
    """),
    {"c": s.company_id, "u": s.user_id},
  )
  await commit_checks(session)
  return s


class TestLedgerUsageStats:
  async def test_counts_posted_account_usage_in_the_window_without_stornos(self, session: AsyncSession, ledger: Seeded) -> None:
    stats = await get_ledger_usage_stats(session, ledger.company_id, WINDOW)
    usage = {a["account_number"]: a for a in stats["account_usage"]}
    # Six simple purchases and two under reverse charge. Moms accounts count here; 4010 (the storno pair and the purchase before
    # the window) and the draft's 9999 do not.
    assert {account: a["postings"] for account, a in usage.items()} == {"1930": 8, "6570": 4, "5810": 2, "5420": 2, "2614": 2, "2645": 2}
    assert usage["5810"]["last_used"] == "2026-06-20"

  async def test_merges_splintered_labels_into_one_counterparty(self, session: AsyncSession, ledger: Seeded) -> None:
    stats = await get_ledger_usage_stats(session, ledger.company_id, WINDOW)
    klarna = pattern(stats, "klarna")
    assert klarna["occurrences"] == 4
    assert (klarna["dominant_category"], klarna["dominant_category_count"]) == ("expense_bank_fees", 3)
    assert klarna["dominant_account_number"] == "6570"
    assert klarna["last_booked"] == "2026-06-10"
    sl = pattern(stats, "sl")
    assert (sl["occurrences"], sl["dominant_account_number"]) == (2, "5810")
    # No second Klarna, nothing from before the window and nothing linked to a storno.
    assert sorted(keys_of(stats)) == ["google", "klarna", "sl"]

  async def test_picks_the_expense_over_the_moms_of_a_reverse_charge(self, session: AsyncSession, ledger: Seeded) -> None:
    google = pattern(await get_ledger_usage_stats(session, ledger.company_id, WINDOW), "google")
    assert (google["occurrences"], google["dominant_account_number"]) == (2, "5420")

  async def test_lists_the_most_booked_counterparties_first(self, session: AsyncSession, ledger: Seeded) -> None:
    stats = await get_ledger_usage_stats(session, ledger.company_id, WINDOW)
    assert [p["occurrences"] for p in stats["counterparty_patterns"]] == [4, 2, 2]

  async def test_leaves_credit_notes_and_reversed_invoices_out_of_the_suppliers(self, session: AsyncSession, ledger: Seeded) -> None:
    stats = await get_ledger_usage_stats(session, ledger.company_id, WINDOW)
    suppliers = {p["supplier"]: p for p in stats["supplier_patterns"]}
    assert suppliers["Telia Sverige AB"] == {
      "supplier": "Telia Sverige AB",
      "invoices": 3,
      "last_invoice": "2026-06-25",
      "vat_treatment": "standard_25",
      "dominant_account_number": "6212",
      # By invoice, not by row.
      "dominant_account_count": 3,
    }
    assert (suppliers["Blandat AB"]["invoices"], suppliers["Blandat AB"]["dominant_account_count"]) == (2, 1)

  async def test_names_the_cost_account_never_moms_or_oresavrundning(self, session: AsyncSession, ledger: Seeded) -> None:
    stats = await get_ledger_usage_stats(session, ledger.company_id, WINDOW)
    dominant = {p["supplier"]: (p["invoices"], p["dominant_account_number"], p["dominant_account_count"]) for p in stats["supplier_patterns"]}
    assert dominant["Programvara AB"] == (3, "5420", 2)
    assert dominant["Momsrad AB"] == (1, "5420", 1)
    # Still listed, with no account to follow.
    assert dominant["Bara Moms AB"] == (1, None, 0)
    assert not [account for _, account, _ in dominant.values() if re.match(r"(19|244|26)|3740$", account or "")]

  async def test_reports_the_windows_vat_treatments_and_the_median_booking_lag(self, session: AsyncSession, ledger: Seeded) -> None:
    stats = await get_ledger_usage_stats(session, ledger.company_id, WINDOW)
    assert stats["vat_treatments_used"] == ["standard_25"]
    # From the posting (committed_at), not the entry date, which is the bank row's own.
    assert stats["median_booking_lag_days"] == 3

  async def test_every_section_of_a_company_without_data_is_empty(self, session: AsyncSession, ledger: Seeded) -> None:
    other = await seed_company(session)
    assert await get_ledger_usage_stats(session, other.company_id, WINDOW) == EMPTY

  async def test_the_same_merchant_in_another_company_does_not_bleed_in(self, session: AsyncSession, ledger: Seeded) -> None:
    other = await seed_company(session)
    await book_merchant(session, other, 1, "KLARNA AB", "expense_card_fees", date(2026, 6, 1), "6580")
    klarna = pattern(await get_ledger_usage_stats(session, other.company_id, WINDOW), "klarna")
    assert (klarna["occurrences"], klarna["dominant_category"], klarna["dominant_account_number"]) == (1, "expense_card_fees", "6580")

  async def test_an_outsider_reads_nothing(self, session: AsyncSession, ledger: Seeded) -> None:
    """Not in the TS suite: RLS hid the rows from a caller outside the company."""
    outsider = await seed_company(session)
    async with as_user(session, outsider.user_id):
      assert await get_ledger_usage_stats(session, ledger.company_id, WINDOW) == EMPTY
    async with as_user(session, ledger.user_id):
      assert (await get_ledger_usage_stats(session, ledger.company_id, WINDOW))["account_usage"]


@pytest_asyncio.fixture
async def unnamed_feed(session: AsyncSession) -> Seeded:
  """Bank rows most of which carry no merchant name."""
  s = await seed_company(session)
  day = date(2026, 6, 1)
  rows: list[tuple[str | None, str | None, str, str, str, date]] = [
    (None, "KORTKÖP SPOTIFY AB 2026-05-01", "SPOTIFY AB", "expense_software", "5420", date(2026, 5, 1)),
    (None, "Spotify AB", "Spotify", "expense_software", "5420", date(2026, 5, 31)),
    (None, "SPOTIFY AB", "Musik", "expense_software", "5420", date(2026, 6, 30)),
    ("", None, "Telia Sverige AB", "expense_telecom", "6212", day),
    ("SL", "KORTKÖP SL ACCESS", "Resa", "expense_travel", "5810", day),
    # Texts that name no one, and a key of one letter.
    *((None, raw, raw, "expense_other", "4010", day) for raw in ("INTERNET BET 4", "Insättning", "Autogiro", "J")),
    (None, LONG_TEXT, "Butik", "expense_other", "4010", day),
  ]
  for number, (merchant, original, description, category, account, booked) in enumerate(rows, 1):
    await book_merchant(session, s, number, merchant, category, booked, account, original_description=original, description=description)
  return s


class TestFeedsWithoutAMerchantName:
  async def test_reads_the_banks_text_then_the_description(self, session: AsyncSession, unnamed_feed: Seeded) -> None:
    stats = await get_ledger_usage_stats(session, unnamed_feed.company_id, WINDOW)
    spotify = pattern(stats, "spotify")
    assert (spotify["occurrences"], spotify["last_booked"], spotify["dominant_account_number"]) == (3, "2026-06-30", "5420")
    assert (spotify["dominant_category"], spotify["dominant_category_count"]) == ("expense_software", 3)
    telia = pattern(stats, "telia sverige")
    assert (telia["counterparty"], telia["occurrences"], telia["dominant_account_number"]) == ("Telia Sverige AB", 1, "6212")
    sl = pattern(stats, "sl")
    assert (sl["counterparty"], sl["occurrences"], sl["dominant_account_number"]) == ("SL", 1, "5810")
    # Not the renamed working title, nor the bank's text beside a merchant name.
    assert not [key for key in keys_of(stats) if key == "musik" or "access" in key]

  async def test_leaves_out_payment_method_texts_and_one_letter_keys(self, session: AsyncSession, unnamed_feed: Seeded) -> None:
    keys = keys_of(await get_ledger_usage_stats(session, unnamed_feed.company_id, WINDOW))
    for raw in ("INTERNET BET 4", "Insättning", "Autogiro"):
      assert not names_counterparty(raw), raw
      assert normalize_counterparty_name(raw) not in keys, raw
    assert "j" not in keys
    assert keys
    assert min(map(len, keys)) >= 2

  async def test_answers_the_templates_own_keys(self, session: AsyncSession, unnamed_feed: Seeded) -> None:
    keys = keys_of(await get_ledger_usage_stats(session, unnamed_feed.company_id, WINDOW))
    assert {normalize_counterparty_name(raw) for raw in ("KORTKÖP SPOTIFY AB 2026-05-01", "Telia Sverige AB", "SL", LONG_TEXT)} == set(keys)

  async def test_cuts_the_display_name_at_60_characters(self, session: AsyncSession, unnamed_feed: Seeded) -> None:
    stats = await get_ledger_usage_stats(session, unnamed_feed.company_id, WINDOW)
    long = pattern(stats, normalize_counterparty_name(LONG_TEXT))
    assert len(LONG_TEXT) > 60
    assert (long["counterparty"], long["occurrences"]) == (LONG_TEXT[:60], 1)
    shape = {
      "counterparty",
      "counterparty_key",
      "dominant_account_number",
      "dominant_category",
      "dominant_category_count",
      "last_booked",
      "occurrences",
    }
    assert all(p.keys() == shape and len(p["counterparty"]) <= 60 for p in stats["counterparty_patterns"])


class TestImportedVoucherCounterparty:
  async def extract(self, session: AsyncSession, raw: str | None) -> str | None:
    return await scalar(session, f"SELECT {imported_voucher_counterparty_sql('d.raw')} FROM (SELECT CAST(:raw AS text) AS raw) d", raw=raw)

  @pytest.mark.parametrize(
    ("raw", "name"),
    [
      ("Levfakt Telia Sverige AB (1234)", "Telia Sverige AB"),
      ("LEVBET Foo (Nord) AB (12)", "Foo (Nord) AB"),
      ("Kundfaktura Acme Konsult AB (1005)", "Acme Konsult AB"),
      ("Leverantörsfaktura från 42 Kommunens Energi AB, 112233", "Kommunens Energi AB"),
      ("Betalning till 1234-5678 Hälsopartner AB, 900001", "Hälsopartner AB"),
      ("Kundfaktura till 17 Anna Exempel, 400100", "Anna Exempel"),
      ("Faktura 1001 Exempel Konsult AB", "Exempel Konsult AB"),
      ("LEVERANTÖRSFAKTURA: Elgrossist Nord AB - 100200 - Inköp varor 25% moms", "Elgrossist Nord AB"),
    ],
  )
  async def test_takes_the_name_out_of_the_previous_systems_wrapper(self, session: AsyncSession, raw: str, name: str) -> None:
    assert await self.extract(session, raw) == name

  @pytest.mark.parametrize(
    ("raw", "name"),
    [
      ("ANTHROPIC* CLAUDE SUB", "ANTHROPIC* CLAUDE SUB"),
      ("Fakturaavgift Bank", "Fakturaavgift Bank"),
      ("Levfakt  (12)", None),
      ("Betalning Leverantörsfaktura V12", None),
      ("Faktura #5001 (OCR 9001)", None),
      ("Leverantörsfaktura: ", None),
      ("   ", None),
      (None, None),
    ],
  )
  async def test_keeps_a_plain_text_and_names_no_one_for_a_bare_wrapper(self, session: AsyncSession, raw: str | None, name: str | None) -> None:
    assert await self.extract(session, raw) == name


@pytest_asyncio.fixture
async def imported(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await session.execute(
    text("""
      INSERT INTO cash_accounts (company_id, ledger_account, currency, name, kind, card_issuer, card_last4, invoice_payee, is_primary, source)
      VALUES (:c, '2890', 'SEK', 'Företagskort', 'card', 'eurocard', ARRAY['3667'], false, false, 'manual')
    """),
    {"c": s.company_id},
  )
  voucher = 100

  async def book(description: str, day: date, *lines: Line) -> UUID:
    nonlocal voucher
    voucher += 1
    entry_id = await insert_posted_journal_entry(
      session, s, voucher_number=voucher, voucher_series="I", source_type="import", entry_date=day, description=description, lines=lines
    )
    await commit_checks(session)
    return entry_id

  # Supplier invoices through the reskontra, and their payments, one with an exchange difference.
  for number, day in (("101", date(2026, 5, 5)), ("102", date(2026, 6, 5)), ("103", date(2026, 6, 25))):
    await book(f"Levfakt Telia Sverige AB ({number})", day, debit("6212", 800), debit("2641", 200), credit("2440", 1000))
  await book("Levbet Telia Sverige AB (101)", date(2026, 5, 30), debit("2440", 1000), credit("1930", 1000))
  await book("Levbet Telia Sverige AB (102)", date(2026, 6, 30), debit("2440", 1000), debit("7960", 5), credit("1930", 1005))
  # Bought abroad under reverse charge, straight from the bank.
  abroad = [debit("6540", 500), debit("2645", 125), credit("2614", 125), credit("1930", 500)]
  await book("ANTHROPIC* CLAUDE SUB SAN FRANCISCO", date(2026, 5, 20), *abroad)
  await book("ANTHROPIC* CLAUDE SUB", date(2026, 6, 20), *abroad)
  # Sales through the reskontra and a customer's payment.
  sale = [debit("1510", 1250), credit("3041", 1000), credit("2611", 250)]
  await book("Kundfaktura Acme Konsult AB (5001)", date(2026, 5, 10), *sale)
  await book("Kundfaktura Acme Konsult AB (5002)", date(2026, 6, 10), *sale)
  await book("Kundbet Acme Konsult AB (5001)", date(2026, 6, 1), debit("1930", 1250), credit("1510", 1250))
  # Reverse charge in Sweden (byggtjänst).
  building = [debit("4425", 1000), debit("2647", 250), credit("2614", 250), credit("2440", 1000)]
  await book("Leverantörsfaktura från 77 Bygg Partner AB, F-123", date(2026, 5, 12), *building)
  await book("Leverantörsfaktura från 77 Bygg Partner AB, F-124", date(2026, 6, 12), *building)
  # 2641 alone: the rate is read off the amounts.
  for day in (date(2026, 5, 14), date(2026, 6, 14)):
    await book("Restaurang Kungen", day, debit("5831", 100), debit("2641", 12), credit("1930", 112))
  for day in (date(2026, 5, 16), date(2026, 6, 16)):
    await book("SPOTIFY", day, debit("6540", 100), debit("2641", 25), credit("2890", 125))
  # Import moms: the account is known, the treatment is not.
  goods = [debit("4010", 1000), debit("2641", 250), credit("2615", 250), credit("2440", 1000)]
  await book("Leverantörsfaktura: Speditören AB - 991 - Import", date(2026, 5, 18), *goods)
  await book("Leverantörsfaktura: Speditören AB - 992 - Import", date(2026, 6, 18), *goods)
  # Never patterns: an accrual, a bare wrapper, one before the window and a reversed one.
  await book("Periodisering hyra", date(2026, 6, 30), debit("1790", 500), credit("5010", 500))
  await book("Levfakt  (55)", date(2026, 6, 2), debit("4010", 100), credit("2440", 100))
  await book("Levfakt Gammal Leverantör AB (1)", date(2026, 2, 1), debit("4010", 100), credit("2440", 100))
  undone = await book("Levfakt Ångrad AB (9)", date(2026, 6, 3), debit("6110", 100), credit("2440", 100))
  storno = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=voucher + 1,
    entry_date=date(2026, 6, 4),
    description="Makulering",
    source_type="storno",
    reverses_id=undone,
    lines=[credit("6110", 100), debit("2440", 100)],
  )
  await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :storno WHERE id = :id"), {"storno": storno, "id": undone})
  await commit_checks(session)
  return s


class TestImportedCounterpartyPatterns:
  async def test_learns_the_booking_account_moms_and_settlement(self, session: AsyncSession, imported: Seeded) -> None:
    patterns = (await get_ledger_usage_stats(session, imported.company_id, WINDOW))["imported_counterparty_patterns"]
    assert [p["vouchers"] for p in patterns] == [3, 2, 2, 2, 2, 2, 2]
    fields = ("vouchers", "settled_via", "dominant_account_number", "dominant_account_count", "vat_treatment", "vat_treatment_count")
    assert {p["counterparty_key"]: tuple(p[f] for f in fields) for p in patterns} == {
      "telia sverige": (3, "payable", "6212", 3, "standard_25", 3),
      "acme konsult": (2, "receivable", "3041", 2, "standard_25", 2),
      "anthropic": (2, "bank", "6540", 2, "reverse_charge", 2),
      "bygg partner": (2, "payable", "4425", 2, "reverse_charge_domestic", 2),
      "restaurang kungen": (2, "bank", "5831", 2, "reduced_12", 2),
      "speditören": (2, "payable", "4010", 2, None, 0),
      "spotify": (2, "bank", "6540", 2, "standard_25", 2),
    }
    assert (patterns[0]["counterparty"], patterns[0]["last_booked"]) == ("Telia Sverige AB", "2026-06-25")
    # The most frequent text names it; a tie goes to the first.
    assert [p["counterparty"] for p in patterns if p["counterparty_key"] == "anthropic"] == ["ANTHROPIC* CLAUDE SUB"]

  async def test_never_learns_from_payments_accruals_bare_wrappers_or_reversed_verifikat(self, session: AsyncSession, imported: Seeded) -> None:
    stats = await get_ledger_usage_stats(session, imported.company_id, WINDOW)
    accounts = {p["dominant_account_number"] for p in stats["imported_counterparty_patterns"]}
    assert not accounts & {"2440", "1510", "1930", "7960", "2890"}
    keys = keys_of(stats, "imported_counterparty_patterns")
    for absent in ("levfakt", "periodisering hyra", "gammal leverantör", "ångrad"):
      assert not [key for key in keys if absent in key], absent
    late = await get_ledger_usage_stats(session, imported.company_id, date(2026, 6, 1))
    assert [p["vouchers"] for p in late["imported_counterparty_patterns"] if p["counterparty_key"] == "telia sverige"] == [2]

  async def test_keys_an_imported_counterparty_as_a_bank_row_and_a_template(self, session: AsyncSession, imported: Seeded) -> None:
    stats = await get_ledger_usage_stats(session, imported.company_id, WINDOW)
    keys = keys_of(stats, "imported_counterparty_patterns")
    for raw in ("Telia Sverige AB", "ANTHROPIC* CLAUDE SUB", "Bygg Partner AB", "SPOTIFY"):
      assert normalize_counterparty_name(raw) in keys, raw
    # An import adds no bank-row pattern.
    assert stats["counterparty_patterns"] == []

  async def test_reads_the_asked_company_only(self, session: AsyncSession, imported: Seeded) -> None:
    other = await seed_company(session)
    assert (await get_ledger_usage_stats(session, other.company_id, WINDOW))["imported_counterparty_patterns"] == []
