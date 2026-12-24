"""What a verifikat that is not posted yet would do to the momsdeklaration (src/lib/vat/voucher-vat-impact.ts, crm#1447): the VAT
period its date falls in, whether the declaration reads it at all, and how much each ruta moves. The staged
gnubok_create_voucher preview carries it, so the agent and the approver see the effect before the voucher is posted. Ported early
by vat.api.02 (filed_period_changes, moved_correction_vat).

Which verifikat the declaration reads is decided in SQL, over posted verifikat only (vat_declaration_special_entries). The
per-verifikat part of that decision is restated here over a verifikat's own lines, with the account lists the app passes to
the SQL; a change to the shapes in SQL must change momsredovisning_shape_of_lines with it. The rutor a counted verifikat
moves come from vat_ruta_contributions, the fold the declaration files. The reports imports are on call: the common types
reach api.vat.service, which re-exports the shapes.
"""

from collections.abc import Collection, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.money import ORE_ROUNDING_ACCOUNT, from_double, round_ore, to_double

log = create_logger("vat/voucher-vat-impact")

type VoucherMomsredovisningShape = Literal["net_account_shape", "tax_account_shape"]

# Why the declaration would leave the voucher out; `opening_balance`: an ingående balans dated on the VAT period's first day, which
# carries only earlier periods.
type VoucherVatExclusion = VoucherMomsredovisningShape | Literal["opening_balance"]

# Lines are {account_number, debit_amount, credit_amount}; account numbers are strings.
type VoucherImpactLine = Mapping[str, Any]


def _amount(value: Any) -> Decimal:
  """`Number(value) || 0`, on the decimals the amount is written with."""
  return from_double(to_double(value)) if value else Decimal(0)


def _side_of_line(line: VoucherImpactLine) -> Literal["debit", "credit"] | None:
  """The side a line stands on, as the SQL reads it: debit when debit exceeds credit, credit the other way round, none for
  a zero line."""
  debit, credit = _amount(line["debit_amount"]), _amount(line["credit_amount"])
  return "debit" if debit > credit else "credit" if debit < credit else None


def momsredovisning_shape_of_lines(lines: Sequence[VoucherImpactLine], tax_accounts: Sequence[str]) -> VoucherMomsredovisningShape | None:
  """momsredovisningShapeOfLines: the momsredovisning shape of a verifikat with these lines, or None when it is an ordinary
  verifikat the rutor read. The shape_flags predicates of vat_declaration_special_entries over one verifikat:

  - net shape: a line on a declaration account AND a line on 2650/1650, unless no declaration-account line stands against a
    2650/1650 line (one in debit, the other in credit) and a declaration line is a sales or purchase base (a declaration
    account outside 26xx, on a side): a sale or a purchase with a 2650/1650 line next to it, which the rutor read. Only 26xx
    declaration lines next to a same-side 2650/1650 line move VAT balances and keep the shape.
  - tax shape: a 26xx declaration line, a skattekonto line, no 2650/1650 line, and nothing else but 26xx, the skattekonto and
    3740.

  `tax_accounts` is skattekonto_shape_accounts for the company: 1630, plus 2012 for an enskild firma."""
  from api.reports.service import VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
  from api.reports.vat_declaration import is_moms_account

  accounts = {line["account_number"] for line in lines}

  def stands(on: Collection[str], side: str) -> bool:
    return any(line["account_number"] in on and _side_of_line(line) == side for line in lines)

  if accounts.intersection(VAT_SETTLEMENT_NET_ACCOUNTS):
    if not accounts.intersection(VAT_ACCOUNTS):
      return None
    against = (stands(VAT_ACCOUNTS, "debit") and stands(VAT_SETTLEMENT_NET_ACCOUNTS, "credit")) or (
      stands(VAT_ACCOUNTS, "credit") and stands(VAT_SETTLEMENT_NET_ACCOUNTS, "debit")
    )
    base_accounts = [a for a in VAT_ACCOUNTS if not is_moms_account(a)]
    base_line = stands(base_accounts, "debit") or stands(base_accounts, "credit")
    return "net_account_shape" if against or not base_line else None

  moms_declaration_line = any(is_moms_account(a) for a in accounts.intersection(VAT_ACCOUNTS))
  tax_line = bool(accounts.intersection(tax_accounts))
  other_line = any(not is_moms_account(a) and a not in tax_accounts and a != ORE_ROUNDING_ACCOUNT for a in accounts)
  return "tax_account_shape" if moms_declaration_line and tax_line and not other_line else None


