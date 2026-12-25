"""Ports of src/lib/collections/__tests__/settlement-posting.test.ts and settlement-samples.test.ts: the payout planner, and the
provider's test payouts of 2026-10-14 (recorded from Node, parity/invoicing) through it."""

import gzip
import json
from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from api.invoices.collections_settlement_posting import (
  ChosenAccounts,
  CollectedCapitalInput,
  SettlementDraftRow,
  SettlementHeld,
  SettlementLineInput,
  SettlementPlan,
  SettlementPlanInput,
  SettlementPlanIssue,
  SettlementVoucher,
  WaitsFor,
  plan_settlement_voucher,
)
from api.money import sum_ore

CASE_A = "case-a"
CASE_B1 = "case-b1"
CASE_B2 = "case-b2"

type Rows = list[tuple[str, Decimal, Decimal]]


def dec(value: Any) -> Decimal:
  return Decimal(str(value))


def line(position: int, kind: str, amount: Any, *cases: str, tax: Any = 0, recipient: str = "creditor", **values: Any) -> SettlementLineInput:
  return SettlementLineInput(
    position=position,
    kind=kind,
    in_payout=values.pop("in_payout", kind != "informational"),
    recipient=recipient,
    amount=dec(amount),
    tax_amount=dec(tax),
    case_ids=cases,
    **values,
  )


def collected(payment_id: str, case_id: str, capital: Any, **values: Any) -> CollectedCapitalInput:
  return CollectedCapitalInput(
    **{"id": payment_id, "case_id": case_id, "capital_paid": dec(capital), "status": "booked", "paid_at": "2026-09-27", "settlement_id": None, **values}
  )


PRINCIPAL = line(0, "principal", 1000, CASE_A)
COMMISSION = line(1, "agency_commission", 125, tax="31.25", recipient="agency")
VAT = line(2, "agency_fee_vat", "31.25", recipient="agency")
FEE_WITH_VAT = line(1, "fee_charged_to_creditor", 125, tax="31.25", recipient="agency")
BASE = SettlementPlanInput(
  settlement_id="stl-1",
  amount=dec("843.75"),
  currency="SEK",
  payment_date="2026-10-01",
  provider_status_ok=True,
  lines=[PRINCIPAL, COMMISSION, VAT],
  collected=[collected("c1", CASE_A, 1000)],
  clearing_account="1689",
  payout_account="1930",
  vat_registered=True,
  vat_invoice_accepted=True,
)


def plan(**values: Any) -> SettlementPlan:
  if "amount" in values:
    values["amount"] = dec(values["amount"])
  return plan_settlement_voucher(replace(BASE, **values))


def held(result: SettlementPlan) -> SettlementHeld:
  assert isinstance(result, SettlementHeld)
  return result


def voucher(result: SettlementPlan) -> SettlementVoucher:
  assert isinstance(result, SettlementVoucher), result
  return result


def rows(result: SettlementPlan) -> Rows:
  """The voucher's (account, debit, credit), which must balance."""
  lines = voucher(result).lines
  assert sum(row["debit_amount"] for row in lines) == sum(row["credit_amount"] for row in lines) > 0
  return [(row["account_number"], row["debit_amount"], row["credit_amount"]) for row in lines]


def issues(result: SettlementPlan) -> list[tuple[str, int | None]]:
  return [(i.reason, i.position) for i in held(result).issues]


def chosen(source: SettlementLineInput, account: str | None = None, vat_account: str | None = None) -> SettlementLineInput:
  return replace(source, chosen=ChosenAccounts(account, vat_account))


def expected(*lines: tuple[str, Any, Any]) -> Rows:
  return [(account, dec(debit), dec(credit)) for account, debit, credit in lines]


BOOKED = expected(("1930", "843.75", 0), ("1689", 0, 1000), ("6062", 125, 0), ("2641", "31.25", 0))
VAT_AS_COST = expected(("1930", "843.75", 0), ("1689", 0, 1000), ("6062", 125, 0), ("6062", "31.25", 0))


