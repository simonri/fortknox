"""Ports of three src/lib/invoices/__tests__ files whose subjects were ported early: is-editable-draft.test.ts (7),
issuance-custom-lines.test.ts (10) and gron-teknik-claim.test.ts (20). The subjects are
api.invoices.drafts.is_editable_invoice_draft, api.invoices.service.parse_custom_issuance_lines and
api.invoices.gron_teknik_claim.evaluate_gron_teknik_claim. makeInvoice is tests/helpers.ts's, as a dict.
"""

from typing import Any

from api.invoices.drafts import is_editable_invoice_draft
from api.invoices.gron_teknik_claim import evaluate_gron_teknik_claim
from api.invoices.service import parse_custom_issuance_lines
from api.tests.parties.owner_fakes import encrypt_personnummer


def make_invoice(**overrides: Any) -> dict[str, Any]:
  """tests/helpers.ts makeInvoice."""
  return {
    "id": "invoice-1",
    "user_id": "user-1",
    "company_id": "company-1",
    "customer_id": "customer-1",
    "invoice_number": "F-2024001",
    "invoice_date": "2024-06-15",
    "due_date": "2024-07-15",
    "delivery_date": None,
    "status": "draft",
    "currency": "SEK",
    "exchange_rate": None,
    "exchange_rate_date": None,
    "subtotal": 10000,
    "subtotal_sek": None,
    "vat_amount": 2500,
    "vat_amount_sek": None,
    "total": 12500,
    "total_sek": None,
    "ore_rounding": None,
    "vat_treatment": "standard_25",
    "vat_rate": 25,
    "moms_ruta": "10",
    "your_reference": None,
    "our_reference": None,
    "notes": None,
    "reverse_charge_text": None,
    "credited_invoice_id": None,
    "document_type": "invoice",
    "converted_from_id": None,
    "paid_at": None,
    "paid_amount": None,
    "remaining_amount": 12500,
    "created_at": "2024-06-15T14:30:00Z",
    "updated_at": "2024-06-15T14:30:00Z",
    **overrides,
  }


# ============================================================
# is-editable-draft.test.ts
# ============================================================


class TestIsEditableInvoiceDraft:
  def test_allows_a_plain_draft_with_no_committed_verifikat(self) -> None:
    assert is_editable_invoice_draft({"status": "draft", "journal_entry_id": None, "is_self_billed": False}) is True

  def test_allows_a_draft_when_the_optional_fields_are_absent(self) -> None:
    assert is_editable_invoice_draft({"status": "draft"}) is True

  def test_blocks_any_non_draft_status(self) -> None:
    for status in ("sent", "paid", "cancelled", "credited", "overdue"):
      assert is_editable_invoice_draft({"status": status}) is False

  def test_blocks_a_draft_that_already_carries_a_committed_verifikat(self) -> None:
    assert is_editable_invoice_draft({"status": "draft", "journal_entry_id": "je-1", "is_self_billed": False}) is False

  def test_blocks_a_received_self_billed_document(self) -> None:
    assert is_editable_invoice_draft({"status": "draft", "journal_entry_id": None, "is_self_billed": True}) is False

  def test_blocks_a_credit_note_draft(self) -> None:
    assert is_editable_invoice_draft({"status": "draft", "journal_entry_id": None, "credited_invoice_id": "invoice-1"}) is False

  def test_allows_an_open_quote_draft_but_blocks_an_accepted_or_declined_one(self) -> None:
    assert is_editable_invoice_draft({"status": "draft", "quote_status": "open"}) is True
    assert is_editable_invoice_draft({"status": "draft", "quote_status": "accepted"}) is False
    assert is_editable_invoice_draft({"status": "draft", "quote_status": "declined"}) is False


# ============================================================
# issuance-custom-lines.test.ts
# ============================================================

BALANCED = [
  {"account_number": "1510", "debit_amount": 12500, "credit_amount": 0},
  {"account_number": "3001", "debit_amount": 0, "credit_amount": 10000},
  {"account_number": "2611", "debit_amount": 0, "credit_amount": 2500},
]


