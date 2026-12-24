"""src/lib/invoices/vat-rules.ts (ported early by invoicing.api.01): the customer-side VAT rules of a sales invoice:
the default and permitted line rates per customer type, the VAT rule (treatment, ruta, statutory notice), the invoice
VAT header, the non-blocking treatment warnings and the per-invoice treatment override (#2906).

The country helpers are vat's (src/lib/vat/country-codes.ts) and are called through api.vat.service (PortStubs until
vat lands).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from api.bookkeeping.invoice_line_vat_treatment import is_zero_rated_invoice_treatment
from api.bookkeeping.result_account_ranges import is_bas_interest_income_account
from api.vat import service as vat_service


@dataclass(frozen=True, slots=True)
class VatRateOption:
  rate: float
  label: str
  treatment: str


@dataclass(frozen=True, slots=True)
class VatRule:
  treatment: str
  rate: float
  moms_ruta: str | None
  """None: no ruta at all (outside_scope: not a supply made in Sweden)."""
  reverse_charge_text: str | None = None


def is_reverse_charge_customer(customer_type: str, vat_number_validated: bool = False, country: str | None | Any = ...) -> bool:
  """Reverse charge needs an EU-business type, a VIES-validated VAT number and a country other than Sweden. An absent
  `country` (the caller did not have it) keeps the type + validation behavior."""
  return customer_type == "eu_business" and bool(vat_number_validated) and _country_permits_reverse_charge(country)


def _country_permits_reverse_charge(country: Any) -> bool:
  return vat_service.country_permits_reverse_charge(None if country is ... else country)


def get_available_vat_rates(customer_type: str, vat_number_validated: bool = False, country: str | None | Any = ...) -> list[VatRateOption]:
  """The DEFAULT rates offered for invoice lines, per customer type (validation gates on get_permitted_vat_rates)."""
  if is_reverse_charge_customer(customer_type, vat_number_validated, country):
    return [VatRateOption(0, "0% (omvänd skattskyldighet)", "reverse_charge")]
  if customer_type == "non_eu_business":
    return [VatRateOption(0, "0% (export)", "export")]
  return [
    VatRateOption(25, "25%", "standard_25"),
    VatRateOption(12, "12%", "reduced_12"),
    VatRateOption(6, "6%", "reduced_6"),
    VatRateOption(0, "0% (momsfritt)", "exempt"),
  ]


def get_article_vat_rate_adoption_set(customer_type: str, vat_number_validated: bool = False, country: str | None | Any = ...) -> frozenset[float]:
  offered = get_available_vat_rates(customer_type, vat_number_validated, country)
  return frozenset(r.rate for r in offered) if len(offered) > 1 else frozenset()


def get_permitted_vat_rates(customer_type: str, vat_number_validated: bool = False, country: str | None | Any = ...) -> list[VatRateOption]:
  """The rates that may LEGALLY appear on a line: the default plus, for a foreign business, the Swedish rates of the
  supplies taxed where performed (ML 6 kap.). The 0 % option stays first."""
  offered = get_available_vat_rates(customer_type, vat_number_validated, country)
  is_foreign_business = customer_type == "non_eu_business" or is_reverse_charge_customer(customer_type, vat_number_validated, country)
  if not is_foreign_business:
    return offered
  return [
    *offered,
    VatRateOption(25, "25%", "standard_25"),
    VatRateOption(12, "12%", "reduced_12"),
    VatRateOption(6, "6%", "reduced_6"),
  ]


def get_vat_treatment_for_rate(rate: Any) -> str:
  return {25: "standard_25", 12: "reduced_12", 6: "reduced_6", 0: "exempt"}.get(rate, "standard_25") if _is_num(rate) else "standard_25"


def _is_num(value: Any) -> bool:
  try:
    hash(value)
  except TypeError:
    return False
  return not isinstance(value, bool)


EU_REVERSE_CHARGE_NOTICE = (
  "Omvänd skattskyldighet / Reverse charge - VAT to be accounted for by the recipient as per Article 196, Council Directive 2006/112/EC"
)
# A service to a business outside the EU (ruta 40): supplied where the buyer is established (ML 6 kap. 33 §), so it carries
# no Swedish VAT. Not an exemption: 10 kap. does not apply.
EXPORT_SERVICES_NOTICE_SV = "Tjänst tillhandahållen utomlands, ej svensk moms, ML 6 kap. 33 §"
# Goods delivered to a place outside the EU (ruta 36): exempt under ML 10 kap. 64 §.
EXPORT_GOODS_NOTICE_SV = "Export, undantagen från skatteplikt, ML 10 kap. 64 §"
# What invoices were stamped with before the two above. Stored invoices keep it, so the PDF still renders it in the
# document language.
LEGACY_EXPORT_NOTICE_SV = "Omsättning utanför EU, ML 10 kap."
EU_GOODS_SUPPLY_NOTICE = "Unionsintern leverans / Intra-Community supply - exempt under Article 138, Council Directive 2006/112/EC (ML 10 kap. 42 §)"
# Omvänd betalningsskyldighet for construction services: the notation ML 17 kap. 24 § requires when the buyer accounts for
# the VAT, with the paragraph that puts the liability on the buyer (ML 16 kap. 13 §). The PDF renders it in the document
# language (localize_vat_notice).
DOMESTIC_REVERSE_CHARGE_NOTICE = "Omvänd betalningsskyldighet, byggtjänster, ML 16 kap. 13 §"
# No Swedish VAT on an amount that is not a supply made in Sweden (treatment outside_scope): today dröjsmålsränta on a
# räntefaktura, neither taxed nor exempt (ML 8 kap. 2-3 §§), so the momsdeklaration has no ruta for it.
OUTSIDE_SCOPE_NOTICE_SV = "Utanför svensk mervärdesskatt: ingen omsättning i Sverige"


def get_vat_rules(customer_type: str, vat_number_validated: bool = False, country: str | None | Any = ...) -> VatRule:
  if customer_type in ("individual", "swedish_business"):
    return VatRule("standard_25", 25, "05")
  if customer_type == "eu_business":
    if is_reverse_charge_customer(customer_type, vat_number_validated, country):
      return VatRule("reverse_charge", 0, "39", EU_REVERSE_CHARGE_NOTICE)
    return VatRule("standard_25", 25, "05")
  if customer_type == "non_eu_business":
    return VatRule("export", 0, "40", EXPORT_SERVICES_NOTICE_SV)
  return VatRule("standard_25", 25, "05")


def derive_invoice_vat_header(vat_rules: VatRule, line_vat_rates: Sequence[float], *, vat_registered: bool) -> dict[str, str | None]:
  """The invoice header columns (vat_treatment, moms_ruta, reverse_charge_text) from the customer's rule and the line
  rates. A non-momsregistrerad seller books every sale as momsfri ('exempt')."""
  if not vat_registered:
    return {"vat_treatment": "exempt", "moms_ruta": None, "reverse_charge_text": None}
  is_special = is_zero_rated_invoice_treatment(vat_rules.treatment)
  has_zero_rated_line = len(line_vat_rates) == 0 or 0 in line_vat_rates
  header = vat_rules if not is_special or has_zero_rated_line else get_vat_rules("swedish_business")
  return {"vat_treatment": header.treatment, "moms_ruta": header.moms_ruta, "reverse_charge_text": header.reverse_charge_text or None}


# ── why the treatment is what it is ──────────────────────────────────────────────────────────────────────────────

_REVERSE_CHARGE_BLOCKED_CODES = frozenset({"EU_BUSINESS_VAT_NUMBER_MISSING", "EU_BUSINESS_VAT_NUMBER_NOT_VALIDATED", "EU_BUSINESS_COUNTRY_IS_SE"})

_TAXED_WHERE_PERFORMED_SV = (
  "tjänster som beskattas där de utförs (ML 6 kap.), till exempel hotell, restaurang, persontransport, fastighetstjänst eller entré till kultur- och "
  + "sportevenemang"
)
_TAXED_WHERE_PERFORMED_EN = (
  "supplies taxed where they are performed (ML 6 kap.), for example hotel, restaurant, passenger transport, property services or admission to "
  + "cultural and sports events"
)


def _js_number(n: float) -> str:
  """`${n}` for a rate."""
  f = float(n)
  return str(int(f)) if f.is_integer() else repr(f)


def _format_rate_list(rates: Sequence[float], conjunction: str) -> str:
  unique = [f"{_js_number(r)} %" for r in sorted({float(r) for r in rates})]
  if len(unique) <= 1:
    return unique[0] if unique else ""
  return f"{', '.join(unique[:-1])} {conjunction} {unique[-1]}"


def _trim(value: Any) -> str:
  from api.common.zod import js_trim

  return js_trim(value) if isinstance(value, str) else ""


def explain_vat_treatment(customer: Mapping[str, Any], line_vat_rates: Sequence[float]) -> list[dict[str, Any]]:
  """Why an invoice to this customer gets the treatment it gets, when that is not what the customer type suggests.
  Never blocks; empty when nothing needs saying."""
  swedish_rates = [r for r in line_vat_rates if r > 0]
  customer_args: dict[str, Any] = {"customer_id": customer["id"]} if customer.get("id") else {}

  if customer.get("customer_type") == "eu_business":
    validated = customer.get("vat_number_validated") or False
    has_vat_number = bool(_trim(customer.get("vat_number")))

    if not vat_service.country_permits_reverse_charge(customer.get("country")):
      return [
        {
          "code": "EU_BUSINESS_COUNTRY_IS_SE",
          "message_sv": "Omvänd skattskyldighet tillämpas inte: kundens land är Sverige. En köpare etablerad i Sverige ska ha svensk moms oavsett "
          + "utländskt momsnummer. Ändra land eller kundtyp på kundkortet om det är fel.",
          "message_en": "Reverse charge is not applied: the customer's country is Sweden. A buyer established in Sweden owes Swedish VAT whatever "
          + "foreign VAT number it holds. Change the country or the customer type on the customer card if that is wrong.",
          "remediation": {
            "description": "Set the customer country to where the buyer is established, or change customer_type to swedish_business.",
            "tool": "gnubok_update_customer",
            "args": customer_args,
          },
        }
      ]

    if not validated and not has_vat_number:
      return [
        {
          "code": "EU_BUSINESS_VAT_NUMBER_MISSING",
          "message_sv": "Omvänd skattskyldighet tillämpas inte: kunden saknar momsnummer. Fakturan får svensk moms tills ett momsnummer har lagts "
          + "till på kundkortet och validerats mot VIES (ML 6 kap. 34 §).",
          "message_en": "Reverse charge is not applied: the customer has no VAT number. The invoice carries Swedish VAT until a VAT number is added "
          + "on the customer card and validated against VIES (ML 6 kap. 34 §).",
          "remediation": {
            "description": "Add the customer EU VAT number (vat_number); it is validated against VIES when the customer is saved.",
            "tool": "gnubok_update_customer",
            "args": customer_args,
          },
        }
      ]

    if not validated:
      return [
        {
          "code": "EU_BUSINESS_VAT_NUMBER_NOT_VALIDATED",
          "message_sv": "Omvänd skattskyldighet tillämpas inte: momsnumret är inte validerat. Fakturan får svensk moms tills momsnumret har "
          + "kontrollerats mot VIES (ML 6 kap. 34 §).",
          "message_en": "Reverse charge is not applied: the VAT number is not validated. The invoice carries Swedish VAT until the number has been "
          + "checked against VIES (ML 6 kap. 34 §).",
          "remediation": {
            "description": 'Validate the VAT number against VIES: "Validera momsnummer" on the customer card or the draft, or save the customer '
            + "with its vat_number again (re-validates on commit).",
            "tool": "gnubok_update_customer",
            "args": {**customer_args, "vat_number": customer.get("vat_number")},
          },
        }
      ]

    if swedish_rates:
      return [
        {
          "code": "SWEDISH_VAT_TO_REVERSE_CHARGE_CUSTOMER",
          "message_sv": f"Svensk moms ({_format_rate_list(swedish_rates, 'och')}) till ett EU-företag med validerat momsnummer gäller bara "
          + f"{_TAXED_WHERE_PERFORMED_SV}. Annars ska raden ha 0 % (omvänd skattskyldighet).",
          "message_en": f"Swedish VAT ({_format_rate_list(swedish_rates, 'and')}) to an EU business with a validated VAT number applies only to "
          + f"{_TAXED_WHERE_PERFORMED_EN}. Otherwise the line should carry 0 % (reverse charge).",
          "remediation": {"description": "Set vat_rate 0 on every line that is not a taxed-where-performed supply."},
        }
      ]
    return []

  if customer.get("customer_type") == "non_eu_business" and swedish_rates:
    return [
      {
        "code": "SWEDISH_VAT_TO_EXPORT_CUSTOMER",
        "message_sv": f"Svensk moms ({_format_rate_list(swedish_rates, 'och')}) till ett företag utanför EU gäller bara {_TAXED_WHERE_PERFORMED_SV}. "
        + "Annars ska raden ha 0 % (export).",
        "message_en": f"Swedish VAT ({_format_rate_list(swedish_rates, 'and')}) to a business outside the EU applies only to "
        + f"{_TAXED_WHERE_PERFORMED_EN}. Otherwise the line should carry 0 % (export).",
        "remediation": {"description": "Set vat_rate 0 on every line that is not a taxed-where-performed supply."},
      }
    ]
  return []


def requires_swedish_vat_acknowledgement(warnings: Sequence[Mapping[str, Any]], line_vat_rates: Sequence[float]) -> bool:
  return any(w["code"] in _REVERSE_CHARGE_BLOCKED_CODES for w in warnings) and any(r > 0 for r in line_vat_rates)


# ── per-invoice treatment (#2906) ────────────────────────────────────────────────────────────────────────────────

_DOMESTIC_RULE = VatRule("standard_25", 25, "05")
_EXPORT_GOODS_RULE = VatRule("export", 0, "36", EXPORT_GOODS_NOTICE_SV)
_EU_GOODS_RULE = VatRule("reverse_charge", 0, "35", EU_GOODS_SUPPLY_NOTICE)
_DOMESTIC_REVERSE_CHARGE_RULE = VatRule("reverse_charge_domestic", 0, "41", DOMESTIC_REVERSE_CHARGE_NOTICE)
_OUTSIDE_SCOPE_RULE = VatRule("outside_scope", 0, None, OUTSIDE_SCOPE_NOTICE_SV)


def outside_scope_line_refusal(items: Sequence[Mapping[str, Any]]) -> dict[str, list[int]] | None:
  """Why the lines of an outside_scope invoice cannot carry the treatment ({rows}, 1-based), or None. No Swedish VAT and
  no ruta holds today only for dröjsmålsränta, so every priced line must book an interest-income account (e.g. 8313); a
  line without one would fall to a sales account that a ruta reads. The 0 % rate is the permitted-rate gate's."""
  rows = [
    index + 1
    for index, item in enumerate(items)
    if item.get("line_type") != "text" and not (item.get("revenue_account") and is_bas_interest_income_account(item["revenue_account"]))
  ]
  return {"rows": rows} if rows else None


