"""The order's currency as an ISO 4217 code, or None when it cannot be known (port of
src/extensions/general/woocommerce/lib/order-currency.ts).

wc/v3 documents `order.currency` as an ISO code, and WooCommerce core writes one, but plugins can write the order currency
themselves and some write the store's currency SYMBOL instead, HTML-encoded the way WooCommerce's own symbol table stores it
("&#107;&#114;" is "kr", the SEK symbol). Stored as-is, such a value broke the Orders page and left every row without a SEK
amount, so it could never be booked.

Rules, in order:
1. Decode HTML entities, trim, uppercase. A known code is the answer ("sek" and "SEK" both give SEK).
2. Otherwise, a value that is one of the STORE currency's own symbols is the store currency: the plugin wrote the symbol of the
   currency the store runs in. The store currency comes from the woocommerce_currency setting, which WooCommerce keeps as a
   code. Its symbols are Intl's (sv-SE and en) plus WooCommerce's own symbol table entry, which is what a plugin copying the
   store symbol actually writes ("kr." for DKK).
3. Anything else is refused (None). A multi-currency plugin writing the euro sign for a EUR order in a SEK store must never be
   read as SEK; the caller skips the order and says why."""

import re

from api.common.zod import js_trim

# Intl.supportedValuesOf("currency") of Node 24.16.0 (CLDR 48.0), what Accounted's runtime knew.
_KNOWN_CODES = frozenset(
  """
  AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP BYN BZD CAD CDF CHF CLP CNY COP CRC CUC CUP CVE CZK DJF
  DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HRK HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW
  KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG
  QAR RON RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SLL SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX USD UYU UZS VES VND
  VUV WST XAF XCD XCG XDR XOF XPF XSU YER ZAR ZMW ZWG ZWL
  """.split()
)

# Intl.NumberFormat's currency symbols (symbol and narrowSymbol, sv-SE and en) of the same Node, lowercased; the code itself is
# left out, since a value that is a known code never gets here.
_INTL_SYMBOLS: dict[str, tuple[str, ...]] = {
  "AFN": ("؋",),
  "AMD": ("֏",),
  "AOA": ("kz",),
  "ARS": ("$",),
  "AUD": ("$", "a$"),
  "AZN": ("₼",),
  "BAM": ("km",),
  "BBD": ("$", "bds$"),
  "BDT": ("৳",),
  "BMD": ("$", "bm$"),
  "BND": ("$",),
  "BOB": ("bs",),
  "BRL": ("br$", "r$"),
  "BSD": ("$", "bs$"),
  "BWP": ("p",),
  "BYN": ("р.",),
  "BZD": ("$", "bz$"),
  "CAD": ("$", "ca$"),
  "CLP": ("$",),
  "CNY": ("cn¥", "¥"),
  "COP": ("$",),
  "CRC": ("₡",),
  "CUC": ("$",),
  "CUP": ("$",),
  "CZK": ("kč",),
  "DKK": ("dkr", "kr"),
  "DOP": ("$", "rd$"),
  "EGP": ("eg£", "e£"),
  "EUR": ("€",),
  "FJD": ("$",),
  "FKP": ("£",),
  "GBP": ("£",),
  "GEL": ("₾",),
  "GHS": ("gh₵",),
  "GIP": ("£",),
  "GNF": ("fg",),
  "GTQ": ("q",),
  "GYD": ("$",),
  "HKD": ("$", "hk$"),
  "HNL": ("l",),
  "HRK": ("kn",),
  "HUF": ("ft",),
  "IDR": ("rp",),
  "ILS": ("₪",),
  "INR": ("₹",),
  "ISK": ("ikr", "kr"),
  "JMD": ("$", "jm$"),
  "JPY": ("¥",),
  "KGS": ("⃀",),
  "KHR": ("៛",),
  "KMF": ("cf",),
  "KPW": ("₩",),
  "KRW": ("₩",),
  "KYD": ("$",),
  "KZT": ("₸",),
  "LAK": ("₭",),
  "LBP": ("l£",),
  "LKR": ("rs",),
  "LRD": ("$",),
  "MGA": ("ar",),
  "MMK": ("k",),
  "MNT": ("₮",),
  "MUR": ("rs",),
  "MXN": ("$", "mx$"),
  "MYR": ("rm",),
  "NAD": ("$",),
  "NGN": ("₦",),
  "NIO": ("c$",),
  "NOK": ("kr", "nkr"),
  "NPR": ("rs",),
  "NZD": ("$", "nz$"),
  "PHP": ("₱",),
  "PKR": ("rs",),
  "PLN": ("zł",),
  "PYG": ("₲",),
  "RON": ("l", "lei"),
  "RUB": ("₽",),
  "RWF": ("rf",),
  "SBD": ("$",),
  "SEK": ("kr",),
  "SGD": ("$",),
  "SHP": ("£",),
  "SRD": ("$",),
  "SSP": ("£",),
  "STN": ("db",),
  "SYP": ("£",),
  "THB": ("฿",),
  "TOP": ("t$",),
  "TRY": ("₺",),
  "TTD": ("$",),
  "TWD": ("$", "nt$"),
  "UAH": ("₴",),
  "USD": ("$", "us$"),
  "UYU": ("$",),
  "VND": ("₫",),
  "XAF": ("fcfa",),
  "XCD": ("$", "ec$"),
  "XCG": ("cg.",),
  "XOF": ("f\u202fcfa",),
  "XPF": ("cfpf",),
  "ZAR": ("r",),
  "ZMW": ("zk",),
}