class TestParseCustomIssuanceLines:
  def test_passes_through_a_missing_body_as_no_lines(self) -> None:
    assert parse_custom_issuance_lines(None) == {"ok": True, "lines": None}

  def test_accepts_a_body_without_lines(self) -> None:
    assert parse_custom_issuance_lines({}) == {"ok": True, "lines": None}

  def test_accepts_balanced_lines(self) -> None:
    result = parse_custom_issuance_lines({"lines": BALANCED})
    assert result["ok"] is True
    assert len(result["lines"]) == 3

  def test_rejects_malformed_bodies_via_the_schema(self) -> None:
    result = parse_custom_issuance_lines({"lines": [{"account_number": "x", "debit_amount": -1}]})
    assert (result["ok"], result["error"]) == (False, "invalid_body")

  def test_rejects_fewer_than_two_lines(self) -> None:
    result = parse_custom_issuance_lines({"lines": [BALANCED[0]]})
    assert (result["ok"], result["error"]) == (False, "invalid_body")

  def test_rejects_unbalanced_lines(self) -> None:
    result = parse_custom_issuance_lines({"lines": [BALANCED[0], {"account_number": "3001", "debit_amount": 0, "credit_amount": 9999}]})
    assert (result["ok"], result["error"]) == (False, "unbalanced")

  def test_rejects_zero_debit_entries(self) -> None:
    result = parse_custom_issuance_lines(
      {
        "lines": [
          {"account_number": "1510", "debit_amount": 0, "credit_amount": 0},
          {"account_number": "3001", "debit_amount": 0, "credit_amount": 0},
        ]
      }
    )
    assert (result["ok"], result["error"]) == (False, "unbalanced")

  def test_rejects_sub_ore_payloads_whose_raw_sums_balance_but_rounded_sums_do_not(self) -> None:
    result = parse_custom_issuance_lines(
      {
        "lines": [
          {"account_number": "1510", "debit_amount": 0.004, "credit_amount": 0},
          {"account_number": "1930", "debit_amount": 0.004, "credit_amount": 0},
          {"account_number": "3001", "debit_amount": 0, "credit_amount": 0.008},
        ]
      }
    )
    assert (result["ok"], result["error"]) == (False, "unbalanced")

  def test_rejects_a_row_carrying_both_debit_and_credit(self) -> None:
    result = parse_custom_issuance_lines(
      {
        "lines": [
          {"account_number": "1510", "debit_amount": 100, "credit_amount": 50},
          {"account_number": "3001", "debit_amount": 0, "credit_amount": 50},
        ]
      }
    )
    assert result == {"ok": False, "error": "invalid_lines", "details": {"reason": "both_sides", "index": 0}}

  def test_rejects_29xx_interim_accounts(self) -> None:
    result = parse_custom_issuance_lines(
      {
        "lines": [
          {"account_number": "1510", "debit_amount": 12500, "credit_amount": 0},
          {"account_number": "2990", "debit_amount": 0, "credit_amount": 12500},
        ]
      }
    )
    assert result == {"ok": False, "error": "invalid_lines", "details": {"reason": "accrual_interim_account", "account": "2990"}}


# ============================================================
# gron-teknik-claim.test.ts
# ============================================================

# Synthetic test identity from Skatteverket's official example files.
PNR = "199110306645"
TODAY = "2026-09-30"


def line(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-labour",
    "invoice_id": "invoice-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Montage solceller",
    "quantity": 1,
    "unit": "st",
    "unit_price": 8000,
    "line_total": 8000,
    "vat_rate": 25,
    "vat_amount": 2000,
    "deduction_type": "gron_teknik",
    "deduction_amount": 1500,
    "labor_hours": 20,
    "work_type": "INSTALLATION_SOLCELLER",
    "housing_designation": "Exempelby 1:1",
    "apartment_number": None,
    "brf_org_number": None,
    "created_at": "2026-09-01T00:00:00Z",
    **overrides,
  }