@dataclass(slots=True)
class ResolvedInvoiceVatRules:
  ok: bool
  rules: VatRule | None = None
  permitted_rates: list[VatRateOption] = field(default_factory=list)
  explain_from_customer: bool = False
  code: str | None = None
  details: dict[str, Any] | None = None


def _implied_treatment_for_delivery(country: str) -> str:
  if country == "SE":
    return "standard"
  return "reverse_charge" if vat_service.is_eu_goods_destination(country) else "export"


def resolve_invoice_vat_rules(customer: Mapping[str, Any], override: Mapping[str, Any] | None = None) -> ResolvedInvoiceVatRules:
  """An invoice's VAT rule from the customer AND what the invoice says about its own supply (#2906). Fails closed: it
  never returns a 0 % rule the stated facts do not support.

  reverse_charge_domestic (construction services, 3231, ruta 41, ML 16 kap. 13 §) goes only to a Swedish business with a
  Swedish VAT number, which the invoice prints (ML 17 kap. 24 §), and outside_scope (no ruta, the line's own account) is
  held to interest-income lines by the builder (outside_scope_line_refusal). Neither takes a delivery_country and neither
  is ever implied: the invoice states it."""
  validated = customer.get("vat_number_validated") or False
  country = customer.get("country")
  customer_rules = get_vat_rules(customer["customer_type"], validated, country)
  customer_rates = get_permitted_vat_rates(customer["customer_type"], validated, country)

  delivery_country = vat_service.normalize_country_code((override or {}).get("delivery_country"))
  requested = (override or {}).get("vat_treatment") or None
  if not requested and not delivery_country:
    return ResolvedInvoiceVatRules(ok=True, rules=customer_rules, permitted_rates=customer_rates, explain_from_customer=True)

  if delivery_country and not vat_service.is_assigned_country_code(delivery_country):
    return ResolvedInvoiceVatRules(
      ok=False,
      code="INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_MISMATCH",
      details={"vat_treatment": requested, "delivery_country": delivery_country, "required": "assigned_iso_country"},
    )

  treatment = requested or _implied_treatment_for_delivery(delivery_country)  # type: ignore[arg-type]
  base = {"vat_treatment": treatment, "delivery_country": delivery_country}

  if treatment in ("reverse_charge_domestic", "outside_scope") and delivery_country:
    return ResolvedInvoiceVatRules(ok=False, code="INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_MISMATCH", details={**base, "required": "no_delivery_country"})

  if treatment == "reverse_charge_domestic":

    def domestic_buyer_refusal(reason: str) -> ResolvedInvoiceVatRules:
      return ResolvedInvoiceVatRules(
        ok=False, code="INVOICE_VAT_TREATMENT_DOMESTIC_BUYER_REQUIRED", details={**base, "reason": reason, "customer_id": customer.get("id")}
      )

    if customer["customer_type"] == "individual":
      return domestic_buyer_refusal("private_person")
    if customer["customer_type"] != "swedish_business":
      return domestic_buyer_refusal("not_swedish_business")
    buyer_vat_number = vat_service.normalize_vat_number(customer["vat_number"]) if customer.get("vat_number") else ""
    if not buyer_vat_number:
      return domestic_buyer_refusal("missing")
    if not vat_service.is_valid_swedish_vat_number(buyer_vat_number):
      return domestic_buyer_refusal("not_swedish_vat_number")
    return ResolvedInvoiceVatRules(
      ok=True,
      rules=_DOMESTIC_REVERSE_CHARGE_RULE,
      permitted_rates=[VatRateOption(0, "0% (omvänd betalningsskyldighet)", "reverse_charge_domestic")],
      explain_from_customer=False,
    )

  if treatment == "outside_scope":
    return ResolvedInvoiceVatRules(
      ok=True, rules=_OUTSIDE_SCOPE_RULE, permitted_rates=[VatRateOption(0, "0% (utanför svensk moms)", "outside_scope")], explain_from_customer=False
    )

  if treatment == "standard":
    return ResolvedInvoiceVatRules(ok=True, rules=_DOMESTIC_RULE, permitted_rates=get_available_vat_rates("swedish_business"), explain_from_customer=False)

  if not delivery_country:
    if customer_rules.treatment == treatment:
      return ResolvedInvoiceVatRules(ok=True, rules=customer_rules, permitted_rates=customer_rates, explain_from_customer=True)
    return ResolvedInvoiceVatRules(
      ok=False, code="INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_REQUIRED", details={**base, "customer_vat_treatment": customer_rules.treatment}
    )

  if treatment == "export":
    if vat_service.is_eu_goods_destination(delivery_country):
      return ResolvedInvoiceVatRules(ok=False, code="INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_MISMATCH", details={**base, "required": "outside_eu"})
    return ResolvedInvoiceVatRules(ok=True, rules=_EXPORT_GOODS_RULE, permitted_rates=[VatRateOption(0, "0% (export)", "export")], explain_from_customer=False)

  if delivery_country == "SE" or not vat_service.is_eu_goods_destination(delivery_country):
    return ResolvedInvoiceVatRules(ok=False, code="INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_MISMATCH", details={**base, "required": "other_eu_member_state"})
  vat_number = _trim(customer.get("vat_number")) or None

  def buyer_refusal(reason: str) -> ResolvedInvoiceVatRules:
    return ResolvedInvoiceVatRules(
      ok=False, code="INVOICE_VAT_TREATMENT_BUYER_VAT_NUMBER_REQUIRED", details={**base, "reason": reason, "customer_id": customer.get("id")}
    )

  if customer["customer_type"] == "individual":
    return buyer_refusal("private_person")
  if not vat_number:
    return buyer_refusal("missing")
  if not vat_service.is_eu_trade_vat_prefix(vat_service.vat_number_country_prefix(vat_number)):
    return buyer_refusal("not_another_member_state")
  if not validated:
    return buyer_refusal("not_validated")
  return ResolvedInvoiceVatRules(
    ok=True,
    rules=_EU_GOODS_RULE,
    permitted_rates=[VatRateOption(0, "0% (unionsintern leverans)", "reverse_charge")],
    explain_from_customer=False,
  )


