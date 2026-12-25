"""The årsredovisning's K2 balance-sheet headings and which one an account is reported under (src/lib/bokslut/ixbrl/k2-mapper.ts:
K2_BR_LAYOUT, k2BrSectionForAccount, k2LegalFormFor).

Owner-value stub (RULINGS 1) for reports.api.01's balansrapport: the post ranges of K2_BR_MAPPINGS folded per section, pinned
against the TS by tests/reports/test_balance_routes.py. closing.api.06 ports the mapper itself and derives these from it.
"""

from typing import Any, Literal

from api.companies.entity_type import supports_member_capital

K2LegalForm = Literal["aktiebolag", "ekonomisk_forening"]


def _section(key: str, label: str) -> dict[str, Any]:
  return {"key": key, "label": label}


K2_BR_LAYOUT: dict[str, list[dict[str, Any]]] = {
  "assets": [
    _section("tecknatEjInbetaltKapital", "Tecknat men ej inbetalt kapital"),
    {
      **_section("anlaggningstillgangar", "Anläggningstillgångar"),
      "sections": [
        _section("immateriellaAnlaggningstillgangar", "Immateriella anläggningstillgångar"),
        _section("materiellaAnlaggningstillgangar", "Materiella anläggningstillgångar"),
        _section("finansiellaAnlaggningstillgangar", "Finansiella anläggningstillgångar"),
      ],
    },
    {
      **_section("omsattningstillgangar", "Omsättningstillgångar"),
      "sections": [
        _section("varulager", "Varulager m.m."),
        _section("kortfristigaFordringar", "Kortfristiga fordringar"),
        _section("kortfristigaPlaceringar", "Kortfristiga placeringar"),
        _section("kassaBank", "Kassa och bank"),
      ],
    },
  ],
  "equityLiabilities": [
    {
      **_section("egetKapital", "Eget kapital"),
      "sections": [_section("bundetEgetKapital", "Bundet eget kapital"), _section("frittEgetKapital", "Fritt eget kapital")],
    },
    _section("obeskattadeReserver", "Obeskattade reserver"),
    _section("avsattningar", "Avsättningar"),
    _section("langfristigaSkulder", "Långfristiga skulder"),
    _section("kortfristigaSkulder", "Kortfristiga skulder"),
  ],
}

_RANGES: dict[str, str] = {
  "tecknatEjInbetaltKapital": "1690-1699",
  "immateriellaAnlaggningstillgangar": "1000-1059 1060-1069 1070-1079 1080-1089 1090-1099",
  "materiellaAnlaggningstillgangar": "1100-1119 1120-1129 1130-1179 1180-1189 1190-1199 1210-1219 1220-1279 1280-1289 1290-1299",
  "finansiellaAnlaggningstillgangar": (
    "1310-1319 1320-1329 1330-1335 1336-1337 1338-1339 1340-1345 1346-1347 1348-1349 1350-1359 1360-1369 1370-1379 1380-1389 1390-1399"
  ),
  "varulager": "1400-1439 1440-1449 1450-1469 1470-1479 1480-1489 1490-1499",
  "kortfristigaFordringar": (
    "1500-1559 1560-1569 1570-1572 1573-1579 1580-1589 1590-1599 1600-1619 1620-1629 1630-1659 1660-1669 1670-1672 1673-1679 1680-1689 1700-1799"
  ),
  "kortfristigaPlaceringar": "1800-1859 1860-1869 1870-1899",
  "kassaBank": "1900-1989 1990-1999",
  "bundetEgetKapital": "2080-2081 2082-2082 2083-2084 2085-2085 2086-2086 2087-2087 2088-2089",
  "frittEgetKapital": "2090-2096 2097-2097 2098-2098 2099-2099",
  "obeskattadeReserver": "2100-2129 2130-2149 2150-2159 2160-2199",
  "avsattningar": "2210-2219 2220-2229 2230-2299",
  "langfristigaSkulder": "2300-2329 2330-2339 2340-2359 2360-2369 2370-2372 2373-2379 2380-2399",
  "kortfristigaSkulder": (
    "2400-2409 2410-2419 2420-2429 2430-2439 2440-2449 2450-2459 2460-2469 2470-2472 2473-2479 2480-2489 2490-2491 2492-2492 2493-2499"
    + " 2500-2599 2600-2899 2900-2999"
  ),
}
# A förening has no share capital and no överkursfond, and carries its insatser as posts of their own.
_RANGES_BY_FORM: dict[K2LegalForm, dict[str, str]] = {
  "aktiebolag": _RANGES,
  "ekonomisk_forening": {
    **_RANGES,
    "bundetEgetKapital": "2083-2083 2084-2084 2085-2085 2086-2086 2087-2087 2088-2089",
    "frittEgetKapital": "2090-2096 2098-2098 2099-2099",
  },
}
_SECTIONS: dict[K2LegalForm, list[tuple[str, str, str]]] = {
  form: [(low, high, key) for key, spans in ranges.items() for low, high in (span.split("-") for span in spans.split())]
  for form, ranges in _RANGES_BY_FORM.items()
}


def k2_br_section_for_account(account_number: str, legal_form: K2LegalForm) -> str | None:
  """k2BrSectionForAccount: the heading an account's balance is reported under, by BAS range only (compared as strings).
  None when no post covers the account: the årsredovisning reports such a balance as missing."""
  return next((key for low, high, key in _SECTIONS[legal_form] if low <= account_number <= high), None)


def k2_legal_form_for(entity_type: Any) -> K2LegalForm:
  """k2LegalFormFor: the table a company's equity is mapped with; a form with member capital has its own."""
  return "ekonomisk_forening" if supports_member_capital(entity_type) else "aktiebolag"
