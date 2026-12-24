"""The momskod of an account: its VAT treatment, the momsdeklaration box it feeds and what an account label says about
both (src/lib/vat/account-vat-treatment.ts)."""

from typing import Any, Literal, TypedDict, get_args

from api.common.js_json import js_to_number
from api.common.js_regex import js_re

# The alias is the one spelling; the tuple and the request schemas are derived from it.
type AccountVatTreatment = Literal[
  "standard_25",
  "reduced_12",
  "reduced_6",
  "exempt",
  "reverse_charge_domestic",
  "reverse_charge_eu_goods",
  "reverse_charge_eu_services",
  "reverse_charge_non_eu_services",
  "export_goods",
  "export_services",
  "vmb",
  "rental_voluntary",
  "oss",
  "triangulation_eu_goods",
  "own_use",
  "import_goods",
]
ACCOUNT_VAT_TREATMENTS: tuple[AccountVatTreatment, ...] = get_args(AccountVatTreatment.__value__)


class AccountVatRutaMapping(TypedDict):
  box: str  # a VatDeclarationRutor key ("ruta05")
  side: Literal["credit", "debit"]


class SuggestedVatTreatment(TypedDict):
  treatment: AccountVatTreatment
  rate: float | None


# Revenue (class 3) treatments and the momsdeklaration box they feed. A key mapped to None is a valid revenue treatment
# whose amounts are deliberately kept out of every ruta: OSS sales (unionsordningen) are declared only in the quarterly OSS
# declaration, never in the Swedish momsdeklaration (Skatteverket: "Den försäljning som du redovisar i OSS ska du inte
# redovisa i den vanliga momsdeklarationen"). Treatments missing from the map are purchase-only.
_REVENUE_RUTA: dict[str, str | None] = {
  "standard_25": "ruta05",
  "reduced_12": "ruta05",
  "reduced_6": "ruta05",
  "exempt": "ruta42",
  "reverse_charge_domestic": "ruta41",
  "reverse_charge_eu_goods": "ruta35",
  "reverse_charge_eu_services": "ruta39",
  "triangulation_eu_goods": "ruta38",
  # Momspliktiga uttag. A separate base box from ruta 05, but the output VAT is ordinary: it lands on 2612/2622/2632 and
  # so in ruta 10/11/12 by account number, exactly as a sale does. The treatment therefore only names the box.
  "own_use": "ruta06",
  "export_goods": "ruta36",
  "export_services": "ruta40",
  "vmb": "ruta07",
  "rental_voluntary": "ruta08",
  "oss": None,
}

_PURCHASE_RUTA: dict[str, str] = {
  # Trepartshandel: the middleman declares the purchase in ruta 37 and the onward sale in ruta 38, with no output or input
  # VAT on either. One treatment rather than two, resolved by account class, as reverse_charge_eu_goods already is.
  "triangulation_eu_goods": "ruta37",
  # Beskattningsunderlag vid import: tullvärde + tullar + bikostnader, booked on its own account because it is not the
  # invoiced amount. The output VAT is on 2615/2625/2635 (ruta 60-62) and the deduction in ruta 48; both reach the
  # declaration by account number, so this names the base box only.
  "import_goods": "ruta50",
  "reverse_charge_eu_goods": "ruta20",
  "reverse_charge_eu_services": "ruta21",
  "reverse_charge_non_eu_services": "ruta22",
}

_DOMESTIC_SERVICE_ACCOUNT = js_re(r"^442[0567]$")


