"""Pure arithmetic for kundförlust (port of src/lib/customer-loss/amounts.ts; build spec 4.2 rows F, F2, G and H).

Every amount is SEK and comes from the ledger: the invoice's own posted voucher (the one invoices.journal_entry_id names) and the
vouchers of its credit notes. The open part of the claim is what 151x still carries for the invoice (open_claim):
invoices.remaining_amount, checked against those vouchers before anything is booked, plus any öresavrundning the invoice's own
verifikat booked on 3740.

- The VAT share of the open part is taken per output VAT account, pro rata to the open part of the receivable: a partial payment paid
  the same proportion of every rate. Reverse charge, export and VAT-exempt invoices have no output VAT line, so their share is zero.
  ML 8 kap 16 § reduces the beskattningsunderlag only by what was not received.
- The ruta 05 base of each share is the share at its rate (vat * 100 / rate, to the öre). Ruta 05 is declared in whole kronor, so the
  öre rounding of a derived base never reaches the declaration.
- The befarad reserve is the open part net of its VAT (BAS practice: the reserve covers the receivable excluding VAT; VAT moves only
  once the loss is konstaterad).

A VatShare is {account, rate, vat, base}, as stored in invoice_write_offs.vat_by_rate. A write-off row is a mapping of its columns.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.bookkeeping.ore_rounding import booked_ore_rounding, ore_rounding_line, ore_settlement_residual
from api.money import ORE_ROUNDING_ACCOUNT, round_ore, sum_ore, to_double
from api.reports.service import ACCOUNT_RUTA

type VatShare = dict[str, Any]
type LedgerLine = Mapping[str, Any]
type WriteOffRow = Mapping[str, Any]

_ZERO = Decimal(0)
_RATE_BY_BOX = {"ruta10": 25, "ruta11": 12, "ruta12": 6}
_RECEIVABLE = re.compile(r"151[0-9]")


def output_vat_rate(account: str) -> int | None:
  """The rate of an output VAT account on domestic sales (rutorna 10 to 12), or None for any other account. Read from the
  momsdeklaration's own mapping so the two can never disagree."""
  mapping = ACCOUNT_RUTA.get(account)
  return _RATE_BY_BOX.get(mapping["box"]) if mapping and mapping["side"] == "credit" else None


def is_receivable_account(account: str) -> bool:
  """Kundfordringar on the invoice's own voucher: 151x except 1513 (Skatteverket's share) and 1519 (the reserve)."""
  return _RECEIVABLE.fullmatch(account) is not None and account not in ("1513", "1519")


def _credit(line: LedgerLine) -> Decimal:
  return (line["credit_amount"] or _ZERO) - (line["debit_amount"] or _ZERO)


def _credit_on(lines: Iterable[LedgerLine], account: str) -> Decimal:
  return round_ore(sum((_credit(line) for line in lines if line["account_number"] == account), _ZERO))


def _pro_rata(amount: Decimal, part: Decimal, whole: Decimal) -> Decimal:
  """`amount * part / whole` to the öre, multiplied first, in the doubles the TS rounded."""
  return round_ore(to_double(amount) * to_double(part) / to_double(whole))


def open_vat_by_account(invoice_lines: Sequence[LedgerLine], credit_note_lines: Sequence[LedgerLine]) -> dict[str, Decimal]:
  """Output VAT per account still standing on the invoice: the credits on the invoice's voucher minus the debits its credit notes
  booked back."""
  lines = [*invoice_lines, *credit_note_lines]
  accounts = dict.fromkeys(line["account_number"] for line in lines if output_vat_rate(line["account_number"]) is not None)
  return {account: vat for account in accounts if (vat := _credit_on(lines, account)) > 0}


def receivable_basis(invoice_lines: Sequence[LedgerLine], credit_note_lines: Sequence[LedgerLine]) -> Decimal:
  """The receivable the invoice put on 151x, less what its credit notes took off."""
  return round_ore(-sum((_credit(line) for line in [*invoice_lines, *credit_note_lines] if is_receivable_account(line["account_number"])), _ZERO))


def booked_ore_on_ledger(invoice_lines: Sequence[LedgerLine], credit_note_lines: Sequence[LedgerLine]) -> Decimal:
  """The öresavrundning the invoice's own voucher and its credit notes' put on 3740, as a credit: > 0 when 151x carries more than the
  invoice total (the total was rounded up to "Att betala"), < 0 when it carries less."""
  return _credit_on([*invoice_lines, *credit_note_lines], ORE_ROUNDING_ACCOUNT)


def reached_ledger_as_receivable(invoice_lines: Sequence[LedgerLine]) -> bool:
  """Whether the invoice's own voucher put a receivable on 151x (the booked-branch rule, build spec 4.2 F)."""
  return any(is_receivable_account(line["account_number"]) and (line["debit_amount"] or _ZERO) > 0 for line in invoice_lines)


def _base_of(vat: Decimal, rate: int) -> Decimal:
  return _pro_rata(vat, Decimal(100), Decimal(rate))


