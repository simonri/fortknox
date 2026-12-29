"""A BG Max file's deposits attached to their bank rows (port of src/lib/import/bgmax/__tests__/attach.test.ts, 17 cases). The
matching is pure; the attaching runs against stored bank rows, open invoices and the company's own bankgiro where the TS mocked
them. Only the two bookings are faked, as there."""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices import customer_payment_auto_book as auto_book
from api.models.user import User
from api.sie import service as sie_service
from api.sie.bgmax.attach import DepositMatch, attach_bg_max_deposits, match_deposits_to_rows
from api.sie.bgmax.parser import parse_bg_max
from api.tests.banking.conftest import insert_transaction, refuse
from api.tests.import_export.arcim import Fake, Fakes
from api.tests.import_export.bgmax_file import OTHER_BG, OWN_BG, OWN_BG_DIGITS, september_file
from api.tests.reports.conftest import Books
from api.transactions.giro_counterparty import build_giro_register
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def deposits() -> list[dict[str, Any]]:
  return parse_bg_max(september_file())["deposits"]


BANK_ROWS: dict[str, dict[str, Any]] = {
  # SEB / Open Payments: the giro and the deposit serial number.
  "seb": {"date": "2026-09-14", "amount": 1500, "description": f"BG {OWN_BG} 00012"},
  # Swedbank PSD2: no text but the phrase; the bankgiro arrives as the reference.
  "swedbank": {"date": "2026-09-15", "amount": 200, "description": "Bankgiro inbetalning", "reference": OWN_BG_DIGITS},
  # Booked a day after Bankgirot's payment date, in words only.
  "worded": {"date": "2026-09-17", "amount": 750, "description": "BANKGIRO INBET"},
  # Same date and amount as deposit 1, but not a bankgiro deposit / another bankgiro.
  "swish": {"date": "2026-09-14", "amount": 1500, "description": "Swish från Anna", "merchant_name": "Anna"},
  "other-bg": {"date": "2026-09-14", "amount": 1500, "description": f"BG {OTHER_BG} 00012"},
}
"""The bank rows the deposits are, as three banks print them, and rows that are not."""


def row(id_: str, day: str, amount: int, description: str, **columns: Any) -> dict[str, Any]:
  return {"id": id_, "date": day, "amount": amount, "description": description, "original_description": description, "currency": "SEK", **columns}


ROWS = [
  row(id_, bank["date"], bank["amount"], bank["description"], reference=bank.get("reference"), merchant_name=bank.get("merchant_name"))
  for id_, bank in BANK_ROWS.items()
]
REGISTER = build_giro_register({"own": [{"bankgiro": OWN_BG_DIGITS}], "suppliers": []})


def matched(of: Sequence[dict[str, Any]], rows: Sequence[dict[str, Any]], accounts: Sequence[set[str] | None] | None = None) -> list[Any]:
  return [match.row["id"] if match.row else match.status for match in match_deposits_to_rows(of, rows, REGISTER, accounts)]