def resolve_vat_treatment_ruta(treatment: AccountVatTreatment, account_class: float, account_number: str | None = None) -> AccountVatRutaMapping | None:
  """resolveVatTreatmentRuta: the momsdeklaration mapping of an account's configured VAT treatment for an account of the
  class, or None. `account_class` is the TS's Number(accountNumber[0]), so NaN for a non-digit, which passes the class
  bounds below as it did there."""
  if account_class == 3:
    box = _REVENUE_RUTA.get(treatment)
    return {"box": box, "side": "credit"} if box else None
  if account_class < 4 or account_class > 6:
    return None
  if treatment == "reverse_charge_domestic":
    # BAS 2026 splits group 44 by what is bought: 4410 and 4415-4417 are råvaror och material (ruta 23), 4420 and
    # 4425-4427 are tjänster (ruta 24). 4420 is the tjänster account without a stated sats; leaving it out of this check
    # filed its basis as varor in ruta 23 (crm#1754).
    is_known_service_account = account_number is not None and _DOMESTIC_SERVICE_ACCOUNT.search(account_number) is not None
    return {"box": "ruta23" if account_class == 4 and not is_known_service_account else "ruta24", "side": "debit"}
  purchase_box = _PURCHASE_RUTA.get(treatment)
  return {"box": purchase_box, "side": "debit"} if purchase_box else None


def is_vat_treatment_allowed_for_account_class(treatment: AccountVatTreatment, account_class: float) -> bool:
  """isVatTreatmentAllowedForAccountClass: a class 3 account takes the revenue treatments (_REVENUE_RUTA's keys, OSS
  included), any other class the treatments resolve_vat_treatment_ruta maps to a box."""
  if account_class == 3:
    return treatment in _REVENUE_RUTA
  return resolve_vat_treatment_ruta(treatment, account_class) is not None


def vat_treatments_for_account_class(account_class: float | None) -> list[AccountVatTreatment]:
  if account_class is None:
    return []
  return [t for t in ACCOUNT_VAT_TREATMENTS if is_vat_treatment_allowed_for_account_class(t, account_class)]


def default_rate_for_vat_treatment(treatment: AccountVatTreatment, account_class: float) -> float | None:
  """defaultRateForVatTreatment: the booking rate (AccountVatRate: 0, 0.06, 0.12, 0.25 or None) an omitted
  default_vat_rate takes for a treatment on an account class."""
  if treatment == "standard_25":
    return 0.25
  if treatment == "reduced_12":
    return 0.12
  if treatment == "reduced_6":
    return 0.06
  if treatment == "exempt":
    return 0
  # VMB has no single sats; OSS accounts carry the destination country's rate, which is not a Swedish sats and never drives
  # ruta 05 arithmetic.
  if treatment in ("vmb", "oss"):
    return None
  if treatment == "rental_voluntary":
    return 0.25
  # Trepartshandel is zero on BOTH sides, so it cannot take the reverse-charge fall-through below. The middleman does not
  # self-assess acquisition VAT at all: that is the simplification the scheme exists for, and the tax is accounted for by
  # the final buyer in the destination country.
  if treatment in ("export_goods", "export_services", "triangulation_eu_goods"):
    return 0
  # Both carry a real sats that the box does not fix: uttag and an import basis exist at 25, 12 and 6 %. 25 % is the common
  # case and the starting point; the account label or a source chart code overrides it.
  if treatment in ("own_use", "import_goods"):
    return 0.25
  # Reverse charge on a class 4 to 6 account carries a real acquisition rate, which drives the rc-basis check.
  return 0.25 if 4 <= account_class <= 6 else 0


def is_account_vat_treatment(value: Any) -> bool:
  return isinstance(value, str) and value in ACCOUNT_VAT_TREATMENTS


# The union's name as it appears in Swedish account labels. "EG" (Europeiska gemenskapen) is the pre-Lisbon term; charts
# created before the 2009 rename kept it, and a single chart routinely carries both spellings. Both mean the same rutor, so
# the vocabulary is defined once here.
#
# _OUTSIDE_UNION must be tested before _UNION everywhere, since "utanför EU" also satisfies _UNION. Its trailing \b keeps
# "utanför Europa" from reading as a sale outside the union.
#
# A negated union name says the same thing as "utanför": "IT-tjänster utlandet (ej EU)", "icke-EU", "exkl. EG" (crm#1146).
# The negation has to sit directly in front of the union word, separated only by a space or a hyphen: "Inköp tjänster EU, ej
# avdragsgill moms" negates the deduction, not the union, and stays an EU label. So does "exkl. EU-moms", where the union
# word is half of a compound and it is the moms that is excluded. The lookbehind is the word boundary on the left, spelled
# with the Swedish letters \b does not know, so "Canon EU" does not read as "non EU".
_UNION = js_re(r"\b(?:eu|eg)\b")
_OUTSIDE_UNION = js_re(r"utanför\s+(?:eu|eg)\b|(?<![a-zåäö])(?:(?:ej|inte|icke|utom|non|exklusive|exkl)[\s-]+|exkl\.\s*)(?:eu|eg)\b(?!-moms)")

