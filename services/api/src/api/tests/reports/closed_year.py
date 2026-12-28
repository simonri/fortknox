"""Port of src/lib/reports/__tests__/closed-year-fixture.ts: one aktiebolag that has been through its bokslut, as the three trial
balances generate_trial_balance can answer.

A generator that sums classes 3-8 from the closed books reads zero everywhere, since the resultatavslut posts the mirror image of
every result account into 2099, and the balance sheet still ties out. A new statement generator is tested against rows_for_mode, so
a wrong mode shows as a wrong number."""

from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from api.money import round_ore
from api.reports.trial_balance import TrialBalanceRow
from sqlalchemy import text

if TYPE_CHECKING:
  from api.tests.reports.conftest import Books

_ZERO = Decimal(0)


def tb_row(account_number: str, account_name: str, balance: int) -> TrialBalanceRow:
  """A row from a debit-positive balance."""
  debit, credit = Decimal(max(balance, 0)), Decimal(max(-balance, 0))
  return {
    "account_number": account_number,
    "account_name": account_name,
    "account_class": int(account_number[0]),
    "opening_debit": _ZERO,
    "opening_credit": _ZERO,
    "period_debit": debit,
    "period_credit": credit,
    "closing_debit": debit,
    "closing_credit": credit,
  }


# Before the resultatavslut (closing_entry "exclude-final"): the dispositions (8811) and the tax (8910) are year_end entries but not
# the closing verifikat. 700 000 - 100 000 + 5 000 - 3 000 = 602 000 after financial items, 442 000 after 100 000 to the
# periodiseringsfond and 60 000 tax. 1630 carries a credit (a skatteskuld) and 2641 a debit (a momsfordran).
PRE_CLOSING_ROWS = [
  tb_row("1630", "Avräkning skatter och avgifter", -20_000),
  tb_row("1930", "Företagskonto", 610_000),
  tb_row("2081", "Aktiekapital", -25_000),
  tb_row("2099", "Årets resultat", 0),
  tb_row("2125", "Periodiseringsfond", -100_000),
  tb_row("2440", "Leverantörsskulder", -15_000),
  tb_row("2512", "Beräknad inkomstskatt", -60_000),
  tb_row("2518", "Betald F-skatt", 50_000),
  tb_row("2641", "Debiterad ingående moms", 2_000),
  tb_row("3001", "Försäljning", -700_000),
  tb_row("5010", "Lokalhyra", 100_000),
  tb_row("8311", "Ränteintäkter", -5_000),
  tb_row("8410", "Räntekostnader", 3_000),
  tb_row("8811", "Avsättning till periodiseringsfond", 100_000),
  tb_row("8910", "Skatt på årets resultat", 60_000),
]

# closing_entry "exclude-all-year-end": the dispositions and the tax go, both legs of each, so the view still balances.
EX_YEAR_END_ROWS = [
  tb_row(row["account_number"], row["account_name"], 0) if row["account_number"] in ("2125", "2512") else row
  for row in PRE_CLOSING_ROWS
  if row["account_number"] not in ("8811", "8910")
]


def _closed(row: TrialBalanceRow) -> TrialBalanceRow:
  if row["account_number"] == "2099":
    return tb_row("2099", "Årets resultat", -442_000)
  return tb_row(row["account_number"], row["account_name"], 0) if row["account_number"] >= "3" else row


# closing_entry "include": every result account is zero and 2099 carries årets resultat.
CLOSED_ROWS = [_closed(row) for row in PRE_CLOSING_ROWS]

REVENUE = 700_000
RESULT_AFTER_FINANCIAL = 602_000
NET_RESULT = 442_000
TAX_ACCOUNT_CREDIT = 20_000
INPUT_VAT_DEBIT = 2_000


def balances_to_zero(rows: list[TrialBalanceRow]) -> Decimal:
  """The debit-positive sum of a view: zero for every trial balance."""
  return round_ore(sum((row["closing_debit"] - row["closing_credit"] for row in rows), _ZERO))


def rows_for_mode(mode: str) -> list[TrialBalanceRow]:
  return {"exclude-final": PRE_CLOSING_ROWS, "exclude-all-year-end": EX_YEAR_END_ROWS}.get(mode, CLOSED_ROWS)


async def book_closed_year(books: "Books", entity_type: str = "aktiebolag") -> UUID:
  """The same year as real verifikat, so generate_trial_balance itself answers the three views: the year's bookings, the
  dispositions and the tax as year_end entries, and the closing verifikat the period points at."""
  company = {"c": books.company_id, "e": entity_type}
  await books.session.execute(text("UPDATE companies SET entity_type = :e WHERE id = :c"), company)
  await books.settings(entity_type=entity_type, address_line1="Testgatan 1", postal_code="11122", city="Stockholm", email="test@example.com")
  for row in PRE_CLOSING_ROWS:
    await books.insert_chart(row["account_number"], row["account_name"])
  period_id = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")

  def lines(rows: list[TrialBalanceRow], sign: int = 1) -> list[tuple[str, Decimal, Decimal]]:
    amounts = [(row["account_number"], sign * (row["closing_debit"] - row["closing_credit"])) for row in rows]
    return [(account, max(amount, _ZERO), max(-amount, _ZERO)) for account, amount in amounts if amount]

  bokslut = {"8811", "2125", "8910", "2512"}
  await books.verifikat("2025-06-30", *lines([r for r in PRE_CLOSING_ROWS if r["account_number"] not in bokslut]), fiscal_period_id=period_id)
  await books.verifikat(
    "2025-12-31", *lines([r for r in PRE_CLOSING_ROWS if r["account_number"] in bokslut]), fiscal_period_id=period_id, source_type="year_end"
  )
  result = [r for r in PRE_CLOSING_ROWS if r["account_number"] >= "3"]
  closing = await books.verifikat("2025-12-31", *lines(result, -1), ("2099", _ZERO, Decimal(NET_RESULT)), fiscal_period_id=period_id, source_type="year_end")
  await books.session.execute(
    text("UPDATE fiscal_periods SET closing_entry_id = :e, is_closed = true, closed_at = now() WHERE id = :p"), {"e": closing, "p": period_id}
  )
  return UUID(period_id)