def rutor_change_of_lines(lines: Sequence[VoucherImpactLine], dynamic_vat_accounts: Mapping[str, Any] | None = None) -> dict[str, Decimal]:
  """rutorChangeOfLines: how much each ruta moves when the declaration reads these lines, signed as filed (ruta 49 positive
  = more moms att betala). Only the rutor that move; empty when the lines touch no ruta account. `dynamic_vat_accounts` is
  the company's own classification (fetch_dynamic_vat_accounts)."""
  from api.reports.vat_declaration import RUTA_49_TERMS, vat_ruta_contributions

  totals: dict[str, dict[str, Decimal]] = {}
  for line in lines:
    t = totals.setdefault(line["account_number"], {"debit": Decimal(0), "credit": Decimal(0)})
    t["debit"] = round_ore(t["debit"] + _amount(line["debit_amount"]))
    t["credit"] = round_ore(t["credit"] + _amount(line["credit_amount"]))

  change: dict[str, Decimal] = {}
  for contribution in vat_ruta_contributions(totals, dynamic_vat_accounts):
    change[contribution["box"]] = change.get(contribution["box"], Decimal(0)) + contribution["amount"]
  change["ruta49"] = sum((sign * change.get(box, Decimal(0)) for box, sign in RUTA_49_TERMS), Decimal(0))
  return {box: amount for box, amount in change.items() if amount != 0}


class VoucherVatPeriod(TypedDict):
  """The VAT period a date falls in, in the (period_type, year, period) form gnubok_get_vat_report takes."""

  type: Literal["monthly", "quarterly", "yearly"]
  year: int
  period: int
  start: str
  end: str
  label: str
  filed_on: str | None  # The date the period was filed, None when it is not on record as filed (filing_record_store.py).


class VoucherVatDeclarationImpact(TypedDict):
  # `not_vat_registered`: the company files no momsdeklaration. `unavailable`: a read failed; nothing is claimed.
  status: Literal["ok", "not_vat_registered", "unavailable"]
  vat_period: VoucherVatPeriod | None  # None when the company has no momsperiod set (or status is not ok).
  # False: the declaration leaves the voucher out and no ruta moves. None: not decided until posting (an opening balance dated
  # after the VAT period's first day counts only when no other verifikat of the period is dated before it), or status is not ok.
  counted: bool | None
  excluded_as: VoucherVatExclusion | None
  rutor_change: dict[str, Decimal]  # Ruta -> signed change as filed, only the rutor that move. Empty when counted is False.
  summary: str  # The same in one Swedish sentence, for the approver.


_RUTA_ORDER = (
  *("ruta05", "ruta06", "ruta07", "ruta08", "ruta10", "ruta11", "ruta12", "ruta20", "ruta21", "ruta22", "ruta23", "ruta24"),
  *("ruta30", "ruta31", "ruta32", "ruta35", "ruta36", "ruta37", "ruta38", "ruta39", "ruta40", "ruta41", "ruta42"),
  *("ruta48", "ruta50", "ruta60", "ruta61", "ruta62", "ruta49"),
)
_MOVES_NO_RUTA = "Påverkar ingen ruta i momsdeklarationen."


def _describe_change(change: Mapping[str, Decimal]) -> str:
  from api.common.format import format_currency

  return ", ".join(f"ruta {box[4:]} {'-' if change[box] < 0 else '+'}{format_currency(abs(change[box]))}" for box in _RUTA_ORDER if box in change)


def _in_period(period: VoucherVatPeriod | None) -> str:
  return f" för {period['label']}" if period else ""


def _filed_note(period: VoucherVatPeriod | None) -> str:
  """Said when the voucher moves a ruta of a period already filed."""
  if not period or not period["filed_on"]:
    return ""
  return f" Momsperioden är redan deklarerad (inlämnad {period['filed_on']}): ändringen når inte Skatteverket av sig själv."


def voucher_vat_declaration_impact(
  *,
  lines: Sequence[VoucherImpactLine],
  entry_date: str,
  is_opening_balance: bool,
  vat_period: VoucherVatPeriod | None,
  tax_accounts: Sequence[str],
  dynamic_vat_accounts: Mapping[str, Any] | None = None,
) -> VoucherVatDeclarationImpact:
  """voucherVatDeclarationImpact: the impact itself, from what the loader read."""

  def answer(counted: bool | None, summary: str, change: dict[str, Decimal] | None = None, excluded_as: VoucherVatExclusion | None = None) -> Any:
    return {
      "status": "ok",
      "vat_period": vat_period,
      "counted": counted,
      "excluded_as": excluded_as,
      "rutor_change": change or {},
      "summary": summary,
    }

  # An opening balance is never a shape (the SQL keeps every IB chain member out of them); it counts only when it is the period's
  # first carrier.
  if is_opening_balance:
    if vat_period and entry_date <= vat_period["start"]:
      return answer(
        False,
        f"Ingår inte i momsdeklarationen{_in_period(vat_period)}: en ingående balans på momsperiodens första dag bär bara tidigare perioder.",
        excluded_as="opening_balance",
      )
    change = rutor_change_of_lines(lines, dynamic_vat_accounts)
    if not change:
      return answer(None, _MOVES_NO_RUTA)
    return answer(
      None,
      f"En ingående balans inne i momsperioden räknas i momsdeklarationen{_in_period(vat_period)} bara om inget annat verifikat i perioden är "
      + f"daterat före den. Räknas den: {_describe_change(change)}.{_filed_note(vat_period)}",
      change,
    )

  shape = momsredovisning_shape_of_lines(lines, tax_accounts)
  if shape:
    why = (
      "verifikatet har en rad på ett momsdeklarationskonto och en på 2650/1650"
      if shape == "net_account_shape"
      else "verifikatet flyttar bara moms mellan momskonton och skattekontot"
    )
    return answer(
      False,
      f"Ingår inte i momsdeklarationen{_in_period(vat_period)}: {why} och räknas därför som momsredovisning. Ingen ruta ändras.",
      excluded_as=shape,
    )

  change = rutor_change_of_lines(lines, dynamic_vat_accounts)
  if not change:
    return answer(True, _MOVES_NO_RUTA)
  return answer(True, f"Ändrar momsdeklarationen{_in_period(vat_period)}: {_describe_change(change)}.{_filed_note(vat_period)}", change)


