"""apply_account_override at f55bc8614 (src/lib/bookkeeping/account-override.ts): side selection, chart validation,
the class-2 VAT drop with the 2610-2649 moms-line exception, the coded same-account guard, the proposal preview's
allow_unlisted, and the reverse-charge basis pair left as the category booked it. The chart rows are database rows.

Every case of src/lib/bookkeeping/__tests__/account-override.test.ts, and the proposal preview's allow_unlisted."""

from typing import Any
from uuid import UUID

import pytest
from api.accounts.account_override import SameAccountOverrideError, UnusableOverrideError, apply_account_override
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.rc_basis_reconcile import reconcile_rc_basis_with_cost_lines
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.bookkeeping.vat_entries import chart_vat_treatments_of
from api.models import User
from api.money import sum_ore
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs, fake_vat_treatment_stubs
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.ledger.conftest import insert_account
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def mapping(**over: Any) -> dict[str, Any]:
  return {
    "rule": None,
    "debit_account": "6991",
    "credit_account": "1930",
    "risk_level": "LOW",
    "confidence": 1.0,
    "requires_review": False,
    "default_private": False,
    "vat_lines": [{"account_number": "2641", "debit_amount": 100, "credit_amount": 0, "description": "Ingående moms 25%"}],
    "description": "Övrig kostnad: test",
    **over,
  }


class TestApplyAccountOverride:
  async def test_replaces_the_debit_side_when_money_goes_out(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "4020")

    result = await apply_account_override(session, company, "4020", -479, mapping(), True)

    assert (result["debit_account"], result["credit_account"], len(result["vat_lines"])) == ("4020", "1930", 1)

  async def test_replaces_the_credit_side_when_money_comes_in(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "3021")

    result = await apply_account_override(session, company, "3021", 479, mapping(debit_account="1930", credit_account="3001"), True)

    assert (result["debit_account"], result["credit_account"]) == ("1930", "3021")

  async def test_refuses_an_account_not_in_the_chart_coded(self, session: AsyncSession, company: UUID) -> None:
    with pytest.raises(UnusableOverrideError, match="finns inte i kontoplanen") as raised:
      await apply_account_override(session, company, "4020", -479, mapping(), True)
    assert raised.value.code == "TX_CATEGORIZE_INVALID_ACCOUNT"

  async def test_refuses_an_inactive_account_with_an_activation_hint(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "4020", is_active=False)

    with pytest.raises(UnusableOverrideError, match="inaktivt") as raised:
      await apply_account_override(session, company, "4020", -479, mapping(), True)
    assert raised.value.code == "TX_CATEGORIZE_INVALID_ACCOUNT"

  async def test_drops_auto_vat_for_a_class_2_override_outside_the_moms_line_range(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "2894")

    result = await apply_account_override(session, company, "2894", -479, mapping(), True)

    assert (result["debit_account"], result["vat_lines"]) == ("2894", [])

  async def test_keeps_auto_vat_for_a_class_2_override_inside_2610_2649(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "2641")

    result = await apply_account_override(session, company, "2641", -479, mapping(), True)

    assert (result["debit_account"], len(result["vat_lines"])) == ("2641", 1)

  async def test_drops_auto_vat_for_any_override_without_explicit_vat_intent(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "4020")

    result = await apply_account_override(session, company, "4020", -479, mapping(), False)

    assert (result["debit_account"], result["vat_lines"]) == ("4020", [])

  async def test_keeps_the_entry_balanced_at_gross_when_a_class_2_override_clears_the_vat_lines(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "2894")
    tx = make_transaction(id="tx-1", company_id="company-1", date="2026-07-10", amount=-479, currency="SEK", description="Second hand")

    mr = build_mapping_result_from_category("expense_other", tx, True, "aktiebolag", "standard_25")
    assert len(mr["vat_lines"]) == 1
    mr = await apply_account_override(session, company, "2894", tx["amount"], mr, True)

    lines = build_transaction_entry_lines(tx, mr)
    assert sum(line.get("debit_amount") or 0 for line in lines) == 479
    assert sum(line.get("credit_amount") or 0 for line in lines) == 479
    assert next(line for line in lines if line["account_number"] == "2894")["debit_amount"] == 479
    assert not any(line["account_number"] == "2641" for line in lines)

  async def test_refuses_a_degenerate_same_account_entry_coded(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "1930")

    with pytest.raises(SameAccountOverrideError, match="samma konto") as raised:
      await apply_account_override(session, company, "1930", -479, mapping(), True)
    assert raised.value.code == "TX_CATEGORIZE_INVALID_MAPPING"

  async def test_leaves_the_reverse_charge_basis_pair_as_booked(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "4535")
    rc_lines = [
      {"account_number": n, "debit_amount": d, "credit_amount": c, "description": n}
      for n, d, c in (("2645", 62.5, 0), ("2614", 0, 62.5), ("4535", 250, 0), ("4598", 0, 250))
    ]

    result = await apply_account_override(session, company, "4535", -250, mapping(vat_lines=rc_lines), True)

    assert [line["account_number"] for line in result["vat_lines"]] == ["2645", "2614", "4535", "4598"]

  async def test_allow_unlisted_places_an_account_the_chart_lacks_with_its_class_from_the_number(self, session: AsyncSession, company: UUID) -> None:
    kept = await apply_account_override(session, company, "4020", -479, mapping(), True, allow_unlisted=True)
    assert (kept["debit_account"], len(kept["vat_lines"])) == ("4020", 1)

    dropped = await apply_account_override(session, company, "2894", -479, mapping(), True, allow_unlisted=True)
    assert (dropped["debit_account"], dropped["vat_lines"]) == ("2894", [])

  async def test_allow_unlisted_places_an_inactive_account(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "4020", is_active=False)

    result = await apply_account_override(session, company, "4020", -479, mapping(), True, allow_unlisted=True)

    assert result["debit_account"] == "4020"


