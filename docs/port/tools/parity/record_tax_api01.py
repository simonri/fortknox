"""Record the tax.api.01 parity fixtures from Accounted (PLAN §6.2): the tax deadline schedule and the calendar feed.

  docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_tax_api01.py          # writes the *.expected.json.gz files

| Fixture (under tax/)              | TS                                       | Python                                             |
| --------------------------------- | ---------------------------------------- | -------------------------------------------------- |
| deadline_configs.expected.json.gz | parity:tax_api01_oracle.ts#configFacts   | api.tax.deadline_config.TAX_DEADLINE_CONFIGS       |
| deadline_schedule...              | parity:tax_api01_oracle.ts#schedule      | get_applicable_deadline_configs, generate_dates    |
| deadline_detection...             | parity:tax_api01_oracle.ts#detection     | the detection half of api.tax.deadline_generator   |
| calendar_feed...                  | parity:tax_api01_oracle.ts#feed          | api.tax.ics_generator.generate_calendar_feed       |
| runes...                          | parity:tax_api01_oracle.ts#splitRunes    | api.common.runes.runes                             |
"""

import calendar
import json
import os
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
TAX = HERE.parents[3] / "services/api/src/api/tests/parity/tax"

FORMS = ["enskild_firma", "aktiebolag", "ekonomisk_forening", "ideell_forening"]
FLAGS = [
  "vat_registered",
  "vat_taxable_base_over_40m",
  "vat_has_eu_trade",
  "employer_seasonal",
  "periodisk_sammanstallning_enabled",
  "kontrolluppgifter_enabled",
  "rot_rut_enabled",
  "oss_enabled",
  "ioss_enabled",
  "intrastat_enabled",
  "punktskatt_enabled",
  "fyllnadsinbetalning_enabled",
]


def _month_end(year: int, month: int) -> date:
  return date(year, month, calendar.monthrange(year, month)[1])


