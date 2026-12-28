"""Which of an SIE file's accounts need a target account, and the refusal when one lacks it (port of
src/lib/import/sie-amounts-without-target.ts). The one definition for the submission, the worker and the accounts a door
offers for mapping.

A voucher with a line on an account without a target is skipped whole, and an opening balance on one is left out. So an
account may go without a target only when no balance moves on it: the vouchers it is on net to zero per account and object
list (Fortnox's 0099 rows), and it has no opening balance. Anything else is an amount the file states and the books would
lack, and the import stops and names the accounts."""

from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from typing import Any, Final

from api.common.format import format_currency
from api.money import round_ore_double, to_double
from api.sie.account_mapper import is_system_account
from api.sie.effective_balances import format_voucher_ref, get_effective_opening_balances

_ACCOUNTS_NAMED: Final = 8


@dataclass(slots=True)
class SIEAccountAmounts:
  """Where a source account carries amounts the import books."""

  vouchers: int = 0
  """Vouchers that move a balance and have a line on the account."""
  first_voucher: str | None = None
  """The first of them, as the file names it ("E12")."""
  opening_balance: float = 0.0


@dataclass(frozen=True, slots=True)
class SIEAccountWithoutTarget:
  account: str
  name: str
  amounts: SIEAccountAmounts


def _moves_a_balance(lines: Iterable[Mapping[str, Any]]) -> bool:
  """100 moved from one project to another on the same account changes no account's balance, but it does each project's."""
  net: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
  for line in lines:
    key = (line["account"], tuple(sorted((line.get("dimensions") or {}).items())))
    net[key] = net.get(key, 0.0) + to_double(line["amount"])
  return any(round_ore_double(amount) != 0 for amount in net.values())


def sie_accounts_carrying_amounts(parsed: Mapping[str, Any], *, import_transactions: bool, import_opening_balances: bool) -> dict[str, SIEAccountAmounts]:
  """sieAccountsCarryingAmounts: every account on a voucher that moves a balance, whatever the line's own amount, and every
  account with an opening balance, for what the import is asked to book."""
  carrying: dict[str, SIEAccountAmounts] = {}
  if import_transactions:
    for ordinal, voucher in enumerate(parsed["vouchers"], 1):
      if not _moves_a_balance(voucher["lines"]):
        continue
      for account in dict.fromkeys(line["account"] for line in voucher["lines"]):
        entry = carrying.setdefault(account, SIEAccountAmounts())
        entry.vouchers += 1
        entry.first_voucher = entry.first_voucher or format_voucher_ref(voucher, ordinal)
  if import_opening_balances:
    for balance in get_effective_opening_balances(parsed)["balances"]:
      amount = to_double(balance["amount"])
      if round_ore_double(amount) != 0:
        entry = carrying.setdefault(balance["account"], SIEAccountAmounts())
        entry.opening_balance = round_ore_double(entry.opening_balance + amount)
  return carrying


def sie_accounts_offered_for_mapping(accounts: Sequence[dict[str, Any]], files: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """sieAccountsOfferedForMapping: every account except a source system's own (0xxx) that carries no amount in any file."""
  carrying = {account for parsed in files for account in sie_accounts_carrying_amounts(parsed, import_transactions=True, import_opening_balances=True)}
  return [account for account in accounts if not is_system_account(account["number"]) or account["number"] in carrying]


def find_sie_amounts_without_target(
  parsed: Mapping[str, Any], mapped: Set[str], *, import_transactions: bool, import_opening_balances: bool
) -> list[SIEAccountWithoutTarget]:
  """findSIEAmountsWithoutTarget: the accounts that carry amounts and are not in `mapped`, by number."""
  names = {account["number"]: account["name"] for account in parsed["accounts"]}
  carrying = sie_accounts_carrying_amounts(parsed, import_transactions=import_transactions, import_opening_balances=import_opening_balances)
  return [SIEAccountWithoutTarget(account, names.get(account) or "", amounts) for account, amounts in sorted(carrying.items()) if account not in mapped]


def _describe(row: SIEAccountWithoutTarget) -> str:
  amounts = row.amounts
  where: list[str] = []
  if amounts.vouchers > 0:
    where.append(f"{amounts.vouchers} {'verifikation' if amounts.vouchers == 1 else 'verifikationer'}, till exempel {amounts.first_voucher}")
  if amounts.opening_balance != 0:
    where.append(f"ingående balans {format_currency(amounts.opening_balance, 'SEK', minimum_fraction_digits=2)}")
  return f"{row.account}{f' {row.name}' if row.name else ''} ({'; '.join(where)})"


def sie_amounts_without_target_sentence(rows: Sequence[SIEAccountWithoutTarget]) -> str:
  """sieAmountsWithoutTargetSentence: the refusal: which accounts, where their amounts are and what to do."""
  named = ", ".join(map(_describe, rows[:_ACCOUNTS_NAMED]))
  more = f" och {len(rows) - _ACCOUNTS_NAMED} konton till" if len(rows) > _ACCOUNTS_NAMED else ""
  one = len(rows) == 1
  return (
    f"{'Ett konto' if one else f'{len(rows)} konton'} med belopp i SIE-filen saknar målkonto: {named}{more}. "
    + "Utan målkonto kan beloppen varken bokföras eller stämmas av mot bokföringen. "
    + f"Välj målkonto för {'kontot' if one else 'kontona'} i kontomappningen och starta importen igen."
  )
