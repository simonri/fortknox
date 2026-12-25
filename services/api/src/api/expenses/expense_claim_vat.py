"""The moms of a privately paid purchase (utlägg; port of src/lib/expenses/expense-claim-vat.ts), decided by where the
seller is and what was bought, never by the currency alone (crm#1028):

  - a seller in Sweden: the receipt's moms is ingående moms on 2641;
  - a seller abroad, no omvänd skattskyldighet: the whole amount is cost. A receipt with foreign VAT, anything taxed where
    it is bought or performed (the exceptions to huvudregeln in ML 6 kap.: hotell as a fastighetstjänst, restaurang,
    persontransport such as a taxi or a flight, tillträde till evenemang; goods sold over the counter abroad), and a
    VAT-exempt service. A receipt without VAT is not enough to make a purchase reverse charge;
  - a service under huvudregeln (ML 6 kap. 33 §: SaaS, licences, ads, consulting) from a seller abroad that charged no VAT:
    omvänd skattskyldighet. The company reports the VAT and deducts it (2614 K / 2645 D) and the purchase lands in ruta 21
    (EU) or ruta 22 (outside the EU).

The last case is booked by the claims service from `reverse_charge` through generate_reverse_charge_purchase_lines, the
producer every other reverse-charge purchase uses, so no client builds those lines and the fiktiv moms never posts without
its basis pair. The inbox dialog previews with the web's port of this file (apps/web/src/lib/expenses/expense-claim-vat.ts).
"""

from decimal import Decimal
from typing import Any, Literal, get_args

from api.bookkeeping.vat_entries import generate_reverse_charge_purchase_lines
from api.bookkeeping.voucher_line_vat_code import ChartVatRow, reverse_charge_account_conflict, vat_code_rule_for_account
from api.common.js_regex import js_re
from api.money import to_double
from api.vat import service as vat

# The omvänd-skattskyldighet purchases an utlägg books without custom lines: a service from a seller in another EU country
# (ruta 21) or outside the EU (ruta 22), the Utlägg form's Utomlands choice.
type ExpenseClaimReverseChargeKind = Literal["eu_services", "non_eu_services"]
EXPENSE_CLAIM_REVERSE_CHARGE_KINDS: tuple[ExpenseClaimReverseChargeKind, ...] = get_args(ExpenseClaimReverseChargeKind.__value__)


def expense_claim_reverse_charge_lines(
  base: Decimal | float, kind: ExpenseClaimReverseChargeKind, expense_account: str, row: ChartVatRow | None
) -> list[dict[str, Any]] | None:
  """The reverse-charge lines of an utlägg on its purchase amount (`base`: the receipt carries no VAT, so the amount is the
  beskattningsunderlag), or None when the cost account cannot carry them (reverse_charge_account_conflict, as bank
  categorization refuses it). The account decides as it does on a konteringsrad (vat_code_rule_for_account, crm#1096), read
  from its chart row (`row`, None when the chart holds none):

    - an account that reports ruta 20-24 itself (4531, or one whose kontoplan momskod is reverse charge) keeps its box and
      rate and takes only the fiktiv moms, and only for the purchase it reports: 4531 with eu_services is None;
    - a purchase account without a momskod reports something else itself (trepartshandel ruta 37, the import basis ruta 50,
      a reverse-charge momskod without a Swedish rate) or is the 4598 offset: None, since the basis pair would declare the
      purchase a second time;
    - any other account (an ordinary cost account, or one in class 7-8, which reports no box) takes the fiktiv moms at 25 %
      and the basis pair of `kind`."""
  if reverse_charge_account_conflict(expense_account, row, kind):
    return None
  rule = vat_code_rule_for_account(expense_account, row)
  if rule["mode"] == "fixed":
    return generate_reverse_charge_purchase_lines(base=to_double(base), rate=rule["code"]["rate"], kind=kind, basis_base=0)
  return generate_reverse_charge_purchase_lines(base=to_double(base), kind=kind)


# The answer to "Var finns säljaren?" in the inbox utlägg dialog, one per booking: Swedish moms on 2641, the whole amount as
# cost abroad, or omvänd skattskyldighet on a service from the EU or from outside it.
type ExpenseVatCase = Literal["domestic", "abroad", "reverse_charge_eu", "reverse_charge_non_eu"]
EXPENSE_VAT_CASES: tuple[ExpenseVatCase, ...] = get_args(ExpenseVatCase.__value__)


def reverse_charge_for_vat_case(vat_case: ExpenseVatCase) -> ExpenseClaimReverseChargeKind | None:
  if vat_case == "reverse_charge_eu":
    return "eu_services"
  if vat_case == "reverse_charge_non_eu":
    return "non_eu_services"
  return None


# Merchant categories of a purchase bought where it is used: a meal, a ride, a hotel night, parking, fuel or groceries.
# Abroad they are taxed where they are performed or sold (ML 6 kap.), never by omvänd skattskyldighet here.
_BOUGHT_ON_THE_SPOT = frozenset({"restaurant", "cafe", "taxi", "parking", "fuel", "grocery", "hotel"})


def expense_vat_cases_for_receipt(merchant_category: str | None = None) -> tuple[ExpenseVatCase, ...]:
  """The answers the dialog offers for a receipt. The extraction's merchant category only routes the question, it never
  answers it: a receipt bought on the spot is offered no reverse-charge answer."""
  return ("domestic", "abroad") if merchant_category in _BOUGHT_ON_THE_SPOT else EXPENSE_VAT_CASES


def vat_case_from_receipt(
  *, currency: str, vat_amount: Decimal | float | None, seller_vat_number: str | None = None, seller_address: str | None = None
) -> ExpenseVatCase | None:
  """The answer a receipt gives by itself, or None when it gives none. Only VAT the receipt shows decides, and only when
  the seller's VAT number agrees with the currency: SEK moms is Swedish, VAT in another currency is foreign and booked as
  cost. SEK moms beside a foreign VAT number, or foreign-currency VAT beside a Swedish one (a Swedish seller billing in
  euro, or the buyer's own number read as the seller's), is asked. So is SEK moms beside a Swedish VAT number and an
  address abroad (vat.swedish_vat_number_abroad): whether that seller is established in Sweden for the sale decides whose
  VAT it is. So is a receipt without VAT, or whose VAT was not read: it may be a Swedish purchase without moms, a meal
  abroad or a service under omvänd skattskyldighet, and neither the currency nor the amount tells them apart."""
  if vat_amount is None or not vat_amount > 0:
    return None
  country = _vat_number_country(seller_vat_number)
  if currency.upper() == "SEK":
    if country is not None and country != "SE":
      return None
    return None if vat.swedish_vat_number_abroad({"vatNumber": seller_vat_number, "address": seller_address}) else "domestic"
  return None if country == "SE" else "abroad"


_COUNTRY_PREFIX = js_re(r"^[A-Z]{2}$")


def _vat_number_country(vat_number: str | None) -> str | None:
  """The country prefix of a VAT number, or None when it has none."""
  prefix = vat.normalize_vat_number(vat_number or "")[:2]
  return prefix if _COUNTRY_PREFIX.search(prefix) else None