async def _vat_period_of_date(session: AsyncSession, company_id: UUID | str, moms_period: Any, entry_date: str) -> VoucherVatPeriod:
  """The VAT period of `entry_date` for a company filing `moms_period`."""
  from api.reports.period_dates import format_period_label
  from api.reports.vat_settlement import vat_period_holding
  from api.vat.filed_period_for_date import filed_vat_periods_of_dates

  month = int(entry_date[5:7])
  period = month if moms_period == "monthly" else (month + 2) // 3 if moms_period == "quarterly" else 1
  # Helårsmoms is the räkenskapsår that holds the date, named by the year it ends. Not the one ending in the date's calendar year:
  # on a broken räkenskapsår that one can end before the date.
  span = await vat_period_holding(session, company_id, moms_period, entry_date)
  year = int((span["end"] if moms_period == "yearly" else entry_date)[:4])
  filed = (await filed_vat_periods_of_dates(session, company_id, [entry_date])).get(entry_date)
  return {
    "type": moms_period,
    "year": year,
    "period": period,
    "start": span["start"],
    "end": span["end"],
    "label": format_period_label(moms_period, year, period),
    "filed_on": filed["filed_on"] if filed else None,
  }


async def _read_impact(
  session: AsyncSession, company_id: UUID | str, entry_date: str, lines: Sequence[VoucherImpactLine], is_opening_balance: bool
) -> VoucherVatDeclarationImpact:
  from api.reports import vat_revenue_accounts
  from api.tax import service as tax_service
  from api.vat.filing_settings_repository import VoucherVatImpactRepository

  settings = await VoucherVatImpactRepository(session, company_id).get_vat_settings()
  if settings is not None and settings["vat_registered"] is False:
    return _no_impact("not_vat_registered", "Företaget är inte momsregistrerat: ingen momsdeklaration påverkas.")
  tax_accounts = await tax_service.skattekonto_shape_accounts(session, UUID(str(company_id)))
  dynamic_vat_accounts = await vat_revenue_accounts.fetch_dynamic_vat_accounts(session, company_id)
  moms_period = str(settings["moms_period"]) if settings is not None and settings["moms_period"] else None
  return voucher_vat_declaration_impact(
    lines=lines,
    entry_date=entry_date,
    is_opening_balance=is_opening_balance,
    vat_period=await _vat_period_of_date(session, company_id, moms_period, entry_date) if moms_period else None,
    tax_accounts=tax_accounts,
    dynamic_vat_accounts=dynamic_vat_accounts,
  )


def _no_impact(status: Literal["not_vat_registered", "unavailable"], summary: str) -> VoucherVatDeclarationImpact:
  return {"status": status, "vat_period": None, "counted": None, "excluded_as": None, "rutor_change": {}, "summary": summary}


async def preview_voucher_vat_declaration(
  session: AsyncSession, company_id: UUID | str, *, entry_date: str, lines: Sequence[VoucherImpactLine], is_opening_balance: bool
) -> VoucherVatDeclarationImpact:
  """previewVoucherVatDeclaration: read what the impact needs (the company's VAT settings and filing record, its skattekonto
  accounts from the function that decides the shapes, its own account classification) and compute it. Read-only, and it never
  raises: a failed read answers `unavailable` so a staging tool stages either way, and says so instead of claiming the voucher
  changes nothing."""
  try:
    async with session.begin_nested():
      return await _read_impact(session, company_id, entry_date, lines, is_opening_balance)
  except Exception as err:
    log.warn("voucher VAT impact unavailable", {"companyId": str(company_id), "error": str(err)})
    return _no_impact("unavailable", "Momspåverkan kunde inte beräknas: kontrollera momsrapporten för perioden efter bokföring.")
