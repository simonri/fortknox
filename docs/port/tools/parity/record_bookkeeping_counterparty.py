"""Re-record the bookkeeping.api.04 parity fixtures from Accounted (PLAN §6.2, the mapping engine).

  docs/port/tools/parity/setup.sh                                     # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_counterparty.py  # writes the *.expected.json.gz files

Covers lib/bookkeeping/charset-repair.ts (every export over an edge corpus: double-encoded, CP437-as-CP1252,
lost-byte and stripped names, BOMs, astral characters, line terminators), lib/bookkeeping/counterparty-templates.ts's
pure exports (normalizeCounterpartyName, namesCounterparty, counterpartyTokenSet, formatCounterpartyName,
calculateConfidence, resolveSource, the template direction readers) and, through bookkeeping_counterparty_oracle.ts,
buildMappingResultFromCounterpartyTemplate and lib/bookkeeping/category-mapping.ts's buildMappingResultFromCategory
over a grid of categories, forms, amounts, currencies, treatments, overrides and VAT registrations, plus the category
defaults. The inputs are fixed, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import itertools
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/bookkeeping"
ORACLE = "parity:bookkeeping_counterparty_oracle.ts"
CHARSET = "src/lib/bookkeeping/charset-repair.ts"
COUNTERPARTY = "src/lib/bookkeeping/counterparty-templates.ts"
CATEGORY = "src/lib/bookkeeping/category-mapping.ts"

UNDEFINED = {"$undefined": True}
FFFD = "�"

CHARSET_CORPUS = [
  "",
  "Kassa",
  "Företagskonto",
  "FÃ¶retagskonto / checkkonto",
  "LeverantÃ¶rsskulder",
  "Ã–vriga bankkonton",
  "Ã…rets resultat",
  "UtgÃ¥ende moms fÃ¶rsÃ¤ljning inom Sverige, 25%",
  "ï»¿FÃ¶retagskonto",
  "ï»¿Kassa",
  "Ã",
  "Ãx",
  "Â£ pund",
  "F”rmedlad frakt",
  "™vriga fastighetskostnader, ej avdragsgilla",
  "V„rdef”r„ndring kapitalf”rs„kring",
  "p† arvoden",
  "BANKTJŽNSTER",
  "UTLŽGG",
  "Betalning enligt avtal ” 2024",
  "Avvaktar underlag …",
  "Kundfordringar – delad faktura",
  "Periodiseringsfond 2021 – nr 2",
  "–start",
  "slut–",
  "a€b",
  "F┤rmedlad",
  f"Ackumulerade nedskrivningar p{FFFD} bilar",
  f"F{FFFD}rmedlad frakt",
  f"Utg{FFFD}ende",
  f"{FFFD}",
  f"Kundfordringar {FFFD} delad faktura",
  "Utgaende moms forsaljning inom Sverige, 25%",
  "Forsaljning webshop",
  "Försäljning varor 25%",
  "Ränteintäkter",
  "HEMKÖP LINNÉ",
  "Café 😀 kostnad",
  "😀",
  "a\nb",
  "line sep",
  "trailing\n",
  "İstanbul",
  "Ångström",
  "é kombinerad",
  "ﬁnans",
]

CANDIDATE_SETS = [
  [],
  ["Företagskonto"],
  ["Utgående moms försäljning inom Sverige, 25%", "Utgående moms på försäljning inom Sverige, 25 %"],
  ["Ackumulerade nedskrivningar på bilar", "Ackumulerade avskrivningar på bilar"],
  ["Utgående", "Utgaende"],
  ["LeverantÃ¶rsskulder", "Leverantörsskulder"],
  ["F”rmedlad frakt", "Förmedlad frakt"],
  ["Kundfordringar – delad faktura"],
  ["Forsaljning webshop"],
  ["Försaljning varor 25%"],
  ["Ränteintakter"],
  ["Café 😀 kostnad", "Cafe x kostnad"],
  ["a\nb", "a\rb", "a b", "a😀b", "axb"],
  ["", "Kassa", "Kassa"],
]

LOST_BYTE_EXTRA = [f"a{FFFD}b", f"Caf{FFFD} 😀 kostnad", f"{FFFD}{FFFD}", f"a{FFFD}b.c", f"(a){FFFD}[b]"]
LOST_BYTE_CANDIDATES = [["a\nb", "a\rb", "a b", "a😀b", "axb"], ["Café 😀 kostnad"], ["😀", "ab"], ["axb.c", "axbxc"], ["(a)x[b]", "ax b"]]

DESCRIPTORS = [
  "",
  " ",
  "KORTKÖP ICA MAXI",
  "kortköp ica maxi",
  "Kortköp 260612 ICA MAXI",
  "KORT KÖP ICA",
  "KORT  KÖP ICA",
  "SWISH ANDERS JOHANSSON",
  "BANKGIRO TELIA SVERIGE AB",
  "AUTOGIRO FOLKSAM",
  "Autogiro",
  "PG 123-4567 Vattenfall",
  "BG5050-1055 Telia",
  "PLUSGIRO ELLEVIO",
  "ICA MAXI 20240615",
  "TELIA 2024-06-15",
  "TELIA 24/06/15",
  "SPOTIFY 20240615 PREMIUM",
  "LEVERANTÖR F2024001",
  "LEVERANTÖR F2024-001-X",
  "Ref #12345 Kalle",
  "INV-123 Acme",
  "inv42 Acme",
  "CLAS OHLSON 12345",
  "CLAS OHLSON 12345   ",
  "SPOTIFY AB",
  "Spotify AB Kortköp",
  "KORTKÖP TELIA SVERIGE AB 20240615",
  "HEMKÖP LINNÉ",
  "ngrok JW",
  "Ngrok Mars",
  "SPOTIFY januari",
  "ICA MAXI AK",
  "NORDEA SEB",
  "KLARNA",
  "JW",
  "Mars",
  "ÅÄ ÖB",
  "Café ÅÖ",
  "ANTHROPIC* CLAUDE SUB SAN FRANCISCO",
  "ANTHROPIC*CLAUDE SUB +14155551234",
  "AMZN MKTP SE*A12B34CD5",
  "PAYPAL *SPOTIFY",
  "SQ *BLUE BOTTLE COFFEE",
  "SQ *BLUE BOTTLE COFFEE OAKLAND",
  "KLARNA*BOOZT FASHION",
  "Google *Cloud",
  "AB*",
  "*",
  "**",
  "X* tail",
  "é* tail",
  "INTERNET BET 4",
  "INTERNET BET 1 IF SKADEFÖRSÄKRING",
  "Överföring via internet 5541",
  "Telia Sverige AB",
  "Stiftelse för Kultur",
  "Föreningen för Hembygd",
  "Bolaget HB och KB",
  "Ek. för. Lantmännen",
  "Mc'Donalds & Co.",
  "Café Nero",
  "Café　Nero",
  "﻿Telia",
  "Telia\n",
  "Telia 😀 Shop",
  "İKEA",
  "straße",
  "IKEA SVERIGE STOCKHOLM",
  "subscription online store",
  "1234",
  "Kortköp 1234 5678",
  "under_score name",
  "Tab\tseparated",
]

CONFIDENCE = [*range(0, 201), 255, 256, 511, 1000, 1023, 1024, 10**6, -1, 0.5]

SOURCES = ["sni_default", "auto_learned", "sie_import", "user_approved", "ai_corrected"]

ACCOUNTS = ["1930", "1910", "1510", "2440", "2890", "2893", "2013", "3001", "6200", "4535", "2641", "19", "1"]

PATTERNS = [
  [],
  [{"account": "5410", "type": "business", "side": "debit", "ratio": 1}],
  [{"account": "3001", "type": "business", "side": "credit", "ratio": 1}],
  [{"account": "5410", "type": "business", "side": "debit", "ratio": 0.5}, {"account": "3001", "type": "business", "side": "credit", "ratio": 0.5}],
  [{"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25}],
  [{"account": "2710", "type": "tax", "side": "debit", "ratio": 1}],
]

CATEGORIES = [
  "income_services",
  "income_products",
  "income_other",
  "expense_equipment",
  "expense_software",
  "expense_travel",
  "expense_office",
  "expense_marketing",
  "expense_professional_services",
  "expense_education",
  "expense_representation",
  "expense_consumables",
  "expense_vehicle",
  "expense_telecom",
  "expense_bank_fees",
  "expense_card_fees",
  "expense_currency_exchange",
  "expense_other",
  "private",
  "uncategorized",
]
FORMS = ["enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening"]
TREATMENTS = [UNDEFINED, "standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt"]
REGISTRATIONS = [UNDEFINED, True, False, None]


def tx(amount: object, **overrides: object) -> dict[str, object]:
  base: dict[str, object] = {
    "id": "tx-1",
    "date": "2026-05-02",
    "description": "ICA MAXI STOCKHOLM",
    "original_description": "ICA MAXI STOCKHOLM",
    "merchant_name": None,
    "amount": amount,
    "currency": "SEK",
    "amount_sek": None,
    "exchange_rate": None,
    "category": "uncategorized",
  }
  return {**base, **overrides}


TRANSACTIONS = [
  tx(-1250),
  tx(1250),
  tx(-415.8),
  tx(-100.03),
  tx(-0.01),
  tx(0.01),
  tx(-1000.005),
  tx(-79.34, description="Stripe"),
  tx(0),
  tx(79.34, currency="USD", exchange_rate=9.51),
  tx(-100, currency="EUR", amount_sek=-1150, exchange_rate=11.5),
  tx(100, currency="USD", amount_sek=950, exchange_rate=10),
  tx(-1000, currency="EUR", exchange_rate=11),
  tx(-100, currency="EUR"),
  tx(-1250, description=None),
]

OVERRIDES = [UNDEFINED, None, 0, -1, 10, 42.43, 180, 83.16, 83.17, 15.87, "5", True, 1e9, {"$num": "NaN"}, {"$num": "Infinity"}]


def category_cases() -> list[list[object]]:
  cases: list[list[object]] = []
  for category, form, t, treatment, reg in itertools.product(CATEGORIES, FORMS, TRANSACTIONS[:9], TREATMENTS, REGISTRATIONS):
    cases.append([category, t, category != "private", form, treatment, UNDEFINED, reg, UNDEFINED])
  for category, t, treatment, override, reg in itertools.product(
    ["expense_representation", "expense_software", "income_services", "expense_bank_fees", "private"], TRANSACTIONS, TREATMENTS, OVERRIDES, [UNDEFINED, False]
  ):
    cases.append([category, t, category != "private", "aktiebolag", treatment, override, reg, UNDEFINED])
  for kind, t, account_category in itertools.product(
    [UNDEFINED, None, "eu_goods", "eu_services", "non_eu_services", "domestic_services"], TRANSACTIONS, ["expense_software", "expense_equipment", "income_services"]
  ):
    cases.append([account_category, t, True, "aktiebolag", "reverse_charge", None, UNDEFINED, kind])
  return cases


def template(**overrides: object) -> dict[str, object]:
  base: dict[str, object] = {
    "id": "tmpl-1",
    "user_id": None,
    "company_id": "company-1",
    "counterparty_name": "telia",
    "counterparty_aliases": ["telia sverige ab"],
    "debit_account": "6200",
    "credit_account": "1930",
    "vat_treatment": "standard_25",
    "vat_account": "2641",
    "category": None,
    "occurrence_count": 5,
    "confidence": 0.7,
    "last_seen_date": "2026-03-10",
    "source": "user_approved",
    "line_pattern": None,
    "is_active": True,
  }
  return {**base, **overrides}


TEMPLATES = [
  template(),
  template(vat_treatment=None),
  template(vat_treatment="reduced_12"),
  template(vat_treatment="reduced_12", last_seen_date="2026-04-20"),
  template(vat_treatment="reduced_12", last_seen_date=None),
  template(vat_treatment="reduced_6"),
  template(vat_treatment="exempt"),
  template(vat_treatment="reverse_charge", debit_account="6540"),
  template(vat_treatment="reverse_charge", debit_account="4531"),
  template(vat_treatment="reverse_charge", debit_account="4535"),
  template(debit_account="1930", credit_account="3001", vat_treatment="standard_25"),
  template(debit_account="1930", credit_account="3001", vat_treatment=None),
  template(debit_account="2013", credit_account="1930", vat_treatment=None),
  template(debit_account="2893", credit_account="1930", vat_treatment=None),
  template(debit_account="1930", credit_account="2440", vat_treatment=None),
  template(debit_account="6200", credit_account="5410", vat_treatment="standard_25"),
  template(default_dimensions={"1": "KS1", "6": "P001"}),
  template(default_dimensions={}),
  template(
    line_pattern=[
      {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
      {"account": "5410", "type": "business", "side": "debit", "ratio": 0.8, "dimensions": {"1": "KS01"}},
      {"account": "2710", "type": "tax", "side": "debit", "ratio": 0.2},
    ]
  ),
  template(line_pattern=[{"account": a, "type": "business", "side": "debit", "ratio": 0.3334} for a in ("6110", "6212", "6991")]),
  template(line_pattern=[{"account": a, "type": "business", "side": "debit", "ratio": 0.333} for a in ("6110", "6212", "6991")]),
  template(line_pattern=[{"account": "6110", "type": "business", "side": "debit", "ratio": 0.5}, {"account": "6212", "type": "business", "side": "debit", "ratio": 0.5}]),
  template(
    debit_account="1930",
    credit_account="3001",
    line_pattern=[
      {"account": "2611", "type": "vat", "side": "credit", "vat_rate": 0.25},
      {"account": "3001", "type": "business", "side": "credit", "ratio": 1},
    ],
  ),
  template(
    vat_treatment=None,
    line_pattern=[
      {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.12},
      {"account": "4010", "type": "business", "side": "debit", "ratio": 1},
    ],
  ),
  template(
    line_pattern=[
      {"account": "2645", "type": "vat", "side": "debit", "vat_rate": 0.25},
      {"account": "2614", "type": "vat", "side": "credit", "vat_rate": 0.25},
      {"account": "4535", "type": "business", "side": "debit", "ratio": 1},
    ]
  ),
  template(line_pattern=[{"account": "5410", "type": "business", "side": "debit", "ratio": 0.5}, {"account": "3001", "type": "business", "side": "credit", "ratio": 0.5}]),
  template(line_pattern=[{"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25}]),
]


def counterparty_cases() -> list[list[object]]:
  cases: list[list[object]] = []
  for tmpl, t, reg in itertools.product(TEMPLATES, TRANSACTIONS, REGISTRATIONS):
    cases.append([tmpl, "exact_alias", 0.85, t, "enskild_firma", reg])
  for confidence in [0, 0.3, 0.68, 0.7000000000000001, 1]:
    cases.append([TEMPLATES[0], "fuzzy", confidence, TRANSACTIONS[0], "aktiebolag", UNDEFINED])
  return cases


def voucher(description: object, number: int, lines: list[dict[str, object]], day: str = "2024-06-15") -> dict[str, object]:
  """makeSIEVoucher: the parser's local-midnight Date (TZ=UTC in the recorder)."""
  return {"series": "A", "number": number, "date": {"$date": f"{day}T00:00:00.000Z"}, "description": description, "lines": lines}