def _share(account: str, rate: int, vat: Decimal) -> VatShare:
  return {"account": account, "rate": rate, "vat": vat, "base": _base_of(vat, rate)}


def vat_shares_of_part(open_vat: Mapping[str, Decimal], basis: Decimal, part: Decimal) -> list[VatShare]:
  """The VAT share of `part` of a claim whose receivable is `basis` with `open_vat` per account. A share is rounded to the öre per
  account; the net side takes whatever is left, so the voucher always balances."""
  if basis <= 0 or part <= 0:
    return []
  ratio = to_double(min(part, basis)) / to_double(basis)
  shares: list[VatShare] = []
  for account, vat in sorted(open_vat.items()):
    rate = output_vat_rate(account)
    if rate is None:
      continue
    share = vat if part >= basis else round_ore(to_double(vat) * ratio)
    if share > 0:
      shares.append(_share(account, rate, share))
  return shares


def total_vat(shares: Iterable[VatShare]) -> Decimal:
  return sum_ore([s["vat"] for s in shares])


def live_rows(rows: Sequence[WriteOffRow]) -> list[WriteOffRow]:
  """The rows still standing: every row that is neither an annulment nor annulled."""
  annulled = {r["reverses_id"] for r in rows if r["kind"] == "annulled"}
  return [r for r in rows if r["kind"] != "annulled" and r["id"] not in annulled]


def reserve_outstanding(rows: Sequence[WriteOffRow]) -> Decimal:
  """The befarad reserve still on 1519 for the invoice."""
  total = _ZERO
  for row in live_rows(rows):
    if row["kind"] == "doubtful":
      total += row["net_amount"]
    elif row["kind"] == "reversed_doubtful":
      total -= row["net_amount"]
    elif row["kind"] == "confirmed":
      total -= row["reserve_released"]
  return max(_ZERO, round_ore(total))


@dataclass(frozen=True, slots=True)
class OpenClaim:
  """The open part of a claim that reached the ledger, and the output VAT riding on it. `amount` is what 151x still carries for the
  invoice: what a konstaterad loss credits 1510."""

  amount: Decimal
  shares: list[VatShare]


def open_claim(*, open_vat: Mapping[str, Decimal], basis: Decimal, paid: Decimal, remaining: Decimal, ore: Decimal) -> OpenClaim | None:
  """The open part of a booked claim: the receivable less what was paid, when it is the reskontra's remaining amount or differs from it
  by exactly the öresavrundning the invoice's own vouchers booked on 3740 (inside the öre band, booked_ore_rounding). None when the
  ledger and the reskontra disagree in any other way, or nothing is left on 151x.

  The VAT share is taken on the reskontra (remaining of paid + remaining), the öre left out: 3740 carries no VAT, so where the öre was
  booked, at issue or at payment, never changes the VAT a decision moves. Without öre on the ledger that is the receivable itself, as
  it always was."""
  remaining = round_ore(remaining)
  amount = round_ore(basis - paid)
  gap = round_ore(amount - remaining)
  if amount <= 0:
    return None
  if gap != 0 and (gap != round_ore(ore) or booked_ore_rounding(remaining, amount) == 0):
    return None
  shares = vat_shares_of_part(open_vat, round_ore(basis - gap), remaining)
  # Rounded down with less than the öre left on 151x, the reskontra's VAT is more than 151x carries: no claim a decision can book net
  # of VAT.
  if gap != 0 and total_vat(shares) > amount:
    return None
  return OpenClaim(amount, shares)


def reserve_target(claim: OpenClaim) -> Decimal:
  """The reserve a still-open claim calls for: the claim net of its VAT."""
  return round_ore(claim.amount - total_vat(claim.shares)) if claim.amount > 0 else _ZERO


def shares_of_reserve(shares: Sequence[VatShare], to_book: Decimal, target: Decimal) -> list[VatShare]:
  """The claim's shares scaled to the part of its reserve target booked now (planDoubtful)."""
  scaled = [{**s, "vat": _pro_rata(s["vat"], to_book, target), "base": _pro_rata(s["base"], to_book, target)} for s in shares]
  return [s for s in scaled if s["vat"] > 0]


def live_confirmed(rows: Sequence[WriteOffRow]) -> WriteOffRow | None:
  """The live konstaterad decision, if the invoice is written off."""
  return next((r for r in live_rows(rows) if r["kind"] == "confirmed"), None)


def recovery_left(confirmed: WriteOffRow, prior_recoveries: Sequence[WriteOffRow]) -> Decimal:
  """What a recovery can still take off a written-off claim: the amount written off less what was recovered."""
  return round_ore(confirmed["amount"] - sum_ore([r["amount"] for r in prior_recoveries]))


