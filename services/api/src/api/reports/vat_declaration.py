"""The momsdeklaration of a period, read off the general ledger (port of src/lib/reports/vat-declaration.ts): the balances of
the VAT and revenue accounts, each on its ruta. The accounting method takes no part: a kontantmetod company's entries are
already dated by payment, so summing the posted lines is right for both methods.
"""

from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.accruals_accounts import is_interim_balance_account
from api.common.dates import today_iso_stockholm
from api.common.invariants.uuid import is_uuid
from api.common.refusal import coded_refusal
from api.money import ORE_ROUNDING_ACCOUNT, multiply_ore, round_ore
from api.reports.period_dates import calculate_period_dates, fiscal_period_for_vat_year
from api.reports.vat_accounts import ACCOUNT_RUTA, VAT_ACCOUNTS, VAT_INPUT_ACCOUNTS, VAT_OUTPUT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.reports.vat_filing_gate import rc_basis_totals_by_rate
from api.reports.vat_revenue_accounts import DynamicVatAccounts, fetch_dynamic_vat_accounts, is_unclassified_revenue_account

_ZERO = Decimal(0)

RUTOR = tuple(
  f"ruta{box}"
  for box in (
    *("05", "06", "07", "08", "10", "11", "12", "20", "21", "22", "23", "24", "30", "31", "32"),
    *("35", "36", "37", "38", "39", "40", "41", "42", "48", "49", "50", "60", "61", "62"),
  )
)
RC_INPUT_VAT_ACCOUNTS = ("2645", "2647")

# The rutor ruta 49 nets (FK009): summaMoms = (10 + 11 + 12 + 30 + 31 + 32 + 60 + 61 + 62) - 48, as box and sign.
RUTA_49_TERMS: tuple[tuple[str, int], ...] = (
  *((box, 1) for box in ("ruta10", "ruta11", "ruta12", "ruta30", "ruta31", "ruta32", "ruta60", "ruta61", "ruta62")),
  ("ruta48", -1),
)


class DeferralShare(TypedDict):
  """One revenue account a verifikat's interim lines read as: `share` of its 29xx lines, `accrued_share` of its 17xx lines."""

  target_account: str
  share: Decimal
  accrued_share: Decimal


type InvoiceDeferralShares = Mapping[str, Sequence[DeferralShare]]


class DeclarationLine(TypedDict):
  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal


class VatRutaContribution(TypedDict):
  """One account's balance as it lands in one ruta, unrounded, on the ruta's side: credit - debit for 'credit'."""

  account_number: str
  box: str
  side: str
  amount: Decimal


def is_moms_account(account: str) -> bool:
  return account.startswith("26")


class PeriodDates(TypedDict):
  start: str
  end: str
  source: str  # 'fiscal_period', 'calendar', or 'calendar_fallback' (a yearly period of a company without räkenskapsår).


async def resolve_period_dates(
  session: AsyncSession, company_id: UUID | str, period_type: str, year: int, period: int, fiscal_period_id: UUID | str | None = None
) -> PeriodDates:
  """resolvePeriodDates: monthly and quarterly periods are calendar ones (SFL 26 kap.). Helårsmoms is declared per räkenskapsår
  (SFL 26 kap. 10-11 §§), which may be broken or up to 18 months long: the given fiscal period's bounds, else the recorded
  räkenskapsår ending in `year`. A company with räkenskapsår and none ending in `year` has no such period, and it is refused
  (VAT_REPORT_FISCAL_YEAR_NOT_FOUND); one with none at all has no verifikat either, and gets the calendar year."""
  if period_type == "yearly":
    rows = await session.execute(
      text("""
        SELECT id::text AS id, period_start::text AS period_start, period_end::text AS period_end
        FROM fiscal_periods WHERE company_id = CAST(:c AS uuid) ORDER BY period_start
      """),
      {"c": str(company_id)},
    )
    recorded = [dict(row) for row in rows.mappings()]
    if fiscal_period_id and is_uuid(str(fiscal_period_id)):
      given = next((fy for fy in recorded if fy["id"] == str(fiscal_period_id).lower()), None)
      if given:
        return {"start": given["period_start"], "end": given["period_end"], "source": "fiscal_period"}
    ending = sorted((fy for fy in recorded if fy["period_end"].startswith(f"{year}-")), key=lambda fy: fy["period_end"], reverse=True)
    # One that has not started only when nothing else ends in `year`.
    found = fiscal_period_for_vat_year(ending, year, today_iso_stockholm()) or next(iter(ending), None)
    if found:
      return {"start": found["period_start"], "end": found["period_end"], "source": "fiscal_period"}
    if recorded:
      raise _no_fiscal_year_ends_in(year, recorded)
  start, end = calculate_period_dates(period_type, year, period)  # type: ignore[arg-type]
  return {"start": start, "end": end, "source": "calendar_fallback" if period_type == "yearly" else "calendar"}


