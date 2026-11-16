"""BAS reference data for Swedish accounting (port of src/lib/bookkeeping/bas-reference.ts, ported early by
ledger.api.01).

The full BAS Kontoplan 2026 (~1,286 accounts) by account class, generated into api.accounts.bas_data from Accounted's
bas-data files (docs/port/tools/parity/record_ledger.py). SRU codes follow Skatteverket's SRU specification for the
NE and INK2 forms. BAS_ACCOUNT_NUMBERS is the sorted list of standard numbers (bas-account-numbers.ts, generated from
the same data in Accounted).
"""

from functools import cache

from api.accounts.bas_data import BAS_REFERENCE
from api.accounts.bas_types import BASReferenceAccount

__all__ = ["BAS_ACCOUNT_NUMBERS", "BAS_REFERENCE", "BASReferenceAccount", "get_bas_reference", "get_bas_reference_by_class", "is_standard_bas_account"]

# src/lib/bookkeeping/bas-account-numbers.ts: the generator sorts the catalogue's numbers (four digits, so string
# order is numeric order).
BAS_ACCOUNT_NUMBERS: tuple[str, ...] = tuple(sorted(a["account_number"] for a in BAS_REFERENCE))


@cache
def _by_account_number() -> dict[str, BASReferenceAccount]:
  return {account["account_number"]: account for account in BAS_REFERENCE}


@cache
def _by_class() -> dict[int, list[BASReferenceAccount]]:
  index: dict[int, list[BASReferenceAccount]] = {}
  for account in BAS_REFERENCE:
    index.setdefault(account["account_class"], []).append(account)
  return index


def get_bas_reference(account_number: str) -> BASReferenceAccount | None:
  """A single BAS reference account by its number, or None when the number is not in the reference data."""
  return _by_account_number().get(account_number)


def get_bas_reference_by_class(account_class: int) -> list[BASReferenceAccount]:
  """All BAS reference accounts of a class (1-8); an empty list when the class has none."""
  return _by_class().get(account_class, [])


def is_standard_bas_account(account_number: str) -> bool:
  """Whether the number is a standard BAS account."""
  return account_number in _by_account_number()
