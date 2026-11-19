"""Port of src/lib/transactions/__tests__/transaction-method.test.ts (21): classify_transaction_method
(api.transactions.transaction_method, ported early by banking.api.08 for the ingest pipeline)."""

from api.common.shared_types import TRANSACTION_METHODS
from api.transactions.transaction_method import classify_transaction_method as classify

# ── Trailing channel phrases (real Swedbank-style PSD2 strings) ──


def test_classifies_and_strips_overforing_via_internet() -> None:
  r = classify({"description": "Vercel Jul Överföring via internet"})
  assert r["method"] == "transfer"
  assert r["displayTitle"] == "Vercel Jul"


def test_classifies_and_strips_kortkop_uttag() -> None:
  r = classify({"description": "ANTHROPIC* CLAUDE SUB SAN FRANCISCO Kortköp/uttag"})
  assert r["method"] == "card"
  assert r["displayTitle"] == "ANTHROPIC* CLAUDE SUB SAN FRANCISCO"


def test_classifies_and_strips_bg_bet_via_internet() -> None:
  r = classify({"description": "Inbetalning skat BG 0000050501055 Bg-bet. via internet"})
  assert r["method"] == "bankgiro"
  assert r["displayTitle"] == "Inbetalning skat BG 0000050501055"


def test_classifies_and_strips_europabetalning_and_its_fee_sibling_pris_betalning() -> None:
  eu = classify({"description": "1260624917587 Europabetalning"})
  assert eu["method"] == "international"
  assert eu["displayTitle"] == "1260624917587"
  fee = classify({"description": "1260624917587 Pris betalning"})
  assert fee["method"] == "fee"
  assert fee["displayTitle"] == "1260624917587"


def test_classifies_and_strips_insattning() -> None:
  r = classify({"description": "SWED2607270AUEOU Insättning"})
  assert r["method"] == "deposit"
  assert r["displayTitle"] == "SWED2607270AUEOU"


def test_keeps_a_title_that_is_the_phrase_instead_of_emptying_it() -> None:
  r = classify({"description": "Insättning"})
  assert r["method"] == "deposit"
  assert r["displayTitle"] == "Insättning"


def test_prefers_the_longer_phrase_over_its_substring() -> None:
  r = classify({"description": "Lön Juli Emil Överföring via internet"})
  assert r["method"] == "transfer"
  assert r["displayTitle"] == "Lön Juli Emil"


def test_does_not_match_a_phrase_inside_a_word() -> None:
  salary = classify({"description": "ACME AB Löneinsättning"})
  assert salary["method"] == "salary"
  assert salary["displayTitle"] == "ACME AB"
  bankfee = classify({"description": "Bankavgift"})
  assert bankfee["method"] is None
  assert bankfee["displayTitle"] == "Bankavgift"


def test_classifies_leading_swish_till_fran_without_stripping_the_counterparty() -> None:
  r = classify({"description": "Swish till Erik Andersson"})
  assert r["method"] == "swish"
  assert r["displayTitle"] == "Swish till Erik Andersson"


def test_adjective_guard_classifies_but_never_strips_egen_insattning_eget_uttag() -> None:
  deposit = classify({"description": "Egen insättning"})
  assert deposit["method"] == "deposit"
  assert deposit["displayTitle"] == "Egen insättning"
  withdrawal = classify({"description": "Eget uttag"})
  assert withdrawal["method"] == "withdrawal"
  assert withdrawal["displayTitle"] == "Eget uttag"
  transfer = classify({"description": "Intern överföring"})
  assert transfer["method"] == "transfer"
  assert transfer["displayTitle"] == "Intern överföring"


# ── ISO 20022 / proprietary codes ──


def test_classifies_from_the_iso_20022_family_when_no_phrase_matches() -> None:
  r = classify({"description": "COOP KONSUM STOCKHOLM", "bankTransactionCode": "PMNT-CCRD-POSD"})
  assert r["method"] == "card"
  assert r["displayTitle"] == "COOP KONSUM STOCKHOLM"


def test_lets_the_iso_subfamily_refine_the_family_default() -> None:
  assert classify({"description": "Payroll run", "bankTransactionCode": "PMNT/ICDT/SALA"})["method"] == "salary"
  assert classify({"description": "Payment abroad", "bankTransactionCode": "PMNT/ICDT/XBCT"})["method"] == "international"


def test_lets_a_subfamily_on_the_second_code_beat_a_family_match_on_the_first() -> None:
  r = classify({"description": "Payroll run", "bankTransactionCode": "PMNT/ICDT", "proprietaryBankTransactionCode": "PMNT-ICDT-SALA"})
  assert r["method"] == "salary"


def test_prefers_the_bank_authored_phrase_over_the_generic_iso_family() -> None:
  r = classify({"description": "TELIA AB Bg-betalning", "bankTransactionCode": "PMNT/ICDT"})
  assert r["method"] == "bankgiro"
  assert r["displayTitle"] == "TELIA AB"


def test_falls_back_to_a_keyword_scan_over_proprietary_codes() -> None:
  assert classify({"description": "Some row", "proprietaryBankTransactionCode": "SWISH_PAYMENT"})["method"] == "swish"


def test_reads_the_flattened_enable_banking_description_kortkop_uttag_as_card_not_withdrawal() -> None:
  assert classify({"description": "AIMO PARK", "bankTransactionCode": "Kortköp/uttag"})["method"] == "card"
  assert classify({"description": "SPOTIFY", "bankTransactionCode": "Card purchase"})["method"] == "card"
  assert classify({"description": "BANKOMAT 123", "bankTransactionCode": "ATM WITHDRAWAL"})["method"] == "withdrawal"


# ── MCC and explicit methods ──


def test_uses_mcc_presence_as_the_card_rail_fallback_6011_atm_withdrawal() -> None:
  assert classify({"description": "SPOTIFY AB", "mccCode": 5815})["method"] == "card"
  assert classify({"description": "BANKOMAT 123", "mccCode": 6011})["method"] == "withdrawal"


def test_lets_an_explicit_source_method_beat_every_heuristic() -> None:
  r = classify({"description": "Stripe-utbetalning po_123 Kortköp", "explicitMethod": "transfer"})
  assert r["method"] == "transfer"
  assert r["displayTitle"] == "Stripe-utbetalning po_123"


def test_returns_null_method_and_the_untouched_title_when_nothing_matches() -> None:
  r = classify({"description": "Okänd transaktion"})
  assert r["method"] is None
  assert r["displayTitle"] == "Okänd transaktion"


def test_every_classified_method_is_part_of_the_closed_vocabulary() -> None:
  samples = [
    "X Överföring via internet",
    "X Kortköp",
    "X Bg-betalning",
    "X Plusgiro",
    "X Swish",
    "X Autogiro",
    "X E-faktura",
    "X Europabetalning",
    "X Insättning",
    "X Uttag",
    "X Lönebetalning",
    "X Avgift",
    "X Ränta",
  ]
  for description in samples:
    method = classify({"description": description})["method"]
    assert method is not None
    assert method in TRANSACTION_METHODS


def test_stripping_yields_a_prefix_of_the_original_dedup_bridge_invariant() -> None:
  cases = [
    "Vercel Jul Överföring via internet",
    "TIC  BG 0000005786439 Bg-bet. via internet",
    "UTBETALNING Insättning",
    "ANTHROPIC* CLAUDE SUB SAN FRANCISCO Kortköp/uttag",
  ]
  for description in cases:
    title = classify({"description": description})["displayTitle"]
    assert description.lower().startswith(title.lower())
