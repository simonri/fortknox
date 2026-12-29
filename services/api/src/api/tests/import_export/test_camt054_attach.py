"""The bank's camt.054 notification through the deposit attachment (port of src/lib/import/camt054/__tests__/attach.test.ts, 17
cases): which bank row an entry is, with the account the notification names as evidence, and what is written. The attachment's own
rules (the date window, ties, idempotence) are tested with BG Max in test_bgmax_attach.py."""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.sie.bgmax.attach import DepositMatch, attach_bg_max_deposits, match_deposits_to_rows
from api.sie.camt054.parser import parse_camt054
from api.tests.banking.conftest import insert_transaction
from api.tests.import_export.bgmax_file import OTHER_BG, OWN_BG, OWN_BG_DIGITS
from api.tests.import_export.camt054_file import OWN_IBAN, Structured, december_file, document, entry, notification, payment
from api.tests.reports.conftest import Books
from api.transactions.giro_counterparty import build_giro_register
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

REGISTER = build_giro_register({"own": [{"bankgiro": OWN_BG_DIGITS}], "suppliers": []})
OWN_ACCOUNT, OTHER_ACCOUNT = "ca-own", "ca-other"
ALFA, BETA = ("Alfa Bygg AB", "10017"), ("Beta Måleri AB", "20025")


def december() -> dict[str, Any]:
  """The 1 500,00 entry of 1 December with its three payments."""
  [deposit] = parse_camt054(december_file())["deposits"]
  return dict(deposit)


def bare(value_date: str | None = None, payer: tuple[str, str] = ("Kund AB", "10017")) -> dict[str, Any]:
  """A 500,00 entry of 1 December with a single payment and no receiving bankgiro."""
  name, ocr = payer
  paid = payment("500.00", Structured(ocr=ocr), receiver_bankgiro=None, payer_name=name)
  [deposit] = parse_camt054(document(notification(entry("500.00", "2026-12-01", paid, value_date=value_date))))["deposits"]
  return dict(deposit)


def row(id_: str, description: str = "Insättning", *, day: str = "2026-12-01", amount: int = 500, **columns: Any) -> dict[str, Any]:
  stored = {"id": id_, "date": day, "amount": amount, "currency": "SEK", "cash_account_id": OWN_ACCOUNT}
  return {**stored, "description": description, "original_description": description, **columns}


def match(deposits: Sequence[dict[str, Any]], rows: Sequence[dict[str, Any]], *, on_account: bool = True) -> list[DepositMatch]:
  accounts = [{OWN_ACCOUNT} for _ in deposits] if on_account else None
  return match_deposits_to_rows(deposits, rows, REGISTER, accounts)


def ids(matches: Sequence[DepositMatch]) -> list[str]:
  return [m.row["id"] if m.row else m.status for m in matches]