class TestWhichRowIsTheDeposit:
  def test_finds_each_deposits_bank_row_by_amount_bankgiro_and_date_and_leaves_a_deposit_with_no_row_out(self) -> None:
    assert matched(deposits(), ROWS) == ["seb", "swedbank", "worded", "no_row"]

  def test_never_takes_a_row_read_as_another_bankgiro_or_a_row_that_does_not_say_bankgiro(self) -> None:
    assert matched(deposits()[:1], ROWS[1:]) == ["no_row"]

  def test_takes_a_row_that_says_autogiro(self) -> None:
    assert matched(deposits()[2:3], [row("autogiro", "2026-09-16", 750, "AUTOGIRO INSÄTTNING")]) == ["autogiro"]

  @pytest.mark.parametrize(("day", "found"), [("2026-09-20", "no_row"), ("2026-09-19", "late"), ("2026-09-13", "late"), ("2026-09-12", "no_row")])
  def test_takes_no_row_further_than_three_days_from_the_payment_date(self, day: str, found: str) -> None:
    assert matched(deposits()[2:3], [row("late", day, 750, "BANKGIRO INBET")]) == [found]

  def test_prefers_the_row_that_prints_the_deposit_serial_number_over_an_equally_dated_one(self) -> None:
    assert matched(deposits()[:1], [row("bare", "2026-09-14", 1500, f"BG {OWN_BG}"), ROWS[0]]) == ["seb"]

  def test_leaves_a_deposit_ambiguous_when_two_rows_fit_it_equally_well(self) -> None:
    twins = [row(id_, "2026-09-16", 750, "BANKGIRO INBET") for id_ in ("a", "b")]
    assert match_deposits_to_rows(deposits()[2:3], twins, REGISTER) == [DepositMatch("ambiguous", candidates=2)]

  def test_pairs_deposits_that_look_the_same_with_as_many_rows_that_look_the_same(self) -> None:
    same = deposits()[2]
    twins = [same, {**same, "payments": [{**same["payments"][0], "payer_name": "Någon Annan AB"}]}]
    assert matched(twins, [row(id_, "2026-09-16", 750, "BANKGIRO INBET") for id_ in ("b", "a")]) == ["a", "b"]

  def test_lets_the_deposit_that_fits_a_row_best_claim_it_first(self) -> None:
    # Two 750,00 deposits on the 16th and the 17th; only the 17th's row has synced.
    sixteenth = deposits()[2]
    assert matched([sixteenth, {**sixteenth, "date": "2026-09-17", "serial": "00016"}], [ROWS[2]]) == ["no_row", "worded"]

  def test_gives_a_row_that_names_a_deposits_reference_or_payer_to_that_deposit(self) -> None:
    """Added in the port: what pairTier's cases in the camt.054 suite show, on BG Max rows."""
    same = deposits()[2]
    twins = [same, {**same, "payments": [{**same["payments"][0], "reference": "20016", "payer_name": "Någon Annan AB"}]}]
    rows = [row("a", "2026-09-16", 750, "BANKGIRO INBET Någon Annan AB"), row("b", "2026-09-16", 750, "BANKGIRO INBET 10041")]
    assert matched(twins, rows) == ["b", "a"]
    assert matched(twins[:1], [rows[0], row("c", "2026-09-16", 750, "BANKGIRO INBET")]) == ["ambiguous"]


type World = Books


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  """The company with its bankgiro and the four open invoices. OCR = the invoice number's digits plus a Luhn check digit:
  1001 -> 10017, 1002 -> 10025, 1003 -> 10033, 1004 -> 10041."""
  books = Books(session, company, user.id, uuid4())
  await books.settings(bankgiro=OWN_BG)
  kund = await books.insert("customers", name="Kund AB", org_number="5560160680", customer_type="swedish_business")
  bolaget = await books.insert("customers", name="Bolaget i Norr AB", org_number="5591234567", customer_type="swedish_business")
  for customer, number, total in ((kund, "1001", 500), (bolaget, "1002", 1000), (kund, "1003", 250), (await books.customer("Fjärde Kunden AB"), "1004", 750)):
    await books.invoice(customer, number, total, remaining_amount=total)
  return books


async def bank_rows(world: World, *names: str) -> dict[str, str]:
  """The named bank rows stored (all of them by default), by name."""
  return {
    name: str(
      await insert_transaction(
        world.session,
        world.company_id,
        world.user_id,
        **{**bank, "date": date.fromisoformat(bank["date"]), "original_description": bank["description"]},
      )
    )
    for name, bank in BANK_ROWS.items()
    if not names or name in names
  }


async def attach(world: World, of: Sequence[dict[str, Any]] | None = None, *, apply: bool = True) -> dict[str, Any]:
  return await attach_bg_max_deposits(world.session, company_id=world.company_id, user_id=world.user_id, deposits=deposits() if of is None else of, apply=apply)


async def _all(world: World, sql: str, **params: Any) -> list[Any]:
  return list((await world.session.execute(text(sql), {"c": world.company_id, **params})).all())


async def parts(world: World) -> dict[str, list[Any]]:
  rows = await _all(
    world,
    """SELECT p.transaction_id, p.amount, p.reference, i.invoice_number, p.suggestion_reason, p.counterparty_name, p.counterparty_org_number,
              p.provider_part_id, p.invoice_numbers, p.message
         FROM bank_transaction_parts p LEFT JOIN invoices i ON i.id = p.suggested_invoice_id WHERE p.company_id = :c ORDER BY p.seq""",
  )
  by_row: dict[str, list[Any]] = {}
  for stored in rows:
    by_row.setdefault(str(stored.transaction_id), []).append(stored)
  return by_row


