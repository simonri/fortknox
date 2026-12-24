"""Record the parity fixtures of the VAT module (vat.api.01) and the printed country names it reads.

  docs/port/tools/parity/setup.sh          # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_vat.py

Writes services/api/src/api/tests/parity/vat/*.expected.json.gz and services/api/src/api/vat/printed_country_names.json.
Fixed inputs, so a re-record against the same Accounted commit and Node (its ICU supplies the names) reproduces the files.
"""

import itertools
import json
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
OUT = ROOT / "services/api/src/api/tests/parity/vat"
NAMES = ROOT / "services/api/src/api/vat/printed_country_names.json"
ORACLE = "parity:vat_oracle.ts"
TREATMENT = "src/lib/vat/account-vat-treatment.ts"
BOX = "src/lib/vat/account-vat-box.ts"
COUNTRY = "src/lib/vat/country-codes.ts"
FILING = "src/lib/vat/filing-record.ts"
BOXES = "src/lib/vat/moms-box-mapping.ts"
LINE_CHECKS = "src/lib/vat/supplier-invoice-line-checks.ts"
VAT_NUMBER = "src/lib/vat/vat-number.ts"
VIES = "src/lib/vat/vies-client.ts"
UNDEFINED = {"$undefined": True}
NAN = {"$num": "NaN"}

TREATMENTS = [
  "standard_25", "reduced_12", "reduced_6", "exempt", "reverse_charge_domestic", "reverse_charge_eu_goods",
  "reverse_charge_eu_services", "reverse_charge_non_eu_services", "export_goods", "export_services", "vmb",
  "rental_voluntary", "oss", "triangulation_eu_goods", "own_use", "import_goods",
]  # fmt: skip
CLASSES = [*range(10), NAN]

# Account labels: every pair of a head and a tail, so the rules' order and the word boundaries meet each other.
HEADS = [
  "Försäljning", "Försäljning varor", "Försäljn tjänst", "Inköp varor", "Inköp tjänster", "Inköp tjanster", "Egna uttag av varor",
  "Hyra lokal", "Uthyrning bostad frivillig", "Uthyrning maskiner", "Faktureringsavgift", "Motkonto varor", "Treparts försäljn varor",
  "Beskattningsunderlag vid import", "Import av varor", "Utgående moms", "Ingående moms", "Utgående moms varuförvärv", "UTGÅENDE MOMS import",
  "Övriga intäkter", "Kassa", "",
]  # fmt: skip
TAILS = [
  "", " 25%", " 12 %", " 6 procent moms", " 0,6 %", " 1.25%", " 12% / 25%", " 16%", " 0 %", " 1,0 %", " EU", " EG 25%", " EU-land momsfri",
  " EU-land, momspliktig", " utanför EU", " utanför  EG momsfri", " utanför Europa", " ej EU", " (ej EU) 12%", " icke-EG", " exkl. EU",
  " exkl. EU-moms", " exkl EU", " utom EU", " non-EU 6%", " Canon EU", " åeu", " exklusive EU", " omvänd skattskyldighet",
  " omvänd Sverige 25%", " omvänd inrikes", " momsfri", " utan moms 25%", " ej momspliktig 25%", " momsbefriad", " undantagen 12%", " VMB",
  " vinstmarginal 25%", " OSS (Spanien 21%)", " boss 25%", " unionsordningen", " One Stop Shop", " export", " export 25%",
  " unionsintern 25%", " EJ EU-LAND", " EU ej avdragsgill moms", " utland 12%", " tredjeland", " tredje land 6 %", " från utlandet",
  " trepart EU", " frivillig 6%", "\u00a025\u00a0%", " import 12 %", " tjänst utanför EU 25 %",
]  # fmt: skip
LABELS = [h + t for h in HEADS for t in TAILS]