class TestPlanSettlementVoucher:
  def test_books_the_payout_against_the_clearing_account_the_commission_and_the_vat_line_once(self) -> None:
    result = plan()
    assert rows(result) == BOOKED
    assert voucher(result).settles == ["c1"]
    assert [row["line_description"] for row in voucher(result).lines] == [
      "Utbetalning från inkassobolaget",
      "Inbetalt kapital",
      "Provision till inkassobolaget",
      "Moms på inkassobolagets avgifter",
    ]

  def test_books_the_vat_on_the_fee_line_itself_when_the_settlement_has_no_vat_line(self) -> None:
    result = plan(lines=[PRINCIPAL, COMMISSION])
    assert rows(result) == BOOKED
    assert voucher(result).lines[-1]["line_description"] == "Moms, Provision till inkassobolaget"

  def test_leaves_the_vat_to_a_person_while_the_settlement_is_not_accepted_as_a_vat_invoice_and_books_the_choice(self) -> None:
    blocked = held(plan(vat_invoice_accepted=False))
    assert blocked.reason == "vat_unconfirmed"
    assert blocked.issues == [SettlementPlanIssue("vat_unconfirmed", 2)]
    assert (blocked.line_accounts[2].account, blocked.line_accounts[2].suggested_account) == (None, "2641")
    assert rows(plan(vat_invoice_accepted=False, lines=[PRINCIPAL, COMMISSION, chosen(VAT, "6062")])) == VAT_AS_COST

  def test_asks_for_the_vat_account_of_a_fee_line_with_vat_on_it_and_books_the_choice_next_to_the_fee(self) -> None:
    assert issues(plan(vat_invoice_accepted=False, lines=[PRINCIPAL, FEE_WITH_VAT])) == [("vat_unconfirmed", 1)]
    assert rows(plan(vat_invoice_accepted=False, lines=[PRINCIPAL, chosen(FEE_WITH_VAT, vat_account="2641")])) == BOOKED

  def test_drafts_the_voucher_a_payout_held_only_by_the_vat_choice_will_book_and_the_choice_completes_it(self) -> None:
    draft = held(plan(vat_invoice_accepted=False)).draft
    assert draft == [
      SettlementDraftRow("1930", None, dec("843.75"), dec(0)),
      SettlementDraftRow("1689", None, dec(0), dec(1000)),
      SettlementDraftRow("6062", None, dec(125), dec(0)),
      SettlementDraftRow(None, WaitsFor(2, "account"), dec("31.25"), dec(0)),
    ]
    # Filling the waiting row with the choice gives the voucher the planner books for that choice.
    result = plan(vat_invoice_accepted=False, lines=[PRINCIPAL, COMMISSION, chosen(VAT, "6062")])
    assert [(row.account or "6062", row.debit, row.credit) for row in draft] == rows(result)

  def test_drafts_the_vat_row_of_a_fee_line_as_waiting_for_its_own_vat_account(self) -> None:
    draft = held(plan(vat_invoice_accepted=False, lines=[PRINCIPAL, FEE_WITH_VAT])).draft
    assert draft is not None
    assert draft[3] == SettlementDraftRow(None, WaitsFor(1, "vatAccount"), dec("31.25"), dec(0))

  def test_drafts_nothing_while_anything_but_a_persons_account_choice_holds_the_payout(self) -> None:
    unbalanced = held(plan(vat_invoice_accepted=False, amount=900))
    assert (unbalanced.reason, unbalanced.draft) == ("vat_unconfirmed", None)
    assert held(plan(lines=[*BASE.lines, line(3, "unknown", -5, recipient="agency")])).draft is None

  def test_books_the_vat_as_cost_for_a_company_that_is_not_vat_registered(self) -> None:
    assert rows(plan(vat_registered=False, vat_invoice_accepted=False)) == VAT_AS_COST

  @pytest.mark.parametrize(
    ("kind", "account", "side"),
    [
      ("interest_to_creditor", "8313", "credit"),
      ("fee_to_creditor", "3990", "credit"),
      ("cost_refund_to_creditor", "6062", "credit"),
      ("agency_commission", "6062", "debit"),
      ("fee_charged_to_creditor", "6062", "debit"),
      ("court_fee", "6062", "debit"),
      ("supplier_invoice_setoff", "2440", "debit"),
      ("excess_direct_payment", "2890", "debit"),
    ],
  )
  def test_each_kind_posts_to_its_account_on_its_side(self, kind: str, account: str, side: str) -> None:
    credit = side == "credit"
    amount = 1050 if credit else 950
    result = plan(amount=amount, lines=[PRINCIPAL, line(1, kind, 50, recipient="creditor" if credit else "agency")])
    assert rows(result) == expected(("1930", amount, 0), ("1689", 0, 1000), (account, 0 if credit else 50, 50 if credit else 0))

  def test_never_books_informational_lines_or_lines_outside_the_payout(self) -> None:
    result = plan(amount=1000, lines=[PRINCIPAL, line(1, "informational", "42.17", recipient="agency"), line(2, "fee_to_creditor", 60, in_payout=False)])
    assert rows(result) == expected(("1930", 1000, 0), ("1689", 0, 1000))
    assert [entry.booked for entry in result.line_accounts] == [True, False, False]

  def test_needs_a_person_for_an_unknown_line_a_chosen_account_books_on_the_side_of_its_recipient(self) -> None:
    unknown = line(1, "unknown", 10, recipient="tax_authority")
    assert held(plan(amount=990, lines=[PRINCIPAL, unknown])).reason == "unknown_line"
    result = plan(amount=990, lines=[PRINCIPAL, chosen(unknown, "6990")])
    assert rows(result) == expected(("1930", 990, 0), ("1689", 0, 1000), ("6990", 10, 0))

  def test_refuses_a_vat_amount_on_a_kind_that_carries_no_vat(self) -> None:
    result = plan(amount=700, lines=[PRINCIPAL, line(1, "court_fee", 300, tax=75, recipient="enforcement_authority")])
    assert issues(result) == [("vat_on_line_without_vat", 1)]

  def test_refuses_a_payout_that_differs_from_its_lines_by_one_ore(self) -> None:
    result = held(plan(amount="843.76"))
    assert result.reason == "unbalanced"
    assert result.details == {"linesTotal": dec("843.75"), "amount": dec("843.76"), "difference": dec("0.01")}

  def test_refuses_a_settlement_the_provider_marks_as_not_valid_in_another_currency_or_paying_out_nothing(self) -> None:
    assert held(plan(provider_status_ok=False)).reason == "provider_status"
    assert held(plan(currency="EUR")).reason == "currency"
    assert held(plan(amount=0)).reason == "non_positive_payout"

  def test_books_a_deducted_kind_the_provider_credits_back_on_the_credit_side(self) -> None:
    result = plan(amount=1125, lines=[PRINCIPAL, line(1, "agency_commission", -125, recipient="agency")])
    assert rows(result) == expected(("1930", 1125, 0), ("1689", 0, 1000), ("6062", 0, 125))

  def test_books_two_lines_of_one_kind_each_on_its_own_side_a_vat_debit_and_a_vat_credit(self) -> None:
    result = plan(
      amount=865,
      lines=[
        PRINCIPAL,
        line(1, "agency_commission", 100, recipient="agency"),
        line(2, "agency_fee_vat", 50, recipient="agency"),
        line(3, "agency_fee_vat", -15, recipient="agency"),
        line(4, "informational", 865),
      ],
    )
    assert rows(result) == expected(("1930", 865, 0), ("1689", 0, 1000), ("6062", 100, 0), ("2641", 50, 0), ("2641", 0, 15))

  def test_refuses_a_negative_amount_on_a_kind_paid_to_the_company_and_negative_vat(self) -> None:
    refund = held(plan(amount=950, lines=[PRINCIPAL, line(1, "cost_refund_to_creditor", -50)]))
    assert SettlementPlanIssue("unknown_line", 1) in refund.issues
    assert refund.draft is None
    vat = held(plan(amount="1156.25", lines=[PRINCIPAL, line(1, "agency_commission", -125, tax="-31.25", recipient="agency")]))
    assert SettlementPlanIssue("unknown_line", 1) in vat.issues

  @pytest.mark.parametrize(("vat_registered", "suggested"), [(True, "2641"), (False, "6062")])
  @pytest.mark.parametrize("vat_invoice_accepted", [True, False])
  def test_leaves_a_vat_line_the_payout_carries_no_fee_for_to_a_person(self, vat_registered: bool, suggested: str, vat_invoice_accepted: bool) -> None:
    pair = [line(2, "agency_fee_vat", 50, recipient="agency"), line(3, "agency_fee_vat", -40, recipient="agency")]
    shown = [line(0, "principal", 1900, CASE_A), line(1, "informational", 1890)]
    company: dict[str, Any] = {"amount": 1890, "vat_registered": vat_registered, "collected": [collected("c1", CASE_A, 1900)]}
    waiting = held(plan(**company, lines=[*shown, *pair], vat_invoice_accepted=vat_invoice_accepted))
    assert issues(waiting) == [("vat_unconfirmed", 2), ("vat_unconfirmed", 3)]
    assert (waiting.line_accounts[2].account, waiting.line_accounts[2].suggested_account) == (None, suggested)
    result = plan(**company, lines=[*shown, *(chosen(vat, "6062") for vat in pair)], vat_invoice_accepted=vat_invoice_accepted)
    assert rows(result) == expected(("1930", 1890, 0), ("1689", 0, 1900), ("6062", 50, 0), ("6062", 0, 40))


