"""Records the report generators and their pure parts (reports.api.01) against Node (reports_oracle.ts):

  docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_api01.py       # writes tests/parity/reports/*.expected.json.gz

| Fixture (under reports/)          | TS (parity:reports_oracle.ts) | Python (api.reports)                                    |
| --------------------------------- | ----------------------------- | ------------------------------------------------------- |
| company_reports                   | companyReports                | the generators, on the same company in the database     |
| cash_flow                         | cashFlow                      | kassaflodesanalys                                       |
| date_range, ledger_as_of          | dateRange, ledgerAsOf         | date_range, ledger_as_of                                |
| outstanding                       | outstanding                   | reskontra_payments                                      |
| ledger_rows                       | arrangeRows                   | general_ledger_rows                                     |
| class_8                           | class8                        | class_8_groups                                          |
| kpi_figures, suppliers_and_days   | kpiFigures, suppliersAndDays  | kpi, over income_statement                              |
| dimension_pnl_measure             | pnlMeasure                    | dimension_pnl.dimension_pnl_measure                     |
| salary_journal                    | salaryJournal                 | salary_journal                                          |
| workbook, filenames               | workbook, filenames           | xlsx_export                                             |
| workbook_csv                      | workbookCsv                   | xlsx_export, bookType csv                               |
| vat_figures                       | vatFigures                    | vat_revenue_accounts, vat_declaration                   |
| period_dates                      | periodDates                   | vat_declaration.resolve_period_dates                    |
| ps_csv                            | psCsv                         | periodisk_sammanstallning_csv                           |
| cp437                             | cp437                         | sie_export.encode_sie_to_cp437                          |

It also writes tests/reports/k2_br_sections.expected.json (k2BrSections), the runs k2_br_section_for_account is pinned by.

Every case comes from a seeded generator, so a re-record against the same Accounted commit reproduces the files.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
TESTS = HERE.parents[3] / "services/api/src/api/tests"
OUT = TESTS / "parity/reports"
UNDEFINED = {"$undefined": True}
rng = random.Random(20261225)

RESULT_ACCOUNTS = """
  3001 3002 3003 3045 3308 3740 3960 3971 3973 4010 4535 5010 6110 6351 6996 7010 7533 7710 7720 7730 7810 7820 7832 7970 7960
  8010 8016 8022 8030 8070 8110 8210 8220 8230 8240 8255 8270 8310 8320 8330 8350 8370 8410 8412 8422 8430 8450 8480 8490 8710
  8811 8820 8830 8850 8910 8920 8940 8990 8999
""".split()
BALANCE_ACCOUNTS = """
  1010 1019 1080 1110 1119 1180 1210 1219 1220 1229 1280 1310 1318 1350 1370 1389 1410 1510 1630 1640 1660 1690 1710 1740 1760
  1810 1880 1910 1930 1940 1950 1960 1974 2010 2081 2087 2091 2093 2097 2098 2099 2110 2150 2210 2240 2330 2350 2390 2410 2440
  2480 2510 2512 2513 2514 2518 2519 2611 2641 2650 2710 2731 2840 2860 2893 2898 2960 2990 9010