def _no_fiscal_year_ends_in(year: int, recorded: Iterable[Mapping[str, str]]) -> Exception:
  named = ", ".join(f"{fy['period_start']}..{fy['period_end']} (year {fy['period_end'][:4]})" for fy in recorded)
  return coded_refusal(
    "VAT_REPORT_FISCAL_YEAR_NOT_FOUND",
    f"No räkenskapsår ends in {year}, so there is no helårsmoms period {year}: helårsmoms is declared per "
    + f"räkenskapsår (SFL 26 kap. 10-11 §§) and named by the year it ends. The company's räkenskapsår: {named}.",
    {
      "description": "Pass year = the year one of the company's räkenskapsår ends (period_type yearly, period 1). gnubok_list_fiscal_periods lists them.",
      "tool": "gnubok_list_fiscal_periods",
    },
  )


class VatAccountTotals(TypedDict):
  totals: dict[str, dict[str, Decimal]]  # {debit, credit} by account.
  settlement_shaped_entries: list[dict[str, Any]]  # The untagged verifikat left out because they look like a momsredovisning.
  source_type_counts: dict[str, int]
  counted_opening_balances: list[dict[str, Any]]


async def fetch_vat_account_totals(
  session: AsyncSession, company_id: UUID | str, start: str, end: str, dynamic_ruta05_accounts: Sequence[str] = ()
) -> VatAccountTotals:
  """fetchVatAccountTotals: the period's totals per declaration account (get_vat_declaration_totals). The company's own ruta 05
  accounts join the measured accounts but never the settlement shape detector: a voucher booked 3013 D / 2650 K would then vanish
  from its own declaration. User accounts widen what is measured, never what counts as a momsredovisning."""
  from api.vat.declaration_totals_rpc import get_vat_declaration_totals

  payload = await get_vat_declaration_totals(
    session,
    UUID(str(company_id)),
    date.fromisoformat(start),
    date.fromisoformat(end),
    [*VAT_ACCOUNTS, *VAT_SETTLEMENT_NET_ACCOUNTS, *dynamic_ruta05_accounts],
    VAT_ACCOUNTS,
    VAT_SETTLEMENT_NET_ACCOUNTS,
  )
  return {
    "totals": {row["account_number"]: {"debit": row["debit"], "credit": row["credit"]} for row in payload["totals"]},
    "settlement_shaped_entries": payload["settlement_shaped_entries"],
    "source_type_counts": payload["source_type_counts"],
    "counted_opening_balances": payload["counted_opening_balances"],
  }


async def fetch_invoice_deferral_shares(session: AsyncSession, company_id: UUID | str) -> InvoiceDeferralShares:
  """fetchInvoiceDeferralShares: which verifikat's interim lines the momsdeklaration reads as a sale, and on which revenue
  account (crm#1919), by verifikat. A periodiserad invoice line credits 29xx (förutbetald) or 17xx (upplupen) instead of
  its revenue account with its whole moms on 26xx the same day, so the sale is reported in the period that carries its
  moms; a month of its periodisering nets to nothing. vat_invoice_deferral_shares decides."""
  from api.invoices.service import vat_invoice_deferral_shares

  shares: dict[str, list[DeferralShare]] = {}
  for row in await vat_invoice_deferral_shares(session, UUID(str(company_id))):
    part: DeferralShare = {"target_account": row["target_account"], "share": row["share"], "accrued_share": row["accrued_share"]}
    shares.setdefault(str(row["journal_entry_id"]), []).append(part)
  return shares