class TestPerCase:
  def test_needs_the_case_of_every_principal_line(self) -> None:
    assert held(plan(amount=1000, lines=[line(0, "principal", 1000)])).reason == "unknown_case"

  def test_waits_for_a_collected_payment_that_is_not_booked_yet(self) -> None:
    assert held(plan(collected=[collected("c1", CASE_A, 1000, status="pending")])).reason == "collected_payment_unbooked"

  def test_refuses_a_principal_the_booked_collected_payments_do_not_add_up_to(self) -> None:
    result = held(plan(collected=[collected("c1", CASE_A, 900)]))
    assert result.reason == "case_mismatch"
    assert result.details["caseMismatch"] == [{"caseIds": [CASE_A], "principal": 1000, "available": 900}]

  def test_settles_the_first_payments_in_payment_order_leaving_a_later_one_for_the_next_payout(self) -> None:
    payments = [
      collected("c3", CASE_A, 200, paid_at="2026-09-29"),
      collected("c1", CASE_A, 400, paid_at="2026-09-20"),
      collected("c2", CASE_A, 600, paid_at="2026-09-25"),
    ]
    assert voucher(plan(collected=payments)).settles == ["c1", "c2"]

  def test_leaves_out_payments_another_payout_already_settled_and_payments_made_after_the_payout(self) -> None:
    payments = [collected("old", CASE_A, 1000, settlement_id="stl-0"), collected("late", CASE_A, 1000, paid_at="2026-10-02")]
    assert held(plan(collected=payments)).reason == "case_mismatch"
    # A payment this payout already claimed stays claimable (re-planning is idempotent).
    assert voucher(plan(collected=[collected("c1", CASE_A, 1000, settlement_id="stl-1")])).settles == ["c1"]

  def test_matches_a_line_on_merged_cases_against_the_payments_of_all_of_them(self) -> None:
    payments = [collected("b1", CASE_B1, 300), collected("b2", CASE_B2, 500), collected("a", CASE_A, 800)]
    result = voucher(plan(amount=800, lines=[line(0, "principal", 800, CASE_B2, CASE_B1)], collected=payments))
    assert sorted(result.settles) == ["b1", "b2"]

  def test_never_counts_one_collected_payment_for_two_lines(self) -> None:
    lines = [PRINCIPAL, line(1, "principal", 1000, CASE_A, CASE_B1)]
    # Only 1000 was collected in all: the clearing account must not be credited 2000.
    short = plan(amount=2000, lines=lines, collected=[collected("a", CASE_A, 1000), collected("b", CASE_B1, "0.01", status="pending")])
    assert [position for _, position in issues(short)] == [1]
    enough = [
      collected("a1", CASE_A, 1000, paid_at="2026-09-20"),
      collected("a2", CASE_A, 400, paid_at="2026-09-21"),
      collected("b", CASE_B1, 600, paid_at="2026-09-22"),
    ]
    assert sorted(voucher(plan(amount=2000, lines=lines, collected=enough)).settles) == ["a1", "a2", "b"]

  def test_reconciles_each_case_on_its_own(self) -> None:
    # The sums agree in total but not per case.
    payments = [collected("a", CASE_A, 1100), collected("b", CASE_B1, 400)]
    result = plan(amount=1500, lines=[PRINCIPAL, line(1, "principal", 500, CASE_B1)], collected=payments)
    assert held(result).reason == "case_mismatch"
    assert [position for _, position in issues(result)] == [0, 1]


