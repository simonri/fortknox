"""Port of src/lib/customer-loss/__tests__/amounts.test.ts (14 cases) and business-event.test.ts (3)."""

import re
from decimal import Decimal
from typing import Any

from api.invoices.customer_loss_amounts import (
  OpenClaim,
  RecoveryPlan,
  booked_ore_on_ledger,
  confirmed_lines,
  doubtful_lines,
  live_rows,
  open_vat_by_account,
  output_vat_rate,
  reached_ledger_as_receivable,
  receivable_basis,
  recovery_lines,
  recovery_shares,
  reserve_outstanding,
  reserve_target,
  total_vat,
  vat_shares_of_part,
)
from api.invoices.customer_loss_record import customer_loss_business_event
from api.invoices.customer_loss_write_off import decision_id
from api.money import round_ore, sum_ore

D = Decimal
INVOICE = "11111111-1111-4111-8111-111111111111"


def ledger(account: str, debit: Any, credit: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": D(str(debit)), "credit_amount": D(str(credit))}


# 25 %: 1000 + 250, 12 %: 500 + 60. Total 1810.
MIXED = [ledger("1510", 1810, 0), ledger("3001", 0, 1000), ledger("2611", 0, 250), ledger("3002", 0, 500), ledger("2621", 0, 60)]


def share(account: str, rate: int, vat: Any, base: Any) -> dict[str, Any]:
  return {"account": account, "rate": rate, "vat": D(str(vat)), "base": D(str(base))}


def tuples(lines: list[dict[str, Any]]) -> list[tuple[str, Decimal, Decimal]]:
  return [(x["account_number"], x["debit_amount"], x["credit_amount"]) for x in lines]


def balanced(lines: list[dict[str, Any]]) -> bool:
  same = sum_ore([x["debit_amount"] for x in lines]) == sum_ore([x["credit_amount"] for x in lines])
  return same and all(x["debit_amount"] >= 0 and x["credit_amount"] >= 0 for x in lines)


def decision(row_id: str, kind: str, **values: Any) -> dict[str, Any]:
  zeros = dict.fromkeys(("amount", "net_amount", "vat_amount", "reserve_released"), D(0))
  return {"id": row_id, "kind": kind, **zeros, "vat_by_rate": [], "reverses_id": None, "journal_entry_id": "je", **values}


def recovery(amount: Any, shares: list[dict[str, Any]]) -> RecoveryPlan:
  taken, vat = D(str(amount)), total_vat(shares)
  return RecoveryPlan(amount=taken, received=taken, net=round_ore(taken - vat), vat=vat, shares=shares)


def test_maps_the_domestic_output_vat_accounts_to_their_rates_and_nothing_else() -> None:
  assert [output_vat_rate(a) for a in ("2611", "2621", "2631")] == [25, 12, 6]
  # vilande (in no ruta until moved), reverse charge (ruta 30), input VAT, revenue.
  assert [output_vat_rate(a) for a in ("2618", "2614", "2641", "3001")] == [None] * 4


class TestOpenVatPerAccountNetOfCreditNotes:
  def test_nets_a_credit_note_per_rate_to_the_ore(self) -> None:
    credit_note = [ledger("1510", 0, 362), ledger("3001", 200, 0), ledger("2611", 50, 0), ledger("3002", 100, 0), ledger("2621", 12, 0)]
    assert open_vat_by_account(MIXED, credit_note) == {"2611": 200, "2621": 48}
    assert receivable_basis(MIXED, credit_note) == 1448

  def test_has_no_vat_share_for_reverse_charge_export_or_exempt_invoices(self) -> None:
    open_vat = open_vat_by_account([ledger("1510", 1000, 0), ledger("3308", 0, 1000)], [])
    assert open_vat == {}
    assert vat_shares_of_part(open_vat, D(1000), D(1000)) == []
    assert reserve_target(OpenClaim(D(600), vat_shares_of_part({}, D(1000), D(600)))) == 600

  def test_knows_whether_the_invoice_reached_the_ledger_as_a_receivable(self) -> None:
    assert reached_ledger_as_receivable(MIXED)
    # Kontantmetoden: the payment voucher books the sale straight against the bank.
    assert not reached_ledger_as_receivable([ledger("1930", 1250, 0), ledger("3001", 0, 1000), ledger("2611", 0, 250)])
    # Skatteverket's share and the reserve are no kundfordran.
    assert not reached_ledger_as_receivable([ledger("1513", 1250, 0), ledger("1519", 10, 0)])
    # A year-end carry puts the full claim on 1510 and counts as booked.
    assert reached_ledger_as_receivable([ledger("1510", 1250, 0), ledger("3001", 0, 1000), ledger("2611", 0, 250)])

  def test_reads_the_oresavrundning_the_invoice_and_its_credit_notes_booked_on_3740_as_a_credit(self) -> None:
    up = [ledger("1510", 1000, 0), ledger("3001", 0, "799.80"), ledger("2611", 0, "199.95"), ledger("3740", 0, "0.25")]
    down = [ledger("1510", 1000, 0), ledger("3740", "0.4", 0), ledger("3001", 0, "800.32"), ledger("2611", 0, "200.08")]
    assert booked_ore_on_ledger(up, []) == D("0.25")
    assert booked_ore_on_ledger(down, []) == D("-0.4")
    assert booked_ore_on_ledger(MIXED, []) == 0
    # A whole credit note mirrors the öre and leaves none.
    mirror = [ledger("1510", 0, 1000), ledger("3001", "799.8", 0), ledger("2611", "199.95", 0), ledger("3740", "0.25", 0)]
    assert booked_ore_on_ledger(up, mirror) == 0


class TestVatShareOfTheOpenPart:
  OPEN = open_vat_by_account(MIXED, [])

  def test_takes_the_whole_vat_when_the_whole_claim_is_open(self) -> None:
    assert vat_shares_of_part(self.OPEN, D(1810), D(1810)) == [share("2611", 25, 250, 1000), share("2621", 12, 60, 500)]

  def test_takes_the_same_proportion_of_every_rate_after_a_partial_payment(self) -> None:
    shares = vat_shares_of_part(self.OPEN, D(1810), D(905))
    assert shares == [share("2611", 25, 125, 500), share("2621", 12, 30, 250)]
    assert reserve_target(OpenClaim(D(905), shares)) == 750

  def test_rounds_each_share_to_the_ore(self) -> None:
    # 250 * 333.33 / 1810 = 46.0400..., 60 * 333.33 / 1810 = 11.0496...
    assert vat_shares_of_part(self.OPEN, D(1810), D("333.33")) == [share("2611", 25, "46.04", "184.16"), share("2621", 12, "11.05", "92.08")]


def test_counts_reserves_releases_and_the_konstaterad_release_ignoring_annulled_decisions() -> None:
  rows = [
    decision("a", "doubtful", net_amount=D(800)),
    decision("b", "reversed_doubtful", net_amount=D(200)),
    decision("c", "doubtful", net_amount=D(100)),
    decision("d", "annulled", reverses_id="c", net_amount=D(100)),
  ]
  assert [r["id"] for r in live_rows(rows)] == ["a", "b"]
  assert reserve_outstanding(rows) == 600
  assert reserve_outstanding([*rows, decision("e", "confirmed", reserve_released=D(600))]) == 0


def test_reports_back_exactly_the_written_off_vat_per_rate_over_several_partial_recoveries() -> None:
  confirmed = decision(
    "g",
    "confirmed",
    amount=D("999.99"),
    net_amount=D("814.26"),
    vat_amount=D("185.73"),
    vat_by_rate=[share("2611", 25, "150.01", "600.04"), share("2621", 12, "35.72", "297.67")],
  )
  prior: list[dict[str, Any]] = []
  for index in range(3):
    amount = D("333.33")
    shares, left = recovery_shares(confirmed, prior, amount)
    assert amount <= left
    plan = recovery(amount, shares)
    prior.append(decision(f"h{index}", "recovered", amount=amount, vat_amount=plan.vat, net_amount=plan.net, vat_by_rate=shares))
    assert balanced(recovery_lines(plan, payment_account="1930", tag="1042"))
  per_account = {a: sum_ore([s["vat"] for r in prior for s in r["vat_by_rate"] if s["account"] == a]) for a in ("2611", "2621")}
  assert per_account == {"2611": D("150.01"), "2621": D("35.72")}
  assert recovery_shares(confirmed, prior, D("0.01"))[1] == 0


class TestVoucherLines:
  def test_books_befarad_on_6352_1519(self) -> None:
    assert tuples(doubtful_lines(D(750), "1042")) == [("6352", 750, 0), ("1519", 0, 750)]

  def test_books_konstaterad_on_6351_and_26xx_against_1510_and_releases_the_reserve(self) -> None:
    shares = vat_shares_of_part(open_vat_by_account(MIXED, []), D(1810), D(905))
    lines = confirmed_lines(amount=D(905), shares=shares, reserve=D(750), receivable_account="1510", tag="1042")
    assert tuples(lines) == [("6351", 750, 0), ("2611", 125, 0), ("2621", 30, 0), ("1510", 0, 905), ("1519", 750, 0), ("6352", 0, 750)]
    assert balanced(lines)
    assert [x["line_description"] for x in lines] == [
      "Konstaterad kundförlust faktura 1042",
      "Minskad utgående moms 25 % kundförlust faktura 1042",
      "Minskad utgående moms 12 % kundförlust faktura 1042",
      "Konstaterad kundförlust faktura 1042",
      "Återförd befarad kundförlust faktura 1042",
      "Återförd befarad kundförlust faktura 1042",
    ]

  def test_books_a_recovery_on_3950_and_26xx(self) -> None:
    lines = recovery_lines(recovery(125, [share("2611", 25, 25, 100)]), payment_account="1930", tag="1042")
    assert tuples(lines) == [("1930", 125, 0), ("3950", 0, 100), ("2611", 0, 25)]
    assert [x["line_description"] for x in lines][1:] == [
      "Återvunnen kundförlust faktura 1042",
      "Utgående moms 25 % återvunnen kundförlust faktura 1042",
    ]


def test_a_decision_id_is_deterministic_per_invoice_kind_and_ordinal_in_uuid_version_5_layout() -> None:
  # The TS's own answer, recorded with node.
  assert decision_id(INVOICE, "confirmed", 0) == "3c3921d8-88dd-5d92-8fde-43cd482f7d16"
  assert len({decision_id(INVOICE, "confirmed", 0), decision_id(INVOICE, "confirmed", 1), decision_id(INVOICE, "doubtful", 0)}) == 3
  assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", decision_id(INVOICE, "doubtful", 7))


class TestCustomerLossBusinessEvent:
  SUBJECT = "00000000-0000-4000-8000-000000000a01"

  def test_records_a_konstaterad_write_off_with_its_moms_dated_the_decision(self) -> None:
    event = customer_loss_business_event(self.SUBJECT, entry_date="2026-10-15", amount=D(1250), vat=D(250))
    assert event.pop("mappingVersion").startswith("se.customer-loss-lines@")
    assert event == {
      "kind": "sale.customer_loss",
      "category": None,
      "occurredOn": "2026-10-15",
      "subject": {"type": "invoice", "id": self.SUBJECT},
      "currency": "SEK",
      "amount": 1250,
      "amountSek": 1250,
      "taxAmounts": [{"tax": "vat", "treatment": None, "amount_sek": 250}],
      "evidence": {},
      "jurisdiction": "SE",
    }

  def test_keeps_amounts_as_magnitudes_and_names_the_evidence_document(self) -> None:
    document = "00000000-0000-4000-8000-000000000d01"
    event = customer_loss_business_event(self.SUBJECT, entry_date="2026-10-15", amount=D(-400), vat=D(-80), evidence_document_id=document)
    assert event["amount"] == 400
    assert event["taxAmounts"] == [{"tax": "vat", "treatment": None, "amount_sek": 80}]
    assert event["evidence"] == {"document_id": document}

  def test_states_no_moms_for_a_befarad_reserve_which_books_none(self) -> None:
    assert customer_loss_business_event(self.SUBJECT, entry_date="2026-10-15", amount=D(1000), vat=D(0))["taxAmounts"] == []
