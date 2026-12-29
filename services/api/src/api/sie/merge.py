"""Several parsed SIE files, one per fiscal year, as one view of the whole dataset (port of src/lib/import/sie-merge.ts).

An export made during a year has few or no vouchers in its newest year, so a preview of a single file says too little. The
merged view is only for presentation: the mapping, the preview's counts and the migration theater. The import runs per
file."""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from typing import Any


def _most_common(values: Iterable[str | None]) -> str | None:
  """The most common value that is not empty; the first to reach the highest count wins a tie."""
  counts: defaultdict[str, int] = defaultdict(int)
  best, best_count = None, 0
  for value in filter(None, values):
    counts[value] += 1
    if counts[value] > best_count:
      best, best_count = value, counts[value]
  return best


def _unique(rows: Iterable[dict[str, Any]], *key: str) -> list[dict[str, Any]]:
  first: dict[tuple[Any, ...], dict[str, Any]] = {}
  for row in rows:
    first.setdefault(tuple(row[name] for name in key), row)
  return list(first.values())


def _accounts(files: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
  """The accounts by number under their first name; a later file fills in an SRU code or a type the earlier ones lack."""
  accounts: dict[str, dict[str, Any]] = {}
  for account in (account for file in files for account in file["accounts"]):
    known = accounts.setdefault(account["number"], {**account})
    known.update({key: account[key] for key in ("sruCode", "accountType") if not known.get(key) and account.get(key)})
  return list(accounts.values())


def merge_parsed_sie_files(files: Sequence[dict[str, Any]]) -> dict[str, Any]:
  """mergeParsedSIEFiles over files given oldest first. A single file is answered as it is.

  The years are the union, oldest first and re-indexed so that the newest is 0. The balances are concatenated as they are:
  each keeps the yearIndex of its own file, so two rows of index 0 can belong to different years."""
  if not files:
    raise ValueError("merge_parsed_sie_files requires at least one parsed file")
  if len(files) == 1:
    return files[0]
  headers = [file["header"] for file in files]

  def rows(key: str) -> list[dict[str, Any]]:
    return [row for file in files for row in file.get(key) or []]

  def first(key: str, *, falsy: bool = True) -> Any:
    return next((value for header in headers if (value := header.get(key)) is not None and (falsy or value)), None)

  years = sorted(_unique((year for header in headers for year in header["fiscalYears"]), "start", "end"), key=lambda year: year["start"])
  fiscal_years = [{"yearIndex": index, "start": year["start"], "end": year["end"]} for index, year in enumerate(years, 1 - len(years))]
  current = fiscal_years[-1] if fiscal_years else {"start": None, "end": None}
  accounts, vouchers = _accounts(files), rows("vouchers")
  sie_type = headers[0]["sieType"]
  for header in headers:
    if header["sieType"] is not None and (sie_type is None or header["sieType"] > sie_type):
      sie_type = header["sieType"]
  return {
    "header": {
      "sieType": sie_type,
      # One file marked as already imported marks the whole view.
      "flagga": 1 if any(header.get("flagga") == 1 for header in headers) else first("flagga"),
      "program": first("program"),
      "programVersion": first("programVersion"),
      "generatedDate": first("generatedDate"),
      "format": first("format"),
      "companyName": _most_common(header.get("companyName") for header in headers),
      "orgNumber": _most_common(header.get("orgNumber") for header in headers),
      "address": first("address"),
      "fiscalYears": fiscal_years,
      "currency": first("currency", falsy=False) or "SEK",
      "kontoPlanType": first("kontoPlanType"),
    },
    "accounts": accounts,
    **{key: rows(key) for key in ("openingBalances", "closingBalances", "resultBalances", "objectOpeningBalances", "objectClosingBalances")},
    "vouchers": vouchers,
    "dimensions": _unique(rows("dimensions"), "sieDimNo"),
    "dimensionValues": _unique(rows("dimensionValues"), "sieDimNo", "code"),
    "issues": rows("issues"),
    "stats": {
      "totalAccounts": len(accounts),
      "totalVouchers": len(vouchers),
      "totalTransactionLines": sum(len(voucher["lines"]) for voucher in vouchers),
      "fiscalYearStart": current["start"],
      "fiscalYearEnd": current["end"],
    },
  }