# ── The provider's test payouts of 2026-10-14 (settlement-samples.test.ts) ───────────────────────────────────────
# Each case's capital was booked as a collected payment (step C) before the payout; the settlement is not accepted as a VAT invoice.

_RECORDED = Path(__file__).parents[1] / "parity/invoicing/collections_settlement_samples.expected.json.gz"
_SAMPLES: dict[str, Any] = json.loads(gzip.decompress(_RECORDED.read_bytes()), parse_float=Decimal)["cases"][0]["result"]
SAMPLES: list[dict[str, Any]] = _SAMPLES["settlements"]
MULTI_CLAIM: dict[str, Any] = _SAMPLES["multiClaim"]

COMPANIES = pytest.mark.parametrize(("vat_registered", "vat_account"), [(True, "2641"), (False, "6062")], ids=["vat-registered", "not-vat-registered"])


def positions_of(settlement: Mapping[str, Any], kind: str) -> list[int]:
  return [position for position, row in enumerate(settlement["lines"]) if row["kind"] == kind]


def sum_of(settlement: Mapping[str, Any], kind: str) -> Decimal:
  return sum_ore([row["amount"] for row in settlement["lines"] if row["kind"] == kind])


PLAIN = [s for s in SAMPLES if all(row["kind"] in ("principal", "informational") for row in s["lines"])]
WITH_VAT = [s for s in SAMPLES if positions_of(s, "agency_fee_vat")]


