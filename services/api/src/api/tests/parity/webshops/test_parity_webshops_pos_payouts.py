"""Parity of the till's payout matching with Accounted (recorded by docs/port/tools/parity/record_webshops_pos_payouts.py): the
bank rows matched over 2,000 seeded fortnights, and what 2,000 row texts and receipt times say."""

from decimal import Decimal
from typing import Any

from api.webshop_orders.pos_payout_match import PayoutBankRow, PayoutCardDay, PayoutSwishReceipt, SwishMatch, match_pos_payouts
from api.webshop_orders.pos_payout_proposals import names_counterparty, receipt_paid_on, says_swish


def _decimals(row: dict[str, Any], key: str) -> dict[str, Any]:
  return {**row, key: Decimal(str(row[key]))}


def pos_payout_matches(input_: dict[str, Any]) -> list[dict[str, Any]]:
  matches = match_pos_payouts(
    card_days=[PayoutCardDay(**_decimals(d, "card")) for d in input_["cardDays"]],
    receipts=[PayoutSwishReceipt(**_decimals(r, "amount")) for r in input_["receipts"]],
    rows=[PayoutBankRow(**_decimals(r, "amount")) for r in input_["rows"]],
  )
  out: list[dict[str, Any]] = []
  for row_id, match in matches.items():
    common = {"id": row_id, "connection_id": match.connection_id, "expected": match.expected}
    if isinstance(match, SwishMatch):
      own = {"kind": "swish", "fit": "receipt", "day_id": match.day_id, "business_date": match.business_date, "receipt_number": match.receipt_number}
      out.append(common | own)
    else:
      out.append(common | {"kind": "card", "fit": match.fit, "day_ids": match.day_ids, "business_dates": match.business_dates})
  return out


def pos_row_wording(row: dict[str, Any], paid_at: str | None) -> dict[str, Any]:
  return {"names": names_counterparty(row), "swish": says_swish(row), "paidOn": receipt_paid_on(paid_at, "2026-10-06")}


def test_pos_payout_matches_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(pos_payout_matches, parity_fixture("webshops/posPayoutMatches.expected.json.gz"))


def test_pos_row_wording_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(pos_row_wording, parity_fixture("webshops/posRowWording.expected.json.gz"))
