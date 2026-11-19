"""TS behavior of the vat module's country helpers (src/lib/vat/country-codes.ts) that invoicing reaches while they
are PortStubs in api.vat.service. Built on the parties fakes of the same table."""

from api.tests.parties import owner_fakes as parties_fakes

ASSIGNED_COUNTRY_CODES = frozenset(
  (
    "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ "
    + "CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR "
    + "GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP "
    + "KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT "
    + "MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW "
    + "SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ "
    + "UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW XI XK"
  ).split(" ")
)

normalize_country_code = parties_fakes.normalize_country_code
is_eu_trade_vat_prefix = parties_fakes._is_eu_trade_vat_prefix
vat_number_country_prefix = parties_fakes._vat_number_country_prefix


def is_assigned_country_code(code: str | None) -> bool:
  return isinstance(code, str) and code in ASSIGNED_COUNTRY_CODES


def country_permits_reverse_charge(country: str | None) -> bool:
  return normalize_country_code(country) != "SE"


def is_eu_goods_destination(code: str) -> bool:
  return parties_fakes._is_eu_vat_area_country(code) or code == "XI"


FAKES = {
  "normalize_country_code": normalize_country_code,
  "is_assigned_country_code": is_assigned_country_code,
  "country_permits_reverse_charge": country_permits_reverse_charge,
  "is_eu_goods_destination": is_eu_goods_destination,
  "is_eu_trade_vat_prefix": is_eu_trade_vat_prefix,
  "vat_number_country_prefix": vat_number_country_prefix,
}
