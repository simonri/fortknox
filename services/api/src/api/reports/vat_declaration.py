"""The momsdeklaration's projection of the ledger onto its rutor (src/lib/reports/vat-declaration.ts), in part: what
vat.api.02 reads (stubs/vat.csv). The other names of the file other modules needed are in api.reports.service; the reports
module's port of the file replaces both.

- RUTA_49_TERMS, isMomsAccount, vatRutaContributions, readDeferredSaleLines and fetchInvoiceDeferralShares are here with
  their TS bodies: a change to a filed period is read with the declaration's own fold, so a raising stub would leave nothing
  of api.vat.filed_period_changes to test.
- fetchVatAccountTotals is here with its TS body too: "rättelse, inte momsredovisning" (api.vat.momsredovisning_marks) asks the
  declaration's own totals which verifikat the shapes catch.
- calculateVatDeclaration raises.
"""

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.accruals_accounts import is_interim_balance_account
from api.common.port_stub import PortStub
from api.money import multiply_ore
from api.reports.service import ACCOUNT_RUTA, VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS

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


async def calculate_vat_declaration(
  session: AsyncSession, company_id: UUID | str, period_type: str, year: int, period: int, *, fiscal_period_id: UUID | str | None = None
) -> dict[str, Any]:
  """calculateVatDeclaration: the period's momsdeklaration, a VatDeclaration under its TS keys (`period`: {type, year,
  period, start, end}, `rutor`, `rcBasisByRate`, ...)."""
  raise PortStub("src/lib/reports/vat-declaration.ts:calculateVatDeclaration")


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