async def hints(world: World) -> dict[str, tuple[str | None, str | None]]:
  """Per bank row with one: the method and the invoice suggested."""
  rows = await _all(
    world,
    """SELECT t.id, t.potential_match_method AS method, i.invoice_number FROM transactions t LEFT JOIN invoices i ON i.id = t.potential_invoice_id
       WHERE t.company_id = :c AND (t.potential_match_method IS NOT NULL OR t.potential_invoice_id IS NOT NULL)""",
  )
  return {str(r.id): (r.method, r.invoice_number) for r in rows}


async def match_log(world: World) -> set[tuple[str, str, str, str | None]]:
  rows = await _all(
    world,
    """SELECT l.transaction_id, l.action, l.match_method, i.invoice_number FROM payment_match_log l JOIN transactions t ON t.id = l.transaction_id
       LEFT JOIN invoices i ON i.id = l.invoice_id WHERE t.company_id = :c""",
  )
  return {(str(r.transaction_id), r.action, r.match_method, r.invoice_number) for r in rows}


@pytest.mark.asyncio
class TestAttaching:
  async def test_previews_without_writing_anything(self, world: World) -> None:
    await bank_rows(world)
    summary = await attach(world, apply=False)
    assert {k: v for k, v in summary.items() if k != "outcomes"} == {
      "applied": False,
      "deposits": 4,
      "payments": 6,
      "matched_deposits": 3,
      "matched_payments": 5,
      "suggested_payments": 0,
      "ready_rows": 0,
      "booked_rows": 0,
      "no_row": 1,
      "ambiguous": 0,
    }
    assert (await parts(world), await hints(world), await match_log(world)) == ({}, {}, set())

  async def test_stores_each_payment_as_a_part_of_its_bank_row_and_proposes_the_invoice_its_ocr_names(self, world: World) -> None:
    ids = await bank_rows(world)
    before = await _all(world, "SELECT id, amount, date, description, original_description FROM transactions WHERE company_id = :c ORDER BY id")
    summary = await attach(world)

    stored = await parts(world)
    assert set(stored) == {ids["seb"], ids["swedbank"], ids["worded"]}
    # Deposit 1: two payers, both resolved, summing to the row: one batch allocation.
    first, second = stored[ids["seb"]]
    assert first[1:8] == (500, "10017", "1001", "ocr_exact", "Kund AB", "5560160680", "000000000101")
    assert (second.amount, second.reference, second.invoice_number, second.invoice_numbers, second.message) == (
      *(1000, "Faktura 1002", "1002", ["10025"]),
      "Tack för leveransen",
    )
    # Deposit 2: the deduction is a negative part that pays no invoice.
    assert [(p.amount, p.invoice_number) for p in stored[ids["swedbank"]]] == [(250, "1003"), (-50, None)]
    # Deposit 3: one payment for one invoice.
    assert [(p.amount, p.invoice_number) for p in stored[ids["worded"]]] == [(750, "1004")]

    # The complete split marks its row; the single payment becomes the row's one-click match.
    assert await hints(world) == {ids["seb"]: ("bankgiro_split", None), ids["worded"]: (None, "1004")}
    assert await match_log(world) == {
      (ids["seb"], "auto_suggested", "bankgiro_split", None),
      (ids["worded"], "auto_suggested", "bgmax_ocr_exact", "1004"),
    }
    # Never a new bank row, never the row's own amount, date or text.
    assert await _all(world, "SELECT id, amount, date, description, original_description FROM transactions WHERE company_id = :c ORDER BY id") == before

    counts = ("applied", "matched_deposits", "matched_payments", "suggested_payments", "ready_rows", "booked_rows", "no_row")
    assert tuple(summary[k] for k in counts) == (True, 3, 5, 4, 2, 0, 1)
    assert summary["outcomes"][0] == {
      "date": "2026-09-14",
      "amount": 1500,
      "bankgiro": OWN_BG,
      "payments": 2,
      "status": "matched",
      "transaction_id": ids["seb"],
      "suggested": 2,
    }
    assert [summary["outcomes"][3][k] for k in ("date", "amount", "status", "transaction_id")] == ["2026-09-30", 999, "no_row", None]

  async def test_a_deposit_with_no_bank_row_writes_nothing_and_attaches_once_the_row_has_synced(self, world: World) -> None:
    await bank_rows(world)
    assert (await attach(world, deposits()[3:]))["matched_deposits"] == 0
    assert await parts(world) == {}
    late = await insert_transaction(world.session, world.company_id, world.user_id, amount=999, tx_date=date(2026, 9, 30), description=f"BG {OWN_BG} 00015")
    assert (await attach(world, deposits()[3:]))["matched_deposits"] == 1
    assert [(p.amount, p.reference, p.invoice_number) for p in (await parts(world))[str(late)]] == [(999, None, None)]

  async def test_is_idempotent_the_same_file_again_writes_the_same_split_and_no_second_hint(self, world: World) -> None:
    await bank_rows(world)
    await attach(world)
    first, hinted = await parts(world), await hints(world)
    assert (await attach(world))["ready_rows"] == 2
    assert (await parts(world), await hints(world)) == (first, hinted)
    logged = await _all(world, "SELECT 1 FROM payment_match_log WHERE match_method = 'bgmax_ocr_exact'")
    assert len(logged) == 1

  @pytest.mark.parametrize("decided", ["is_ignored", "journal_entry_id"])
  async def test_stores_the_split_of_a_booked_row_without_proposing_invoices(self, world: World, decided: str) -> None:
    ids = await bank_rows(world, "seb")
    if decided == "is_ignored":
      await _set(world, ids["seb"], is_ignored=True)
    else:
      await _set(world, ids["seb"], journal_entry_id=uuid4())
    await attach(world, deposits()[:1])
    assert [p.invoice_number for p in (await parts(world))[ids["seb"]]] == [None, None]
    assert await hints(world) == {}

  async def test_a_row_that_already_carries_a_suggestion_keeps_it(self, world: World) -> None:
    """Added in the port: the hint of another invoice, or of a verifikat, stands and the row is not counted as ready."""
    ids = await bank_rows(world, "worded")
    await _set(world, ids["worded"], potential_journal_entry_id=uuid4(), potential_match_method="auto_exact", potential_match_confidence=0.9)
    assert (await attach(world, deposits()[2:3]))["ready_rows"] == 0
    assert await hints(world) == {ids["worded"]: ("auto_exact", None)}

  async def test_fails_the_call_when_the_split_write_is_refused(self, world: World) -> None:
    await bank_rows(world, "seb")
    await attach(world, deposits()[:1])
    async with refuse(world.session, "bank_transaction_parts", "DELETE"):
      with pytest.raises(RuntimeError, match="bank_transaction_parts delete refused"):
        await attach(world, deposits()[:1])

  async def test_a_deposit_on_a_named_account_takes_only_that_accounts_row(self, world: World) -> None:
    """Added in the port: depositAccounts, against stored cash accounts. The Autogiro doors enter through api.sie.service."""
    iban = "SE4550000000058398257466"
    account = await world.insert("cash_accounts", name="Företagskonto", ledger_account="1930", currency="SEK", iban=iban)
    other = await world.insert("cash_accounts", name="Sparkonto", ledger_account="1940", currency="SEK", iban="SE3550000000054910000003")
    ids = await bank_rows(world, "swish")
    entry = {**deposits()[0], "bankgiro": None, "booked": True, "account": {"iban": iban, "clearing": None, "account_number": None}}

    async def found() -> str | None:
      options = {"company_id": world.company_id, "user_id": world.user_id, "deposits": [entry], "apply": False}
      return (await sie_service.attach_bg_max_deposits(world.session, **options))["outcomes"][0]["transaction_id"]

    assert await found() is None
    await _set(world, ids["swish"], cash_account_id=UUID(account))
    assert await found() == ids["swish"]
    await _set(world, ids["swish"], cash_account_id=UUID(other))
    assert await found() is None
    # Not even a row that says bankgiro.
    ids |= await bank_rows(world, "seb")
    await _set(world, ids["seb"], cash_account_id=UUID(other))
    assert await found() is None
    await _set(world, ids["seb"], cash_account_id=None)
    assert await found() == ids["seb"]


