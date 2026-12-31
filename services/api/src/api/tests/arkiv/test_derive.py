"""Port of src/lib/arkiv/agreements/__tests__/derive.test.ts."""

from decimal import Decimal
from typing import Any

import pytest
from api.arkiv.agreements.derive import DeadlineDraft, Derivation, ObligationDraft, agreement_kind_for, derive_agreement

TODAY = "2026-09-15"


def payload(pages: dict[str, int] | None = None, **fields: str | float) -> dict[str, Any]:
  return {
    name: {
      "value": value,
      "normalized": value,
      "page": (pages or {}).get(name, 1),
      "quote": None,
      "bbox": None,
      "confidence": 1,
      "method": "consensus",
      "readings": [],
    }
    for name, value in fields.items()
  }


def derive(schema_type: str, record: dict[str, Any], *review_fields: str, today: str = TODAY) -> Derivation:
  out = derive_agreement(schema_type=schema_type, payload=record, review_fields=review_fields, today=today)
  assert out
  return out


def of_kind(out: Derivation, kind: str) -> list[ObligationDraft]:
  return [o for o in out.obligations if o.kind == kind]


def test_agreement_kind_for_knows_the_agreement_schemas_and_nothing_else() -> None:
  assert agreement_kind_for("agreement.rental") == "rental"
  assert agreement_kind_for("agreement.loan") == "loan"
  assert agreement_kind_for("registration.bolagsverket") is None
  assert agreement_kind_for(None) is None
  assert derive_agreement(schema_type="generic", payload={}, review_fields=[], today=TODAY) is None


class TestRental:
  RENTAL = payload(
    {"monthly_rent": 2, "ends_on": 3, "notice_months": 3},
    landlord_name="Fastighets AB Kvarnen",
    landlord_org_number="5560167452",
    premises_address="Vasagatan 12",
    monthly_rent=12500,
    rent_currency="SEK",
    starts_on="2026-01-01",
    ends_on="2028-12-31",
    notice_months=9,
    renewal_terms="3 år i taget",
    deposit_amount=37500,
  )

  def test_produces_the_agreement_the_rents_inside_the_horizon_and_the_notice_and_end_dates_with_their_pages(self) -> None:
    out = derive("agreement.rental", self.RENTAL)
    agreement = out.agreement
    assert (agreement.kind, agreement.title) == ("rental", "Hyresavtal Vasagatan 12")
    assert (agreement.counterparty.name, agreement.counterparty.org_number) == ("Fastighets AB Kvarnen", "5560167452")
    assert (agreement.amount, agreement.period, agreement.ends_on, agreement.notice_months) == (12500, "monthly", "2028-12-31", 9)
    assert agreement.sources["monthly_rent"] == {"page": 2, "quote": None}
    due_dates = [o.due_on for o in of_kind(out, "payment")]
    assert (due_dates[0], due_dates[-1], len(due_dates)) == ("2026-08-01", "2027-09-01", 14)
    assert all(o.amount == 12500 and not o.estimate for o in out.obligations)
    # The deposit fell due before the horizon and is not listed.
    assert not of_kind(out, "deposit")
    assert out.deadlines == [
      DeadlineDraft("notice", "Sista dag att säga upp hyresavtalet Vasagatan 12", "2028-03-31", "important", ["ends_on", "notice_months"]),
      DeadlineDraft("end", "Hyresavtal Vasagatan 12 löper ut, förlängs annars", "2028-12-31", "normal", ["ends_on"]),
    ]
    assert out.waiting_on == []

  def test_holds_the_schedule_while_the_rent_is_under_review_and_says_so(self) -> None:
    out = derive("agreement.rental", self.RENTAL, "monthly_rent")
    assert out.obligations == []
    assert out.agreement.amount is None
    assert out.waiting_on == ["monthly_rent"]
    assert len(out.deadlines) == 2

  def test_lists_a_deposit_that_falls_inside_the_horizon_and_skips_dates_that_already_passed(self) -> None:
    fresh = payload(landlord_name="Kvarnen AB", monthly_rent=10000, starts_on="2026-10-01", ends_on="2026-03-01", notice_months=3, deposit_amount=20000)
    out = derive("agreement.rental", fresh)
    assert [(o.due_on, o.amount) for o in of_kind(out, "deposit")] == [("2026-10-01", 20000)]
    assert out.deadlines == []