def by_ref(settlements: list[dict[str, Any]]) -> Any:
  return pytest.mark.parametrize("settlement", settlements, ids=[s["settlementRef"] for s in settlements])


def own_case(row: Mapping[str, Any]) -> list[str]:
  return [f"case-{row['caseRef']}"] if row["caseRef"] else []


def sample_plan(
  settlement: Mapping[str, Any],
  vat_registered: bool,
  choices: Mapping[int, str] | None = None,
  *,
  cases_of: Any = own_case,
  payments: list[CollectedCapitalInput] | None = None,
) -> SettlementPlan:
  if payments is None:
    principal: dict[str, Decimal] = {}
    for row in settlement["lines"]:
      if row["kind"] == "principal" and row["caseRef"]:
        principal[row["caseRef"]] = principal.get(row["caseRef"], Decimal(0)) + dec(row["amount"])
    payments = [collected(f"collected-{ref}", f"case-{ref}", capital, paid_at="2026-10-08") for ref, capital in principal.items()]
  picked = choices or {}
  lines = [
    line(
      position,
      row["kind"],
      row["amount"],
      *cases_of(row),
      tax=row["taxAmount"],
      recipient=row["recipient"],
      in_payout=row["inPayout"],
      chosen=ChosenAccounts(picked[position]) if position in picked else None,
    )
    for position, row in enumerate(settlement["lines"])
  ]
  return plan(
    settlement_id=f"stl-{settlement['settlementRef']}",
    amount=settlement["amount"],
    currency=settlement["currency"],
    payment_date=settlement["paymentDate"],
    provider_status_ok=settlement["statusOk"],
    lines=lines,
    collected=payments,
    vat_registered=vat_registered,
    vat_invoice_accepted=False,
  )