def read_deferred_sale_lines(entry_id: str, lines: Sequence[DeclarationLine], shares: InvoiceDeferralShares) -> list[DeclarationLine]:
  """readDeferredSaleLines: one verifikat's lines as the momsdeklaration reads them. On a verifikat that books a deferred or
  accrued sale, every interim line adds that sale on each revenue account at the part of its class, rounded to öre per line
  and part as the SQL's round(amount * share, 2). The interim line itself stays; it reaches no ruta."""
  read = list(lines)
  for line in lines:
    if not is_interim_balance_account(line["account_number"]):
      continue
    accrued = line["account_number"].startswith("17")
    for part in shares.get(entry_id, ()):
      share = part["accrued_share"] if accrued else part["share"]
      if share == 0:
        continue
      read.append(
        {
          "account_number": part["target_account"],
          "debit_amount": multiply_ore(line["debit_amount"], share),
          "credit_amount": multiply_ore(line["credit_amount"], share),
        }
      )
  return read


def vat_ruta_contributions(totals: Mapping[str, Mapping[str, Decimal]], dynamic_vat_accounts: Mapping[str, Any] | None = None) -> list[VatRutaContribution]:
  """vatRutaContributions: what each account adds to its ruta, in the order the rutor are summed: the fixed BAS map
  (ACCOUNT_RUTA) minus the accounts the company classified itself (`explicitAccounts`), then the company's own
  classification (`mappingByAccount`). The rutor are a fold over this list."""
  explicit = dynamic_vat_accounts["explicitAccounts"] if dynamic_vat_accounts else ()
  own = dynamic_vat_accounts["mappingByAccount"] if dynamic_vat_accounts else {}
  mappings = [(account, mapping) for account, mapping in ACCOUNT_RUTA.items() if account not in explicit] + list(own.items())
  contributions: list[VatRutaContribution] = []
  for account, mapping in mappings:
    t = totals.get(account)
    if t is None:
      continue
    amount = t["credit"] - t["debit"] if mapping["side"] == "credit" else t["debit"] - t["credit"]
    contributions.append({"account_number": account, "box": mapping["box"], "side": mapping["side"], "amount": amount})
  return contributions


def rutor_from_totals(totals: Mapping[str, Mapping[str, Any]], dynamic_vat_accounts: Mapping[str, Any] | None = None) -> dict[str, Decimal]:
  """rutorFromTotals: every ruta of the form from the per-account {debit, credit} totals, with the recomputed ruta 49 net."""
  rutor = dict.fromkeys(RUTOR, _ZERO)
  exact = {account: {side: Decimal(str(t[side])) for side in ("debit", "credit")} for account, t in totals.items()}
  for contribution in vat_ruta_contributions(exact, dynamic_vat_accounts):
    rutor[contribution["box"]] = round_ore(rutor[contribution["box"]] + contribution["amount"])
  rutor["ruta49"] = round_ore(sum((sign * rutor[box] for box, sign in RUTA_49_TERMS), _ZERO))
  return rutor


class VatDeclarationLedger(VatAccountTotals):
  dynamic_vat_accounts: DynamicVatAccounts
  rutor: dict[str, Decimal]


async def load_vat_declaration_ledger(session: AsyncSession, company_id: UUID | str, start: str, end: str) -> VatDeclarationLedger:
  """loadVatDeclarationLedger: the one definition of a period's rutor: the company's own account classification, the ledger
  totals over those accounts and the fixed BAS map, and rutor_from_totals over both. The declaration and the settlement
  proposal both read it, so the net the settlement books is the net the declaration files."""
  dynamic = await fetch_dynamic_vat_accounts(session, company_id)
  # The unconfigured accounts are only measured, so the declaration can name the ones with a balance: no ruta sums them.
  measured = [*dynamic["accounts"], *dynamic["unconfiguredRevenueAccounts"], *dynamic["unconfiguredVatAccounts"]]
  ledger = await fetch_vat_account_totals(session, company_id, start, end, measured)
  return {**ledger, "dynamic_vat_accounts": dynamic, "rutor": rutor_from_totals(ledger["totals"], dynamic)}


