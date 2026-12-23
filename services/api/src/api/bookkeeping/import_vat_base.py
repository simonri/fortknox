"""Importmoms is booked with its beskattningsunderlag (port of src/lib/bookkeeping/import-vat-base.ts,
bookkeeping.api.14; ported early by bookkeeping.delta.26 for the inline rättelse).

Import VAT on goods is self-assessed in the momsdeklaration: the beskattningsunderlag in ruta 50 (BAS 4545/4546/4547)
and the utgående moms in rutor 60-62 (BAS 2615/2625/2635). Skatteverket refuses a declaration with one and not the
other (kontroll FK005/FK006). Most lines that carry importmoms alone are reverse-charge purchases on the pre-2015
account, so adding a base line would be wrong: the doors refuse the shape and say what to change.

Read with the company's own momsruta per account, as the declaration resolves it. The rättelse doors judge the verifikat
a correction leaves (#94), never the replacement lines alone.
"""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.service import IMPORT_VAT_WITHOUT_BASE, ImportVatWithoutBaseError
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.reports import service as reports
from api.reports import vat_revenue_accounts

log = create_logger("bookkeeping/import-vat-base")

IMPORT_VAT_WITHOUT_BASE_CODE = IMPORT_VAT_WITHOUT_BASE

_IMPORT_VAT_RUTOR = frozenset({"ruta60", "ruta61", "ruta62"})

type AccountRuta = Callable[[str], str | None]
"""The ruta an account reports to for this company, or None for none."""


def account_ruta_for(dynamic: Mapping[str, Any]) -> AccountRuta:
  """The company's momsruta per account: its own classification first, the fixed BAS map for every account it did not
  classify. Mirrors vatRutaContributions (lib/reports/vat-declaration.ts)."""
  mapping: Mapping[str, Mapping[str, Any]] = dynamic["mappingByAccount"]
  explicit: Collection[str] = dynamic["explicitAccounts"]

  def ruta_of(account: str) -> str | None:
    own = mapping.get(account)
    if own:
      return own["box"]
    if account in explicit:
      return None
    bas = reports.ACCOUNT_RUTA.get(account)
    return bas["box"] if bas else None

  return ruta_of


def _credited(line: Mapping[str, Any]) -> bool:
  """Number(line.credit_amount) > 0: the sign of the amount, never its value."""
  try:
    return float(line.get("credit_amount") or 0) > 0
  except ValueError:
    return False


def import_vat_without_base(lines: Sequence[Mapping[str, Any]], ruta_of: AccountRuta) -> list[str] | None:
  """The importmoms accounts the lines credit (rutor 60-62) while no line of the same verifikat reaches ruta 50; None
  when the shape is right. A debit on 2615 is the reversal side of a credited import and is not checked."""
  import_vat = [line["account_number"] for line in lines if _credited(line) and ruta_of(line["account_number"]) in _IMPORT_VAT_RUTOR]
  if not import_vat or any(ruta_of(line["account_number"]) == "ruta50" for line in lines):
    return None
  return sorted(set(import_vat))


def _may_carry_import_vat(lines: Sequence[Mapping[str, Any]]) -> bool:
  """Whether the lines can carry importmoms at all, before the chart is read: a credit on a BAS importmoms account, or
  on a 26xx number BAS does not know, which a company may have routed to ruta 60-62 itself."""
  for line in lines:
    account = line["account_number"]
    if not _credited(line) or not account.startswith("26"):
      continue
    bas = reports.ACCOUNT_RUTA.get(account)
    if bas is None or bas["box"] in _IMPORT_VAT_RUTOR:
      return True
  return False


@dataclass(frozen=True, slots=True)
class ImportVatWithoutBaseRefusal:
  details: dict[str, list[str]]
  message_sv: str
  message_en: str
  code: str = IMPORT_VAT_WITHOUT_BASE_CODE