class TestWhichRowIsTheEntry:
  def test_takes_the_row_on_the_notifications_account_booked_that_day_whatever_its_text_says(self) -> None:
    assert ids(match([bare()], [row("plain")])) == ["plain"]
    # Without an account to go by, such a row is not evidence enough.
    assert ids(match([bare()], [row("plain")], on_account=False)) == ["no_row"]

  def test_takes_such_a_row_on_the_value_date_too_but_on_no_other_day(self) -> None:
    next_day = row("next", day="2026-12-02")
    assert ids(match([bare()], [next_day])) == ["no_row"]
    assert ids(match([bare("2026-12-02")], [next_day])) == ["next"]

  def test_never_takes_a_row_on_another_account_even_one_that_says_bankgiro(self) -> None:
    elsewhere = row("elsewhere", "BANKGIRO INBET", amount=1500, cash_account_id=OTHER_ACCOUNT)
    assert ids(match([december()], [elsewhere])) == ["no_row"]
    # The same row is the deposit when the source names no account.
    assert ids(match([december()], [elsewhere], on_account=False)) == ["elsewhere"]

  def test_reads_a_row_with_no_account_by_its_bankgiro_wording_on_the_entrys_day(self) -> None:
    assert ids(match([december()], [row("unbound", "BANKGIRO INBET", amount=1500, cash_account_id=None)])) == ["unbound"]

  def test_reads_a_row_through_one_of_the_companys_bankgiros_and_never_another_giros_row(self) -> None:
    assert ids(match([bare()], [row("own", f"BG {OWN_BG} 00012")])) == ["own"]
    assert ids(match([december()], [row("other", f"BG {OTHER_BG} 00012", amount=1500)])) == ["no_row"]

  def test_takes_no_row_on_another_day_than_the_booking_or_value_date_whatever_the_row_says(self) -> None:
    # The entry's own row has not synced; a bankgiro deposit of the same amount sits two days later.
    assert ids(match([bare()], [row("nearby", f"BG {OWN_BG} 00014", day="2026-12-03")])) == ["no_row"]
    assert ids(match([december()], [row("worded", "BANKGIRO INBET", day="2026-12-02", amount=1500)])) == ["no_row"]
    # A value date far from the booking date is still the entry's day.
    assert ids(match([bare("2026-12-08")], [row("far", day="2026-12-08")])) == ["far"]

  def test_gives_each_of_two_entries_with_different_value_dates_its_own_row_in_either_order(self) -> None:
    first, second = bare("2026-12-01"), bare("2026-12-02")
    rows = [row("first"), row("second", day="2026-12-02")]
    assert ids(match([first, second], rows)) == ["first", "second"]
    assert ids(match([second, first], rows)) == ["second", "first"]

  def test_prefers_the_row_that_says_bankgiro_over_one_that_only_sits_on_the_account(self) -> None:
    assert ids(match([december()], [row("plain", amount=1500), row("worded", "Bankgiro inbetalning", amount=1500)])) == ["worded"]

  def test_leaves_an_entry_ambiguous_when_two_rows_on_the_account_fit_it_equally_well(self) -> None:
    assert match([bare()], [row("a"), row("b")]) == [DepositMatch("ambiguous", candidates=2)]

  def test_takes_the_row_that_carries_the_entrys_reference_when_two_rows_fit_equally_well(self) -> None:
    assert ids(match([bare()], [row("blank"), row("referenced", reference="10017")])) == ["referenced"]
    assert ids(match([bare()], [row("blank"), row("in-text", "Insättning ref 10017")])) == ["in-text"]

  def test_pairs_entries_of_the_same_day_and_amount_with_the_rows_that_name_their_payers_or_references(self) -> None:
    entries = [bare(payer=ALFA), bare(payer=BETA)]
    named = [row("beta", "Insättning Beta Måleri AB"), row("alfa", merchant_name="ALFA BYGG AB")]
    assert ids(match(entries, named)) == ["alfa", "beta"]
    assert ids(match(entries[::-1], named)) == ["beta", "alfa"]
    assert ids(match(entries, [row("20025", reference="20025"), row("10017", reference="10017")])) == ["10017", "20025"]

  def test_leaves_such_entries_ambiguous_when_the_rows_differ_and_say_nothing_that_tells_which_is_which(self) -> None:
    entries = [bare(payer=ALFA), bare(payer=BETA)]
    x = row("x", "Insättning 1")
    assert match(entries, [x, row("y", "Insättning 2")]) == [DepositMatch("ambiguous", candidates=2)] * 2
    # One of them names its payer: that entry is settled, and the other takes the row that is left.
    assert ids(match(entries, [x, row("beta", "Insättning Beta Måleri AB")])) == ["x", "beta"]

  def test_pairs_entries_that_look_the_same_with_as_many_rows_that_say_the_same_thing_in_order(self) -> None:
    assert ids(match([bare(payer=ALFA), bare(payer=BETA)], [row("b"), row("a")])) == ["a", "b"]