def vat_clearing_accounts(dynamic_vat_accounts: Mapping[str, Any]) -> list[str]:
  """vatClearingAccounts: every 26xx account a ruta of the declaration reads, which a momsredovisning clears: the BAS ones and
  those the company gave a momsruta of its own (a Fortnox chart's 2617)."""
  own = (account for account in dynamic_vat_accounts["mappingByAccount"] if account.startswith("26"))
  return sorted({*VAT_OUTPUT_ACCOUNTS, *VAT_INPUT_ACCOUNTS, *own})


def _rc_input_totals(totals: Mapping[str, Mapping[str, Decimal]]) -> dict[str, dict[str, Decimal]]:
  """The reverse-charge input pair, zeros included: an absent field says the producer does not carry it."""
  return {account: {side: round_ore(totals.get(account, {}).get(side, _ZERO)) for side in ("debit", "credit")} for account in RC_INPUT_VAT_ACCOUNTS}


def rc_input_totals_from_declaration(declaration: Mapping[str, Any]) -> Mapping[str, Mapping[str, Any]] | None:
  """rcInputTotalsFromDeclaration: the totals run_vat_declaration_checks compares the fiktiva momsen with. None when the
  declaration does not carry the pair, so the check falls back to ruta 48: no totals at all would read as 0 kr of input VAT."""
  return declaration.get("rcInputAccountTotals")


# Class 3 accounts that are no omsättning and are booked without moms on ordinary sales and payments: öresutjämning and
# valutakursvinster. No momskod fits them, so they are never listed as lacking one.
_NON_TURNOVER_REVENUE_ACCOUNTS = frozenset({ORE_ROUNDING_ACCOUNT, "3960"})


def _is_revenue_account_read_by_number(account: str) -> bool:
  return account in ACCOUNT_RUTA or account in _NON_TURNOVER_REVENUE_ACCOUNTS


def revenue_account_needs_vat_code(row: Mapping[str, Any]) -> bool:
  """revenueAccountNeedsVatCode: whether a class 3 chart row needs a momskod before the declaration can read it."""
  return is_unclassified_revenue_account(row) and not _is_revenue_account_read_by_number(row["account_number"])


# 3950 Återvunna, tidigare avskrivna kundfordringar: a recovery reaches ruta 05 through customer_loss_vat_adjustment.
_CUSTOMER_LOSS_RECOVERY_ACCOUNT = "3950"
# The ruta of the sale behind an output VAT account (ruta 05 unless listed): uttag, vinstmarginal, hyra.
_CUSTOMER_LOSS_BASE_RUTA = {
  **dict.fromkeys(("2612", "2622", "2632"), "ruta06"),
  **dict.fromkeys(("2616", "2626", "2636"), "ruta07"),
  **dict.fromkeys(("2613", "2623", "2633"), "ruta08"),
}


def customer_loss_vat_adjustment(rows: Sequence[Mapping[str, Any]]) -> dict[str, Decimal]:
  """customerLossVatAdjustment: what the period's kundförlust decisions move ruta 05 to 08 by ({ruta05 .. ruta08, base25,
  base12, base6, recovered_net}; ML 8 kap. 16 § and 7 kap. 43 §). The voucher moves the VAT on 26xx but books the net on 6351
  and 3950, which no class 3 sum sees, so the base comes from the decision (vat_by_rate): a konstaterad förlust lowers it, a
  recovery raises it, an annulment undoes either, each in the ruta its sale was declared in."""
  out = dict.fromkeys(("ruta05", "ruta06", "ruta07", "ruta08", "base25", "base12", "base6", "recovered_net"), _ZERO)
  for row in rows:
    annulled = row["kind"] == "annulled"
    effective = row.get("reversed_kind") if annulled else row["kind"]
    direction = {"confirmed": -1, "recovered": 1}.get(effective or "", 0) * (-1 if annulled else 1)
    if direction == 0:
      continue
    if effective == "recovered":
      out["recovered_net"] = round_ore(out["recovered_net"] + direction * Decimal(str(row.get("net_amount") or 0)))
    for share in row["vat_by_rate"] or ():
      base = Decimal(str(share.get("base") or 0))
      if base == 0:
        continue
      ruta = _CUSTOMER_LOSS_BASE_RUTA.get(share.get("account") or "", "ruta05")
      out[ruta] = round_ore(out[ruta] + direction * base)
      if ruta == "ruta05" and share["rate"] in (25, 12, 6):
        bucket = f"base{int(share['rate'])}"
        out[bucket] = round_ore(out[bucket] + direction * base)
  return out