def import_vat_without_base_messages(accounts: Sequence[str], door: Literal["booking", "correction"] = "booking") -> tuple[str, str]:
  """The refusal's sentence (Swedish, English), naming the accounts. 'correction' words it for a rättelse, whose lines
  come from the person, not from a mall."""
  listed = ", ".join(accounts)
  if door == "correction":
    return (
      f"Efter rättelsen skulle verifikationen ha importmoms på {listed} (ruta 60-62) men inget "
      + "beskattningsunderlag i ruta 50, och då tar Skatteverket inte emot momsdeklarationen. Är köpet "
      + "en import av varor från ett land utanför EU: ta med underlaget på 4545, 4546 eller 4547 i "
      + "rättelsen. Är det ett köp av varor från ett annat EU-land eller av tjänster från utlandet är "
      + "det omvänd skattskyldighet: rätta den utgående momsen till 2614, 2624 eller 2634.",
      f"After the correction the voucher would carry import VAT on {listed} (boxes 60-62) but no taxable "
      + "amount in box 50, and Skatteverket refuses such a VAT return. For an import of goods from outside "
      + "the EU, include the taxable amount on 4545, 4546 or 4547 in the correction. For goods from another "
      + "EU country or services from abroad it is reverse charge: correct the output VAT to 2614, 2624 or 2634.",
    )
  return (
    f"Verifikationen har importmoms på {listed} (ruta 60-62) men inget beskattningsunderlag i ruta 50, "
    + "och då tar Skatteverket inte emot momsdeklarationen. Är köpet en import av varor från ett land "
    + "utanför EU: bokför underlaget på 4545, 4546 eller 4547 i samma verifikation. Är det ett köp av "
    + "varor från ett annat EU-land eller av tjänster från utlandet är det omvänd skattskyldighet: "
    + "bokför den utgående momsen på 2614, 2624 eller 2634 i stället. Kommer raderna från en "
    + "bokföringsmall, rätta mallen under Inställningar, Bokföringsmallar.",
    f"The voucher carries import VAT on {listed} (boxes 60-62) but no taxable amount in box 50, "
    + "and Skatteverket refuses such a VAT return. For an import of goods from outside the EU, book the "
    + "taxable amount on 4545, 4546 or 4547 in the same voucher. For goods from another EU country or "
    + "services from abroad it is reverse charge: book the output VAT on 2614, 2624 or 2634 instead. If "
    + "the lines come from a booking template, correct the template under Settings \u2192 Bookkeeping \u2192 Bookkeeping templates.",
  )


async def refuse_import_vat_without_base(
  session: AsyncSession, company_id: UUID | str, lines: Sequence[Mapping[str, Any]]
) -> ImportVatWithoutBaseRefusal | None:
  """The door's guard for this company's chart, read only when a line can carry importmoms. A chart that cannot be read
  refuses nothing (logged): the momsdeklaration's own FK005/FK006 check still stops such a period from being filed."""
  if not _may_carry_import_vat(lines):
    return None
  try:
    async with session.begin_nested():
      dynamic = await vat_revenue_accounts.fetch_dynamic_vat_accounts(session, company_id)
  except PortStub:
    raise
  except Exception as err:
    log.warn("importmoms base guard skipped: the chart could not be read", {"companyId": str(company_id), "err": err})
    return None
  accounts = import_vat_without_base(lines, account_ruta_for(dynamic))
  if not accounts:
    return None
  message_sv, message_en = import_vat_without_base_messages(accounts)
  return ImportVatWithoutBaseRefusal({"import_vat_accounts": accounts}, message_sv, message_en)


# Verifikat whose 26xx lines are balances moved, not an affärshändelse's moms: a credit on 2615 needs no ruta 50 line.
_BALANCE_SOURCE_TYPES = frozenset({"opening_balance", "vat_settlement"})


async def refuse_corrected_import_vat_without_base(
  session: AsyncSession, company_id: UUID | str, source_type: str | None, corrected_lines: Sequence[Mapping[str, Any]]
) -> ImportVatWithoutBaseRefusal | None:
  """The rättelse doors' guard (#94): refuses the lines a correction leaves in the verifikat when they book importmoms
  without its base. `source_type` is the corrected verifikat's own."""
  if source_type in _BALANCE_SOURCE_TYPES:
    return None
  refusal = await refuse_import_vat_without_base(session, company_id, corrected_lines)
  if refusal is None:
    return None
  message_sv, message_en = import_vat_without_base_messages(refusal.details["import_vat_accounts"], "correction")
  return replace(refusal, message_sv=message_sv, message_en=message_en)


async def assert_corrected_import_vat_base(
  session: AsyncSession, company_id: UUID | str, source_type: str | None, corrected_lines: Sequence[Mapping[str, Any]]
) -> None:
  """The same guard for a door that raises."""
  refusal = await refuse_corrected_import_vat_without_base(session, company_id, source_type, corrected_lines)
  if refusal is not None:
    raise ImportVatWithoutBaseError(refusal.details["import_vat_accounts"], refusal.message_sv)