def L(account: str, amount: float, dims: dict[str, str] | None = None) -> dict[str, object]:  # noqa: N802 - a line literal
  return {"account": account, "amount": amount, **({"dimensions": dims} if dims else {})}


def repeat(description: object, lines: list[dict[str, object]], n: int = 3, day: str = "2024-06-15") -> list[dict[str, object]]:
  return [voucher(description, i + 1, lines, day) for i in range(n)]


def populate_cases() -> list[list[object]]:
  simple = [L("1930", -1000), L("6212", 1000)]
  cases: list[list[object]] = [
    [[voucher("Telia Sverige AB", 1, [L("1930", -1000), L("6200", 800), L("2641", 200)]), voucher("TELIA SVERIGE", 2, [L("1930", -1000), L("6200", 800), L("2641", 200)])]],
    [repeat("Telia", simple, 3) + [voucher("Telia", 4, [L("1930", -1000), L("6230", 1000)])]],
    [repeat("Telia", simple, 2) + [voucher("Telia", 3, [L("1930", -1000), L("6230", 1000)]), voucher("Telia", 4, [L("1930", -1000), L("6230", 1000)])]],
    [repeat("Telia", simple, 38) + [voucher("Telia", 39, [L("1930", -1000), L("6230", 1000)]), voucher("Telia", 40, [L("1930", -1000), L("6230", 1000)])]],
    [repeat("Telia", simple, 7) + [voucher("Telia", 8, [L("1930", -1000), L("6230", 1000)])]],
    [repeat("Lön", simple) + repeat("Moms", simple) + repeat("  Telia  ", simple) + repeat("AB", simple) + repeat("", simple)],
    [repeat("Complex", [L("1930", -6000)] + [L(a, 1000) for a in ("6200", "6210", "6220", "6230", "6240", "6250")])],
    [repeat("Kund AB", [L("1510", 10000), L("3001", -10000)])],
    [repeat("Kund AB", [L("1930", 12500), L("3001", -10000), L("2611", -2500)])],
    [repeat("Företaget AB", [L("2890", -1000), L("6200", 1000)])],
    [repeat("Leverantören", [L("2440", 1250), L("1930", -1250)])],
    [repeat("Projektbygget AB", [L("1930", -1100), L("6212", 600, {"1": "KS01"}), L("5410", 500, {"6": "P001"})])],
    [
      [
        voucher("Projektbygget AB", v, [L("1930", -1100), L("6212", 600, {"1": "KS02" if v == 2 else "KS01"}), L("5410", 500, None if v == 2 else {"6": "P001"})])
        for v in (1, 2, 3)
      ]
    ],
    [repeat("Restaurang AB", [L("1930", -1120), L("6072", 1000), L("2641", 120)])],
    [repeat("Utlandet Ltd", [L("1930", -1190), L("6100", 1000), L("2641", 190)])],
    [repeat("Import Goods Ltd", [L("1930", -1000), L("4545", 1000), L("2645", 250), L("2615", -250)])],
    [repeat("Google Cloud EMEA", [L("1930", -1000), L("4535", 1000), L("2645", 250), L("2614", -250)])],
    [repeat("Blandat RC", [L("1930", -1000), L("4535", 1000), L("2645", 250), L("2614", -250)], 2) + [voucher("Blandat RC", 3, [L("1930", -1000), L("4535", 1000)])]],
    [repeat("Tre kostnader", [L("1930", -1000), L("6110", 333.33), L("6212", 333.33), L("6991", 333.34)])],
    [
      [
        voucher("Varierad split", 1, [L("1930", -1000), L("6110", 600), L("6212", 400)]),
        voucher("Varierad split", 2, [L("1930", -1000), L("6110", 700), L("6212", 300)]),
        voucher("Varierad split", 3, [L("1930", -900), L("6110", 333.33), L("6212", 566.67)]),
      ]
    ],
    [repeat("Udda öre", [L("1930", -100.03), L("6110", 50.01), L("6212", 50.02)])],
    [repeat("Skatt och avgift", [L("1930", -1250), L("6200", 900), L("2710", 100), L("2641", 250)])],
    [repeat("Två moms", [L("1930", -1370), L("6200", 1000), L("2641", 250), L("2621", 120)])],
    [repeat("Öresavrundning", [L("1930", -1250), L("6200", 999.6), L("2641", 250), L("3740", 0.4)])],
    [repeat("Noll", [L("1930", 0), L("6200", 0)])],
    [repeat("Bara moms", [L("1930", -250), L("2641", 250)])],
  ]
  for vat in (264.9, 265, 265.1, 235, 234.9, 135, 135.1, 105, 104.9, 75, 75.1, 45, 44.9, 46):
    cases.append([repeat(f"Snap {vat}", [L("1930", -(1000 + vat)), L("6100", 1000), L("2641", vat)])])
  # Recency: the cutoff is setMonth(getMonth() - n) with its rollover past a short month's end.
  cases += [
    [[voucher("Gammal", n, simple, "2021-01-01") for n in (1, 2, 3)] + [voucher("Ny", 4, simple, "2024-06-15")]],
    [[voucher("Kant", 1, simple, "2024-05-30"), voucher("Kant", 2, simple, "2024-05-31"), voucher("Max", 3, simple, "2026-05-31")]],
    [[voucher("Skott", 1, simple, "2022-02-28"), voucher("Skott", 2, simple, "2022-03-01"), voucher("Max", 3, simple, "2024-02-29")]],
    [[voucher("Kort", 1, simple, "2026-03-02"), voucher("Kort", 2, simple, "2026-03-03"), voucher("Max", 3, simple, "2026-03-31")], 1],
    [[voucher("Ingen", 1, simple, "2026-03-31"), voucher("Ingen", 2, simple, "2026-03-31")], 0],
    [[voucher("Senast", 1, simple, "2025-01-10"), voucher("Senast", 2, simple, "2026-02-20"), voucher("Senast", 3, simple, "2025-11-01")]],
  ]
  return cases


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    names = [[s] for s in CHARSET_CORPUS]
    for export, stem in [
      ("hasLostByte", "has_lost_byte"),
      ("hasMojibakeSignature", "has_mojibake_signature"),
      ("hasCp1252Artifact", "has_cp1252_artifact"),
      ("isClean", "is_clean"),
      ("deaccent", "deaccent"),
      ("reverseMojibake", "reverse_mojibake"),
      ("reverseCp437Mojibake", "reverse_cp437_mojibake"),
    ]:
      record(CHARSET, export, names, OUT / f"charset_repair_{stem}.expected.json.gz", t)
    resolve = [[s, c] for s in CHARSET_CORPUS for c in CANDIDATE_SETS]
    resolve += [[s, c] for s in LOST_BYTE_EXTRA for c in LOST_BYTE_CANDIDATES]
    record(CHARSET, "resolveCorrectName", resolve, OUT / "charset_repair_resolve_correct_name.expected.json.gz", t)

    descriptors = [[s] for s in DESCRIPTORS]
    record(COUNTERPARTY, "normalizeCounterpartyName", descriptors, OUT / "counterparty_normalize_name.expected.json.gz", t)
    record(COUNTERPARTY, "namesCounterparty", descriptors, OUT / "counterparty_names_counterparty.expected.json.gz", t)
    record(COUNTERPARTY, "counterpartyTokenSet", descriptors, OUT / "counterparty_token_set.expected.json.gz", t)
    record(COUNTERPARTY, "stripTrailingNoiseTokens", descriptors, OUT / "counterparty_strip_trailing_noise.expected.json.gz", t)
    formats = [[s] for s in ["telia sverige ab", "", " ", "ab", "hb kb ek ef uf", "a  b", "éclair", "😀 smile", "ßtraße", "ica maxi", "x"]]
    record(COUNTERPARTY, "formatCounterpartyName", formats, OUT / "counterparty_format_name.expected.json.gz", t)
    record(COUNTERPARTY, "calculateConfidence", [[n] for n in CONFIDENCE], OUT / "counterparty_calculate_confidence.expected.json.gz", t)
    record(COUNTERPARTY, "resolveSource", [[a, b] for a in SOURCES for b in SOURCES], OUT / "counterparty_resolve_source.expected.json.gz", t)
    record(COUNTERPARTY, "legacyTemplateDirection", [[a, b] for a in ACCOUNTS for b in ACCOUNTS], OUT / "counterparty_legacy_direction.expected.json.gz", t)
    record(COUNTERPARTY, "patternDirection", [[p] for p in PATTERNS], OUT / "counterparty_pattern_direction.expected.json.gz", t)
    record(ORACLE, "counterpartyMapping", counterparty_cases(), OUT / "counterparty_mapping.expected.json.gz", t)
    record(ORACLE, "populateCapture", populate_cases(), OUT / "counterparty_populate.expected.json.gz", t)

    record(ORACLE, "categoryMapping", category_cases(), OUT / "category_mapping_build.expected.json.gz", t)
    defaults = [[c, f] for c in CATEGORIES for f in FORMS]
    record(CATEGORY, "getDefaultAccountForCategory", defaults, OUT / "category_mapping_default_account.expected.json.gz", t)
    record(CATEGORY, "getExpenseAccountForCategory", [[c] for c in CATEGORIES], OUT / "category_mapping_expense_account.expected.json.gz", t)
    record(
      CATEGORY,
      "getDefaultVatTreatmentForCategory",
      [[c, r] for c in CATEGORIES for r in REGISTRATIONS],
      OUT / "category_mapping_default_vat_treatment.expected.json.gz",
      t,
    )


if __name__ == "__main__":
  sys.exit(main())