async def fetch_customer_loss_vat_adjustment(session: AsyncSession, company_id: UUID | str, start: str, end: str) -> dict[str, Decimal]:
  """fetchCustomerLossVatAdjustment: the adjustment of the decisions dated in the period, whatever the customer-loss switch
  says: a filed figure includes every decision that exists."""
  rows = await session.execute(
    text("""
      SELECT w.kind, w.vat_by_rate, w.net_amount, r.kind AS reversed_kind
      FROM invoice_write_offs w LEFT JOIN invoice_write_offs r ON r.id = w.reverses_id AND r.company_id = w.company_id
      WHERE w.company_id = CAST(:c AS uuid) AND w.kind IN ('confirmed', 'recovered', 'annulled')
        AND w.entry_date BETWEEN CAST(CAST(:start AS text) AS date) AND CAST(CAST(:end AS text) AS date)
      ORDER BY w.id
    """),
    {"c": str(company_id), "start": start, "end": end},
  )
  return customer_loss_vat_adjustment([dict(row) for row in rows.mappings()])


def _without_ruta(names: Mapping[str, str], amount_of: Mapping[str, Decimal]) -> list[dict[str, Any]]:
  return [{"account_number": account, "account_name": names[account], "amount": amount_of[account]} for account in sorted(amount_of) if amount_of[account] != 0]


def revenue_accounts_without_ruta(
  totals: Mapping[str, Mapping[str, Decimal]], dynamic_vat_accounts: Mapping[str, Any], customer_loss: Mapping[str, Decimal] | None = None
) -> list[dict[str, Any]]:
  """revenueAccountsWithoutRuta: the class 3 accounts with a balance (credit side) this declaration puts in no ruta, from the
  same resolution the figures use. A recovery on 3950 is declared through ruta 05 already."""
  names = dynamic_vat_accounts.get("unconfiguredRevenueAccounts", {})
  amounts: dict[str, Decimal] = {}
  for account in names:
    if account in totals and not _is_revenue_account_read_by_number(account):
      elsewhere = customer_loss["recovered_net"] if customer_loss and account == _CUSTOMER_LOSS_RECOVERY_ACCOUNT else _ZERO
      amounts[account] = round_ore(totals[account]["credit"] - totals[account]["debit"] - elsewhere)
  return _without_ruta(names, amounts)


def vat_accounts_without_ruta(totals: Mapping[str, Mapping[str, Decimal]], dynamic_vat_accounts: Mapping[str, Any]) -> list[dict[str, Any]]:
  """vatAccountsWithoutRuta: the moms accounts (2610-2649) with a balance this declaration puts in no ruta, on the account's
  own side: credit for utgående moms, debit for ingående (2640 on)."""
  names = dynamic_vat_accounts.get("unconfiguredVatAccounts", {})
  amounts: dict[str, Decimal] = {}
  for account in names:
    if account in totals and account not in ACCOUNT_RUTA:
      net = totals[account]["credit"] - totals[account]["debit"]
      amounts[account] = round_ore(net if account < "2640" else -net)
  return _without_ruta(names, amounts)


_INVOICE_SOURCES = frozenset({"invoice_created", "invoice_paid", "invoice_cash_payment", "credit_note"})
_RATE_BUCKET = {0.25: "base25", 0.12: "base12", 0.06: "base6"}