class TestReverseChargeBasisPairOnTheOverride:
  """The door settles the pair on the final account (rc_basis_reconcile)."""

  TX = make_transaction(amount=-250, amount_sek=-250, currency="SEK", exchange_rate=1, description="GOOGLE PLAY")

  @pytest.fixture(autouse=True)
  def _owners(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_currency_owner_stubs(monkeypatch)
    fake_vat_treatment_stubs(monkeypatch)

  async def settled(self, session: AsyncSession, company: UUID, user: User, override: str, treatment: str | None = None) -> dict[str, Any]:
    await insert_account(session, company, user.id, override)
    booked = build_mapping_result_from_category("expense_software", self.TX, True, "aktiebolag", "reverse_charge")
    overridden = await apply_account_override(session, company, override, -250, dict(booked), True)
    assert overridden["debit_account"] == override
    return reconcile_rc_basis_with_cost_lines(overridden, chart_vat_treatments_of([{"account_number": override, "default_vat_treatment": treatment}]))

  @pytest.mark.parametrize(
    ("override", "treatment", "accounts"),
    [
      ("6540", None, ["2645", "2614", "4535", "4598"]),
      ("4535", None, ["2645", "2614"]),
      ("6541", "reverse_charge_non_eu_services", ["2645", "2614"]),
      ("4538", None, ["2645", "2614", "4535", "4598"]),
    ],
    ids=["keeps-on-an-ordinary-cost-account", "drops-on-a-bas-basis-account", "drops-on-a-configured-account", "keeps-on-a-45xx-that-reports-no-box"],
  )
  async def test_the_pair_follows_the_account(
    self, session: AsyncSession, company: UUID, user: User, override: str, treatment: str | None, accounts: list[str]
  ) -> None:
    result = await self.settled(session, company, user, override, treatment)
    assert [line["account_number"] for line in result["vat_lines"]] == accounts

  async def test_the_resulting_verifikat_balances_with_the_pair_dropped(self, session: AsyncSession, company: UUID, user: User) -> None:
    lines = build_transaction_entry_lines(self.TX, await self.settled(session, company, user, "4531"))
    assert sum_ore(line["debit_amount"] for line in lines) == sum_ore(line["credit_amount"] for line in lines)
    assert next(line for line in lines if line["account_number"] == "4531")["debit_amount"] == 250
    assert not any(line["account_number"] == "4598" for line in lines)