def solar_items() -> list[dict[str, Any]]:
  """Skatteverket's SOLCELLER ärende: labour + material = 50 000 incl. moms, 1 000 övrigt."""
  return [
    line(),
    line(
      id="item-material",
      sort_order=1,
      description="Solpaneler och växelriktare",
      unit_price=32000,
      line_total=32000,
      vat_amount=8000,
      deduction_amount=6000,
      labor_hours=None,
    ),
    line(
      id="item-travel",
      sort_order=2,
      description="Resa",
      unit_price=800,
      line_total=800,
      vat_amount=200,
      deduction_type=None,
      deduction_amount=0,
      labor_hours=None,
      work_type=None,
      housing_designation=None,
    ),
  ]


def gron_invoice(overrides: dict[str, Any] | None = None, items: list[dict[str, Any]] | None = None) -> dict[str, Any]:
  return make_invoice(
    **{
      "status": "paid",
      "paid_at": "2026-09-15T10:00:00Z",
      "total": 51000,
      "subtotal": 40800,
      "vat_amount": 10200,
      "deduction_total": 7500,
      "paid_amount": 43500,
      "deduction_personnummer_encrypted": encrypt_personnummer(PNR),
      "deduction_personnummer_last4": PNR[-4:],
      "items": solar_items() if items is None else items,
      **(overrides or {}),
    }
  )


def blocker_of(invoice: dict[str, Any]) -> dict[str, Any] | None:
  result = evaluate_gron_teknik_claim(invoice, today=TODAY)
  return None if result["ok"] else result["blocker"]


