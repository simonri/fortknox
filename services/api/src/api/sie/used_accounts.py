"""The accounts an SIE file uses, and an import of only those (#63; sieUsedAccounts and onlyUsedSIEMappings of
src/lib/import/sie-preview-mappings.ts, whose other functions are import_export.api.12's)."""

from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Final

from api.accounts.bas_reference import is_standard_bas_account

_BALANCES: Final = ("openingBalances", "closingBalances", "resultBalances", "objectOpeningBalances", "objectClosingBalances")


def sie_used_accounts(parsed: Mapping[str, Any]) -> set[str]:
  """Every account on a voucher line whatever its amount, with the struck and the added lines of a rättelse, on a balance
  with an amount, or named by a parse issue. A provider's chart declares hundreds of #KONTO that none of these touch."""

  def named() -> Iterator[str | None]:
    for voucher in parsed["vouchers"]:
      corrections = voucher.get("corrections") or {}
      for line in (*voucher["lines"], *(corrections.get("struck") or ()), *(corrections.get("added") or ())):
        yield line["account"]
    for key in _BALANCES:
      yield from (balance["account"] for balance in parsed.get(key) or () if balance["amount"] != 0)
    yield from (issue.get("account") for issue in parsed["issues"])

  return {account for account in named() if account}


def only_used_sie_mappings(parsed: Mapping[str, Any], mappings: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
  """The mappings without every BAS account the file does not use, which the BAS catalog can add whenever it is needed. An
  unused account outside BAS is the company's own (BFNAR 2013:2 p. 9.2), which no catalog has, so it is kept."""
  used = sie_used_accounts(parsed)
  return [mapping for mapping in mappings if mapping["sourceAccount"] in used or not is_standard_bas_account(mapping["sourceAccount"])]