class TestProviderTestPayouts:
  def test_are_nine_five_of_principal_and_payout_only_four_with_the_vat_pair(self) -> None:
    assert len(SAMPLES) == 9
    assert [s["settlementRef"] for s in PLAIN] == ["1000000216", "1000000217", "1000000218", "1000000219", "1000000224"]
    assert [s["settlementRef"] for s in WITH_VAT] == ["1000000220", "1000000221", "1000000222", "1000000223"]
    for settlement in WITH_VAT:
      assert [settlement["lines"][p]["amount"] for p in positions_of(settlement, "agency_fee_vat")] == [50, -40]

  @COMPANIES
  @by_ref(PLAIN)
  def test_a_plain_payout_books_on_its_own(self, settlement: dict[str, Any], vat_registered: bool, vat_account: str) -> None:
    result = sample_plan(settlement, vat_registered)
    assert rows(result) == expected(("1930", settlement["amount"], 0), ("1689", 0, sum_of(settlement, "principal")))
    assert voucher(result).settles == [f"collected-{settlement['lines'][0]['caseRef']}"]
    # The payout line is shown, never booked.
    assert [entry.booked for entry in result.line_accounts] == [row["kind"] != "informational" for row in settlement["lines"]]

  @COMPANIES
  @by_ref(WITH_VAT)
  def test_waits_for_a_person_to_place_the_vat_pair_then_books_it_as_chosen(self, settlement: dict[str, Any], vat_registered: bool, vat_account: str) -> None:
    pair = positions_of(settlement, "agency_fee_vat")
    waiting = held(sample_plan(settlement, vat_registered))
    # Nothing but the person's VAT choice holds it: the VAT lines are never booked on their own.
    assert waiting.reason == "vat_unconfirmed"
    assert issues(waiting) == [("vat_unconfirmed", position) for position in pair]
    for position in pair:
      entry = waiting.line_accounts[position]
      assert (entry.account, entry.suggested_account, entry.booked) == (None, vat_account, True)
    assert (waiting.details["amount"], waiting.details["difference"]) == (settlement["amount"], 0)

    # The voucher it will book, the VAT rows waiting: +50 a debit, -40 a credit.
    refund = sum_of(settlement, "cost_refund_to_creditor")
    placed = expected(("1930", settlement["amount"], 0), ("1689", 0, sum_of(settlement, "principal")), *([("6062", 0, refund)] if refund > 0 else []))
    assert waiting.draft == [
      *(SettlementDraftRow(account, None, debit, credit) for account, debit, credit in placed),
      SettlementDraftRow(None, WaitsFor(pair[0], "account"), dec(50), dec(0)),
      SettlementDraftRow(None, WaitsFor(pair[1], "account"), dec(0), dec(40)),
    ]
    result = sample_plan(settlement, vat_registered, dict.fromkeys(pair, vat_account))
    assert rows(result) == [*placed, *expected((vat_account, 50, 0), (vat_account, 0, 40))]
    assert voucher(result).settles == [f"collected-{settlement['lines'][0]['caseRef']}"]

  def test_1000000222_the_fees_paid_in_advance_come_back_as_a_credit_to_6062(self) -> None:
    [settlement] = [s for s in SAMPLES if s["settlementRef"] == "1000000222"]
    result = sample_plan(settlement, True, {3: "2641", 4: "2641"})
    assert rows(result) == expected(("1930", 7790, 0), ("1689", 0, 7500), ("6062", 0, 300), ("2641", 50, 0), ("2641", 0, 40))


# 1000000225: one payout over a merged case of three of the company's invoices and two claims that are not the company's. Each line's
# cases are found as the import finds them (settlements.ts): by the claim, else by the company's own invoice, else by the original
# invoices, every one of which must be the company's.
CASE_OF_CLAIM = {"205627": "case-11", "205628": "case-12", "205629": "case-13"}
CASE_OF_INVOICE = {f"qa-settle-inv-20261014-{n}": f"case-{n}" for n in (11, 12, 13)}