async def _set(world: World, transaction_id: str, **columns: Any) -> None:
  """The row's state written past the triggers: its verifikat exists nowhere."""
  await world.session.execute(text("SET LOCAL session_replication_role = replica"))
  sets = ", ".join(f"{name} = :{name}" for name in columns)
  await world.session.execute(text(f"UPDATE transactions SET {sets} WHERE id = CAST(:t AS uuid)"), {**columns, "t": transaction_id})
  await world.session.execute(text("SET LOCAL session_replication_role = origin"))


@pytest.mark.asyncio
class TestWithAutoBookCustomerPayments:
  """crm#2226."""

  @pytest.fixture
  def booking(self, monkeypatch: pytest.MonkeyPatch) -> Fakes:
    return Fakes(monkeypatch)

  @staticmethod
  async def switch_on(world: World) -> None:
    await world.session.execute(text("UPDATE company_settings SET auto_book_customer_payments = true WHERE company_id = :c"), {"c": world.company_id})

  @staticmethod
  async def invoice_id(world: World, number: str) -> str:
    [found] = await _all(world, "SELECT id FROM invoices WHERE company_id = :c AND invoice_number = :n", n=number)
    return str(found.id)

  async def test_books_the_payment_whose_ocr_names_its_invoice_instead_of_hinting_it(self, world: World, booking: Fakes) -> None:
    payment: Fake = booking.patch(auto_book, "auto_book_customer_payment", {"ok": True, "journalEntryId": "je-1"})
    split: Fake = booking.patch(auto_book, "auto_book_split_deposit", {"ok": True})
    await self.switch_on(world)
    ids = await bank_rows(world)
    summary = await attach(world)
    # Deposit 3: one payment, OCR 10041 for invoice 1004.
    [(args, _)] = payment.calls
    assert args[:2] == (world.company_id, world.user_id)
    assert (args[3]["id"], args[4]) == (ids["worded"], {"id": await self.invoice_id(world, "1004")})
    # Deposit 1 names invoice 1002 in a message, not by OCR: it stays a suggestion.
    assert split.calls == []
    assert await hints(world) == {ids["seb"]: ("bankgiro_split", None)}
    assert (summary["ready_rows"], summary["booked_rows"]) == (1, 1)

  async def test_books_a_complete_split_whose_every_part_names_its_invoice_by_ocr(self, world: World, booking: Fakes) -> None:
    booking.patch(auto_book, "auto_book_customer_payment", {"ok": False, "code": "INVOICE_PAID_NO_FISCAL_PERIOD"})
    split: Fake = booking.patch(auto_book, "auto_book_split_deposit", {"ok": True, "journalEntryId": "je-split"})
    await self.switch_on(world)
    ids = await bank_rows(world)
    # The second payer writes its OCR this time.
    first, *others = deposits()
    first["payments"][1] |= {"reference": "10025", "extra_references": []}
    summary = await attach(world, [first, *others])
    [(args, _)] = split.calls
    assert (args[0]["company_id"], args[0]["user_id"], args[1]) == (world.company_id, world.user_id, ids["seb"])
    assert args[2] == [
      {"invoice_id": await self.invoice_id(world, "1001"), "amount": 500},
      {"invoice_id": await self.invoice_id(world, "1002"), "amount": 1000},
    ]
    # The single payment's booking was refused: it keeps its hint.
    assert (await hints(world))[ids["worded"]] == (None, "1004")
    assert (summary["booked_rows"], summary["ready_rows"]) == (1, 1)

  async def test_books_nothing_with_the_switch_off(self, world: World, booking: Fakes) -> None:
    fakes: list[Fake] = [booking.patch(auto_book, name, {"ok": True}) for name in ("auto_book_customer_payment", "auto_book_split_deposit")]
    await bank_rows(world)
    summary = await attach(world)
    assert [fake.calls for fake in fakes] == [[], []]
    assert (summary["ready_rows"], summary["booked_rows"]) == (2, 0)