def test_a_lease_derives_the_end_from_the_term_the_first_and_residual_payments_and_the_monthly_fees() -> None:
  lease = payload(
    lessor_name="Wasa Kredit AB",
    object_description="Volvo XC40 ABC123",
    monthly_fee=4990,
    term_months=36,
    starts_on="2026-09-01",
    first_payment=50000,
    residual_value=150000,
  )
  out = derive("agreement.lease", lease)
  assert (out.agreement.kind, out.agreement.title) == ("lease", "Leasingavtal Volvo XC40 ABC123")
  assert (out.agreement.ends_on, out.agreement.amount) == ("2029-09-01", 4990)
  assert [(o.due_on, o.amount) for o in of_kind(out, "first_payment")] == [("2026-09-01", 50000)]
  assert not of_kind(out, "residual")
  assert len(of_kind(out, "payment")) == 13
  assert out.deadlines == [DeadlineDraft("end", "Leasingavtal Volvo XC40 ABC123 löper ut", "2029-09-01", "normal", ["ends_on"])]


class TestLoan:
  LOAN = payload(
    lender_name="Almi Stockholm AB",
    principal=500000,
    currency="SEK",
    interest_rate=11.1,
    term_months=60,
    disbursed_on="2026-02-02",
    amortisation_free_months=12,
    instalment_amount=10417,
    instalment_frequency="månadsvis",
    loan_number="500050956",
  )

  def test_estimates_interest_on_the_remaining_principal_schedules_amortisation_after_the_free_months_and_dates_the_maturity(self) -> None:
    out = derive("agreement.loan", self.LOAN)
    agreement = out.agreement
    assert (agreement.kind, agreement.title, agreement.principal) == ("loan", "Lån 500050956", 500000)
    assert (agreement.interest_rate, agreement.amount, agreement.period, agreement.ends_on) == (Decimal("11.1"), 10417, "monthly", "2031-02-02")
    interest = of_kind(out, "interest")
    assert (interest[0].due_on, interest[0].amount, interest[0].estimate) == ("2026-08-02", 4625, True)
    amortisation = of_kind(out, "amortisation")
    assert (amortisation[0].due_on, amortisation[0].amount, amortisation[0].estimate) == ("2027-03-02", 10417, False)
    # Interest after the first instalment is charged on what remains.
    assert [o.amount for o in interest if o.due_on == "2027-04-02"] == [Decimal("4528.64")]
    assert out.deadlines == [
      DeadlineDraft("maturity", "Lån 500050956 förfaller till slutbetalning", "2031-02-02", "important", ["maturity_on"]),
      DeadlineDraft("amortisation_start", "Amorteringen på lånet 500050956 börjar", "2027-03-02", "normal", ["disbursed_on", "amortisation_free_months"]),
    ]

  def test_computes_the_instalment_from_the_principal_and_term_when_none_is_printed_and_reads_a_quarterly_rhythm(self) -> None:
    quarterly = payload(
      lender_name="Banken AB", principal=120000, interest_rate=6, term_months=24, disbursed_on="2026-01-15", instalment_frequency="kvartalsvis"
    )
    out = derive("agreement.loan", quarterly)
    assert (out.agreement.amount, out.agreement.period) == (15000, "quarterly")
    first = of_kind(out, "amortisation")[0]
    assert (first.due_on, first.amount, first.estimate) == ("2026-10-15", 15000, True)
    assert [o.amount for o in of_kind(out, "interest") if o.due_on == "2026-10-15"] == [1350]

  def test_treats_a_convertible_with_compounding_interest_as_a_bullet_loan(self) -> None:
    convertible = payload(
      lender_name="Exempel Kapital AB",
      lender_org_number="5533557798",
      principal=400000,
      interest_rate=10,
      interest_terms="10% per year, compounded, added to the Loan; payable on Maturity Date or upon Conversion",
      term_months=24,
      disbursed_on="2025-10-13",
      maturity_on="2027-10-13",
      amortisation_free_months=24,
    )
    out = derive("agreement.loan", convertible)
    assert (out.agreement.amount, out.agreement.period, out.agreement.principal, out.agreement.ends_on) == (400000, "one_time", 400000, "2027-10-13")
    assert out.obligations == []
    assert out.deadlines == [DeadlineDraft("maturity", "Lån Exempel Kapital AB förfaller till slutbetalning", "2027-10-13", "important", ["maturity_on"])]
    soon = derive("agreement.loan", convertible, today="2027-06-01")
    assert soon.obligations == [ObligationDraft("amortisation", "2027-10-13", Decimal(400000), "SEK", estimate=True, fields=["principal", "maturity_on"])]

  def test_waits_for_the_principal_before_scheduling_anything(self) -> None:
    out = derive("agreement.loan", self.LOAN, "principal")
    assert out.obligations == []
    assert out.waiting_on == ["principal"]