COUNTRY_INPUTS: list[object] = [
  None, UNDEFINED, "", "   ", "SE", "se", " no ", "EL", "el", "UK", "SE.", "S", "SWE", "Sweden", "SVERIGE", "Deutschland", "Deutschland (Bayern)",
  "U.S.A.", "u.s.a", "USA...", "Hong  Kong", "hong\u00a0kong sar", "St. Kitts and Nevis", "ST KITTS & NEVIS", "Türkiye", "TÜRKIYE", "turkiye",
  "\u00d6sterrike", "O\u0308sterrike", "osterrike", "Curaçao", "curacao", "Atlantis", "Norway.", "AQ", "ZZ", "XI", "XK", "MC", "GR", "Monaco", "de\u0308",
  "\ufeffDE", "ｄｅ", "straße", "ß",
]  # fmt: skip
PARTIES = ["swedish_business", "eu_business", "non_eu_business", "individual", "other"]
VAT_NUMBERS: list[object] = [
  UNDEFINED, None, "", "DE811234567", " de 811 234 567", "ATU12345678", "EL123456789", "GR123456789", "SE556677889901", "811234567", "XI123456789",
  "FR12345678901", "CHE123456789", "GB123456789", "D.E-811", "D1", "Ö1234", "\u00a0fi 12",
]  # fmt: skip
CODES = ["SE", "DE", "GR", "MC", "XI", "GB", "NO", "CH", "de", "", "XK", "US", "FR"]

FISCAL_YEARS: list[list[dict[str, object]]] = [
  [],
  [{"start": "2025-01-01", "end": "2025-12-31"}],
  [{"start": "2024-07-01", "end": "2025-06-30"}, {"start": "2025-07-01", "end": "2026-06-30"}],
  [{"start": "2025-03-01", "end": "2026-08-31"}],
  [{"start": "2025-03-15", "end": "2025-12-31"}],
  [{"start": "2025-06-01", "end": "2025-12-31", "declaredFirst": True}],
  # An omläggning: two years end in 2026, and a gap before a later year.
  [{"start": "2025-09-01", "end": "2026-08-31"}, {"start": "2026-09-01", "end": "2026-12-31"}, {"start": "2028-01-01", "end": "2028-12-31"}],
  [{"start": "2027-05-01", "end": "2028-02-29"}, {"start": "2023-01-01", "end": "2023-12-31"}],
  [{"start": "2025-12-31", "end": "2025-01-01"}, {"start": "bad", "end": "2025-12-31"}],
]  # fmt: skip
FORMS = ["aktiebolag", "enskild_firma", "ideell_forening", "ekonomisk_forening", "handelsbolag", None, "okänd"]


# Every day of 14 months at noon, and the two instants around each Swedish midnight of the month and deadline days.
DAYS = [date(2025, 12, 1) + timedelta(days=n) for n in range(430)]
INSTANTS = [f"{d}T12:00:00Z" for d in DAYS] + [
  f"{d}T{at}:00Z" for d in DAYS if d.day in (1, 12, 13, 17, 18, 19) or d + timedelta(days=1) in DAYS and (d + timedelta(days=1)).day == 1 for at in ("21:59", "22:00", "22:59", "23:00")
]  # fmt: skip
RATES: list[object] = [
  None, UNDEFINED, NAN, {"$num": "Infinity"}, {"$num": "-Infinity"}, 0, 0.06, 0.12, 0.19, 0.2, 0.24995, 0.245, 0.255, 0.25, 0.124, 0.115, 0.055, 0.5, 1, 1.5,
  6, 12, 19, 20, 24.5, 25, 25.4, 99.9, 100, 100.5, 101, -0.25, -25, "25", " 12 ", "0.06", "", "6 %", "0x19", "1e1", "abc", True, False,
]  # fmt: skip
ORG_NUMBERS: list[object] = [
  None, UNDEFINED, "", "  ", "5561234567", "556123-4567", "16556123-4567", "198501010006", "19850101-0006", "850101-0006", "850101+0006", "1234567890",
  "18850101-0006", "17850101-0006", "55612345", "SE556123456701", "55 61 23 45 67", "\u00a0556123-4567", "５５６１２３４５６７",
]  # fmt: skip
RAW_VAT_NUMBERS = [
  "DE123456789", "SE123456789012", "GR123456789", "EL123456789", "DE 123 456 789", "de123456789", "US123456789", "DE", "D", "", "   ", "FRXX999999999", "SE556123456701",
  "SE19900101123401", "se556123456701", "SE 556123 4567 01", "se 556123-4567 01", "SE556123456701\n", "XI123456789", "GB123456789", "AT U12345678", "\ufeffDE\u00a0123456789",
  "DE-123456789", "ß12", "EL", "GR1",
]  # fmt: skip