def get_vat_treatment_label(treatment: str) -> str:
  return {
    "standard_25": "25% moms",
    "reduced_12": "12% moms",
    "reduced_6": "6% moms",
    "reverse_charge": "Omvänd skattskyldighet (0%)",
    "reverse_charge_domestic": "Omvänd betalningsskyldighet, byggtjänster (0%)",
    "export": "Export (0%)",
    "exempt": "Momsfritt",
    "outside_scope": "Utanför svensk moms",
  }.get(treatment, "")


def format_vat_rate(rate: float) -> str:
  return "0%" if rate == 0 else f"{_js_number(rate)}%"


def get_moms_ruta_description(ruta: str) -> str:
  return {
    "05": "Utgående moms 25%",
    "06": "Utgående moms 12%",
    "07": "Utgående moms 6%",
    "39": "Försäljning av tjänster till annat EU-land",
    "40": "Export utanför EU",
  }.get(ruta, ruta)


def calculate_vat(subtotal: float, vat_rate: float) -> float:
  """`Math.round(subtotal * vatRate) / 100`."""
  from api.money import js_math_round

  return js_math_round(float(subtotal) * float(vat_rate)) / 100


def calculate_total(subtotal: float, vat_rate: float) -> float:
  from api.money import js_math_round

  return js_math_round((float(subtotal) + calculate_vat(subtotal, vat_rate)) * 100) / 100


def get_vat_summary_from_items(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """One rate across the items gives its label and treatment; mixed rates give "Blandade momssatser"."""
  rates = list(dict.fromkeys(item.get("vat_rate") if item.get("vat_rate") is not None else 0 for item in items))
  if len(rates) == 1:
    rate = rates[0]
    treatment = get_vat_treatment_for_rate(rate)
    return {"label": get_vat_treatment_label(treatment), "treatment": treatment, "rate": rate, "isMixed": False}
  return {"label": "Blandade momssatser", "treatment": None, "rate": None, "isMixed": True}