# A Swedish sats as account labels spell it: "12%", "12 %", "12 procent", with or without "moms" after it. The lookbehind
# keeps a decimal ("0,6 %", "1.25%") from reading as 6 or 25 percent.
_LABEL_RATE = js_re(r"(?<![\d,.])\b(25|12|6)\s*(?:%|procent\b)")


def vat_rate_from_label(label: str) -> float | None:
  """vatRateFromLabel: the momssats an account label spells out ("Inköp varor EU 12%", "Försäljning 6 % moms"), or None
  when it names none. Shared by the label suggestion and the provider-code prefill: a source system's reverse-charge code
  says which ruta the basis feeds but not the acquisition rate, and Fortnox ships 4516/4517-style 12% and 6% accounts under
  the same IVEU code as 4515."""
  named = {match.group(1) for match in _LABEL_RATE.finditer(label.lower())}
  # Two different rates in one label ("Livsmedel 12% / övrigt 25%") name no single sats, so the label decides nothing.
  if len(named) != 1:
    return None
  return {"25": 0.25, "12": 0.12, "6": 0.06}[named.pop()]


# Words that say a class 3 account is NOT a domestic taxable sale even when its label names a Swedish rate: exempt,
# zero-rated export, a supply taxed elsewhere in the union or by the buyer, or a margin scheme. The specific rules in
# suggest_vat_treatment run first and give most of these their own treatment; this only stops a leftover from being filed in
# ruta 05 on the strength of its percentage. The one veto of the import suggestion and of the declaration's inference
# (inferDomesticSalesRate).
NOT_DOMESTIC_SALE = js_re(
  r"momsfri|utan moms|\bej moms|undantag|momsbefri|omvänd|\bvmb\b|vinstmarginal|export|utanför|eu-land|unionsintern|\boss\b|(?<![\d,.])\b0\s*%",
  "i",
)

_OSS = js_re(r"\boss\b|one stop shop|unionsordning")
_VMB = js_re(r"vmb|vinstmarginal")
_RENTAL = js_re(r"hyra|uthyrning")
_SERVICES = js_re(r"tjänst|tjanst")
_EXEMPT = js_re(r"momsfri|utan moms")
_PREMISES = js_re(r"lokal|fastighet|bostad")
_DOMESTIC = js_re(r"sverige|svensk|inrikes")


def _is_premises_rental(name: str) -> bool:
  """Renting out premises or a dwelling is exempt; it carries moms only under frivillig skattskyldighet (ML 12 kap), which
  files ruta 08, not ruta 05 (swedish-vat skill, section 6). The frivillig rule in suggest_vat_treatment handles a label
  that says so; any other premises rental with a rate stays for review rather than being suggested as a ruta 05 sale."""
  return "hyr" in name and _PREMISES.search(name) is not None


def _suggested(treatment: AccountVatTreatment, rate: float | None) -> SuggestedVatTreatment:
  return {"treatment": treatment, "rate": rate}


