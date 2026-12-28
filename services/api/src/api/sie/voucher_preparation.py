"""An SIE file's verifikat prepared for the import job (prepareSIEVouchers, seriesNumberedInOrder and
computeVoucherNumberRanges of src/lib/import/sie-import.ts).

Each verifikat keeps the series and number of the source system (BFNAR 2013:2), so books moved from Fortnox (B
kundfakturor, C inbetalningar) can still be traced to it. One that cannot be booked is skipped and its number held: the
next booked verifikat of the series carries the count as `numberGap`, the writer reserves that many numbers before it and
documents the gap (voucher_gap_explanations). Without that, every later verifikat of the series lands one number low.

Entries, skipped verifikat and held numbers are dicts under their TS keys, since the job stores them as JSON."""

import copy
import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from api.bookkeeping.line_balance import line_balance
from api.common.js_error import js_slice, js_trim
from api.dimensions.resolver import normalize_line_dimensions
from api.money import ORE_ROUNDING_ACCOUNT, round_ore, to_double
from api.sie.effective_balances import format_voucher_ref, get_effective_opening_balances, reads_as_opening_balance
from api.sie.import_entries import ZERO

_GAP_REFS_NAMED: Final = 5
"""How many held verifikat a gap's explanation names before it counts the rest."""
_EXPLANATION_LIMIT: Final = 500

type PendingNumberGaps = dict[str, dict[str, Any]]
"""By series, the skipped verifikat no booked one has followed yet: `{count, refs, named?}`, `named` being the numbers the
refs cover once one of them names a range; absent, one each."""


def _has_number(voucher: Mapping[str, Any]) -> bool:
  """Whether the verifikat's own number identifies it. A SIE4I one has none and a repeated number belongs to the earlier
  verifikat (journal_import_source_owned_idx)."""
  number = voucher.get("number")
  return not voucher.get("numberOmitted") and not voucher.get("numberRepeated") and number is not None and math.isfinite(number)


def _series_of(voucher: Mapping[str, Any]) -> str:
  return js_trim(voucher.get("series") or "")


def series_numbered_in_order(vouchers: Sequence[Mapping[str, Any]]) -> list[str]:
  """seriesNumberedInOrder: the series whose numbers rise through the whole file. Only there can a number missing between
  two verifikat hold its place."""
  last: dict[str, int] = {}
  disordered: set[str] = set()
  for voucher in vouchers:
    series = _series_of(voucher)
    if not series or not _has_number(voucher):
      continue
    if series in last and voucher["number"] <= last[series]:
      disordered.add(series)
    last[series] = voucher["number"]
  return [series for series in last if series not in disordered]