""".split()


def money(low: int = 1, high: int = 9_000_000) -> float:
  return rng.randint(low, high) / 100


def cash_flow_case(number: int) -> list[Any]:
  """A räkenskapsår with an opening balance, vouchers of 2-5 lines, stornos and perhaps a resultatavslut."""
  year = rng.choice([2024, 2025, 2026, 2027])
  period = {
    "id": f"f0000000-0000-4000-8000-{number:012d}",
    "period_start": f"{year}-01-01",
    "period_end": f"{year}-12-31",
    "opening_balance_entry_id": "ib",
    "previous_period_id": None,
  }
  quiet = [a for a in RESULT_ACCOUNTS if a not in ("8990", "8999")] + BALANCE_ACCOUNTS
  # Fewer accounts give vouchers that move likvida medel against exchange differences alone.
  pool = rng.sample(quiet, rng.choice([4, 8, 16])) + ["1930", rng.choice(["1940", "3960", "7960", "8330", "2350"])]
  if number % 4 == 0:
    # Generic tax debt beside other taxes: transferred, settled together, or refused.
    pool = ["2510", *rng.sample(["2512", "2513", "2514", "7533", "8910", "1630", "8980"], 3), *rng.sample(["1930", "2513"], 1)]

  def lines(accounts: list[str]) -> list[dict[str, Any]]:
    cents = [rng.randint(-5_000_000, 5_000_000) for _ in accounts[1:]]
    cents.append(-sum(cents))
    return [{"account_number": a, "debit": max(c, 0) / 100, "credit": max(-c, 0) / 100} for a, c in zip(accounts, cents, strict=True) if c]

  def entry(id_: str, day: str, source: str, rows: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
      "id": id_, "entry_date": day, "voucher_number": len(entries) + 1, "description": id_, "source_type": source,
      "status": "posted", "fiscal_period_id": period["id"], "reverses_id": None, "lines": rows, **extra,
    }  # fmt: skip

  entries: list[dict[str, Any]] = []
  entries.append(entry("ib", period["period_start"], "opening_balance", lines(rng.sample([a for a in BALANCE_ACCOUNTS if a != "9010"], 6))))
  for n in range(rng.randint(1, 14)):
    made = entry(f"e{n}", f"{year}-{rng.randint(1, 11):02d}-15", "manual", lines(rng.sample(pool, rng.choice([2, 2, 2, 3, min(5, len(pool))]))))
    entries.append(made)
    if rng.random() < 0.15:
      made["status"] = "reversed"
      swapped = [{**line, "debit": line["credit"], "credit": line["debit"]} for line in made["lines"]]
      entries.append(entry(f"s{n}", f"{year}-12-01", "storno", swapped, reverses_id=made["id"]))
  if rng.random() < 0.3:
    entries.append(entry("close", period["period_end"], "year_end", lines([rng.choice(["8999", "3001"]), "2099"])))
  return [period, entries, rng.choice([[], [], ["1880"], ["18", "1689"]])]


def trial_rows(count: int) -> list[dict[str, Any]]:
  rows = []
  for account in sorted(rng.sample(sorted({*RESULT_ACCOUNTS, *BALANCE_ACCOUNTS, "2612", "2645", "1650", "2614"}), count)):
    sums = {f"{when}_{side}": rng.choice([0, 0, money()]) for when in ("opening", "period", "closing") for side in ("debit", "credit")}
    rows.append({"account_number": account, "account_name": f"Konto {account}", "account_class": int(account[0]), **sums})
  return rows


def pnl_report(columns: int, *, budget: bool) -> dict[str, Any]:
  def many() -> list[float]:
    return [rng.choice([0, money(), -money()]) for _ in range(columns)]

  def one() -> float:
    return rng.choice([0, money(), -money()])

  def rows() -> list[dict[str, Any]]:
    found = []
    for account in rng.sample(RESULT_ACCOUNTS, 3):
      row: dict[str, Any] = {"account_number": account, "account_name": account, "values": many(), "total": one()}
      if budget and rng.random() < 0.8:
        row |= {"budget_values": many()[: rng.choice([columns, columns - 1])], "budget_total": one()}
      found.append(row)
    return found

  report: dict[str, Any] = {
    "dimension": {"sie_dim_no": "6", "name": "Projekt"},
    "columns": [{"code": f"P{n}", "name": None} for n in range(columns)],
    "groups": [
      {"class": k, "class_label": f"Klass {k}", "rows": rows(), "subtotals": many(), "subtotal_total": one()}
      | ({"budget_subtotals": many(), "budget_subtotal_total": one()} if budget else {})
      for k in (3, 5)
    ],
    "net_per_column": many(),
    "net_total": one(),
    "period": {"start": "2026-01-01", "end": "2026-12-31"},
  }
  if budget:
    report |= {"budget": {"id": "b", "applied": rng.random() < 0.85}, "budget_net_per_column": many(), "budget_net_total": one()}
  return report


def salary_case() -> list[dict[str, Any]]:
  out = []
  for n in range(rng.randint(0, 7)):
    employee = {
      "id": f"m{n % 4}", "first_name": "Åsa", "last_name": f"Öberg {n}", "personnummer_last4": rng.choice(["1234", None]),
      "employment_type": rng.choice(["employee", "employee", "company_owner", "board_member"]),
      "personnel_category": rng.choice(["arbetare", "tjansteman", None]), "f_skatt_status": "a_skatt",
    }  # fmt: skip
    sre = {
      key: rng.choice([0, money(), money()])
      for key in ("gross_salary", "tax_withheld", "net_salary", "avgifter_amount", "avgifter_basis", "vacation_accrual", "vacation_accrual_avgifter")
    }
    sre |= {
      "employee_id": f"m{n % 4}", "employee": employee if rng.random() < 0.9 else None, "avgifter_rate": rng.choice([0.3142, 0.1021, 0]),
      "tax_withheld_override": rng.choice([None, None, money()]), "avgifter_amount_override": rng.choice([None, None, money()]),
      "sick_days": rng.randint(0, 5), "vab_days": rng.choice([0, 0.5]), "parental_days": 0, "vacation_days_taken": rng.randint(0, 9),
      "personnel_category": rng.choice(["arbetare", "tjansteman", None]),
    }  # fmt: skip
    status = rng.choice(["booked", "corrected", "review"])
    out.append({"sre": sre, "run": {"period_year": 2026, "period_month": rng.randint(1, 12), "payment_date": "2026-05-25", "status": status}})
  return out


def workbook_case() -> list[Any]:
  formats = ["text", "currency", "decimal", "date", "integer", "percent", UNDEFINED]
  columns = [{"header": f"Kolumn {n}"[: rng.randint(3, 8)], "format": f} for n, f in enumerate(rng.sample(formats, rng.randint(1, 7)))]

  def value(column_format: Any) -> Any:
    if rng.random() < 0.1:
      return None
    match column_format:
      case "text":
        return rng.choice(["Kund AB", "Åäö " * 20, "0123", "=1+1", "", "a\nb"])
      case "date":
        return {"$date": f"202{rng.randint(4, 7)}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}T00:00:00.000Z"}
      case "integer":
        return rng.choice([0, -1234, rng.randint(1, 10_000_000)])
      case "percent":
        return rng.choice([0.25, -0.125, 1.5])
      case _:
        return rng.choice([0, 0.1, -money(), money(), 1234567.891])

  rows = [[value(c["format"]) for c in columns] for _ in range(rng.randint(0, 5))]
  return [rng.choice(["Reskontra", "Ett bladnamn som är längre än trettioen tecken"]), columns, rows]


def vat_case() -> list[Any]:
  names = ["Försäljning 25 %", "Butik moms 12%", "Böcker 6 % moms", "Uthyrning", "Utgående moms", "Momsfri försäljning", "EU-varor", "Ingående moms 25%"]
  treatments = [
    *(None,) * 6, "standard_25", "reduced_12", "reduced_6", "exempt", "reverse_charge_domestic", "reverse_charge_eu_goods",
    "reverse_charge_eu_services", "reverse_charge_non_eu_services", "export_goods", "export_services", "vmb", "rental_voluntary",
    "oss", "triangulation_eu_goods", "own_use", "import_goods", "unknown",
  ]  # fmt: skip
  accounts = rng.sample(
    "3000 3001 3002 3004 3045 3100 3108 3305 3308 3540 3590 3740 3950 3960 3990 2611 2618 2621 2639 2641 2646 2648 4010 4535 4545".split(), 9
  )
  chart = [
    {
      "company_id": "c0000000-0000-4000-8000-000000000001", "account_number": account, "account_name": rng.choice(names),
      "account_class": int(account[0]), "default_vat_treatment": rng.choice(treatments),
      "default_vat_rate": rng.choice([None, None, None, 0.25, 0.12, 0.06, 0]),
      "vat_box": rng.choice([None, None, "10", "12", "31", "48", "60"]) if account.startswith("26") else None,
    }
    for account in accounts
  ]  # fmt: skip
  ledgered = {*rng.sample(accounts, 6), *rng.sample("2611 2614 2624 2641 2645 2647 3001 3308 3108 4531 4535 4545 4415 2650".split(), 6)}
  totals = {account: {"debit": rng.choice([0, money()]), "credit": rng.choice([0, money()])} for account in sorted(ledgered)}
  losses = []
  for _ in range(rng.randint(0, 5)):
    kind = rng.choice(["confirmed", "recovered", "annulled"])
    shares = [
      {"rate": rng.choice([25, 12, 6]), "base": rng.choice([0, money()]), "vat": money(), "account": rng.choice(["2611", "2612", "2616", "2623", None])}
      for _ in range(rng.randint(0, 3))
    ]
    reversed_kind = rng.choice(["confirmed", "recovered", None]) if kind == "annulled" else None
    losses.append({"kind": kind, "vat_by_rate": rng.choice([shares, shares, None]), "net_amount": money(), "reversed_kind": reversed_kind})
  return [chart, totals, losses]


def ps_csv_case() -> list[Any]:
  period_type = rng.choice(["monthly", "quarterly"])
  buckets = [0, 0, 1234, -50, 7_000_000]
  names = ("services", "goods", "triangulation")
  rows = [
    {"country": rng.choice(["DE", "EL"]), "vatNumber": rng.choice(["123456789", "12;3", "ÅÄ\u20141"]), **{b: rng.choice(buckets) for b in names}}
    for _ in range(rng.randint(0, 4))
  ]  # fmt: skip
  warnings = [{"level": rng.choice(["warning", "warning", "error"]), "code": "X", "message": "x"} for _ in range(rng.choice([0, 0, 1, 2]))]
  report = {
    "period": {"type": period_type, "year": rng.choice([2025, 2026, 2009]), "period": rng.choice([1, 2, 3, 4, 5, 12, 13, 0])},
    "rows": rows,
    "warnings": warnings,
  }
  filer = {
    "organizationNumber": rng.choice(["556677-8899", "5566778899", "", "abc"]) if rng.random() < 0.3 else "556677-8899",
    "contactName": rng.choice(["Åsa; Öberg", "Eva\r\nLi", " "]) if rng.random() < 0.5 else "Eva Li",
    "contactPhone": "+46 70 123", "contactEmail": rng.choice(["a@b.se", "a@b.se", ""]),
  }  # fmt: skip
  return [report, filer]


def outstanding_case() -> list[Any]:
  invoice = {"id": "i", "paid_at": rng.choice([None, "2026-05-01T10:00:00+00:00", "2026-07-01"])}
  amounts = [money(1, 5000) for _ in range(rng.randint(0, 4))]
  facts = [{"id": rng.choice(["i", "i", "j"]), "has_payment_rows": rng.random() < 0.7, "payment_amounts": rng.choice([amounts, None])}]
  return [invoice, money(), rng.choice([0, money()]), facts, rng.choice([[], ["i"]]), "2026-06-01"]


def cases() -> dict[str, tuple[str, list[list[Any]]]]:
  period = {"period_start": "2026-01-01", "period_end": "2026-12-31"}
  dates = ["", "2026-01-01", "2026-06-30", "2026-12-31", "2025-12-31", "2027-01-01", "2026-02-30", "2026-6-1", "2026-06-30T00:00", "x"]
  queries = ["", *(f"from_date={a}" for a in dates), *(f"to_date={a}" for a in dates), *(f"from_date={a}&to_date={b}" for a in dates for b in dates)]
  queries += ["from_date=2026-02-01&from_date=x", "to_date=x&to_date=2026-02-01", "from_date=2026-05-01%0A", "FROM_DATE=x"]
  now = {"$date": "2026-06-15T22:30:00.000Z"}  # Already the 16th in Stockholm.
  as_of = [
    None,
    UNDEFINED,
    "",
    "2026-06-15",
    "2026-06-16",
    "2026-06-17",
    "2026-02-29",
    "2024-02-29",
    "2026-6-1",
    " 2026-06-01",
    "idag",
    20260601,
    "1899-12-31",
    "0000-01-01",
  ]
  years = [("1", "2024-05-01", "2025-08-31"), ("2", "2025-09-01", "2026-08-31"), ("3", "2026-09-01", "2026-12-31")]
  periods = [
    {"company_id": "c0000000-0000-4000-8000-000000000001", "id": f"f0000000-0000-4000-8000-00000000000{n}", "period_start": a, "period_end": b}
    for n, a, b in years
  ]
  resolved: list[list[Any]] = [[[], "yearly", 2026, 1], [periods, "yearly", 2024, 1], [periods, "yearly", 2026, 1, "garbage"]]
  resolved += [[periods, "yearly", year, 1] for year in (2025, 2026)]
  resolved += [[periods, "yearly", 2026, 1, fp["id"]] for fp in periods]
  resolved += [[periods, "monthly", year, m] for year in (2024, 2026) for m in range(1, 13)] + [[periods, "quarterly", 2026, q] for q in range(1, 5)]
  measures = ("actual", "budget", "deviation")
  names = ["Älg & Co AB", "", "  Bolaget/Söder:1 AB ", "ÉCOLE Ærø", "a" * 90, "日本", "---", "A_B.C"]
  return {
    "company_reports": ("companyReports", [[]]),
    "cash_flow": ("cashFlow", [cash_flow_case(n) for n in range(400)]),
    "date_range": ("dateRange", [[query, period] for query in queries]),
    "ledger_as_of": ("ledgerAsOf", [[value, now] for value in as_of]),
    "outstanding": ("outstanding", [outstanding_case() for _ in range(200)]),
    "ledger_rows": ("arrangeRows", [ledger_rows_case(n) for n in range(600)]),
    "class_8": ("class8", [[[str(a) for a in range(8000, 9000)]], [["8910", "8410", "8811", "8999", "8310"]], [[]]]),
    "kpi_figures": ("kpiFigures", [[trial_rows(rng.randint(0, 40)), rng.sample(["1930", "1940", "2611", "2641", "2650"], 2)] for _ in range(200)]),
    "suppliers_and_days": ("suppliersAndDays", [[suppliers_case(), {"invoiceCount": rng.randint(0, 12), "totalDays": rng.randint(0, 900)}] for _ in range(60)]),
    "dimension_pnl_measure": ("pnlMeasure", [[pnl_report(rng.randint(1, 4), budget=n % 4 != 0), m] for n in range(20) for m in measures]),
    "salary_journal": ("salaryJournal", [[salary_case()] for _ in range(80)]),
    "workbook": ("workbook", [workbook_case() for _ in range(60)]),
    "workbook_csv": ("workbookCsv", [workbook_csv_case(n) for n in range(300)]),
    "filenames": ("filenames", [["resultatrapport", name, day] for name in names for day in ("2026-01-01_2026-12-31", "2026-06-30")]),
    "vat_figures": ("vatFigures", [vat_case() for _ in range(150)]),
    "period_dates": ("periodDates", resolved),
    "ps_csv": ("psCsv", [ps_csv_case() for _ in range(200)]),
    "cp437": ("cp437", [["".join(map(chr, range(0x20, 0x500))) + "₧ƒ⌐¬░▒▓│┤╡╢╖╕╣║╗╝╜╛┐∞φε∩≡±≥≤⌠⌡÷≈√ⁿ■€\U0001f600\r\n"]]),
  }  # fmt: skip


def ledger_rows_case(n: int) -> list[Any]:
  """An account in ledger order with ties on every column, a sort token (or none, or no sort) and a search."""
  draw = random.Random(f"ledger rows {n}")
  amounts = [0, 0, 8000, 12500, 45.5, 0.01, 1.005, 300, 99.99, 1930]
  texts = ["Hyra januari", "Kundbetalning 12500", "ÅTERBETALNING", "Insättning A71", "", "Straße 5%", "2026-02-01"]
  rows = [
    {
      "date": f"2026-{draw.randint(1, 4):02}-{draw.choice([1, 15, 28]):02}", "voucher_series": draw.choice(["A", "A", "B", "L"]),
      "voucher_number": draw.choice([1, 2, 7, 10, 71, 209]), "description": draw.choice(texts), "debit": draw.choice(amounts), "credit": draw.choice(amounts),
    }
    for _ in range(draw.randint(0, 14))
  ]  # fmt: skip
  rows.sort(key=lambda row: (row["date"], row["voucher_number"]))
  sides = [f"{column}_{way}" for column in ("date", "voucher", "debit", "credit") for way in ("asc", "desc")]
  searches = ["", "", "  ", "hyra", "HYRA ", "å", "a 71", "B-1", "A209", "12 500 kr", "45,50", "1930", "0", "2026-02", "2026-02-01", "2026-13", "1,01", "5%", "l7", "ss"]
  return [rows, draw.choice([*sides, None, "balance_asc"]), draw.choice(searches)]


def workbook_csv_case(n: int) -> list[Any]:
  """A register export's sheet: the values SheetJS formats, quotes and leaves blank."""
  draw = random.Random(f"workbook csv {n}")
  texts = ["Kund AB", "Räksmörgås, Söder", 'Citat "x"', "a\nb", "a\rb", "a\r\nb", "ID", "0123", "=1+1", "", " kant ", "1;2", "TRUE", "日本"]
  numbers = [0, 1, -1, 0.1, 0.005, -0.004, 1.005, 2.675, 999.995, 1234.5, -1234.56, 1234567.891, -0.5, 0.5, 2.5, 100000000]
  headers = ["ID", "Konto", "Belopp, kr", 'Ett "namn"', "Antal"]
  columns = [
    {"header": draw.choice(headers), "format": draw.choice(["text", "text", "currency", "decimal", "date", "integer", "percent"])}
    for _ in range(draw.randint(1, 5))
  ]

  def value(column_format: str) -> Any:
    if draw.random() < 0.15:
      return draw.choice([None, UNDEFINED])
    if column_format == "date":
      return {"$date": f"{draw.choice([1999, 2009, 2026])}-{draw.randint(1, 12):02d}-{draw.randint(1, 28):02d}T00:00:00.000Z"}
    if column_format == "text":
      return draw.choice([*texts, *texts, True, False, 42, 0.255])
    return draw.choice(numbers)

  return [columns, [[value(column["format"]) for column in columns] for _ in range(draw.randint(0, 6))]]