class TestEvaluateGronTeknikClaim:
  def test_matches_skatteverkets_solceller_example(self) -> None:
    result = evaluate_gron_teknik_claim(gron_invoice(), today=TODAY)
    assert result["ok"] is True
    value = result["value"]
    assert value["personnummer_last4"] == "6645"
    assert value["betalnings_datum"] == "2026-09-15"
    assert value["property"] == {"fastighet": "Exempelby 1:1"}
    assert value["ovrig_kostnad"] == 1000
    assert value["begart_belopp"] == 7500
    assert value["warnings"] == []
    assert value["installations"] == [
      {
        "work_type": "INSTALLATION_SOLCELLER",
        "label": "Installation av solceller",
        "antal_timmar": 20,
        "kostnad": 50000,
        "begart_belopp": 7500,
        "betalt_belopp": 42500,
      }
    ]

  def test_gives_one_entry_per_installation_type_in_skatteverket_order(self) -> None:
    items = [
      line(id="charger", work_type="INSTALLATION_LADDPUNKT", unit_price=16000, line_total=16000, vat_amount=4000, deduction_amount=10000, labor_hours=20),
      *solar_items(),
    ]
    result = evaluate_gron_teknik_claim(gron_invoice({"deduction_total": 17500}, items), today=TODAY)
    assert result["ok"] is True
    assert [[i["work_type"], i["kostnad"], i["begart_belopp"], i["betalt_belopp"]] for i in result["value"]["installations"]] == [
      ["INSTALLATION_SOLCELLER", 50000, 7500, 42500],
      ["INSTALLATION_LADDPUNKT", 20000, 10000, 10000],
    ]
    assert result["value"]["begart_belopp"] == 17500

  def test_drops_the_ore_from_kostnad_begart_and_betalt(self) -> None:
    # 10 004.16 kr incl. moms, 1 500.62 credited: the buyer paid 8 503.54 (SFS 2020:1066 5 §).
    items = [line(unit_price=8003.33, line_total=8003.33, vat_amount=2000.83, deduction_amount=1500.62)]
    result = evaluate_gron_teknik_claim(gron_invoice({"deduction_total": 1500.62}, items), today=TODAY)
    assert result["ok"] is True
    installation = result["value"]["installations"][0]
    assert (installation["kostnad"], installation["begart_belopp"], installation["betalt_belopp"]) == (10004, 1500, 8503)

  def test_drops_50_ore_or_more_too_never_rounding_kostnad_up_to_a_krona_the_buyer_was_not_charged(self) -> None:
    # 26 667 kr + 6 666.75 kr moms = 33 333.75 kr, and the invoice credits 4 999 (15 % of 33 333 with the öre
    # dropped): kostnad 33 333, not 33 334, and the buyer paid 28 334.75, so betalt is 28 334.
    items = [line(unit_price=26667, line_total=26667, vat_amount=6666.75, deduction_amount=4999)]
    result = evaluate_gron_teknik_claim(gron_invoice({"deduction_total": 4999}, items), today=TODAY)
    assert result["ok"] is True
    installation = result["value"]["installations"][0]
    assert (installation["kostnad"], installation["begart_belopp"], installation["betalt_belopp"]) == (33333, 4999, 28334)
    assert installation["begart_belopp"] + installation["betalt_belopp"] <= installation["kostnad"]

  def test_never_asks_more_than_the_rate_allows_on_what_the_buyer_paid(self) -> None:
    # SFS 2020:1066 7 §. An older invoice that credited öre. Solar: 1 254 kr incl. moms with 188.10 credited, so the
    # buyer paid 1 065.90. 15 % of the kostnad is 188, but three seventeenths of the 1 065 paid is 187.94: it asks 187.
    solar_line = line(unit_price=1003.2, line_total=1003.2, vat_amount=250.8, deduction_amount=188.1)
    solar = evaluate_gron_teknik_claim(gron_invoice({"deduction_total": 188.1}, [solar_line]), today=TODAY)
    assert solar["ok"] is True
    installation = solar["value"]["installations"][0]
    assert (installation["kostnad"], installation["begart_belopp"], installation["betalt_belopp"]) == (1254, 187, 1065)

    # Battery: 100 000 kr incl. moms with 50 000.50 credited, so the buyer paid 49 999.50. At 50 % the payout is at most
    # what the buyer paid.
    battery_line = line(work_type="INSTALLATION_LAGRING", unit_price=80000, line_total=80000, vat_amount=20000, deduction_amount=50000.5)
    battery = evaluate_gron_teknik_claim(gron_invoice({"deduction_total": 50000.5}, [battery_line]), today=TODAY)
    assert battery["ok"] is True
    installation = battery["value"]["installations"][0]
    assert (installation["kostnad"], installation["begart_belopp"], installation["betalt_belopp"]) == (100000, 49999, 49999)

  def test_drops_the_ore_from_ovrig_kostnad(self) -> None:
    items = solar_items()
    items[2] = {**items[2], "unit_price": 800.6, "line_total": 800.6, "vat_amount": 200.15}
    result = evaluate_gron_teknik_claim(gron_invoice({}, items), today=TODAY)
    assert result["ok"] is True
    assert result["value"]["ovrig_kostnad"] == 1000

  def test_never_requests_more_than_the_rate_of_the_whole_krona_kostnad(self) -> None:
    items = [line(unit_price=26666.79, line_total=26666.79, vat_amount=6666.7, deduction_amount=5000.02)]
    result = evaluate_gron_teknik_claim(gron_invoice({"deduction_total": 5000.02}, items), today=TODAY)
    assert result["ok"] is True
    installation = result["value"]["installations"][0]
    assert (installation["kostnad"], installation["begart_belopp"], installation["betalt_belopp"]) == (33333, 4999, 28333)
    assert result["value"]["begart_belopp"] == 4999

  def test_says_the_e_tjanst_refuses_a_request_above_the_ceiling(self) -> None:
    over = evaluate_gron_teknik_claim(
      gron_invoice(
        {"deduction_total": 60000},
        [line(work_type="INSTALLATION_LAGRING", unit_price=96000, line_total=96000, vat_amount=24000, deduction_amount=60000)],
      ),
      today=TODAY,
    )
    assert over["ok"] is True
    assert "e-tjänsten tar inte emot" in over["value"]["warnings"][0]
    assert "beviljar" not in over["value"]["warnings"][0]

  def test_reads_a_bostadsratt_as_lagenhetsnummer_plus_the_forening_orgnr(self) -> None:
    items = [
      {**i, "housing_designation": None, "apartment_number": "1201", "brf_org_number": "799900-0040"} if i["deduction_type"] else i for i in solar_items()
    ]
    result = evaluate_gron_teknik_claim(gron_invoice({}, items), today=TODAY)
    assert result["ok"] is True
    assert result["value"]["property"] == {"lagenhetsNr": "1201", "brfOrgNr": "167999000040"}

  def test_warns_above_the_ceiling_and_after_the_31_january_deadline(self) -> None:
    items = [line(work_type="INSTALLATION_LAGRING", unit_price=80000, line_total=80000, vat_amount=20000, deduction_amount=50000)]
    result = evaluate_gron_teknik_claim(gron_invoice({"deduction_total": 50000, "paid_at": "2025-06-01T10:00:00Z"}, items), today=TODAY)
    assert result["ok"] is True
    assert result["value"]["begart_belopp"] == 50000
    assert len(result["value"]["warnings"]) == 1
    assert "passerat sista dag" in result["value"]["warnings"][0]

    over = evaluate_gron_teknik_claim(
      gron_invoice(
        {"deduction_total": 60000},
        [line(work_type="INSTALLATION_LAGRING", unit_price=96000, line_total=96000, vat_amount=24000, deduction_amount=60000)],
      ),
      today=TODAY,
    )
    assert over["ok"] is True
    assert "överstiger årsmaximum 50" in over["value"]["warnings"][0]