@pytest.mark.asyncio
class TestAttaching:
  @pytest_asyncio.fixture
  async def world(self, session: AsyncSession, company: UUID, user: User) -> Books:
    """The company's bankgiro, its two cash accounts and three open invoices. OCR = the number's digits plus a Luhn check digit."""
    books = Books(session, company, user.id, uuid4())
    await books.settings(bankgiro=OWN_BG)
    for customer, org_number, number, total in (
      ("Kund AB", "5560160680", "1001", 500),
      ("Fjärde Kunden AB", None, "1004", 750),
      ("Bolaget i Norr AB", "5591234567", "1005", 250),
    ):
      customer_id = await books.insert("customers", name=customer, org_number=org_number, customer_type="swedish_business")
      await books.invoice(customer_id, number, total, remaining_amount=total)
    return books

  async def bank_row(self, world: Books, amount: int, *, day: date = date(2026, 12, 1), iban: str = OWN_IBAN, ledger: str = "1930") -> str:
    """An "Insättning" on the cash account with the IBAN."""
    account = await world.insert("cash_accounts", name=f"Konto {ledger}", ledger_account=ledger, currency="SEK", iban=iban)
    columns = {"amount": amount, "tx_date": day, "description": "Insättning", "original_description": "Insättning"}
    return str(await insert_transaction(world.session, world.company_id, world.user_id, cash_account_id=UUID(account), **columns))

  async def attach(self, world: Books, deposit: dict[str, Any], *, apply: bool = True) -> dict[str, Any]:
    options = {"company_id": world.company_id, "user_id": world.user_id, "deposits": [deposit]}
    return await attach_bg_max_deposits(world.session, **options, apply=apply, source="camt054")

  async def all(self, world: Books, sql: str) -> list[tuple[Any, ...]]:
    return [tuple(found) for found in await world.session.execute(text(sql), {"c": world.company_id})]

  async def test_finds_the_row_through_the_notifications_account_and_stores_each_payment_as_a_part(self, world: Books) -> None:
    await self.bank_row(world, 1500, iban="SE3550000000054910000003", ledger="1940")
    plain = await self.bank_row(world, 1500)
    summary = await self.attach(world, december())

    parts = await self.all(
      world,
      """SELECT p.transaction_id::text, p.seq, p.amount, p.reference, p.counterparty_name, p.counterparty_org_number, p.message, p.provider_part_id,
                i.invoice_number
           FROM bank_transaction_parts p LEFT JOIN invoices i ON i.id = p.suggested_invoice_id WHERE p.company_id = :c ORDER BY p.seq""",
    )
    assert parts == [
      (plain, 1, 500, "10017", "Kund AB", None, None, "492950108394", "1001"),
      (plain, 2, 750, "1004", "Fjärde Kunden AB", None, "Faktura 1004", "492950108395", "1004"),
      (plain, 3, 250, None, "Bolaget i Norr AB", "5591234567", None, "492950108396", "1005"),
    ]
    assert await self.all(world, "SELECT suggestion_reason FROM bank_transaction_parts WHERE company_id = :c AND seq = 1") == [("ocr_exact",)]
    # Every payment resolved and they sum to the row: one batch allocation. No bank row is ever created.
    hints = "SELECT potential_match_method, potential_match_confidence::float, potential_invoice_id, potential_supplier_invoice_id FROM transactions"
    assert sorted(await self.all(world, f"{hints} WHERE company_id = :c"), key=str) == [("bankgiro_split", 0.95, None, None), (None, None, None, None)]
    counts = ("applied", "deposits", "payments", "matched_deposits", "suggested_payments", "ready_rows", "no_row")
    assert tuple(summary[key] for key in counts) == (True, 1, 3, 1, 3, 1, 0)
    [outcome] = summary["outcomes"]
    assert (outcome["bankgiro"], outcome["status"], outcome["transaction_id"]) == (OWN_BG, "matched", plain)

  async def test_gives_a_single_payment_its_rows_one_click_match_and_logs_where_it_came_from(self, world: Books) -> None:
    plain = await self.bank_row(world, 500)
    summary = await self.attach(world, bare())
    hinted = "SELECT t.id::text, i.invoice_number FROM transactions t JOIN invoices i ON i.id = t.potential_invoice_id WHERE t.company_id = :c"
    assert await self.all(world, hinted) == [(plain, "1001")]
    logged = """SELECT l.transaction_id::text, l.action, l.match_method, i.invoice_number
                  FROM payment_match_log l JOIN invoices i ON i.id = l.invoice_id WHERE i.company_id = :c"""
    assert await self.all(world, logged) == [(plain, "auto_suggested", "camt054_ocr_exact", "1001")]
    assert summary["ready_rows"] == 1
    assert (summary["outcomes"][0]["bankgiro"], summary["outcomes"][0]["status"]) == (None, "matched")

  async def test_reads_the_bank_rows_of_the_value_date_too(self, world: Books) -> None:
    late = await self.bank_row(world, 500, day=date(2026, 12, 10))
    assert (await self.attach(world, bare("2026-12-10"), apply=False))["outcomes"][0]["transaction_id"] == late
    assert (await self.attach(world, bare(), apply=False))["no_row"] == 1

  async def test_previews_without_writing_and_reports_an_entry_whose_row_has_not_synced(self, world: Books) -> None:
    summary = await self.attach(world, december(), apply=False)
    assert (summary["applied"], summary["matched_deposits"], summary["no_row"]) == (False, 0, 1)
    assert await self.all(world, "SELECT 1 FROM bank_transaction_parts WHERE company_id = :c") == []
