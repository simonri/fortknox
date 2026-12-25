"""Port of src/lib/expenses/__tests__/expense-payout-candidates.test.ts (purchasing.api.04) over
api.expenses.payout_candidates."""

from typing import Any

from api.agent.service import ExpensePayoutDue
from api.expenses.payout_candidates import group_expense_claims_by_person, match_transactions_to_expense_payouts, outstanding_by_claimant

ANNA: ExpensePayoutDue = {
  "key": "emp-1",
  "employee_id": "emp-1",
  "claimant_name": "Anna Berg",
  "liability_account": "2820",
  "claim_count": 2,
  "claim_ids": ["c2", "c3"],
  "total_sek": 1596,
  "oldest_expense_date": "2026-09-02",
}
OWNER: ExpensePayoutDue = {
  "key": "owner:Anna",
  "employee_id": None,
  "claimant_name": "Anna",
  "liability_account": "2893",
  "claim_count": 1,
  "claim_ids": ["c1"],
  "total_sek": 1240,
  "oldest_expense_date": "2026-09-03",
}


def _claim(id_: str, name: str, account: str, amount: object, day: str, employee_id: str | None = None) -> dict[str, object]:
  return {"id": id_, "employee_id": employee_id, "claimant_name": name, "liability_account": account, "amount_sek": amount, "expense_date": day}


class TestGroupExpenseClaimsByPerson:
  def test_sums_per_person_in_ore_safe_arithmetic_and_keeps_claim_ids_in_date_order(self) -> None:
    out = group_expense_claims_by_person([_claim("a", "Anna", "2893", "0.1", "2026-09-01"), _claim("b", "Anna", "2893", 0.2, "2026-09-02")])
    assert len(out) == 1
    assert out[0]["total_sek"] == 0.3
    assert out[0]["claim_ids"] == ["a", "b"]

  def test_treats_anna_and_anna_space_as_one_owner_the_way_the_payout_rpc_does(self) -> None:
    out = group_expense_claims_by_person([_claim("a", "Anna", "2893", 100, "2026-09-01"), _claim("b", "anna ", "2893", 50, "2026-09-02")])
    assert len(out) == 1
    assert {k: out[0][k] for k in ("key", "claimant_name", "total_sek", "claim_ids")} == {
      "key": "owner:anna",
      "claimant_name": "Anna",
      "total_sek": 150,
      "claim_ids": ["a", "b"],
    }

  def test_leaves_an_enskild_firma_owner_out_egen_insattning_is_not_a_debt(self) -> None:
    out = group_expense_claims_by_person(
      [_claim("a", "Sara", "2018", 500, "2026-09-01"), _claim("b", "Anna Berg", "2820", 200, "2026-09-02", employee_id="emp-1")]
    )
    assert [p["key"] for p in out] == ["emp-1"]


def _tx(id_: str, amount: float, currency: str = "SEK", is_business: bool | None = None, journal_entry_id: str | None = None) -> dict[str, object]:
  return {"id": id_, "amount": amount, "currency": currency, "is_business": is_business, "journal_entry_id": journal_entry_id}


class TestMatchTransactionsToExpensePayouts:
  def test_pairs_an_sek_outflow_with_the_one_person_owed_exactly_that_amount(self) -> None:
    m = match_transactions_to_expense_payouts([_tx("tx-1", -1596)], [ANNA, OWNER])
    assert m["tx-1"]["person"]["key"] == "emp-1"

  def test_ignores_inflows_booked_rows_foreign_currency_and_near_misses(self) -> None:
    m = match_transactions_to_expense_payouts(
      [
        _tx("in", 1596),
        _tx("booked", -1596, is_business=True, journal_entry_id="je"),
        _tx("eur", -1596, currency="EUR"),
        _tx("near", -1596.01),
      ],
      [ANNA],
    )
    assert len(m) == 0

  def test_skips_a_total_two_people_share_the_amount_alone_cannot_say_who(self) -> None:
    twin: ExpensePayoutDue = {**OWNER, "key": "owner:Emil", "claimant_name": "Emil", "total_sek": 1596}
    m = match_transactions_to_expense_payouts([_tx("tx-1", -1596)], [ANNA, twin])
    assert len(m) == 0


def _outstanding(claimant_name: str, amount_sek: float, awaits_payout: bool = True) -> dict[str, Any]:
  return {"employee_id": None, "claimant_name": claimant_name, "amount_sek": amount_sek, "awaits_payout": awaits_payout}


class TestOutstandingByClaimant:
  """An owner who typed their name in two cases on the Utlägg page and left it empty once: two people to pay, not three,
  as the payout RPC sees it."""

  def test_sums_kim_and_kim_in_lower_case_as_one_person_keyed_like_the_payout_rpc(self) -> None:
    out = outstanding_by_claimant(
      [_outstanding("Kim", 400), _outstanding("Kim", 271.43), _outstanding("kim", 1232), _outstanding("Ägare", 900), _outstanding("Kim", 5000, False)]
    )
    assert out == [
      {"key": "owner:kim", "claimant_name": "Kim", "total_sek": 1903.43},
      {"key": "owner:ägare", "claimant_name": "Ägare", "total_sek": 900},
    ]

  def test_keeps_an_employee_apart_from_an_owner_with_the_same_name(self) -> None:
    out = outstanding_by_claimant(
      [_outstanding("Anna Berg", 100), {"employee_id": "emp-1", "claimant_name": "Anna Berg", "amount_sek": "50", "awaits_payout": True}]
    )
    assert [p["key"] for p in out] == ["owner:anna berg", "emp-1"]