def suppliers_case() -> list[dict[str, Any]]:
  out = []
  for n in range(rng.randint(0, 14)):
    supplier = rng.randint(1, 9)
    named = {"id": f"s{supplier}", "name": f"Leverantör {supplier}"}
    out.append(
      {
        "id": n, "supplier_id": rng.choice([f"s{supplier}", f"s{supplier}", None]), "total": rng.choice([None, money(), money()]),
        "total_sek": rng.choice([None, None, money()]), "currency": rng.choice(["SEK", "SEK", "EUR", None]),
        "exchange_rate": rng.choice([None, 11.25]), "supplier": rng.choice([named, named, None]),
      }
    )  # fmt: skip
  return out


def record(tmp: Path, export: str, args: list[list[Any]], out: Path) -> None:
  inputs = tmp / f"{export}.json"
  inputs.write_text(json.dumps({"cases": [{"args": a} for a in args]}))
  command = ["node", str(HERE / "run.mjs"), "parity:reports_oracle.ts", export, str(inputs), "--out", str(out)]
  subprocess.run([*command, "--conditions", "react-server"], check=True)


def main() -> None:
  OUT.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    for name, (export, args) in cases().items():
      record(tmp, export, args, OUT / f"{name}.expected.json.gz")
    record(tmp, "k2BrSections", [[]], tmp / "k2.json")
    forms = json.loads((tmp / "k2.json").read_text())["cases"][0]["result"]
  body = ",\n".join(f'  "{form}": [\n' + ",\n".join(f"    {json.dumps(run)}" for run in runs) + "\n  ]" for form, runs in sorted(forms.items()))
  (TESTS / "reports/k2_br_sections.expected.json").write_text("{\n" + body + "\n}\n")


if __name__ == "__main__":
  main()
