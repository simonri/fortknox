"""Port of src/lib/transactions/__tests__/categorize-core.duplicate-message.test.ts (9): the duplicate-guard refusal
message of categorize_matched_transaction and build_duplicate_booking_claim.

The number the message labels "kr" is ALWAYS the candidate's SEK figure (`dup.amount`), never the raw foreign
transactions.amount; with no SEK figure at all the message states the sibling's own currency and says the kronor
value cannot be determined. The candidate is the faked detector's answer; the transaction is a database row.
"""

import re
from datetime import date
from typing import Any

import pytest
from api.tests.banking.categorize_core_world import Core, core, tx
from api.transactions.categorize_core import build_duplicate_booking_claim, categorize_matched_transaction

__all__ = ["core"]

OPTS: Any = {"category": "expense_software"}


def sv(n: float) -> str:
  """Math.abs(n).toLocaleString('sv-SE', {minimumFractionDigits: 2, maximumFractionDigits: 2}) as Node prints it:
  U+00A0 grouping, decimal comma."""
  whole, frac = f"{abs(n):,.2f}".split(".")
  return whole.replace(",", " ") + "," + frac


def candidate(**over: Any) -> dict[str, Any]:
  return {
    "transaction_id": "sib-1",
    "journal_entry_id": "je-1",
    "voucher_label": "A142",
    "entry_date": "2026-06-01",
    "description": "PROGRAMVARA AB",
    "amount": -1616,
    "account_number": None,
    "currency": None,
    "amount_in_currency": None,
    "amount_verified": True,
    "unverified_reason": None,
    **over,
  }


async def refuse(c: Core, **tx_columns: Any) -> dict[str, Any]:
  tx_id = await tx(c.session, c.company, c.user, description="PROGRAMVARA AB", **tx_columns)
  return dict(await categorize_matched_transaction(c.session, c.user.id, c.company, tx_id, OPTS))


@pytest.mark.asyncio
async def test_states_a_verified_sek_twin_as_an_absolute_sv_se_formatted_kr_amount(core: Core) -> None:
  core.duplicate = candidate()
  result = await refuse(core)

  assert result["status"] == 409
  assert "verifikat A142" in result["error"]
  assert f"bokför redan {sv(1616)} kr" in result["error"]
  assert "-1616" not in result["error"]
  # A raw number inside Swedish prose is the finding: '1616 kr' must be '1 616,00 kr'.
  assert "1616 kr" not in result["error"]


@pytest.mark.asyncio
async def test_prints_the_sibling_sek_figure_for_a_verified_fx_twin_never_the_raw_eur_number_as_kr(core: Core) -> None:
  # A 1 000 EUR sibling whose own booking states 11 500 kr.
  core.duplicate = candidate(amount=-11500, currency="EUR", amount_in_currency=-1000)
  result = await refuse(core, amount=-1000, currency="EUR", amount_sek=-11450, exchange_rate=11.45)

  assert result["status"] == 409
  assert f"bokför redan {sv(11500)} kr" in result["error"]
  assert f"{sv(1000)} kr" not in result["error"]
  assert "1000 kr" not in result["error"]


@pytest.mark.asyncio
async def test_refuses_to_fabricate_kronor_for_a_rateless_foreign_sibling(core: Core) -> None:
  core.duplicate = candidate(amount=None, currency="EUR", amount_in_currency=-1000, amount_verified=False, unverified_reason="transaction_missing_sek_value")
  result = await refuse(core, amount=-1000, currency="EUR")

  assert result["status"] == 409
  assert f"samma belopp ({sv(1000)} EUR)" in result["error"]
  assert "kan inte fastställas" in result["error"]
  # No number in the message wears a kr label (the sv-SE group separator is a non-breaking space).
  assert re.search(r"\d ?kr\b", result["error"]) is None


@pytest.mark.asyncio
async def test_says_the_amounts_could_not_be_compared_for_an_unverified_ledger_candidate(core: Core) -> None:
  # Ledger-voucher candidate for a rateless foreign bank line: the kr figure is the leg's own SEK amount.
  core.duplicate = candidate(transaction_id=None, amount=98565, account_number="1930", amount_verified=False, unverified_reason="transaction_missing_sek_value")
  result = await refuse(core, amount="-8570.87", currency="EUR")

  assert result["status"] == 409
  assert f"bokför {sv(98565)} kr" in result["error"]
  assert "beloppen kunde inte jämföras" in result["error"]
  assert "EUR" in result["error"]


def test_claim_never_renders_null_kr_for_the_rateless_foreign_sibling_shape() -> None:
  claim = build_duplicate_booking_claim({"amount": None, "currency": "EUR", "amount_in_currency": -1000, "amount_verified": False}, "EUR")
  assert f"samma belopp ({sv(1000)} EUR)" in claim
  assert "växelkurs saknas" in claim
  assert "null" not in claim


def test_claim_uses_magnitude_and_sv_se_formatting_for_the_verified_kr_figure() -> None:
  claim = build_duplicate_booking_claim({"amount": -11500, "currency": "EUR", "amount_in_currency": -1000, "amount_verified": True}, "EUR")
  assert claim == f"bokför redan {sv(11500)} kr på bankkontot"


def test_claim_attributes_the_missing_rate_to_the_target_transaction_in_the_unverified_branch() -> None:
  claim = build_duplicate_booking_claim({"amount": 98565, "currency": None, "amount_in_currency": None, "amount_verified": False}, "EUR")
  assert f"bokför {sv(98565)} kr" in claim
  assert "transaktionen är i EUR utan växelkurs" in claim


def test_claim_names_a_covering_samlingsverifikat_as_such_with_what_it_books_and_what_is_unlinked() -> None:
  claim = build_duplicate_booking_claim(
    {
      "amount": 2785,
      "currency": None,
      "amount_in_currency": None,
      "amount_verified": True,
      "account_number": "1686",
      "covering": {"booked": 2785, "held": 98, "unlinked": 2687},
    },
    "SEK",
  )
  assert "samlingsverifikat" in claim
  assert f"{sv(2785)} kr på 1686" in claim
  assert f"{sv(2687)} kr av det är inte kopplat" in claim
  # Not the same-movement claim: the row's amount is not what it books.
  assert "bokför redan" not in claim


@pytest.mark.asyncio
async def test_agent_message_for_a_covering_samlingsverifikat_asks_to_link_or_ignore_the_row(core: Core) -> None:
  core.duplicate = candidate(
    transaction_id=None,
    journal_entry_id="je-sam",
    voucher_label="A13",
    entry_date="2026-10-17",
    amount=2785,
    account_number="1686",
    covering={"booked": 2785, "held": 98, "unlinked": 2687},
  )
  result = await refuse(core, amount=49, tx_date=date(2026, 10, 8))

  assert result["status"] == 409
  assert result["errorCode"] == "TRANSACTION_BOOK_POSSIBLE_DUPLICATE"
  assert result["data"] == {"candidate": core.duplicate}
  assert "verifikat A13 (2026-10-17) är ett samlingsverifikat" in result["error"]
  assert "gnubok_reconcile_match" in result["error"]
  assert "gnubok_ignore_transaction" in result["error"]
  assert "allow_duplicate=true" in result["error"]
  assert core.created == []