# WooCommerce's own symbol for a currency, decoded, from get_woocommerce_currency_symbols() in wc-core-functions.php. Limited to
# the currencies a Swedish seller plausibly runs a store in; other store currencies still get Intl's symbols. Keyed by code, so a
# symbol only ever counts for the store currency it belongs to: "kr." is DKK's and ISK's, never SEK's ("kr").
WOOCOMMERCE_CURRENCY_SYMBOLS: dict[str, str] = {
  "SEK": "kr",
  "NOK": "kr",
  "DKK": "kr.",
  "ISK": "kr.",
  "EUR": "€",
  "USD": "$",
  "GBP": "£",
  "CHF": "CHF",
  "PLN": "zł",
}

# Named entities WooCommerce's currency symbol table uses.
_NAMED_ENTITIES = {"amp": "&", "nbsp": " ", "euro": "€", "pound": "£", "yen": "¥", "cent": "¢", "dollar": "$"}
_ENTITY = re.compile(r"&(?:#[xX]([0-9a-fA-F]+)|#([0-9]+)|([a-zA-Z]+));")


def is_known_currency_code(code: str) -> bool:
  """Whether `code` is an ISO 4217 code (upper case) Intl knows."""
  return code in _KNOWN_CODES


def _decode_entity(match: re.Match[str]) -> str:
  hexadecimal, decimal, name = match.groups()
  if name is not None:
    return _NAMED_ENTITIES.get(name.lower(), match[0])
  digits = (hexadecimal or decimal).lstrip("0")
  # No code point has more digits than this; int() refuses very long ones.
  code_point = int(digits, 16 if hexadecimal else 10) if 0 < len(digits) <= 7 else 0
  return chr(code_point) if 0 < code_point <= 0x10FFFF else match[0]


def decode_currency_entities(value: str) -> str:
  """Decode the numeric and named HTML entities a currency value can carry."""
  return _ENTITY.sub(_decode_entity, value)


def _symbols_of(code: str) -> set[str]:
  """Every way the store currency is commonly written as a symbol, lowercased."""
  symbols = set(_INTL_SYMBOLS.get(code, ()))
  if code in WOOCOMMERCE_CURRENCY_SYMBOLS:
    symbols.add(WOOCOMMERCE_CURRENCY_SYMBOLS[code].lower())
  return symbols


def resolve_order_currency(raw: object, store_currency: object) -> str | None:
  if not isinstance(raw, str):
    return None
  decoded = js_trim(decode_currency_entities(raw))
  upper = decoded.upper()
  if is_known_currency_code(upper):
    return upper

  store = js_trim(store_currency).upper() if isinstance(store_currency, str) else ""
  return store if is_known_currency_code(store) and decoded.lower() in _symbols_of(store) else None