def ts_calendar(form: object, month: object, years: list[dict[str, object]]) -> dict[str, object]:
  return {"entity_type": form, "fiscal_year_start_month": month, "fiscal_years": years}


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
  subprocess.run(["node", str(HERE / "run.mjs"), module, export, str(inputs), "--out", str(out)], check=True)


def ask(export: str, tmp: Path) -> object:
  out = tmp / f"{export}.json"
  record(ORACLE, export, [[]], out, tmp)
  return json.loads(out.read_text())["cases"][0]["result"]


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)

    names = ask("printedNames", tmp)
    NAMES.write_text(json.dumps(names, ensure_ascii=False, indent=2, sort_keys=True) + "\n")

    def save(name: str, module: str, export: str, cases: list[list[object]]) -> None:
      record(module, export, cases, OUT / f"{name}.expected.json.gz", tmp)

    printed = [[n] for n in ask("printedNameInputs", tmp)]  # type: ignore[attr-defined]
    countries = [[c] for c in COUNTRY_INPUTS]
    save("country_code_of_printed_name", COUNTRY, "countryCodeOfPrintedName", [*printed, *countries])
    save("normalize_country_code", COUNTRY, "normalizeCountryCode", countries)
    save("is_assigned_country_code", COUNTRY, "isAssignedCountryCode", [[a + b] for a, b in itertools.product("ABCDEFGHIJKLMNOPQRSTUVWXYZ", repeat=2)])
    save("get_country_name", COUNTRY, "getCountryName", [[c, locale] for c in COUNTRY_INPUTS for locale in ("sv", "en")])
    save("country_permits_reverse_charge", COUNTRY, "countryPermitsReverseCharge", countries)
    save("vat_number_country_prefix", COUNTRY, "vatNumberCountryPrefix", [[v] for v in VAT_NUMBERS])
    save("default_country_for_party", COUNTRY, "defaultCountryForParty", [[p, v] for p in PARTIES for v in VAT_NUMBERS])
    save(
      "check_country_consistency",
      COUNTRY,
      "checkCountryConsistency",
      [[{"partyType": p, "country": c, "vatNumber": v}] for p in PARTIES for c in [*CODES, None, "Sverige", "Atlantis"] for v in VAT_NUMBERS],
    )
    for name, export in [
      ("vat_prefix_for_country", "vatPrefixForCountry"),
      ("is_eu_trade_vat_prefix", "isEuTradeVatPrefix"),
      ("is_eu_vat_area_country", "isEuVatAreaCountry"),
      ("is_eu_goods_destination", "isEuGoodsDestination"),
    ]:
      save(name, COUNTRY, export, [[c] for c in [*CODES, "EL", "FI"]])
    save("constants", ORACLE, "constants", [[]])
    save("is_other_eu_country", "src/lib/vat/eu-countries.ts", "isOtherEuCountry", [[c] for c in [*CODES, "se", "el", "fi"]])

    accounts: list[object] = [UNDEFINED, "4400", "4410", "4415", "4420", "4421", "4425", "4426", "4427", "4428", "44250"]
    save("resolve_vat_treatment_ruta", TREATMENT, "resolveVatTreatmentRuta", [[t, c, a] for t in TREATMENTS for c in CLASSES for a in accounts])
    pairs = [[t, c] for t in TREATMENTS for c in CLASSES]
    save("is_vat_treatment_allowed", TREATMENT, "isVatTreatmentAllowedForAccountClass", pairs)
    save("default_rate_for_vat_treatment", TREATMENT, "defaultRateForVatTreatment", pairs)
    save("vat_treatments_for_account_class", TREATMENT, "vatTreatmentsForAccountClass", [[c] for c in [*CLASSES, None]])
    save("suggest_vat_treatment", TREATMENT, "suggestVatTreatment", [[a, name] for a in ("3041", "4056", "6541", "2611", "A1", "") for name in LABELS])
    save("vat_rate_from_label", TREATMENT, "vatRateFromLabel", [[name] for name in LABELS])
    save("not_domestic_sale", ORACLE, "notDomesticSale", [[name] for name in [*LABELS, *(name.upper() for name in LABELS)]])

    vat_accounts = [str(n) for n in range(2600, 2700)] + ["1650", "4545", "26150", "261", "２６１０", ""]
    save("is_vat_box_account", BOX, "isVatBoxAccount", [[a] for a in vat_accounts])
    save("bas_vat_box", BOX, "basVatBox", [[a] for a in vat_accounts])
    save("suggest_vat_box_from_name", BOX, "suggestVatBoxFromName", [[name] for name in LABELS])
    save("vat_box_deviation_from_name", BOX, "vatBoxDeviationFromName", [[a, name] for a in ("2611", "2615", "2617", "2641", "2650", "4545") for name in LABELS])
    boxes = [[b] for b in ("10", "11", "12", "30", "31", "32", "60", "61", "62", "48")]
    save("vat_box_label", BOX, "vatBoxLabel", boxes)
    save("vat_box_ruta_mapping", BOX, "vatBoxRutaMapping", boxes)

    save("moms_boxes", ORACLE, "momsBoxes", [[]])
    chart = [str(n) for n in range(2600, 2700)] + [a for a, _ in ask("momsBoxes", tmp)["VAT_ACCOUNT_TABLE"]] + ["1930", "2611\n", "261", "26100", "２６１１", "4518", ""]  # type: ignore[index]
    save("booking_vat_role", BOXES, "bookingVatRole", [[a] for a in chart])
    save("is_declaration_vat_account", BOXES, "isDeclarationVatAccount", [[a] for a in chart])
    kinds = ["eu_goods", "eu_services", "non_eu_services", "domestic_goods", "domestic_services", "import"]
    save("vat_basis_account", BOXES, "vatBasisAccount", [[k, r] for k in kinds for r in (0.25, 0.12, 0.06, 0, 0.2, 25)])
    save("normalize_vat_rate_to_fraction", LINE_CHECKS, "normalizeVatRateToFraction", [[r] for r in RATES])
    save("normalize_vat_rate_to_decimal", LINE_CHECKS, "normalizeVatRateToDecimal", [[r] for r in RATES])
    save("derive_swedish_vat_number", VAT_NUMBER, "deriveSwedishVatNumber", [[o] for o in ORG_NUMBERS])
    save("vat_registered_without_org_number", VAT_NUMBER, "vatRegisteredWithoutOrgNumber", [[r, o] for r in (None, True, False) for o in ORG_NUMBERS])
    save("normalize_vat_number", VAT_NUMBER, "normalizeVatNumber", [[v] for v in RAW_VAT_NUMBERS])
    save("is_valid_swedish_vat_number", VAT_NUMBER, "isValidSwedishVatNumber", [[v] for v in RAW_VAT_NUMBERS])
    save("parse_vat_number", VIES, "parseVatNumber", [[v] for v in RAW_VAT_NUMBERS])

    end_months: list[object] = [UNDEFINED, 1, 4, 6, 8, 12]
    save("last_ended_calendar_period", ORACLE, "lastEnded", [[t, at] for t in ("monthly", "quarterly") for at in INSTANTS])
    dated: list[tuple[str, bool, object]] = [("monthly", big, UNDEFINED) for big in (False, True)]
    dated += [("quarterly", False, UNDEFINED), *(("yearly", False, m) for m in end_months)]
    save("most_recent_ended_vat_period", ORACLE, "endedPeriod", [[t, at, big, m] for t, big, m in dated for at in INSTANTS])
    save("current_vat_period", ORACLE, "currentPeriod", [[t, at, m] for t, big, m in dated if not big for at in INSTANTS])
    filings: list[object] = [None, [], ["*"], ["quarterly:2026:1", "quarterly:2026:2"], ["monthly:2026:3", "monthly:2026:4", "monthly:2026:5"], ["yearly:2025:1", "yearly:2026:1"]]
    noons = [at for at in INSTANTS if at.endswith("T12:00:00Z")][::7]
    save("initial_vat_period_selection", ORACLE, "initialSelection", [[t, at, big, m, f] for t, big, m in [*dated, (None, False, UNDEFINED)] for f in filings for at in noons])

    periods = [("monthly", p) for p in range(1, 13)] + [("quarterly", p) for p in range(1, 5)] + [("yearly", 1)]
    placed: list[list[object]] = [[t, y, p, m] for t, p in periods for y in (2024, 2026) for m in (range(1, 13) if t == "yearly" else (6, 12))]
    save("vat_filing_tax_period", FILING, "vatFilingTaxPeriod", placed)
    save("vat_filing_period_range", FILING, "vatFilingPeriodRange", placed)
    tax_periods: list[object] = [
      None, UNDEFINED, "", "2026", "2026-01", "2026-12", "2026-13", "2026-00", "2026-1", "2026-Q1", "2026-Q4", "2026-Q5", "2025/2026", "2024/2026", "2026\n", "２０２６", "x2026",
    ]  # fmt: skip
    save("vat_filing_period_from_tax_period", FILING, "vatFilingPeriodFromTaxPeriod", [[t] for t in tax_periods])
    notes: list[object] = [
      None, UNDEFINED, "", "Egen", "Skatteverkets referens: ", "Skatteverkets referens: KV-1", "Egen\nSkatteverkets referens:  KV-2 \nMer",
      "Skatteverkets referens: \nSkatteverkets referens: KV-3", " Skatteverkets referens: KV-4", "\n\nEgen \n",
    ]  # fmt: skip
    save("parse_vat_filing_reference", FILING, "parseVatFilingReference", [[n] for n in notes])
    save("with_vat_filing_reference", FILING, "withVatFilingReference", [[n, r] for n in notes for r in (UNDEFINED, None, "", "  ", "KV-9", " KV 9 ")])

    calendars = [ts_calendar(f, m, y) for f in FORMS for m in (None, 1, 5, 7, 12, 13, 0) for y in FISCAL_YEARS]
    save("deadline_config_end_month_in", ORACLE, "endMonthOf", [[y, c] for y in (2022, 2024, 2025, 2026, 2027, 2028) for c in calendars])
    save("deadline_config_years_ending_in", ORACLE, "endingIn", [[ys, c] for ys in ([2026], [2025, 2026], [2024, 2029]) for c in calendars])
    save("deadline_config_end_key", ORACLE, "endKey", [[2026, m] for m in (1, 6, 12)])
    profiles: list[object] = [
      {"entity_type": f, "fiscal_year_start_month": m, "vat_taxable_base_over_40m": big, "vat_has_eu_trade": eu, "vat_filing_method": how}
      for f in FORMS
      for m in (None, *range(1, 13))
      for big in (False, True)
      for eu in (None, False, True)
      for how in (None, "electronic", "paper")
    ]
    short = [("monthly", p) for p in range(14)] + [("quarterly", p) for p in range(6)]
    plain = [{"vat_taxable_base_over_40m": big} for big in (False, True)]
    deadlines = [[t, 2026, p, s] for t, p in short for s in plain] + [["yearly", 2026, 1, s] for s in profiles] + [["yearly", 2026, 2, profiles[-1]]]
    save("deadline_config_vat_deadline", ORACLE, "vatDeadline", deadlines)
    save("linked_report_period", ORACLE, "linkedPeriod", [[p] for p in ("2026-Q2", "2026-07", "2025/2026", "2026", "", "20267", "abcd")])
    save("helarsmoms_has_eu_trade", ORACLE, "euTradeRule", [[s, b] for s in (None, UNDEFINED, False, True) for b in (False, True)])


if __name__ == "__main__":
  main()