def merged_cases(row: Mapping[str, Any]) -> list[str]:
  by_case = CASE_OF_CLAIM.get(row["caseRef"] or "") or CASE_OF_INVOICE.get(row["invoiceRef"] or "")
  return [by_case] if by_case else [CASE_OF_INVOICE[ref] for ref in row["originalInvoiceRefs"] if ref in CASE_OF_INVOICE]


def multi_claim_plan(vat_registered: bool, choices: Mapping[int, str] | None = None, extra: Mapping[str, int] | None = None) -> SettlementPlan:
  others = extra or {}
  payments = [
    collected("collected-13", "case-13", 2500, paid_at="2026-10-08"),
    collected("collected-12", "case-12", 1500, paid_at="2026-10-08"),
    *(collected(f"collected-{ref}", f"case-{ref}", capital, paid_at="2026-10-08") for ref, capital in others.items()),
  ]
  cases_of = lambda row: own_case(row) if row["caseRef"] in others else merged_cases(row)  # noqa: E731
  return sample_plan(MULTI_CLAIM, vat_registered, choices, cases_of=cases_of, payments=payments)


class TestPayoutOverSeveralClaims:
  def test_is_ten_lines(self) -> None:
    assert [(row["kind"], row["amount"], row["inPayout"]) for row in MULTI_CLAIM["lines"]] == [
      ("principal", 2500, True),
      ("principal", 1500, True),
      ("principal", 10000, True),
      ("principal", 1000, True),
      ("cost_refund_to_creditor", 300, True),
      ("informational", 3990, False),
      ("informational", 9990, False),
      ("informational", 1290, False),
      ("agency_fee_vat", 150, True),
      ("agency_fee_vat", -120, True),
    ]
    # The payout lines are the payout; the VAT pair is three times the one-invoice pair.
    assert sum_of(MULTI_CLAIM, "informational") == MULTI_CLAIM["amount"]
    merged = ["case-11", "case-12", "case-13"]
    assert [merged_cases(row) for row in MULTI_CLAIM["lines"]] == [["case-13"], ["case-12"], [], [], [], merged, [], [], merged, merged]

  @COMPANIES
  def test_waits_for_a_person_the_capital_of_the_two_claims_that_are_not_the_companys_is_never_placed(self, vat_registered: bool, vat_account: str) -> None:
    result = held(multi_claim_plan(vat_registered))
    assert result.reason == "unknown_case"
    assert issues(result) == [("vat_unconfirmed", 8), ("vat_unconfirmed", 9), ("unknown_case", 2), ("unknown_case", 3)]
    # The merged case's capital matches its booked collected payments; nothing else is held.
    assert result.details == {"linesTotal": 15270, "amount": 15270, "difference": 0}
    # Not only a person's account choice holds it: no draft to fill in.
    assert result.draft is None
    assert [(e.position, e.account, e.suggested_account, e.booked) for e in result.line_accounts] == [
      *((position, "1689", None, True) for position in range(4)),
      (4, "6062", None, True),
      *((position, None, None, False) for position in (5, 6, 7)),
      (8, None, vat_account, True),
      (9, None, vat_account, True),
    ]
    # A person's VAT choice does not place capital the company has no case for.
    assert issues(multi_claim_plan(vat_registered, {8: vat_account, 9: vat_account})) == [("unknown_case", 2), ("unknown_case", 3)]

  @COMPANIES
  def test_were_the_two_claims_the_companys_own_cases_one_debit_of_the_whole_payout(self, vat_registered: bool, vat_account: str) -> None:
    result = multi_claim_plan(vat_registered, {8: vat_account, 9: vat_account}, {"203834": 10000, "203835": 1000})
    assert rows(result) == expected(
      ("1930", 15270, 0),
      ("1689", 0, 2500),
      ("1689", 0, 1500),
      ("1689", 0, 10000),
      ("1689", 0, 1000),
      ("6062", 0, 300),
      (vat_account, 150, 0),
      (vat_account, 0, 120),
    )
    # Each invoice's capital clears its own collected payment.
    assert voucher(result).settles == ["collected-13", "collected-12", "collected-203834", "collected-203835"]