class TestSubscription:
  def test_bills_per_period_from_the_start_reads_the_notice_period_out_of_prose_and_marks_automatic_renewal(self) -> None:
    subscription = payload(
      provider_name="Fortnox AB",
      service_description="Fortnox Bokföring",
      fee_amount=299,
      fee_period="monthly",
      starts_on="2026-03-10",
      ends_on="2027-03-09",
      notice_period="3 månader före bindningstidens slut",
      auto_renewal="yes",
    )
    out = derive("agreement.subscription", subscription)
    agreement = out.agreement
    assert (agreement.kind, agreement.title, agreement.amount) == ("subscription", "Abonnemang Fortnox Bokföring", 299)
    assert (agreement.period, agreement.notice_months, agreement.renewal_terms) == ("monthly", 3, "Förlängs automatiskt")
    months = ["2026-08", "2026-09", "2026-10", "2026-11", "2026-12", "2027-01", "2027-02"]
    assert [o.due_on for o in out.obligations] == [f"{month}-10" for month in months]
    end = "Bindningstiden för abonnemanget Fortnox Bokföring går ut, förlängs annars automatiskt"
    assert out.deadlines == [
      DeadlineDraft("notice", "Sista dag att säga upp abonnemanget Fortnox Bokföring", "2026-12-09", "important", ["ends_on", "notice_period"]),
      DeadlineDraft("end", end, "2027-03-09", "normal", ["ends_on"]),
    ]

  def test_anchors_on_today_when_no_start_date_is_printed_and_bills_a_one_time_fee_once(self) -> None:
    yearly = payload(provider_name="Domänbolaget", service_description="domän", fee_amount=1200, fee_period="yearly")
    assert [o.due_on for o in derive("agreement.subscription", yearly).obligations] == [TODAY, "2027-09-15"]
    once = payload(provider_name="X", service_description="licens", fee_amount=5000, fee_period="one_time", starts_on="2026-10-01")
    assert derive("agreement.subscription", once).obligations == [
      ObligationDraft("payment", "2026-10-01", Decimal(5000), "SEK", estimate=False, fields=["fee_amount", "fee_period", "starts_on"])
    ]