def _fiscal_years(rng: random.Random) -> list[dict[str, object]]:
  """One to four räkenskapsår from 2023-2026: a first of 1 to 18 months, starting on the 1st or mid-month, then twelve-month
  years, now and then with a gap or a re-laid shorter year."""
  start = date(rng.randint(2023, 2026), rng.randint(1, 12), rng.choice([1, 1, 1, 15, 28]))
  length = rng.choice([12, 12, 12, rng.randint(1, 18)])
  years: list[dict[str, object]] = []
  for index in range(rng.randint(1, 4)):
    months = start.year * 12 + start.month - 1 + length - 1
    end = _month_end(months // 12, months % 12 + 1)
    year: dict[str, object] = {"start": start.isoformat(), "end": end.isoformat()}
    if index == 0 and rng.random() < 0.3:
      year["declared_first"] = True
    years.append(year)
    start = end + timedelta(days=1)
    if rng.random() < 0.15:
      start = date(start.year + 1, start.month, 1)
    length = rng.choice([12, 12, 12, 12, rng.randint(1, 18)])
  rng.shuffle(years)
  return years


def _settings(rng: random.Random) -> dict[str, object]:
  row: dict[str, object] = {"entity_type": rng.choice(FORMS), "moms_period": rng.choice(["monthly", "quarterly", "yearly", "yearly", None])}
  row |= {flag: rng.random() < (0.8 if flag == "vat_registered" else 0.35) for flag in FLAGS}
  row["fiscal_year_start_month"] = rng.randint(1, 12)
  row["preliminary_tax_monthly"] = rng.choice([None, 0, 1500, 0.5])
  row["preliminary_tax_first_due_date"] = rng.choice([None, None, "2026-05-12", "2026-08-17", "2027-02-12"])
  row["pays_salaries"] = rng.random() < 0.3
  row["employer_registered"] = rng.choice([None, None, True, False])
  row["vat_filing_method"] = rng.choice(["electronic", "electronic", "paper"])
  row["periodisk_sammanstallning_period"] = rng.choice(["monthly", "quarterly"])
  row["periodisk_sammanstallning_filing_method"] = rng.choice(["electronic", "paper"])
  row["rot_rut_payment_years"] = rng.choice([[], [2025], [2025, 2026]])
  row["salaried_employee_since"] = rng.choice([None, "2026-03-16", "2025-11-01"])
  row["fiscal_years"] = _fiscal_years(rng) if rng.random() < 0.7 else []
  row["eu_trade_fiscal_year_ends"] = rng.choice([[], ["2025-12"], ["2026-12", "2026-06", "2027-04"]])
  row["tax_assessment_notices"] = rng.choice(
    [
      [],
      [{"id": "11111111-1111-4111-8111-111111111111", "fiscal_period_name": "Räkenskapsår 2025", "decision_type": "final", "payment_due_date": "2026-11-12"}],
      [
        {"id": "22222222-2222-4222-8222-222222222222", "fiscal_period_name": "2024/2025", "decision_type": "reassessment", "payment_due_date": "2027-01-12"},
        {"id": "33333333-3333-4333-8333-333333333333", "fiscal_period_name": "", "decision_type": "final", "payment_due_date": "2025-04-12"},
      ],
    ]
  )
  return row


def _yearly_rows(rng: random.Random, today: date) -> list[dict[str, object]]:
  rows: list[dict[str, object]] = []
  for _ in range(rng.randint(0, 4)):
    end_year = rng.randint(today.year - 2, today.year)
    due = rng.choice([date(end_year + 1, 2, 26), date(end_year + 1, 5, 12), date(end_year + 1, 8, 17), date(end_year + 1, rng.randint(1, 12), 26)])
    rows.append(
      {
        "tax_deadline_type": rng.choice(["moms_yearly", "moms_yearly", "moms_yearly", "f_skatt", None]),
        "tax_period": rng.choice([f"{end_year}", f"{end_year - 1}/{end_year}"]),
        "due_date": due.isoformat(),
        "is_completed": rng.random() < 0.15,
        "dismissed_at": rng.choice([None, None, None, "2026-01-01T00:00:00Z"]),
      }
    )
  return rows


def schedule_cases() -> list[list[object]]:
  rng = random.Random(20261224)
  cases: list[list[object]] = [[{"entity_type": form, "moms_period": period, "vat_registered": True}, [2025, 2026, 2027]] for form in FORMS for period in ("monthly", "yearly")]
  # Every räkenskapsår end month of a juridisk person, by filing method and EU trade.
  for start_month in range(1, 13):
    for method, trade in (("electronic", False), ("paper", False), ("electronic", True)):
      row = {"entity_type": "aktiebolag", "moms_period": "yearly", "vat_registered": True, "fiscal_year_start_month": start_month}
      cases.append([{**row, "vat_filing_method": method, "vat_has_eu_trade": trade, "fyllnadsinbetalning_enabled": True}, [2026, 2027]])
  return cases + [[_settings(rng), [2025, 2026, 2027]] for _ in range(400)]


def detection_cases() -> list[list[object]]:
  rng = random.Random(24122026)
  cases: list[list[object]] = []
  for _ in range(400):
    today = date(2026, 1, 1) + timedelta(days=rng.randint(0, 500))
    row = _settings(rng)
    if rng.random() < 0.6:
      row |= {"moms_period": "yearly", "vat_registered": True}
    cases.append([row, _yearly_rows(rng, today), today.isoformat()])
  return cases


def _deadline(**over: object) -> dict[str, object]:
  row: dict[str, object] = {"id": "d1", "title": "Momsdeklaration Q1 2026", "due_date": "2026-05-12", "due_time": None, "deadline_type": "tax"}
  row |= {"source": "system", "is_completed": False, "reminder_offsets": [14, 7, 1, 0], "tax_deadline_type": "moms_quarterly"}
  return {**row, "tax_period": "2026-Q1", "notes": None, "status": "upcoming", **over}


def _invoice(**over: object) -> dict[str, object]:
  row: dict[str, object] = {"id": "i1", "invoice_number": "F-1001", "due_date": "2026-06-30", "total": 12500.5, "currency": "SEK", "status": "sent"}
  return {**row, "customer": {"name": "Kund AB"}, **over}


TEXTS = [
  "",
  "Kort",
  "Rad ett\nrad två\r\nrad tre; med, tecken \\ och \\n",
  "Å" * 75,
  "Å" * 76,
  "abc " * 80,
  "Familjen 👨‍👩‍👧‍👦 och 🇸🇪 " * 12,
  "👍🏽" * 90,
  "e\u0308\u20dd❤️" * 60,
  "🏴󠁧󠁢󠁥󠁮󠁧󠁿 flagga " * 20,
]


def feed_cases() -> list[list[object]]:
  cases: list[list[object]] = [[[], [], True, True]]
  cases += [[[_deadline(title=t or "x", notes=t)], [], True, False] for t in TEXTS]
  cases += [[[], [_invoice(customer={"name": t}, invoice_number=t or None)], True, True] for t in TEXTS]
  cases += [
    [[_deadline(status=s, is_completed=s == "confirmed")], [], True, True] for s in ("upcoming", "action_needed", "in_progress", "submitted", "confirmed", "overdue", None)
  ]
  cases += [[[], [_invoice(status=s, total=t, customer=c)], True, True] for s, t, c in (("paid", 0, None), ("overdue", 1234567.899, {}), ("partially_paid", 99, None), ("sent", 1e21, None))]
  cases += [[[_deadline(due_date=d, due_time=t)], [], True, True] for d in ("2026-01-15", "2026-07-01", "2026-03-29", "2026-10-25") for t in (None, "14:30:00", "02:30:00", "00:00")]
  cases += [[[_deadline(reminder_offsets=o)], [], True, True] for o in (None, [], [0], [30, 0, 7])]
  mixed = [_deadline(id=f"d{i}", deadline_type=k, source=s) for i, (k, s) in enumerate((("other", "user"), ("tax", "system"), ("tax", "user"), ("delivery", "system"), ("invoicing", "user")))]
  cases += [[mixed, [_invoice()], tax, invoices] for tax in (True, False) for invoices in (True, False)]
  cases.append([[_deadline(deadline_type=None)], [], True, True])
  types = ["f_skatt", "moms_monthly", "moms_yearly", "arbetsgivardeklaration", "skatteinbetalning", "inkomstdeklaration_ef", "inkomstdeklaration_ab"]
  types += ["inkomstdeklaration_ekonomisk_forening", "inkomstdeklaration_ideell_forening", "arsredovisning", "arsredovisning_ekonomisk_forening", "arsstamma"]
  types += ["foreningsstamma", "forenklat_arsbokslut", "periodisk_sammanstallning", "kvarskatt", None]
  return cases + [[[_deadline(tax_deadline_type=t, tax_period=None)], [], True, True] for t in types]


def record(export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), "parity:tax_api01_oracle.ts", export, str(inputs), "--out", str(out)], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  TAX.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("configFacts", [[]], TAX / "deadline_configs.expected.json.gz", t)
    record("schedule", schedule_cases(), TAX / "deadline_schedule.expected.json.gz", t)
    record("detection", detection_cases(), TAX / "deadline_detection.expected.json.gz", t)
    record("feed", feed_cases(), TAX / "calendar_feed.expected.json.gz", t)
    record("splitRunes", [[text] for text in [*TEXTS, "\u0e01\u0e33", "👩‍", "🏴x", "🇸🇪🇳", "a\u200db", "নি"]], TAX / "runes.expected.json.gz", t)


if __name__ == "__main__":
  main()
