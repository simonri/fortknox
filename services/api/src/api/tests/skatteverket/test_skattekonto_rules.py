"""Which counter account a skattekonto event books on, over the rules the migrations seed: the resolver behind the booking and the
list's suggestion alike (__tests__/skattekonto-booking.test.ts and the suggestions of skattekonto-booking-batch.test.ts)."""

from decimal import Decimal
from typing import Any

import pytest
from api.accounts import account_balance
from api.accounts.bas_reference import get_bas_reference
from api.salary.agi import avgifter_liability_account
from api.skatteverket import skattekonto_rules
from api.skatteverket.skattekonto_rules import CounterAccount, SkattekontoEvent, attach_booking_suggestions, load_rule_context
from api.tests.banking.conftest import insert_cash_account
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks

pytestmark = pytest.mark.asyncio

REFUND = "Moms juli 2026 - sept 2026"
KVITTNING = "Kvittning av utbetalning för rot- och rutarbeten"
DRAW = "Arbetsgivaravgift sept 2026"


async def resolve(books: SkattekontoBooks, text: str, belopp: Any = None, on: str | None = None) -> CounterAccount | str:
  ctx = await load_rule_context(books.session, books.seeded.company_id)
  return await ctx.resolve(SkattekontoEvent(text, None if belopp is None else Decimal(str(belopp)), on))


async def account(books: SkattekontoBooks, text: str, belopp: Any = None, on: str | None = None) -> str:
  """The account, or why there is none."""
  counter = await resolve(books, text, belopp, on)
  return counter if isinstance(counter, str) else counter.account


def open_row(text: str, belopp: Any = 1, on: str = "2026-01-15", **columns: Any) -> dict[str, Any]:
  row = {"transaktionstext": text, "belopp_skatteverket": Decimal(str(belopp)), "transaktionsdatum": on, "status": "booked", "journal_entry_id": None}
  return row | columns


async def suggest(books: SkattekontoBooks, *rows: dict[str, Any]) -> list[dict[str, Any]]:
  return await attach_booking_suggestions(books.session, books.seeded.company_id, rows)


async def receivable(books: SkattekontoBooks, amount: Any, on: str = "2026-09-30") -> None:
  """The momsavräkning that left the receivable on 1650."""
  await books.verifikat(("1650", str(amount), 0), ("2650", 0, str(amount)), on=on)


def unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
  async def failing(*_: Any, **__: Any) -> None:
    raise RuntimeError("statement timeout")

  monkeypatch.setattr(account_balance, "_opening_balance_floor_date", failing)