class TestPhase6Kinds:
  def test_schedules_insurance_premiums_per_period_with_renewal_and_notice_dates(self) -> None:
    insurance = payload(
      insurer_name="Trygg AB",
      policy_number="P-1",
      premium_amount=3720,
      premium_period="quarterly",
      starts_on="2026-01-01",
      ends_on="2026-12-31",
      notice_months=1,
      auto_renewal="yes",
    )
    out = derive("agreement.insurance", insurance)
    agreement = out.agreement
    assert (agreement.kind, agreement.title, agreement.amount) == ("insurance", "Försäkring P-1", 3720)
    assert (agreement.period, agreement.renewal_terms, agreement.notice_months) == ("quarterly", "Förnyas automatiskt", 1)
    assert [(o.kind, o.due_on, o.amount, o.estimate) for o in out.obligations] == [("payment", "2026-10-01", 3720, False)]
    assert [(d.key, d.due_on, d.title) for d in out.deadlines] == [
      ("notice", "2026-11-30", "Sista dag att säga upp försäkringen P-1"),
      ("end", "2026-12-31", "Försäkring P-1 förnyas"),
    ]

  def test_keeps_salary_out_of_expected_payments_and_watches_a_probation_end(self) -> None:
    employment = payload(
      employee_name="Alice Jönsson", monthly_salary=42000, starts_on="2026-09-01", ends_on="2027-02-28", employment_form="probation", notice_months=1
    )
    out = derive("agreement.employment", employment)
    agreement = out.agreement
    assert (agreement.kind, agreement.title) == ("employment", "Anställningsavtal Alice Jönsson")
    assert (agreement.counterparty.name, agreement.counterparty.org_number) == ("Alice Jönsson", None)
    assert (agreement.amount, agreement.period) == (42000, "monthly")
    assert out.obligations == []
    assert out.deadlines == [DeadlineDraft("end", "Provanställningen för Alice Jönsson går ut", "2027-02-28", "important", ["ends_on"])]

  def test_expects_an_investment_to_arrive_at_closing_and_a_customer_fee_to_arrive_each_period(self) -> None:
    investment = payload(
      investor_name="Exempel Invest AB", investor_org_number="5533557798", investment_amount=400000, closing_on="2026-10-13", signed_on="2026-09-10"
    )
    out = derive("agreement.investment", investment)
    fields = ["investment_amount", "closing_on"]
    assert out.obligations == [ObligationDraft("payment", "2026-10-13", Decimal(400000), "SEK", estimate=False, fields=fields, direction="in")]
    assert (out.deadlines[0].key, out.deadlines[0].title) == ("closing", "Tillträde för investeringen Exempel Invest AB")

    customer = payload(customer_name="Kund AB", service_description="Bokföring", fee_amount=2500, fee_period="monthly", starts_on="2026-08-01")
    out = derive("agreement.customer", customer)
    assert (out.agreement.kind, out.agreement.title, out.agreement.period) == ("customer", "Kundavtal Kund AB", "monthly")
    assert {o.direction for o in out.obligations} == {"in"}
    assert [o.due_on for o in out.obligations][:3] == ["2026-08-01", "2026-09-01", "2026-10-01"]

  def test_files_an_adherence_agreement_under_the_joining_party_not_as_a_second_copy_of_the_main_agreement(self) -> None:
    adherence = payload(
      parties_summary="Partnerbolaget AB ansluter",
      company_name="Exempelbolaget AB",
      adherence="yes",
      adhering_party_name="Partnerbolaget AB",
      adhering_party_org_number="5522446680",
    )
    agreement = derive("agreement.shareholder", adherence).agreement
    assert (agreement.kind, agreement.title) == ("shareholder", "Anslutningsavtal Partnerbolaget AB till aktieägaravtal Exempelbolaget AB")
    joining = agreement.counterparty
    assert (joining.name, joining.org_number, joining.hint) == ("Partnerbolaget AB", "5522446680", None)
    investment = payload(investor_name="Partnerbolaget AB", investment_amount=1000000, adherence="yes")
    assert derive("agreement.investment", investment).agreement.title == "Investering Partnerbolaget AB (anslutning)"

  def test_shows_a_counterparty_name_that_is_under_review_as_a_hint_never_as_a_source(self) -> None:
    loan = payload(
      lender_name="Exempel Kapital AB",
      lender_org_number="5533557798",
      principal=400000,
      disbursed_on="2025-10-13",
      interest_terms="10% compounded, added to the loan",
    )
    agreement = derive("agreement.loan", loan, "lender_name").agreement
    # The hint names the title; the settled name stays None so no party is made from a disputed reading.
    assert agreement.title == "Lån Exempel Kapital AB"
    assert (agreement.counterparty.name, agreement.counterparty.org_number, agreement.counterparty.hint) == (None, "5533557798", "Exempel Kapital AB")
    assert "lender_name" not in agreement.sources

  def test_records_a_shareholders_agreement_and_any_other_agreement_without_inventing_payments(self) -> None:
    shareholders = derive("agreement.shareholder", payload(parties_summary="A och B", company_name="Exempelbolaget AB", effective_on="2026-01-01"))
    agreement = shareholders.agreement
    assert (agreement.kind, agreement.title, agreement.starts_on, agreement.amount) == (
      "shareholder",
      "Aktieägaravtal Exempelbolaget AB",
      "2026-01-01",
      None,
    )
    assert shareholders.obligations == []
    other = derive("agreement.other", payload(counterparty_name="Sting", subject="Core-programmet", amount=0, ends_on="2026-12-31", notice_months=2))
    assert (other.agreement.kind, other.agreement.title, other.agreement.period) == ("other", "Avtal Sting", "one_time")
    assert other.obligations == []
    assert [d.key for d in other.deadlines] == ["notice", "end"]
    assert other.waiting_on == []


@pytest.mark.parametrize(("prose", "period"), [("per year", "yearly"), ("per år", "monthly"), ("årligen", "monthly")])
def test_the_rhythm_reads_swedish_yearly_prose_as_monthly_as_accounted_does(prose: str, period: str) -> None:
  loan = payload(principal=120000, term_months=24, disbursed_on="2026-01-15", instalment_frequency=prose)
  assert derive("agreement.loan", loan).agreement.period == period