class TestGronTeknikBlockers:
  def test_points_a_rot_invoice_at_the_rot_rut_file(self) -> None:
    rot = [line(deduction_type="rot", work_type="BYGG")]
    blocker = blocker_of(gron_invoice({}, rot))
    assert blocker is not None
    assert blocker["code"] == "NO_DEDUCTION_OF_TYPE"
    assert "ROT- eller RUT-fil" in blocker["message"]

  def test_refuses_an_invoice_mixing_gron_teknik_with_rot_or_rut(self) -> None:
    items = [*solar_items(), line(id="rut", deduction_type="rut", work_type="STAD")]
    assert (blocker_of(gron_invoice({}, items)) or {})["code"] == "MIXED_DEDUCTION_TYPES"

  def test_waits_for_the_customer_share_to_be_paid(self) -> None:
    assert (blocker_of(gron_invoice({"status": "sent", "paid_at": None, "paid_amount": 0})) or {})["code"] == "NOT_PAID"

  def test_needs_the_personnummer(self) -> None:
    assert (blocker_of(gron_invoice({"deduction_personnummer_encrypted": None})) or {})["code"] == "MISSING_PERSONNUMMER"

  def test_needs_the_property(self) -> None:
    items = [{**i, "housing_designation": None} for i in solar_items()]
    blocker = blocker_of(gron_invoice({}, items))
    assert blocker is not None
    assert blocker["code"] == "MISSING_PROPERTY"
    assert "Grön teknik kräver fastighetsbeteckning" in blocker["message"]

  def test_needs_hours_on_at_least_one_row_of_each_installation_type(self) -> None:
    items = [{**i, "labor_hours": None} for i in solar_items()]
    assert (blocker_of(gron_invoice({}, items)) or {})["code"] == "MISSING_HOURS"

  def test_needs_a_valid_installation_type(self) -> None:
    assert (blocker_of(gron_invoice({}, [line(work_type=None)])) or {})["code"] == "MISSING_WORK_TYPE"
    assert (blocker_of(gron_invoice({}, [line(work_type="EL")])) or {})["code"] == "INVALID_WORK_TYPE"

  def test_refuses_a_refused_share_already_booked_back_on_the_customer(self) -> None:
    assert (blocker_of(gron_invoice({"deduction_reclaimed_total": 7500})) or {})["code"] == "DEDUCTION_RECLAIMED"

  def test_refuses_a_foreign_invoice_with_or_without_a_booking_rate(self) -> None:
    for rate in (None, 11.2):
      assert (blocker_of(gron_invoice({"currency": "EUR", "exchange_rate": rate})) or {})["code"] == "FOREIGN_CURRENCY"

  def test_has_nothing_to_request_when_the_deduction_rounds_to_0_kr(self) -> None:
    items = [line(unit_price=1, line_total=1, vat_amount=0.25, deduction_amount=0.19)]
    assert (blocker_of(gron_invoice({"deduction_total": 0.19}, items)) or {})["code"] == "ZERO_DEDUCTION"