def never_read(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
  """Reading the ledger for this event fails the test (pytest's failure is no Exception, which the resolver would swallow)."""

  async def read(*_: Any, **__: Any) -> None:
    pytest.fail(f"{name} was read")

  monkeypatch.setattr(skattekonto_rules, name, read)


class TestLegalForms:
  async def an_aktiebolag_rule(self, books: SkattekontoBooks) -> None:
    await books.rule("slutlig skatt", "2510", "Slutlig skatt (bolagsskatt)", company_type="aktiebolag")

  async def test_an_aktiebolag_rule_applies_to_an_ekonomisk_forening(self, books: SkattekontoBooks) -> None:
    await self.an_aktiebolag_rule(books)
    await books.become("ekonomisk_forening")
    assert await account(books, "Slutlig skatt 2025") == "2510"

  @pytest.mark.parametrize("entity_type", ["enskild_firma", "ideell_forening"])
  async def test_and_to_no_form_that_does_not_book_its_own_income_tax(self, books: SkattekontoBooks, entity_type: str) -> None:
    await self.an_aktiebolag_rule(books)
    await books.become(entity_type)
    assert await account(books, "Slutlig skatt 2025") != "2510"


class TestSeedRules:
  @pytest.mark.parametrize(
    ("text", "expected"),
    [
      ("Inbetalning bokförd 240412", "1930"),
      ("INBETALNING BOKFÖRD 240412", "1930"),
      ("Utbetalning 1234", "1930"),
      ("Återbetalning av moms", "1930"),
      ("Debiterad preliminärskatt", "2518"),
      ("Arbetsgivaravgifter januari", "2731"),
      ("Sociala avgifter Q1", "2731"),
      # Only an enskild firma is gated: an aktiebolag with a personalskatt line has payroll.
      ("Avdragen skatt anställda", "2710"),
      ("Mervärdesskatt mars", "2650"),
      ("Moms Q1 2025", "2650"),
      ("Kostnadsränta skattekonto", "8423"),
      # Skattekontots ränta is tax free (IL 8 kap. 7 §): 8314, not 8313.
      ("Intäktsränta skattekonto", "8314"),
      ("Skattetillägg 20%", "6992"),
      ("Förseningsavgift arbetsgivardeklaration", "6992"),
      # A penalty that names its tax comes before the tax's own rule.
      ("Förs.avgift moms/arbetsgivardeklaration", "6992"),
      ("Skattetillägg moms jul", "6992"),
      ("Skattetillägg arbetsgivaravgift mars", "6992"),
      # A re-assessment of the underlying tax is no penalty.
      ("Omprövning av momsdeklaration", "2650"),
      # Deferred at Skatteverket: the ledger does not move.
      ("Anstånd med skattebetalning", "none"),
      ("Något konstigt vi inte känner igen", "none"),
    ],
  )
  async def test_an_aktiebolag_books_it_on(self, books: SkattekontoBooks, text: str, expected: str) -> None:
    assert await account(books, text) == expected

  async def test_an_enskild_firma_pays_its_preliminarskatt_as_eget_uttag(self, books: SkattekontoBooks) -> None:
    await books.become("enskild_firma")
    assert await account(books, "Debiterad preliminärskatt") == "2013"

  async def test_an_enskild_firma_has_avdragen_skatt_only_as_a_registered_employer(self, books: SkattekontoBooks) -> None:
    await books.become("enskild_firma")
    assert await account(books, "Avdragen skatt") == "employer_gated"
    await books.settings(employer_registered=True)
    assert await account(books, "Avdragen skatt") == "2710"

  async def test_a_payment_goes_through_the_primary_bank_account(self, books: SkattekontoBooks) -> None:
    await insert_cash_account(books.session, books.seeded.company_id, ledger_account="1932", is_primary=True)
    assert await account(books, "Inbetalning bokförd") == "1932"

  async def test_no_rules_no_account(self, books: SkattekontoBooks) -> None:
    await books.execute("DELETE FROM skattekonto_rules WHERE company_id IS NULL")
    assert await account(books, "Inbetalning bokförd") == "none"


class TestVatRefund:
  """A refund clears the 1650 receivable the momsavräkning booked, not 2650."""

  async def test_clears_the_receivable_on_the_day(self, books: SkattekontoBooks) -> None:
    await receivable(books, 1240)
    # Not there yet on the event's date.
    await receivable(books, 500, on="2026-10-06")
    assert await resolve(books, REFUND, 1240, "2026-10-05") == CounterAccount("1650", "Momsfordran")

  async def test_keeps_2650_without_a_receivable(self, books: SkattekontoBooks) -> None:
    assert await account(books, REFUND, 1240, "2026-10-05") == "2650"

  @pytest.mark.parametrize(
    ("text", "belopp"),
    [pytest.param(REFUND, -1240, id="a charge"), ("Omprövning av momsdeklaration", 1240), ("Beslut moms 2026-06", 1240)],
  )
  async def test_never_reads_1650_for(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch, text: str, belopp: int) -> None:
    await receivable(books, 1240)
    never_read(monkeypatch, "account_balance_through")
    assert await account(books, text, belopp, "2026-10-05") == "2650"

  async def test_keeps_2650_when_1650_cannot_be_read(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    await receivable(books, 1240)

    async def no_sum(*_: Any, **__: Any) -> None:
      return None

    monkeypatch.setattr(account_balance, "sum_account_balance", no_sum)
    assert await account(books, REFUND, 1240, "2026-10-05") == "2650"

  async def test_keeps_2650_when_the_ingaende_balans_cannot_be_read(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    await receivable(books, 1240)
    unreadable(monkeypatch)
    assert await account(books, REFUND, 1240, "2026-10-05") == "2650"

  @pytest.mark.parametrize(
    ("refund", "on_1650", "expected", "rounding"),
    [
      (1241, 1240, "1650", 1),
      (1239, 1240, "1650", -1),
      ("1240.30", 1240, "1650", "0.30"),
      (1240, 1240, "1650", 0),
      (1242, 1240, "2650", 0),
      (1238, 1240, "2650", 0),
      (1240, 3000, "2650", 0),
    ],
  )
  async def test_takes_a_gap_of_at_most_a_krona_as_rounding(self, books: SkattekontoBooks, refund: Any, on_1650: int, expected: str, rounding: Any) -> None:
    await receivable(books, on_1650)
    counter = await resolve(books, REFUND, refund, "2026-10-05")
    assert isinstance(counter, CounterAccount)
    assert (counter.account, counter.ore_rounding) == (expected, Decimal(rounding))

  async def test_the_companys_own_rule_stays_on_2650(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    await receivable(books, 1240)
    await books.rule("moms", "2650", "Egen momsregel")
    never_read(monkeypatch, "account_balance_through")
    assert await resolve(books, REFUND, 1240, "2026-10-05") == CounterAccount("2650", "Egen momsregel")

  async def restated(self, books: SkattekontoBooks) -> None:
    """3 000 kr on 1650 from 2025, which the ingående balans of 2026 repeats."""
    await receivable(books, 3000, on="2025-12-31")
    await books.verifikat(("1650", 3000, 0), ("2099", 0, 3000), on="2026-01-01", source_type="opening_balance")

  async def test_counts_a_year_the_ingaende_balans_restates_once(self, books: SkattekontoBooks) -> None:
    await self.restated(books)
    assert await account(books, REFUND, 3000, "2026-10-05") == "1650"

  async def test_a_receivable_a_refund_already_cleared_is_not_found_again(self, books: SkattekontoBooks) -> None:
    await self.restated(books)
    await books.verifikat(("1630", 3000, 0), ("1650", 0, 3000), on="2026-02-12")
    assert await account(books, REFUND, 3000, "2026-10-05") == "2650"


class TestRotRutSetOff:
  """The payout Skatteverket set off never reached the bank: it clears the 1513 receivable (crm#1255)."""

  async def test_books_1513_and_never_looks_at_the_bank(self, books: SkattekontoBooks) -> None:
    async with books.reads("cash_accounts") as reads:
      assert await resolve(books, KVITTNING, 7202) == CounterAccount("1513", "Rot/rut-utbetalning kvittad på skattekontot")
    assert reads == []

  async def test_the_same_for_an_enskild_firma(self, books: SkattekontoBooks) -> None:
    await books.become("enskild_firma")
    assert await account(books, KVITTNING, 4447) == "1513"

  async def test_an_ordinary_and_a_returned_payout_stay_on_the_bank(self, books: SkattekontoBooks) -> None:
    assert await account(books, "Utbetalning", -15000) == "1930"
    assert await account(books, "Återsänd utbetalning från bank", 9000) == "1930"

  async def test_a_private_buyers_skattereduktion_has_no_account(self, books: SkattekontoBooks) -> None:
    await books.become("enskild_firma")
    assert await account(books, "Preliminär skattereduktion för rot/rut/grön teknik", -7500) == "none"


class TestAvgiftDraw:
  """The draw clears the account the company's own liability was last booked on (accounted#68)."""

  async def liability(self, books: SkattekontoBooks, on: str, day: str = "2026-09-25") -> None:
    await books.verifikat(("7510", 22319, 0), (on, 0, 22319), on=day)

  async def test_debits_2730_when_the_payroll_books_there_by_the_day(self, books: SkattekontoBooks) -> None:
    await self.liability(books, "2730")
    await self.liability(books, "2731", "2026-10-25")
    assert await resolve(books, DRAW, -22319, "2026-10-12") == CounterAccount("2730", "Arbetsgivaravgifter")

  async def test_keeps_2731_when_the_payroll_books_there(self, books: SkattekontoBooks) -> None:
    await self.liability(books, "2730", "2026-08-25")
    await self.liability(books, "2731")
    assert await account(books, DRAW, -22319, "2026-10-12") == "2731"

  async def test_keeps_2731_without_a_liability(self, books: SkattekontoBooks) -> None:
    assert await account(books, DRAW, -22319, "2026-10-12") == "2731"

  async def test_keeps_2731_when_the_liability_cannot_be_read(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.liability(books, "2730")
    monkeypatch.setattr(avgifter_liability_account, "_ENTRIES_SQL", "SELECT refused FROM journal_entries")
    assert await account(books, DRAW, -22319, "2026-10-12") == "2731"

  async def test_a_decision_in_the_companys_favour_follows_it_too(self, books: SkattekontoBooks) -> None:
    await self.liability(books, "2730")
    assert await account(books, "Beslut 260703 arbetsgivaravgift mars 2026", 1200, "2026-10-12") == "2730"

  async def test_is_not_read_for_other_events(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    never_read(monkeypatch, "find_avgifter_liability_account")
    assert await account(books, "Avdragen skatt sept 2026", -5000, "2026-10-12") == "2710"

  async def test_the_companys_own_rule_stays(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.liability(books, "2730")
    await books.rule("arbetsgivaravgift", "2731", "Egen avgiftsregel")
    never_read(monkeypatch, "find_avgifter_liability_account")
    assert await resolve(books, DRAW, -22319, "2026-10-12") == CounterAccount("2731", "Egen avgiftsregel")

  async def test_the_list_suggests_the_same_account(self, books: SkattekontoBooks) -> None:
    await self.liability(books, "2730")
    [row] = await suggest(books, open_row(DRAW, -22319, "2026-10-12"))
    assert (row["booking_suggestion"]["account"], row["booking_suggestion"]["label"]) == ("2730", "Arbetsgivaravgifter")


class TestOneResolver:
  @pytest.mark.parametrize(
    ("text", "belopp", "entity_type", "expected"),
    [
      ("Intäktsränta", 12, "aktiebolag", "8314"),
      ("Debiterad preliminärskatt", -900, "enskild_firma", "2013"),
      ("Debiterad preliminärskatt", -900, "aktiebolag", "2518"),
      ("Avdragen skatt", -500, "enskild_firma", None),
      ("Avdragen skatt", -500, "employer", "2710"),
      ("Utbetalning", 3000, "aktiebolag", "1931"),
      (KVITTNING, 7202, "aktiebolag", "1513"),
      ("Mervärdesskatt mars", -3000, "aktiebolag", "2650"),
      (REFUND, 1240, "aktiebolag", "1650"),
    ],
  )
  async def test_the_booking_and_the_list_name_the_same_account(
    self, books: SkattekontoBooks, text: str, belopp: int, entity_type: str, expected: str | None
  ) -> None:
    await insert_cash_account(books.session, books.seeded.company_id, ledger_account="1931", is_primary=True)
    await receivable(books, 1240)
    if entity_type != "aktiebolag":
      await books.become("enskild_firma")
      await books.settings(employer_registered=entity_type == "employer")
    [row] = await suggest(books, open_row(text, belopp, "2026-10-05"))
    counter = await resolve(books, text, belopp, "2026-10-05")
    assert (counter.account if isinstance(counter, CounterAccount) else None) == expected
    assert (row["booking_suggestion"] or {}).get("account") == expected


class TestSuggestions:
  async def test_names_the_account_and_the_rule(self, books: SkattekontoBooks) -> None:
    [row] = await suggest(books, open_row("Intäktsränta"))
    reference = get_bas_reference("8314")
    assert reference
    assert row["booking_suggestion"] == {"account": "8314", "account_name": reference["account_name"], "label": "Intäktsränta skattekonto"}

  async def test_none_without_a_rule(self, books: SkattekontoBooks) -> None:
    [row] = await suggest(books, open_row("Något helt okänt"))
    assert row["booking_suggestion"] is None
    assert "booking_gate" not in row

  @pytest.mark.parametrize(
    ("registered", "pays_salaries", "gated"),
    [(None, False, True), (True, False, False), (None, True, False), pytest.param(False, True, True, id="the registration is the stronger answer")],
  )
  async def test_the_employer_gate_of_an_enskild_firma(self, books: SkattekontoBooks, registered: bool | None, pays_salaries: bool, gated: bool) -> None:
    await books.become("enskild_firma")
    await books.settings(employer_registered=registered, pays_salaries=pays_salaries)
    [row] = await suggest(books, open_row("Avdragen skatt"))
    if gated:
      assert (row["booking_suggestion"], row["booking_gate"]) == (None, "requires_employer")
    else:
      assert row["booking_suggestion"]["account"] == "2710"
      assert "booking_gate" not in row

  async def test_an_aktiebolag_is_never_gated(self, books: SkattekontoBooks) -> None:
    [row] = await suggest(books, open_row("Avdragen skatt"))
    assert row["booking_suggestion"]["account"] == "2710"

  async def test_reads_the_rules_and_the_bank_account_once_for_all_rows(self, books: SkattekontoBooks) -> None:
    await insert_cash_account(books.session, books.seeded.company_id, ledger_account="1932", is_primary=True)
    texts = ["Intäktsränta", "Kostnadsränta", "Debiterad preliminärskatt", "Inbetalning bokförd 240412", "Inbetalning bokförd 240513"]
    async with books.reads("skattekonto_rules") as rules, books.reads("cash_accounts") as bank:
      rows = await suggest(books, *map(open_row, texts))
    assert [row["booking_suggestion"]["account"] for row in rows] == ["8314", "8423", "2518", "1932", "1932"]
    assert (len(rules), len(bank)) == (1, 1)

  async def test_reads_nothing_when_no_row_needs_one(self, books: SkattekontoBooks) -> None:
    async with books.reads("skattekonto_rules") as rules, books.reads("company_settings") as settings:
      rows = await suggest(books, open_row("Intäktsränta", journal_entry_id="je-9"), open_row("Intäktsränta", status="upcoming"))
    assert [row["booking_suggestion"] for row in rows] == [None, None]
    assert (rules, settings) == ([], [])

  async def test_shows_the_rounding_and_reads_1650_once_per_day(self, books: SkattekontoBooks) -> None:
    await receivable(books, 1240)
    async with books.reads("journal_entry_lines") as reads:
      first, second = await suggest(books, open_row(REFUND, 1241, "2026-10-05"), open_row("Mervärdesskatt", 1, "2026-10-05"))
    one_day = len(reads)
    name = get_bas_reference("1650")
    assert name
    assert first["booking_suggestion"] == {"account": "1650", "account_name": name["account_name"], "label": name["account_name"], "ore_rounding": 1}
    assert second["booking_suggestion"]["account"] == "2650"
    async with books.reads("journal_entry_lines") as reads:
      await suggest(books, open_row(REFUND, 1241, "2026-10-05"))
    assert len(reads) == one_day

  async def test_two_refunds_never_clear_one_receivable(self, books: SkattekontoBooks) -> None:
    await receivable(books, 1240)
    # The last one is dated later: what the first took is gone for it too.
    rows = await suggest(books, open_row(REFUND, 1240, "2026-10-05"), open_row(REFUND, 1240, "2026-10-05"), open_row("Mervärdesskatt", 1240, "2026-10-09"))
    assert [row["booking_suggestion"]["account"] for row in rows] == ["1650", "2650", "2650"]
