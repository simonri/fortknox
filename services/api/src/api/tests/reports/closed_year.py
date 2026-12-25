"""Port of src/lib/reports/__tests__/closed-year-fixture.ts: one aktiebolag that has been through its bokslut, as the three trial
balances generate_trial_balance can answer.

A generator that sums classes 3-8 from the closed books reads zero everywhere, since the resultatavslut posts the mirror image of
every result account into 2099, and the balance sheet still ties out. A new statement generator is tested against rows_for_mode, so
a wrong mode shows as a wrong number."""

from decimal import Decimal

from api.money import round_ore
from api.reports.trial_balance import TrialBalanceRow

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