def _revenue_by_rate(totals: Mapping[str, Mapping[str, Decimal]], dynamic: Mapping[str, Any], customer_loss: Mapping[str, Decimal]) -> dict[str, Decimal]:
  """The ruta 05 base per momssats, for the breakdown only: no check and no filed figure reads it."""
  bases = dict.fromkeys(("base25", "base12", "base6"), _ZERO)

  def add(account: str, bucket: str) -> None:
    if total := totals.get(account):
      bases[bucket] = round_ore(bases[bucket] + total["credit"] - total["debit"])

  for account, bucket in (("3001", "base25"), ("3002", "base12"), ("3003", "base6")):
    if account not in dynamic["explicitAccounts"]:
      add(account, bucket)
  # The accounts ruta 05 sums by number whose rate only exists on the account (3000) are in staticRateByAccount.
  for rates in (dynamic["rateByAccount"], dynamic["staticRateByAccount"]):
    for account, rate in rates.items():
      add(account, _RATE_BUCKET[rate])
  return {bucket: round_ore(base + customer_loss[bucket]) for bucket, base in bases.items()}


async def compute_vat_declaration(
  session: AsyncSession, company_id: UUID | str, period_type: str, year: int, period: int, *, fiscal_period_id: UUID | str | None = None
) -> dict[str, Any]:
  """computeVatDeclaration: {declaration, periodSource, settlementShapedEntries}: the declaration, which branch of
  resolve_period_dates gave its range, and the untagged verifikat its totals left out as momsredovisning."""
  dates = await resolve_period_dates(session, company_id, period_type, year, period, fiscal_period_id)
  start, end = dates["start"], dates["end"]
  ledger = await load_vat_declaration_ledger(session, company_id, start, end)
  totals, dynamic, rutor = ledger["totals"], ledger["dynamic_vat_accounts"], ledger["rutor"]
  customer_loss = await fetch_customer_loss_vat_adjustment(session, company_id, start, end)
  for ruta in ("ruta05", "ruta06", "ruta07", "ruta08"):
    rutor[ruta] = round_ore(rutor[ruta] + customer_loss[ruta])

  invoice_rutor = ("ruta05", "ruta06", "ruta07", "ruta10", "ruta11", "ruta12", "ruta39", "ruta40")
  reverse_charge_rutor = ("ruta20", "ruta21", "ruta22", "ruta23", "ruta24", "ruta30", "ruta31", "ruta32")
  declaration = {
    "period": {"type": period_type, "year": year, "period": period, "start": start, "end": end},
    "rutor": rutor,
    "rcInputAccountTotals": _rc_input_totals(totals),
    "rcBasisByRate": rc_basis_totals_by_rate(totals, dynamic),
    "revenueAccountsWithoutRuta": revenue_accounts_without_ruta(totals, dynamic, customer_loss),
    "vatAccountsWithoutRuta": vat_accounts_without_ruta(totals, dynamic),
    "invoiceCount": sum(count for source, count in ledger["source_type_counts"].items() if source in _INVOICE_SOURCES),
    "transactionCount": ledger["source_type_counts"].get("bank_transaction", 0),
    "breakdown": {
      "invoices": {**{ruta: rutor[ruta] for ruta in invoice_rutor}, **_revenue_by_rate(totals, dynamic, customer_loss)},
      "transactions": {"ruta48": rutor["ruta48"]},
      "receipts": {"ruta48": _ZERO},
      "reverseCharge": {ruta: rutor[ruta] for ruta in reverse_charge_rutor},
    },
  }
  return {"declaration": declaration, "periodSource": dates["source"], "settlementShapedEntries": ledger["settlement_shaped_entries"]}


async def calculate_vat_declaration(
  session: AsyncSession, company_id: UUID | str, period_type: str, year: int, period: int, *, fiscal_period_id: UUID | str | None = None
) -> dict[str, Any]:
  """calculateVatDeclaration: the declaration alone, a VatDeclaration under its TS keys."""
  computed = await compute_vat_declaration(session, company_id, period_type, year, period, fiscal_period_id=fiscal_period_id)
  return computed["declaration"]