def recovery_shares(confirmed: WriteOffRow, prior_recoveries: Sequence[WriteOffRow], amount: Decimal) -> tuple[list[VatShare], Decimal]:
  """The VAT share of a recovery of `amount` on a written-off claim, and what was left to recover: pro rata to the written-off VAT per
  account, and the exact remainder when the recoveries reach the written-off amount, so every recovery together reports back exactly
  the VAT the write-off took off, per rate, to the öre."""
  written_off = confirmed["amount"]
  left = recovery_left(confirmed, prior_recoveries)
  if amount <= 0 or written_off <= 0:
    return [], left
  prior: dict[str, Decimal] = {}
  for row in prior_recoveries:
    for s in row["vat_by_rate"] or []:
      prior[s["account"]] = round_ore(prior.get(s["account"], _ZERO) + s["vat"])
  closes = round_ore(amount - left) >= 0
  shares: list[VatShare] = []
  for s in confirmed["vat_by_rate"] or []:
    remaining_vat = round_ore(s["vat"] - prior.get(s["account"], _ZERO))
    vat = remaining_vat if closes else min(remaining_vat, _pro_rata(s["vat"], amount, written_off))
    if vat > 0:
      shares.append(_share(s["account"], s["rate"], vat))
  return shares, left


def recovery_closing_amounts(*, left: Decimal, total: Decimal, basis: Decimal, to_pay_rounding: Decimal | None) -> list[Decimal]:
  """The amounts other than `left` that close a written-off claim: what the invoice itself asked for, its "Att betala" (total +
  to_pay_rounding) or its exact total, less what was paid and recovered. The write-off took off what 151x carried (basis less paid), so
  the gap to either figure is constant: the figure less basis. A recovery of one of them settles the claim in full, its VAT reported
  again to the öre, and the gap goes to 3740 like the öre of any payment (ore_settlement_residual, the band every payment books by).
  Any other gap is not rounding: above what is left it is refused, below it a part payment. to_pay_rounding None (a credit note changed
  what the invoice asks for): no figure but `left` closes."""
  left = round_ore(left)
  if left <= 0 or to_pay_rounding is None:
    return []
  out: list[Decimal] = []
  for asked in (round_ore(total + to_pay_rounding), round_ore(total)):
    amount = round_ore(left + asked - basis)
    if amount == left or amount <= 0 or ore_settlement_residual(left, amount) == 0 or amount in out:
      continue
    out.append(amount)
  return out


# ── Voucher lines ────────────────────────────────────────────────────────────────────────────────────────────────


def _line(account: str, debit: Decimal, credit: Decimal, description: str) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": round_ore(debit), "credit_amount": round_ore(credit), "line_description": description}


def doubtful_lines(reserve: Decimal, tag: str) -> list[dict[str, Any]]:
  """F: Dr 6352 / Cr 1519."""
  text = f"Befarad kundförlust faktura {tag}"
  return [_line("6352", reserve, _ZERO, text), _line("1519", _ZERO, reserve, text)]


def reserve_release_lines(release: Decimal, tag: str) -> list[dict[str, Any]]:
  """F2: Dr 1519 / Cr 6352."""
  text = f"Återförd befarad kundförlust faktura {tag}"
  return [_line("1519", release, _ZERO, text), _line("6352", _ZERO, release, text)]


def confirmed_lines(*, amount: Decimal, shares: Sequence[VatShare], reserve: Decimal, receivable_account: str, tag: str) -> list[dict[str, Any]]:
  """G: Dr 6351 (net) + Dr 26xx per account / Cr 1510, plus the reserve back."""
  text = f"Konstaterad kundförlust faktura {tag}"
  net = round_ore(amount - total_vat(shares))
  return [
    *([_line("6351", net, _ZERO, text)] if net > 0 else []),
    *(_line(s["account"], s["vat"], _ZERO, f"Minskad utgående moms {s['rate']} % kundförlust faktura {tag}") for s in shares),
    _line(receivable_account, _ZERO, amount, text),
    *(reserve_release_lines(reserve, tag) if reserve > 0 else []),
  ]


@dataclass(frozen=True, slots=True)
class RecoveryPlan:
  """recovered.ts RecoveryPlan: `amount` is taken off the written-off claim, VAT included; `received` is the money that came in,
  `amount` or an öresavrundning away from it."""

  amount: Decimal
  received: Decimal
  net: Decimal
  vat: Decimal
  shares: Sequence[Mapping[str, Any]]


def recovery_lines(plan: RecoveryPlan, *, payment_account: str, tag: str) -> list[dict[str, Any]]:
  """H: Dr payment account / Cr 3950 (net) + Cr 26xx per account, for the `amount` taken off the claim. When the money that came in
  differs from it by the öresavrundning (recovery_closing_amounts), the bank leg books what came in and 3740 the gap."""
  text = f"Återvunnen kundförlust faktura {tag}"
  ore = round_ore(plan.amount - plan.received)
  return [
    _line(payment_account, plan.received, _ZERO, text),
    *([_line("3950", _ZERO, plan.net, text)] if plan.net > 0 else []),
    *(_line(s["account"], _ZERO, s["vat"], f"Utgående moms {s['rate']} % återvunnen kundförlust faktura {tag}") for s in plan.shares),
    *([dict(ore_rounding_line(ore, "customer"))] if ore != 0 else []),
  ]