def suggest_vat_treatment(account_number: str, account_name: str) -> SuggestedVatTreatment | None:
  """suggestVatTreatment: suggest a VAT treatment from a SIE account label. SIE #SRU and #KTYP are deliberately excluded:
  neither record carries a momsdeklaration treatment. Suggestions are persisted only after the user reviews the import
  mapping."""
  account_class = js_to_number(account_number[:1])
  if account_class < 3 or account_class > 6:
    return None
  name = account_name.lower()
  # A motkonto is the technical credit side of a basis booking, never the basis. It carries no ruta by construction: BAS
  # says so about 4598 "Motkonto beräknad omvänd moms". Checked first because such a name repeats the basis account's own
  # words: "Motkonto beskattningsunderlag import" would otherwise read as the ruta 50 account and subtract its own credit
  # from the box it was meant to fill.
  if "motkonto" in name:
    return None
  percent = vat_rate_from_label(name)
  rate = percent if percent is not None else 0.25
  union = _UNION.search(name) is not None
  outside_union = _OUTSIDE_UNION.search(name) is not None
  goods = "var" in name
  services = _SERVICES.search(name) is not None

  if account_class == 3:
    if _OSS.search(name):
      return _suggested("oss", None)
    if _VMB.search(name):
      return _suggested("vmb", None)
    if _RENTAL.search(name) and "frivillig" in name:
      return _suggested("rental_voluntary", rate)
    if "omvänd" in name:
      return _suggested("reverse_charge_domestic", 0)
    if ("export" in name or outside_union) and goods:
      return _suggested("export_goods", 0)
    if ("export" in name or outside_union) and services:
      return _suggested("export_services", 0)
    # Before the plain EU-goods rule, which would otherwise swallow it: a trepartshandel label names EU and varor too, but
    # files ruta 38, not 35.
    if "trepart" in name and goods:
      return _suggested("triangulation_eu_goods", 0)
    if union and goods:
      # BAS 3106 "Försäljning varor till annat EU-land, momspliktig" carries Swedish moms below the OSS threshold and
      # destination-country moms (OSS) above it. The label cannot tell which, so leave the row for review instead of
      # suggesting the momsfri ruta 35 treatment.
      return None if "momspliktig" in name else _suggested("reverse_charge_eu_goods", 0)
    if union and services:
      return _suggested("reverse_charge_eu_services", 0)
    if _EXEMPT.search(name):
      return _suggested("exempt", 0)
    # After the momsfri rule on purpose: BAS 3404 "Momsfria uttag" is ruta 42, not ruta 06, and it names uttag too.
    if "uttag" in name:
      return _suggested("own_use", rate)
    # A label that states a Swedish sats is a domestic taxable supply at that sats, whatever the income is called
    # ("Faktureringsavgift 12%", "Fakturerade frakter 25%"): a 35xx account the company numbered itself is in no static ruta
    # map, so unconfigured it reaches no ruta at all while its moms still lands in ruta 10-12 through 2611/2621/2631. A
    # union or exempt marker that no rule above resolved means the label is not a domestic sale, so it stays for review.
    if percent and not union and not NOT_DOMESTIC_SALE.search(name) and not _is_premises_rental(name):
      return _suggested("reduced_12" if percent == 0.12 else "reduced_6" if percent == 0.06 else "standard_25", percent)
    return None

  # Classes 4 to 6 get no suggestion from a rate alone. A domestic purchase has no base box in the momsdeklaration: its
  # input VAT reaches ruta 48 through 2641 by account number, so "Inköp varor 12%" stays on the BAS default. Only the
  # special purchases below own a base ruta.
  if "omvänd" in name and _DOMESTIC.search(name):
    return _suggested("reverse_charge_domestic", rate)
  # Before the rule that declines import: an account whose name says beskattningsunderlag IS the ruta 50 account, and nothing
  # else is. A plain "Inköp varor import" carries what the supplier invoiced, while ruta 50 is tullvärde + tullar +
  # bikostnader, so reading one as the other would overstate the basis. That is why the decline below stays.
  if "beskattningsunderlag" in name and "import" in name:
    return _suggested("import_goods", rate)
  if (outside_union or "import" in name) and goods:
    return None
  if outside_union and services:
    return _suggested("reverse_charge_non_eu_services", rate)
  if "trepart" in name and goods:
    return _suggested("triangulation_eu_goods", 0)
  # An exempt intra-EU acquisition is not self-assessed, so there is nothing to declare and no rate to carry: BAS lists 4518
  # "Inköp av råvaror och material från annat EU-land momsfri" beside 4515 to 4517 and only the latter three are in
  # ACCOUNT_RUTA. Purchases only: on the sales side a momsfri EU supply IS ruta 35.
  if union and _EXEMPT.search(name):
    return None
  if union and goods:
    return _suggested("reverse_charge_eu_goods", rate)
  if union and services:
    return _suggested("reverse_charge_eu_services", rate)
  return None
