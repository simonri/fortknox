"""The two years of Accounted's ixbrl/__tests__/fixtures.ts (CURRENT and PREVIOUS): a small AB with a balanced balansräkning
(380 000 kr) and a result of 120 000 kr. Each year as booked after the closing entry (`full`: every class 3-8 account zeroed,
the result on 2099) and before it (`pre_closing`). And the rows and pairs a test makes of its own."""

from collections.abc import Sequence
from typing import Any

from api.annual_report.trial_balance import TrialBalancePair
from api.money import Number


def tb_row(account: str, debit: Number, credit: Number, name: str | None = None, **activity: int) -> dict[str, Any]:
  return {"account_number": account, "account_name": name or f"Konto {account}", "closing_debit": debit, "closing_credit": credit, **activity}


def unclosed(rows: Sequence[Any]) -> TrialBalancePair:
  """A year without a closing entry: both trial balances are the same."""
  return TrialBalancePair(full=rows, pre_closing=rows)


_CURRENT_BALANCES = [
  ("1220", "Inventarier", 80_000, 0),
  ("1229", "Ack avskrivningar", 0, 20_000),
  ("1510", "Kundfordringar", 50_000, 0),
  ("1930", "Bank", 270_000, 0),
  ("2081", "Aktiekapital", 0, 25_000),
  ("2091", "Balanserad vinst", 0, 100_000),
  ("2110", "Periodiseringsfond", 0, 40_000),
  ("2440", "Leverantörsskulder", 0, 30_000),
  ("2510", "Skatteskulder", 0, 35_000),
  ("2610", "Utgående moms", 0, 20_000),
  ("2941", "Upplupna sociala avgifter", 0, 10_000),
]
_CURRENT_RESULT = [
  ("3010", "Försäljning", 0, 1_000_000),
  ("4310", "Inköp av råvaror och material", 200_000, 0),
  ("5010", "Lokalhyra", 100_000, 0),
  ("7010", "Löner", 400_000, 0),
  ("7510", "Arbetsgivaravgifter", 125_660, 0),
  ("7832", "Avskrivningar", 20_000, 0),
  ("8310", "Ränteintäkter", 0, 1_000),
  ("8410", "Räntekostnader", 4_000, 0),
  ("8811", "Avsättning periodiseringsfond", 10_000, 0),
  ("8910", "Skatt", 21_340, 0),
]
_PREVIOUS_BALANCES = [
  ("1220", "Inventarier", 80_000, 0),
  ("1229", "Ack avskrivningar", 0, 12_000),
  ("1930", "Bank", 185_000, 0),
  ("2081", "Aktiekapital", 0, 25_000),
  ("2091", "Balanserad vinst", 0, 60_000),
  ("2110", "Periodiseringsfond", 0, 30_000),
  ("2440", "Leverantörsskulder", 0, 25_000),
  ("2510", "Skatteskulder", 0, 15_000),
  ("2610", "Utgående moms", 0, 8_000),
  ("2941", "Upplupna sociala avgifter", 0, 50_000),
]
_PREVIOUS_RESULT = [
  ("3010", "Försäljning", 0, 500_000),
  ("4310", "Inköp av råvaror och material", 200_000, 0),
  ("5010", "Lokalhyra", 80_000, 0),
  ("7010", "Löner", 150_000, 0),
  ("7832", "Avskrivningar", 8_000, 0),
  ("8410", "Räntekostnader", 2_000, 0),
  ("8910", "Skatt", 20_000, 0),
]


def _rows(*rows: tuple[str, str, int, int]) -> list[dict[str, Any]]:
  return [
    {"account_number": account, "account_name": name, "closing_debit": debit, "closing_credit": credit}
    for account, name, debit, credit in sorted(rows, key=lambda row: row[0])
  ]


def _closed(result: list[tuple[str, str, int, int]]) -> list[tuple[str, str, int, int]]:
  return [(account, name, debit + credit, debit + credit) for account, name, debit, credit in result]


# 2099 holds the churn of last year's result, balanced away by the disposition.
CURRENT = TrialBalancePair(
  full=_rows(*_CURRENT_BALANCES, ("2099", "Årets resultat", 40_000, 160_000), *_closed(_CURRENT_RESULT)),
  pre_closing=_rows(*_CURRENT_BALANCES, ("2099", "Årets resultat", 40_000, 40_000), *_CURRENT_RESULT),
)
PREVIOUS = TrialBalancePair(
  full=_rows(*_PREVIOUS_BALANCES, ("2099", "Årets resultat", 0, 40_000), *_closed(_PREVIOUS_RESULT)),
  pre_closing=_rows(*_PREVIOUS_BALANCES, *_PREVIOUS_RESULT),
)