def compute_voucher_number_ranges(mapping: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """computeVoucherNumberRanges: the first and last number each series got, from `{sourceId, series, targetNumber}` rows."""
  by_series: dict[str, list[int]] = {}
  for entry in mapping:
    by_series.setdefault(entry["series"], []).append(entry["targetNumber"])
  return [{"series": series, "from": min(numbers), "to": max(numbers)} for series, numbers in by_series.items()]


def _number_gap_explanation(held: Mapping[str, Any]) -> str:
  rest = held["count"] - held.get("named", len(held["refs"]))
  named = ", ".join(held["refs"]) + (f" och {rest} till" if rest > 0 else "")
  one = held["count"] == 1
  text = (
    f"SIE-import: källsystemets {'verifikation' if one else 'verifikationer'} {named} bokfördes inte. "
    + f"{'Numret hålls tomt' if one else 'Numren hålls tomma'} så att serien följer källsystemets numrering."
  )
  return text if len(text.encode("utf-16-le")) // 2 <= _EXPLANATION_LIMIT else f"{js_slice(text, _EXPLANATION_LIMIT - 1)}…"


@dataclass(slots=True)
class _NumberHolds:
  """The numbers held per series, and the last source number seen, carried from one group of verifikat to the next."""

  pending: PendingNumberGaps
  last_numbers: dict[str, int]
  numbered_in_order: Collection[str]

  def hold(self, series: str, ref: str, count: int) -> None:
    held = self.pending.setdefault(series, {"count": 0, "refs": []})
    held["count"] += count
    if len(held["refs"]) < _GAP_REFS_NAMED:
      named = held.get("named", len(held["refs"]))
      held["refs"].append(ref)
      if count != 1 or "named" in held:
        held["named"] = named + count

  def hold_missing_before(self, voucher: Mapping[str, Any]) -> None:
    """Hold the numbers the file skips before this verifikat: ones the source system left out of the export."""
    series = _series_of(voucher)
    if not series or series not in self.numbered_in_order or not _has_number(voucher):
      return
    number, last = voucher["number"], self.last_numbers.get(series)
    if last is not None and number > last + 1:
      missing = number - last - 1
      first = f"{series}{last + 1}"
      self.hold(series, f"{first if missing == 1 else f'{first}-{series}{number - 1}'} (finns inte i filen)", missing)
    self.last_numbers[series] = number

  def release(self, series: str) -> dict[str, Any]:
    held = self.pending.pop(series, None)
    return {} if held is None else {"numberGap": {"count": held["count"], "explanation": _number_gap_explanation(held)}}


def _mapped_lines(voucher: Mapping[str, Any], account_map: Mapping[str, str]) -> tuple[list[dict[str, Any]], list[str]]:
  """The verifikat's lines on the company's accounts, without its zero lines, and the accounts that have no mapping. In SIE
  a positive amount is debit."""
  lines: list[dict[str, Any]] = []
  unmapped: dict[str, None] = {}
  for line in voucher["lines"]:
    target = account_map.get(line["account"])
    if not target:
      unmapped[line["account"]] = None
      continue
    amount = to_double(line["amount"])
    if amount != 0:
      lines.append(
        {
          "account_number": target,
          "debit_amount": round_ore(amount) if amount > 0 else ZERO,
          "credit_amount": round_ore(abs(amount)) if amount < 0 else ZERO,
          "line_description": line.get("description") or None,
          "dimensions": line.get("dimensions"),
        }
      )
  return lines, list(unmapped)


def _signature(line: Mapping[str, Any]) -> str | None:
  return js_trim(line.get("signature") or "") or None


def _correction_snapshots(source_lines: Sequence[Mapping[str, Any]], account_map: Mapping[str, str]) -> list[dict[str, Any]]:
  """The rättelselogg's rows for lines struck or added in the source system. They are a trail and no booking, so an unmapped
  account stays the source's own."""
  moved = [line for line in source_lines if line["amount"] != 0]
  return [
    {
      "account_number": account_map.get(line["account"], line["account"]),
      "debit_amount": round_ore(line["amount"]) if line["amount"] > 0 else ZERO,
      "credit_amount": round_ore(abs(line["amount"])) if line["amount"] < 0 else ZERO,
      "line_description": line.get("description") or None,
      "sort_order": index,
      "signature": _signature(line),
    }
    for index, line in enumerate(moved)
  ]


def _corrections_of(voucher: Mapping[str, Any], account_map: Mapping[str, str]) -> dict[str, Any]:
  """The verifikat's #BTRANS (struck) and #RTRANS (added) history. Its own signature is the first of its rows', for the log
  row's external_signature."""
  history = voucher.get("corrections")
  if not history:
    return {}
  struck, added = (_correction_snapshots(history[key], account_map) for key in ("struck", "added"))
  if not struck and not added:
    return {}
  signature = next((found for line in (*history["struck"], *history["added"]) if (found := _signature(line))), None)
  return {"corrections": {"struck": struck, "added": added, "signature": signature}}


def _refusal(voucher: Mapping[str, Any], lines: Sequence[Mapping[str, Any]], unmapped: Sequence[str]) -> tuple[dict[str, Any], str] | None:
  """Why the verifikat cannot be booked, as the skipped row's own keys and as the gap's explanation words it, or None."""
  if unmapped:
    return {"reason": "unmapped", "unmappedAccounts": list(unmapped)}, "konto utan mappning"
  if not lines:
    cancelled = bool((voucher.get("corrections") or {}).get("struck"))
    return {"reason": "zero_lines"}, "makulerat i källsystemet" if cancelled else "saknar rader med belopp"
  if len(lines) == 1:
    return {"reason": "single_line"}, "bara en rad"
  balance = line_balance(lines)
  if abs(balance.difference) > 1:
    totals = {"balanceDiff": abs(balance.difference), "totalDebit": balance.total_debit, "totalCredit": balance.total_credit}
    return {"reason": "unbalanced", **totals}, "balanserar inte"
  return None


def _description(voucher: Mapping[str, Any], voucher_id: str) -> str:
  if voucher.get("numberRepeated"):
    # It carries no source number, so the text names the source verifikat.
    return f"{voucher.get('description') or 'Import'} ({_series_of(voucher)}{voucher['number']} i filen, numret upprepas)"
  return voucher.get("description") or f"Import: {voucher_id}"


def prepare_sie_vouchers(
  parsed: Mapping[str, Any],
  account_map: Mapping[str, str],
  default_series: str,
  sie_import_id: str,
  *,
  start_ordinal: int,
  account_ids: Mapping[str, str],
  has_current_year_ib: bool | None = None,
  pending_number_gaps: PendingNumberGaps | None = None,
  numbered_in_order: Collection[str] = (),
  last_source_numbers: Mapping[str, int] | None = None,
) -> dict[str, Any]:
  """prepareSIEVouchers: `{preparedEntries, skippedDetails, pendingNumberGaps, lastSourceNumbers}`; the last two are the next
  group's input.

  A verifikat is skipped when an account has no mapping, when fewer than two lines carry an amount, or when it is more than
  1 SEK off balance. A smaller difference gets a line of its own on 3740, never a changed line. `start_ordinal` is the
  group's offset in the file. `default_series` is only for a verifikat without a series (SIE4I). `numbered_in_order`
  (series_numbered_in_order) names the series where a missing number is held; an append holds none."""
  holds = _NumberHolds(copy.deepcopy(pending_number_gaps or {}), dict(last_source_numbers or {}), numbered_in_order)
  if has_current_year_ib is None:
    has_current_year_ib = bool(get_effective_opening_balances(parsed)["balances"])
  year_start = parsed["stats"].get("fiscalYearStart")
  entries: list[dict[str, Any]] = []
  skipped: list[dict[str, Any]] = []

  for ordinal, voucher in enumerate(parsed["vouchers"], start_ordinal):
    voucher_id = format_voucher_ref(voucher, ordinal + 1)
    source_series = _series_of(voucher)
    series = source_series or default_series
    lines, unmapped = _mapped_lines(voucher, account_map)
    holds.hold_missing_before(voucher)

    refusal = _refusal(voucher, lines, unmapped)
    if refusal is not None:
      reason, why = refusal
      skipped.append(
        {
          "voucherId": voucher_id,
          "date": voucher["date"].isoformat(),
          "description": voucher.get("description"),
          **reason,
          "mappedLineCount": len(lines),
          "originalLineCount": len(voucher["lines"]),
          "sourceLines": [{"account": line["account"], "amount": line["amount"]} for line in voucher["lines"]],
        }
      )
      if _has_number(voucher):
        holds.hold(series, f"{voucher_id} ({why})", 1)
      continue

    difference = line_balance(lines).difference
    if difference != 0:
      rounding = {"debit_amount": max(-difference, ZERO), "credit_amount": max(difference, ZERO)}
      lines.append({"account_number": ORE_ROUNDING_ACCOUNT, **rounding, "line_description": "Öresutjämning", "dimensions": None})

    accounts = [line["account_number"] for line in lines]
    opening = not has_current_year_ib and reads_as_opening_balance(voucher["date"], year_start, accounts, voucher.get("description"))
    entries.append(
      {
        "sourceId": voucher_id,
        "sieImportId": sie_import_id,
        "sourceOrdinal": ordinal,
        "series": series,
        "date": voucher["date"].isoformat(),
        "description": _description(voucher, voucher_id),
        "sourceSeries": source_series or None,
        "sourceNumber": voucher["number"] if _has_number(voucher) else None,
        "sourceType": "opening_balance" if opening else "import",
        **holds.release(series),
        **_corrections_of(voucher, account_map),
        "lines": [
          {
            "account_number": line["account_number"],
            "account_id": account_ids.get(line["account_number"]) or None,
            "debit_amount": line["debit_amount"],
            "credit_amount": line["credit_amount"],
            "currency": "SEK",
            "line_description": line["line_description"],
            "sort_order": index,
            "dimensions": normalize_line_dimensions({"dimensions": line["dimensions"]}),
          }
          for index, line in enumerate(lines)
        ],
      }
    )

  return {"preparedEntries": entries, "skippedDetails": skipped, "pendingNumberGaps": holds.pending, "lastSourceNumbers": holds.last_numbers}
