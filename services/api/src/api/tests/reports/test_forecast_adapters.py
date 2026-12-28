"""Port of src/lib/forecast/__tests__/adapters.test.ts: each adapter's share of "count each krona once" (accounted#136), what a source
projects and what it leaves to another source."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from api.common.dates import add_days_iso
from api.reports.forecast_adapters.forecast_rows import forecast_row_flows
from api.reports.forecast_adapters.invoices import payable_flows, receivable_flows
from api.reports.forecast_adapters.opening import opening_from_bank_balances
from api.reports.forecast_adapters.payment_orders import payment_order_flows, skattekonto_payments_in_flight
from api.reports.forecast_adapters.recurring import recurring_flows, recurring_run_total
from api.reports.forecast_adapters.salary import SalaryResult, salary_flows
from api.reports.forecast_adapters.tax import TaxCharge, f_skatt_due_dates, tax_charges, tax_outflows
from api.reports.forecast_calendar import forecast_end
from api.reports.forecast_types import ForecastWindow

TODAY = "2026-10-28"
YESTERDAY = add_days_iso(TODAY, -1)
WINDOW: ForecastWindow = {"today": TODAY, "end": forecast_end(TODAY, 13)}


def at(iso: str) -> datetime:
  return datetime.fromisoformat(iso)


def codes(caveats: Sequence[Mapping[str, Any]]) -> list[str]:
  return [c["code"] for c in caveats]


def picked(rows: Sequence[Mapping[str, Any]], *keys: str) -> list[tuple[Any, ...]]:
  return [tuple(row[key] for key in keys) for row in rows]


def ar_report(*invoices: tuple[str, str, float | None]) -> dict[str, Any]:
  rows = [{"invoice_id": id_, "invoice_number": f"F-{id_}", "due_date": due, "outstanding_sek": outstanding} for id_, due, outstanding in invoices]
  return {"entries": [{"customer_id": "c1", "customer_name": "Kund AB", "invoices": rows}], "unconverted_fx_count": 0}


def ap_report(*invoices: tuple[str, str, float], unconverted: int = 0) -> dict[str, Any]:
  rows = [
    {"supplier_invoice_id": id_, "supplier_invoice_number": f"L-{id_}", "due_date": due, "outstanding_sek": outstanding} for id_, due, outstanding in invoices
  ]
  return {"entries": [{"supplier_id": "s1", "supplier_name": "Städbolaget AB", "invoices": rows}], "unconverted_fx_count": unconverted}


def order(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "po-1",
    "purpose": "supplier_invoice",
    "status": "approved",
    "amount": 1000,
    "currency": "SEK",
    "requested_execution_date": "2026-11-05",
    "supplier_invoice_id": "si-1",
    "salary_run_id": None,
    "cash_account_id": "ca-1",
    "payee_name": "Städbolaget AB",
    "reference": "4471",
    "executed_at": None,
    "matched_at": None,
    "signing": None,
    **overrides,
  }


class TestOpeningBalance:
  def account(self, **overrides: Any) -> dict[str, Any]:
    return {
      "id": "ca-1",
      "name": "Företagskonto",
      "ledger_account": "1930",
      "currency": "SEK",
      "balance": 1000,
      "balance_updated_at": "2026-10-26T06:00:00Z",
      "enabled": True,
      "kind": "bank",
      **overrides,
    }

  def test_sums_the_sek_bank_balances_the_banks_reported_with_the_oldest_one_as_its_age(self) -> None:
    r = opening_from_bank_balances(
      [
        self.account(),
        self.account(id="ca-2", ledger_account="1940", balance=250.55, balance_updated_at="2026-10-28T05:00:00Z"),
        self.account(id="ca-3", ledger_account="1941", currency="EUR", balance=99),
        self.account(id="ca-4", ledger_account="2890", kind="card", balance=-500),
        self.account(id="ca-5", ledger_account="1950", balance=None),
      ],
      TODAY,
    )
    assert r.opening is not None
    assert (r.opening["amount"], r.opening["source"], r.opening["as_of"], r.opening["age_days"]) == (Decimal("1250.55"), "bank", "2026-10-26T06:00:00Z", 2)
    assert [a["ledger_account"] for a in r.opening["accounts"]] == ["1930", "1940"]
    assert codes(r.caveats) == ["FOREIGN_CURRENCY_ACCOUNTS_LEFT_OUT", "BANK_ACCOUNTS_WITHOUT_BALANCE"]
    assert r.balance_times["ca-2"] == at("2026-10-28T05:00:00Z")

  def test_answers_no_opening_when_no_bank_account_has_a_reported_balance_so_the_booked_one_is_used(self) -> None:
    assert opening_from_bank_balances([self.account(balance=None)], TODAY).opening is None


class TestReceivables:
  def test_projects_open_invoices_on_their_due_date_and_lists_overdue_ones_apart(self) -> None:
    report = ar_report(("a", "2026-11-15", 1250), ("b", "2026-10-20", 500), ("c", "2027-03-01", 99), ("d", "2026-11-15", -200), ("e", "2026-11-15", None))
    r = receivable_flows(report, WINDOW)
    assert picked(r.flows, "date", "direction", "amount", "kind", "ref") == [("2026-11-15", "in", 1250, "known", {"type": "invoice", "id": "a"})]
    assert picked(r.overdue, "invoice_id", "days_overdue", "amount") == [("b", 8, 500)]
    assert codes(r.caveats) == ["RECEIVABLES_WITHOUT_RATE"]


class TestPaymentQueueAndSupplierInvoices:
  def test_counts_an_invoice_inside_a_payment_order_at_the_order_date_and_only_the_rest_at_its_due_date(self) -> None:
    queue = payment_order_flows([order(amount=600)], WINDOW, {})
    ap = payable_flows(ap_report(("si-1", "2026-11-20", 1000)), queue.covered_supplier_invoices, WINDOW)
    assert picked(queue.flows, "date", "amount", "source") == [("2026-11-05", 600, "payment_order")]
    assert picked(ap.flows, "date", "amount", "source") == [("2026-11-20", 400, "supplier_invoice")]
    assert sum(f["amount"] for f in [*queue.flows, *ap.flows]) == 1000

  def test_drops_a_fully_covered_invoice_and_lists_an_overdue_invoice_no_order_covers(self) -> None:
    queue = payment_order_flows([order(amount=1000)], WINDOW, {})
    ap = payable_flows(ap_report(("si-1", "2026-11-20", 1000), ("si-2", "2026-10-01", 300)), queue.covered_supplier_invoices, WINDOW)
    assert ap.flows == []
    assert picked(ap.overdue, "supplier_invoice_id", "amount", "days_overdue") == [("si-2", 300, 27)]

  def test_counts_an_invoice_due_today_as_on_time_on_both_ledgers_and_the_day_before_it_as_overdue(self) -> None:
    receivables = receivable_flows(ar_report(("today", TODAY, 100), ("yesterday", YESTERDAY, 200)), WINDOW)
    assert picked(receivables.flows, "ref") == [({"type": "invoice", "id": "today"},)]
    assert picked(receivables.overdue, "invoice_id", "days_overdue") == [("yesterday", 1)]

    payables = payable_flows(ap_report(("today", TODAY, 100), ("yesterday", YESTERDAY, 200)), {}, WINDOW)
    assert picked(payables.flows, "ref") == [({"type": "supplier_invoice", "id": "today"},)]
    assert picked(payables.overdue, "supplier_invoice_id", "days_overdue") == [("yesterday", 1)]

  def test_says_how_many_supplier_invoices_have_no_rate(self) -> None:
    assert codes(payable_flows(ap_report(unconverted=2), {}, WINDOW).caveats) == ["PAYABLES_WITHOUT_RATE"]

  def test_moves_an_order_whose_date_passed_to_today_and_leaves_out_cancelled_settled_and_foreign_ones(self) -> None:
    queue = payment_order_flows(
      [
        order(id="late", requested_execution_date="2026-10-20"),
        order(id="gone", status="cancelled"),
        order(id="settled", status="executed", executed_at=at("2026-10-27T10:00:00Z"), matched_at=at("2026-10-27T12:00:00Z")),
        order(id="eur", currency="EUR", supplier_invoice_id="si-9"),
      ],
      WINDOW,
      {},
    )
    assert [(f["ref"] and f["ref"]["id"], f["date"]) for f in queue.flows] == [("late", TODAY)]
    assert "si-9" not in queue.covered_supplier_invoices
    assert codes(queue.caveats) == ["FOREIGN_CURRENCY_PAYMENTS_LEFT_OUT"]

  def test_an_executed_payment_is_in_the_opening_when_the_bank_reported_its_balance_after_it_and_out_today_when_before(self) -> None:
    executed = order(status="executed", executed_at=at("2026-10-27T10:00:00Z"))
    fresh = payment_order_flows([executed], WINDOW, {"ca-1": at("2026-10-28T05:00:00Z")})
    assert fresh.flows == []
    assert fresh.covered_supplier_invoices == {"si-1": 1000}
    stale = payment_order_flows([executed], WINDOW, {"ca-1": at("2026-10-27T05:00:00Z")})
    assert picked(stale.flows, "date", "amount") == [(TODAY, 1000)]

  def test_without_a_bank_balance_only_an_executed_salary_payment_is_in_the_booked_opening(self) -> None:
    executed = {"status": "executed", "executed_at": at("2026-10-27T10:00:00Z")}
    salary = order(id="salary", purpose="salary", supplier_invoice_id=None, salary_run_id="run-10", **executed)
    queue = payment_order_flows([salary, order(id="supplier", **executed)], WINDOW, {})
    assert [f["ref"] and f["ref"]["id"] for f in queue.flows] == ["supplier"]
    assert queue.covered_salary_runs == {"run-10": 1000}

  def test_lets_a_skattekonto_draft_pay_nothing_as_hem_counts_it(self) -> None:
    skattekonto = {"purpose": "skattekonto", "supplier_invoice_id": None}
    queue = payment_order_flows([order(id="draft", status="draft", **skattekonto), order(id="sent", status="accepted", amount=700, **skattekonto)], WINDOW, {})
    assert [f["ref"] and f["ref"]["id"] for f in queue.flows] == ["sent"]
    assert skattekonto_payments_in_flight(queue.skattekonto_orders, None) == 700

  def test_lets_a_skattekonto_payment_whose_bankid_nobody_finished_pay_nothing_once_its_signing_cannot_finish(self) -> None:
    now = datetime(2026, 10, 28, 10, tzinfo=UTC)

    def started_before(minutes: int) -> dict[str, Any]:
      return {"status": "awaiting_signature", "signing_started_at": now - timedelta(minutes=minutes)}

    waiting = {"purpose": "skattekonto", "status": "awaiting_signature", "supplier_invoice_id": None}
    queue = payment_order_flows(
      [
        order(id="signing", amount=700, signing=started_before(5), **waiting),
        order(id="stuck", amount=900, signing=started_before(8 * 24 * 60), **waiting),
      ],
      WINDOW,
      {},
      now,
    )
    # The stuck one neither leaves the bank nor fills the skattekonto: its charge is cash still to pay.
    assert [f["ref"] and f["ref"]["id"] for f in queue.flows] == ["signing"]
    assert skattekonto_payments_in_flight(queue.skattekonto_orders, None, now) == 700


class TestSalary:
  def run(self, **overrides: Any) -> dict[str, Any]:
    return {
      "id": "run-11",
      "period_year": 2026,
      "period_month": 11,
      "payment_date": "2026-11-25",
      "status": "approved",
      "total_net": 30000,
      "total_tax": 12000,
      "total_avgifter": 13196,
      "is_correction": False,
      **overrides,
    }

  def october(self, **overrides: Any) -> dict[str, Any]:
    return self.run(**{"id": "run-10", "period_month": 10, "payment_date": "2026-10-25", "status": "paid", **overrides})

  def flows(self, **overrides: Any) -> SalaryResult:
    asked: dict[str, Any] = {"runs": [], "basis_run": None, "employees": [], "pay_day": 25, "avgifter_rate": None, "covered": {}, "window": WINDOW}
    return salary_flows(**{**asked, **overrides})

  def test_counts_a_run_once_as_net_pay_less_what_salary_payment_orders_already_pay_and_hands_tax_and_avgifter_to_the_agi(self) -> None:
    r = self.flows(runs=[self.run()], basis_run=self.october(), covered={"run-11": Decimal(10000)})
    known = [f for f in r.flows if f["source"] == "salary_run"]
    assert picked(known, "date", "amount", "kind", "estimate") == [("2026-11-25", 20000, "known", False)]
    assert r.tax_basis["2026-11"] == {"tax": 12000, "avgifter": 13196, "estimate": False}

  def test_estimates_each_month_without_a_run_from_the_latest_run_and_says_so(self) -> None:
    r = self.flows(runs=[self.run()], basis_run=self.october(total_net=29000))
    estimated = [f for f in r.flows if f["source"] == "salary_estimate"]
    # January's pay day (the 25th) falls after the last week (Sunday 24 January).
    assert picked(estimated, "date", "amount", "estimate", "kind") == [("2026-12-25", 29000, True, "derived")]
    assert r.tax_basis["2026-12"] == {"tax": 12000, "avgifter": 13196, "estimate": True}
    assert codes(r.caveats) == ["SALARY_ESTIMATED"]

  def test_estimates_from_the_employee_register_when_there_is_no_run_gross_30_percent_tax_avgifter_at_the_year_rate(self) -> None:
    def employee(salary_type: str, salary: int | None, degree: int, end: str | None = None) -> dict[str, Any]:
      return {
        "salary_type": salary_type,
        "monthly_salary": salary,
        "employment_degree": degree,
        "employment_start": "2025-01-01",
        "employment_end": end,
      }

    employees = [employee("monthly", 40000, 100), employee("monthly", 30000, 50, "2026-11-30"), employee("hourly", None, 100)]
    r = self.flows(employees=employees, avgifter_rate=0.3142)
    assert picked(r.flows, "date", "amount") == [("2026-11-25", 38500), ("2026-12-25", 28000)]
    assert r.tax_basis["2026-11"] == {"tax": 16500, "avgifter": 17281, "estimate": True}
    assert codes(r.caveats) == ["SALARY_ESTIMATED", "SALARY_HOURLY_NOT_ESTIMATED"]

  def test_estimates_a_month_whose_run_is_an_uncalculated_draft_and_skips_a_month_whose_pay_day_has_passed(self) -> None:
    draft = self.run(status="draft", total_net=0, total_tax=0, total_avgifter=0)
    r = self.flows(runs=[draft], basis_run=self.run(id="run-10", status="paid"), pay_day=20)
    # October's 20th has passed; November's draft is not a run yet.
    assert picked(r.flows, "date", "source") == [(day, "salary_estimate") for day in ("2026-11-20", "2026-12-20", "2027-01-20")]


class TestTaxes:
  def charges(self, **overrides: Any) -> list[TaxCharge]:
    asked: dict[str, Any] = {"synced": False, "upcoming": [], "f_skatt_monthly": None, "f_skatt_dates": [], "vat": [], "agi": [], "salary_basis": {}}
    return tax_charges(**{**asked, "window": WINDOW, **overrides})

  def test_leaves_filed_declarations_and_preliminary_tax_to_skatteverkets_own_debits_on_a_synced_skattekonto(self) -> None:
    charges = self.charges(
      synced=True,
      upcoming=[
        {"due_date": "2026-11-12", "amount": -5000, "text": "Debiterad preliminärskatt"},
        {"due_date": "2026-11-12", "amount": -20000, "text": "Moms sep 2026"},
        {"due_date": "2026-11-12", "amount": 300, "text": "Intäktsränta"},
      ],
      f_skatt_monthly=5000,
      f_skatt_dates=["2026-11-12", "2026-12-14"],
      vat=[
        {"period": "2026-09", "due_date": "2026-11-12", "declared": 20000, "filed": True, "open": False},
        {"period": "2026-10", "due_date": "2026-12-14", "declared": 18000, "filed": False, "open": False},
      ],
      agi=[{"month": "2026-10", "due_date": "2026-11-12", "declared": 25196, "filed": True, "paid": False}],
    )
    assert picked(charges, "source", "due_date", "amount", "estimate") == [
      ("skattekonto", "2026-11-12", 5000, False),
      ("skattekonto", "2026-11-12", 20000, False),
      # December's preliminary tax is not in Skatteverket's list yet: from the settings.
      ("f_skatt", "2026-12-14", 5000, False),
      # Not filed: the books so far, an estimate.
      ("vat", "2026-12-14", 18000, True),
    ]

  def test_without_a_synced_skattekonto_counts_filed_declarations_f_skatt_and_the_agi_from_runs_or_the_estimate(self) -> None:
    def agi(month: str, due: str, declared: int | None = None, *, filed: bool = False, paid: bool = False) -> dict[str, Any]:
      return {"month": month, "due_date": due, "declared": declared, "filed": filed, "paid": paid}

    charges = self.charges(
      f_skatt_monthly=5000,
      f_skatt_dates=["2026-11-12"],
      vat=[{"period": "2026-Q3", "due_date": "2026-11-12", "declared": 42000, "filed": True, "open": False}],
      agi=[
        agi("2026-10", "2026-11-12"),
        agi("2026-11", "2026-12-14"),
        agi("2026-09", "2026-10-12", 1, filed=True),
        agi("2026-12", "2027-01-18", 900, filed=True, paid=True),
      ],
      salary_basis={
        "2026-10": {"tax": Decimal(12000), "avgifter": Decimal(13196), "estimate": False},
        "2026-11": {"tax": Decimal(11000), "avgifter": Decimal(12000), "estimate": True},
      },
    )
    assert picked(charges, "source", "due_date", "amount", "kind", "estimate") == [
      ("f_skatt", "2026-11-12", 5000, "known", False),
      ("vat", "2026-11-12", 42000, "known", False),
      ("agi", "2026-11-12", 25196, "derived", False),
      ("agi", "2026-12-14", 23000, "derived", True),
    ]

  def test_meets_each_charge_first_from_the_skattekonto_saldo_and_payments_under_way_in_due_order(self) -> None:
    def charge(due: str, amount: int) -> TaxCharge:
      return {"due_date": due, "amount": Decimal(amount), "kind": "known", "source": "vat", "estimate": False, "reference": None, "ref": None}

    flows = tax_outflows([charge("2026-12-14", 10000), charge("2026-11-12", 6000), charge("2026-10-01", 100)], 7000, WINDOW)
    # 7000 covers the overdue 100 and the 6000 of November, then 900 of December.
    assert picked(flows, "date", "amount") == [("2026-12-14", 9100)]

  def test_places_f_skatt_on_the_12th_the_17th_in_january_moved_to_a_banking_day(self) -> None:
    assert f_skatt_due_dates(WINDOW, {"vat_registered": True, "vat_taxable_base_over_40m": False}) == ["2026-11-12", "2026-12-14", "2027-01-18"]

  def test_starts_f_skatt_at_the_first_forfallodag_the_company_states(self) -> None:
    settings = {"vat_registered": True, "vat_taxable_base_over_40m": False, "preliminary_tax_first_due_date": "2027-01-18"}
    assert f_skatt_due_dates(WINDOW, settings) == ["2027-01-18"]


class TestRecurringInvoices:
  def schedule(self, **overrides: Any) -> dict[str, Any]:
    return {
      "id": "rs-1",
      "name": "Hyra lokal",
      "day_of_month": 1,
      "interval_months": 1,
      "payment_terms_days": 30,
      "currency": "SEK",
      "next_run_date": "2026-11-01",
      "customer": {"name": "Kund AB", "customer_type": "swedish_business", "vat_number_validated": False, "country": "SE"},
      "items": [{"quantity": 2, "unit_price": 500, "vat_rate": 25}, {"line_type": "text", "quantity": 1, "unit_price": 0, "vat_rate": None}],
      **overrides,
    }

  def test_totals_a_run_the_way_the_cron_does_vat_at_the_line_rate_none_when_not_vat_registered(self) -> None:
    assert recurring_run_total(self.schedule(), True) == 1250
    assert recurring_run_total(self.schedule(), False) == 1000

  def test_expects_each_run_inside_the_horizon_on_run_date_plus_payment_terms(self) -> None:
    flows, caveats = recurring_flows([self.schedule(), self.schedule(id="rs-eur", currency="EUR")], True, WINDOW)
    assert picked(flows, "date", "amount", "kind") == [("2026-12-01", 1250, "derived"), ("2026-12-31", 1250, "derived")]
    assert codes(caveats) == ["FOREIGN_CURRENCY_SCHEDULES_LEFT_OUT"]


class TestForecastRows:
  def row(self, **overrides: Any) -> dict[str, Any]:
    return {
      "id": "r1",
      "expected_date": "2026-11-20",
      "amount": 48000,
      "direction": "in",
      "category": "revenue",
      "confidence": "likely",
      "invoice_id": None,
      "supplier_invoice_id": None,
      "external_source": "boom",
      "note": "Bokning vecka 47",
      **overrides,
    }

  def test_counts_open_rows_on_their_date_yields_to_a_linked_invoice_and_reports_rows_dated_before_today(self) -> None:
    flows, caveats = forecast_row_flows(
      [
        self.row(),
        self.row(id="linked", invoice_id="inv-1"),
        self.row(id="linked-ap", supplier_invoice_id="si-1", direction="out"),
        self.row(id="old", expected_date="2026-10-01"),
      ],
      WINDOW,
      2,
    )
    assert picked(flows, "date", "amount", "kind", "source", "confidence", "ref") == [
      ("2026-11-20", 48000, "forecast", "forecast_row", "likely", {"type": "cash_forecast_row", "id": "r1"})
    ]
    assert codes(caveats) == ["FORECAST_ROWS_PAST"]
    assert caveats[0]["message_en"].startswith("3 open forecast row")
