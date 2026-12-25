"""Records the momsdeklaration's filed amounts and files, the systemdokumentation and the booked semesterskuld
(reports.api.02) against Node (reports_api02_oracle.ts):

  docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_api02.py       # writes tests/parity/reports/{vat_filing,systemdokumentation,vacation_spec,archive_readmes,archive_csv}.expected.json.gz

Every case comes from a seeded generator, so a re-record against the same Accounted commit reproduces the file.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"
rng = random.Random(20261225)

RUTOR = [f"ruta{n:02d}" for n in (5, 6, 7, 8, 10, 11, 12, *range(20, 25), 30, 31, 32, *range(35, 43), 48, 49, 50, 60, 61, 62)]
ORG_NUMBERS = ["556000-0175", "5560000175", "165560000175", "198001011234", "800101-1234", "12345", "", "5560000176", "835560000175"]
PERIOD_ENDS = ["2026-01-31", "2025-06-30", "2026-12-31", "2025-3", "2025-13-31", "20260331"]


def amount() -> float:
  return rng.choice([0, 0, 0, rng.randint(-99, 99) / 100, rng.randint(-5_000_000, 90_000_000) / 100, float(rng.randint(-900, 90_000))])


def vat_filing_case(number: int) -> list[Any]:
  # The ruta 49 of the declaration itself is never read: every case carries one that would show.
  rutor = {**{ruta: amount() for ruta in RUTOR}, "ruta49": 987654.32}
  options = {"orgNumber": rng.choice(ORG_NUMBERS[: 3 if number % 2 else None]), "periodEnd": rng.choice(PERIOD_ENDS[: 3 if number % 2 else None])}
  return [rutor, options]


def flag() -> bool:
  return rng.random() < 0.5


SOURCES = ["invoice_created", "salary_payment", "system", "tax_account", "customer_loss", "manual", "accrual"]
CONNECTIONS = ["bank", "skatteverket", "peppol", "stripe", "shopify", "woocommerce", "zettle", "whatsapp", "email_inbox", "cloud_backup"]


def systemdokumentation_case(number: int) -> list[Any]:
  settings = {
    "entity_type": rng.choice(["aktiebolag", "enskild_firma", "ideell_forening", None]),
    "accounting_method": rng.choice(["accrual", "cash", None]),
    "moms_period": rng.choice(["monthly", "quarterly", "yearly", None]),
    "vat_registered": rng.choice([True, False, None]),
    "pays_salaries": rng.choice([True, False, None]),
    "fiscal_year_start_month": rng.choice([1, 7, None]),
    "bookkeeping_locked_through": rng.choice(["2026-03-31", None]),
    "auto_lock_period_days": rng.choice([0, 45, None]),
    "default_voucher_series_per_source_type": rng.choice([None, {source: rng.choice(["B", "K", "Q", "AB", ""]) for source in rng.sample(SOURCES, 3)}]),
    "voucher_series_labels": rng.choice([None, {}, {"K": " Löner ", "Q": "Egen", "A": " "}]),
    "ore_rounding": rng.choice([True, False, None]),
    "dimensions_enabled": rng.choice([True, False, None]),
    "salary_vacation_liability_method": rng.choice([None, "accrual", "remeasure"]),
    "salary_calculation_policy": rng.choice([None, {}, {"vacation_day_value": "percent_4_6"}, {"vacation_day_value": "daily_divisor"}]),
  }
  collections = {
    "display_name": "Acme Inkasso",
    "state": rng.choice(["connecting", "needs_setup", "active"]),
    "minimum_amount": rng.choice([0, 250, 1250.5, 99.95]),
    "default_start_step": rng.choice(["reminder", "collection"]),
    "reminder_fee_terms_since": rng.choice(["2025-01-01", None]),
    "late_interest_percent": rng.choice([None, 0, 12.5, 8.125]),
    "late_interest_agreed_since": rng.choice(["2026-02-01", None]),
    "clearing_account": "1689",
    "payout_account": "1930",
    "auto_book_collected_payments": flag(),
    "auto_book_settlements": flag(),
  }
  members = [
    {"user_id": f"u{n}", "role": rng.choice(["owner", "admin", "member", "viewer", "invoicer"]), "joined_at": f"2026-0{9 - n}-01T00:00:00Z"} for n in range(4)
  ]
  keys = [
    {
      "name": f"Nyckel {n}",
      "key_prefix": f"gnubok_sk_{n}",
      "user_id": f"u{n}",
      "scopes": rng.choice([None, [], ["bookkeeping:write", "reports:read"], ["unknown:scope"]]),
      "created_at": f"2026-0{7 - n}-01T00:00:00Z",
      "last_used_at": None,
      "unattended_commit_limit": rng.choice([None, 0, 5000, 99.5]),
    }
    for n in range(rng.randint(0, 3))
  ]
  accounts = [
    {"account_number": n, "account_name": f"Konto {n}", "account_class": rng.choice([int(n[0]), None]), "sru_code": None}
    for n in ("1930", "2440", "2641", "3001", "8999")
  ]
  cash = [
    {
      "name": rng.choice(["Kassa", None]),
      "ledger_account": account,
      "voucher_series": rng.choice([None, "F", "f", "", "QQ"]),
      "source": rng.choice(["manual", "enable_banking"]),
      "enabled": flag(),
    }
    for account in ("1910", "1930", "1940")
  ]
  used = ["cashPartialPayments", "customerLoss", "counterpartySetoff"]
  facts = {
    "company": {"name": rng.choice(["Test AB", None]), "org_number": rng.choice(["5560000175", None]), "accounting_framework": rng.choice(["k2", "k3", None])},
    "settings": settings if number % 8 else None,
    "period": {"id": "p1", "name": "2026", "period_start": "2026-01-01", "period_end": "2026-12-31", "is_closed": flag(), "locked_at": None},
    "accounts": accounts,
    "sequences": [{"voucher_series": letter, "last_number": rng.randint(1, 900)} for letter in rng.sample("ABCKQ", 3)],
    "cashAccounts": cash,
    "members": members,
    "apiKeys": keys,
    "dimensions": rng.choice([[], [{"name": "Kostnadsställe"}, {"name": "Projekt"}]]),
    "connections": {key: flag() for key in CONNECTIONS},
    "collections": rng.choice([None, collections]),
    "switchedRules": {
      "switches": {**{key: flag() for key in used}, "collections": flag()},
      "vouchers": {**{key: flag() for key in used}, "collectionSettlement": flag()},
    },
    "labels": {"u0": "anna@example.se", "u2": "Bo"},
    "env": {
      "appName": "App",
      "appUrl": "https://app.example",
      "hosted": flag(),
      "mfaRequired": flag(),
      "appVersion": rng.choice([None, "abc1234"]),
      "generatedAt": "2026-09-25T10:00:00.000Z",
    },
  }
  return [facts]


def vacation_spec_case(number: int) -> list[Any]:
  as_of = rng.choice(["2026-12-31", "2026-06-30", "2026-03-31", "2025-12-31"])
  ids = [f"e{n}" for n in range(3)]

  def kronor(top: int) -> float:
    return rng.randint(0, top * 100) / 100

  employees = [
    {
      "id": employee,
      "first_name": "Förnamn",
      "last_name": employee,
      "personnummer_last4": "0000",
      "employment_type": rng.choice(["employee", "company_owner", "board_member"]),
      "personnel_category": rng.choice(["arbetare", "tjansteman", None]),
      "employment_start": rng.choice(["2015-01-01", "2026-03-15", "2025-09-01"]),
      "vacation_rule": rng.choice(["procentregeln", "sammaloneregeln"]),
      "vacation_days_per_year": rng.choice([25, 30]),
      "vacation_days_saved": rng.choice([0, 3]),
      "workdays_per_week": rng.choice([5, 4, 3, None]),
    }
    for employee in ids
  ]
  days = ["2025-02-25", "2025-08-25", "2025-12-31", "2026-01-25", "2026-03-31", "2026-04-25", "2026-06-30", "2026-11-25"]
  runs = [{"id": f"r{n}", "payment_date": day, "status": "booked"} for n, day in enumerate(days)]
  slips = [
    {
      "employee_id": employee,
      "vacation_accrual": kronor(6000),
      "vacation_accrual_avgifter": kronor(2000),
      "avgifter_rate": rng.choice([0.3142, 0.1021, 0]),
      "vacation_days_taken": rng.choice([0, 1, 2.5]),
      "vacation_paid_days_per_day_off": rng.choice([None, 1, 1.25, 5 / 3]),
      "salary_run": run,
    }
    for run in runs
    for employee in ids
    if rng.random() < 0.7
  ]
  measured = [
    {
      "as_of_date": run["payment_date"],
      "created_at": f"{run['payment_date']}T{rng.randint(10, 20)}:00:00+00:00",
      "kind": kind,
      "salary_run_id": run["id"] if kind == "salary_run" else None,
      "journal_entry_id": rng.choice([None, "je"]),
      "report": {
        "rows": [{"employee_id": e, "computed_liability_sek": kronor(40000), "computed_avgifter_sek": kronor(12000)} for e in ids[: rng.randint(1, 3)]]
      },
      "salary_run": {"status": rng.choice(["booked", "booked", "corrected"])} if kind == "salary_run" else None,
      "journal_entry": {"status": rng.choice(["posted", "posted", "reversed"])},
    }
    for run in rng.sample(runs, rng.randint(0, 3))
    if run["payment_date"] <= as_of
    for kind in [rng.choice(["salary_run", "standalone"])]
  ]
  measured.sort(key=lambda row: (row["as_of_date"], row["created_at"]), reverse=True)
  statutory = flag()
  starts = ["2025-04-01", "2024-04-01"] if statutory else ["2025-01-01", "2024-01-01"]
  closures = [
    {
      "vacation_year_start": start,
      "closed_at": rng.choice([f"{'2026-03-31' if statutory else '2025-12-31'}T15:00:00+00:00", None]),
      "report": {
        "rows": [{"employee_id": e, "computed_liability_sek": kronor(40000), "avgifter_rate": rng.choice([0.3142, 0.1021])} for e in ids[: rng.randint(1, 3)]]
      },
    }
    for start in starts
    if flag()
  ]
  return [
    {
      "company_settings": [{"salary_vacation_year_basis": "statutory_apr_mar" if statutory else "calendar"}],
      "vacation_year_closures": closures,
      "employees": employees,
      "salary_run_employees": slips,
      "employee_vacation_balances": [
        {
          "employee_id": e,
          "entitled_days": rng.choice([25, 12.5]),
          "taken_days": rng.choice([0, 4.5]),
          "saved_days": {"2024": 5},
          "saved_days_taken": rng.choice([None, {"2024": 2}]),
        }
        for e in ids
        if rng.random() < 0.4
      ],
      "employee_opening_balances": [
        {
          "employee_id": e,
          "cutover_date": rng.choice(["2025-01-01", "2026-05-01"]),
          "vacation_paid_days_remaining": rng.choice([0, 12.5]),
          "vacation_saved_days_by_year": rng.choice([None, {"2024": 2, "2025": 1.5}]),
          "opening_semester_liability": kronor(50000),
          "opening_semester_liability_avgifter": kronor(15000),
          "opening_advance_vacation_debt": rng.choice([None, 0, 4500]),
        }
        for e in ids
        if flag()
      ],
      "vacation_liability_remeasurements": measured,
    },
    as_of,
  ]


def archive_readme_case(number: int) -> list[Any]:
  params = {
    "companyName": rng.choice(["Åkeri AB", 'Bageriet "Ö" & Co']),
    "orgNumber": rng.choice(["556000-0175", "", None]),
    "generatedAt": "2026-12-25 12:00",
    "scope": ("all", "period")[number % 2],
    "appName": rng.choice(["Fortknox", "Byråns bokföring"]),
  }
  return [params | ({"periodLabel": rng.choice(["2025", "2025-07-01 - 2026-06-30", ""])} if rng.random() < 0.8 else {})]


NAMES = ["Företagskonto", 'Kassa; "extra"', "Rad\nbruten", "Vagn\rretur", "Hyra, lokal", "", "=1+1"]


def archive_amount() -> float:
  """Amounts of whole öre, and a few finer ones, which toFixed rounds by the double."""
  return rng.choice([0, rng.randint(-10_000_000, 10_000_000) / 100, rng.randint(-10_000, 10_000) / 1000, 1.005, -0.001, 1234567890123.45])


def sections() -> list[dict[str, Any]]:
  def rows() -> list[dict[str, Any]]:
    return [{"account_number": str(rng.randint(1000, 8999)), "account_name": rng.choice(NAMES), "amount": archive_amount()} for _ in range(rng.randint(0, 3))]

  return [
    {"title": title, "rows": rows(), "subtotal": archive_amount()} for title in rng.sample(["Övriga INTÄKTER", "Kassa och bank", "Årets"], rng.randint(0, 3))
  ]


def archive_csv_case(_number: int) -> list[Any]:
  columns = [f"{when}_{side}" for when in ("opening", "period", "closing") for side in ("debit", "credit")]
  totals = ["totalDebit", "totalCredit", "total_revenue", "total_expenses", "total_financial", "net_result", "total_assets", "total_equity_liabilities"]
  line = {"date": "2026-03-01", "journal_entry_id": "e", "source_type": "manual"}
  return [
    {
      "rows": [{"account_number": "1930", "account_name": rng.choice(NAMES), **{c: archive_amount() for c in columns}} for _ in range(rng.randint(0, 3))],
      **{total: archive_amount() for total in totals},
      **{f"{kind}_sections": sections() for kind in ("revenue", "expense", "financial", "asset", "equity_liability")},
      "accounts": [
        {
          "account_number": "1510",
          "account_name": rng.choice(NAMES),
          "opening_balance": archive_amount(),
          "lines": [
            {
              **line,
              "voucher_series": rng.choice(["A", "K", ""]),
              "voucher_number": rng.randint(1, 5000),
              "description": rng.choice(NAMES),
              **{column: archive_amount() for column in ("debit", "credit", "balance")},
            }
            for _ in range(rng.randint(0, 3))
          ],
          **{column: archive_amount() for column in ("closing_balance", "total_debit", "total_credit")},
        }
        for _ in range(rng.randint(0, 2))
      ],
    }
  ]


def record(tmp: Path, export: str, args: list[list[Any]], out: Path) -> None:
  fixture = tmp / f"{export}.json"
  fixture.write_text(json.dumps({"cases": [{"args": a} for a in args]}, ensure_ascii=False))
  command = ["node", str(HERE / "run.mjs"), "parity:reports_api02_oracle.ts", export, str(fixture), "--out", str(out)]
  subprocess.run(command, check=True)


def main() -> None:
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "vatFiling", [vat_filing_case(n) for n in range(160)], OUT / "vat_filing.expected.json.gz")
    record(tmp, "systemdokumentation", [systemdokumentation_case(n) for n in range(120)], OUT / "systemdokumentation.expected.json.gz")
    record(tmp, "vacationSpec", [vacation_spec_case(n) for n in range(200)], OUT / "vacation_spec.expected.json.gz")
    record(tmp, "archiveReadmes", [archive_readme_case(n) for n in range(40)], OUT / "archive_readmes.expected.json.gz")
    record(tmp, "archiveCsv", [archive_csv_case(n) for n in range(80)], OUT / "archive_csv.expected.json.gz")


if __name__ == "__main__":
  main()
