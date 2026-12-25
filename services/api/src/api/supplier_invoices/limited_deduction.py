"""Begränsat momsavdrag on a supplier invoice row (crm#1617): the part of src/lib/supplier-invoices/limited-deduction.ts
that books a deduction, read by the MCP inbox door. The rest of the file (the personbil accounts, limitedDeductionApplies,
deductionForStatedVat) serves the editor alone: apps/web/src/lib/supplier-invoices/limited-deduction.ts.

Some purchases carry full Swedish moms on the invoice but give only part of it as ingående moms (ML 2023:200 13 kap.): half
the moms on leasing or hiring a personbil, the moms on at most 300 kr per person on representation. The part that cannot be
deducted is a cost, so it belongs on the row's cost account, not on 2641, and the payable stays the invoice total.

The row's amount grows by the non-deductible moms and its vat_amount is the deductible part. A row whose moms is not
deductible at all goes at 0 % with the moms in its amount, because a stored vat_amount of 0 reads as "nothing stored" and
would be recomputed from the rate.

The arithmetic is the TS's, in doubles; amounts leave as Decimal.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, TypedDict

from api.bookkeeping.gross_split import net_vat
from api.money import Number, from_double, round_ore_double, to_double


@dataclass(frozen=True, slots=True)
class BookedLimitedDeduction:
  items: list[dict[str, Any]]
  """The rows as the registration books them, without vat_deduction_share."""
  non_deductible_vat: list[Decimal]
  """Per row, the moms booked as cost instead of ingående moms."""


class DeductedLine(TypedDict):
  line_number: int
  invoiced_vat: Decimal
  deductible_vat: Decimal
  vat_as_cost: Decimal


@dataclass(frozen=True, slots=True)
class StagedLineDeduction:
  lines: list[dict[str, Any]]
  """The lines to stage: a deducted line keeps its share, its amount grown by the moms booked as cost."""
  deducted: list[DeductedLine]
  """Per deducted line: the moms the invoice states, the part deducted and the part booked as cost."""
  invalid_lines: list[int]
  """Line numbers given a share that the invoice does not have or that carry no moms."""


def _invoiced_row_vat(row: Mapping[str, Any]) -> float:
  if row.get("invoiced_vat") is not None:
    return round_ore_double(to_double(row["invoiced_vat"]))
  return net_vat(round_ore_double(to_double(row["amount"])), to_double(row["vat_rate"]))


def _deductible_row_vat(row: Mapping[str, Any], share: Number) -> float:
  full = _invoiced_row_vat(row)
  return min(full, max(0.0, round_ore_double(full * to_double(share))))


def invoiced_row_vat(row: Mapping[str, Any]) -> Decimal:
  """invoicedRowVat: the row's moms as the invoice states it: its invoiced_vat, else amount x moms sats."""
  return from_double(_invoiced_row_vat(row))


def deductible_row_vat(row: Mapping[str, Any], share: Number) -> Decimal:
  """deductibleRowVat: the moms deducted on a row at a share of its moms, in whole öre."""
  return from_double(_deductible_row_vat(row, share))


def book_limited_deduction(items: Sequence[Mapping[str, Any]], applies: bool) -> BookedLimitedDeduction:
  """bookLimitedDeduction: the rows the registration books. A deduction only applies to a row with moms on a positive
  amount, on an invoice that can carry one (`applies`); it is held between 0 and the row's moms."""
  booked: list[dict[str, Any]] = []
  non_deductible_vat: list[Decimal] = []
  for item in items:
    row = {key: value for key, value in item.items() if key != "vat_deduction_share"}
    booked.append(row)
    share = item.get("vat_deduction_share")
    full = _invoiced_row_vat(item)
    if not applies or share is None or full <= 0:
      non_deductible_vat.append(Decimal(0))
      continue
    deductible = _deductible_row_vat(item, share)
    non_deductible = round_ore_double(full - deductible)
    non_deductible_vat.append(from_double(non_deductible))
    if non_deductible == 0:
      continue
    row["amount"] = from_double(round_ore_double(round_ore_double(to_double(item["amount"])) + non_deductible))
    if deductible == 0:
      row["vat_rate"] = Decimal(0)
      row.pop("vat_amount", None)
    else:
      row["vat_amount"] = from_double(deductible)
  return BookedLimitedDeduction(items=booked, non_deductible_vat=non_deductible_vat)


def deduct_staged_lines(lines: Sequence[Mapping[str, Any]], shares: Mapping[int, Number]) -> StagedLineDeduction:
  """deductStagedLines: begränsat momsavdrag on the MCP inbox door's staged lines (`{line_number, line_total, vat_rate,
  vat_amount}`, vat_amount being the line's part of the document's moms), by line number: each line is booked as the editor's
  row is, from the moms the line carries, so the lines incl. moms stay the invoice total."""
  vat_by_line: dict[int, float] = {}
  for line in lines:
    vat_by_line.setdefault(line["line_number"], to_double(line["vat_amount"]))
  booked = book_limited_deduction(
    [
      {
        "amount": line["line_total"],
        "vat_rate": line["vat_rate"],
        "invoiced_vat": line["vat_amount"],
        "vat_deduction_share": shares.get(line["line_number"]),
      }
      for line in lines
    ],
    True,
  )
  staged: list[dict[str, Any]] = []
  deducted: list[DeductedLine] = []
  for line, row, vat_as_cost in zip(lines, booked.items, booked.non_deductible_vat, strict=True):
    if vat_as_cost == 0:
      staged.append(dict(line))
      continue
    deductible = row.get("vat_amount", Decimal(0))
    deducted.append(
      {
        "line_number": line["line_number"],
        "invoiced_vat": from_double(to_double(line["vat_amount"])),
        "deductible_vat": deductible,
        "vat_as_cost": vat_as_cost,
      }
    )
    staged.append(
      {
        **line,
        "line_total": row["amount"],
        "vat_rate": row["vat_rate"],
        "vat_amount": deductible,
        "vat_deduction_share": shares[line["line_number"]],
      }
    )
  return StagedLineDeduction(
    lines=staged,
    deducted=deducted,
    invalid_lines=[line_number for line_number in shares if not vat_by_line.get(line_number, 0.0) > 0],
  )
