"""Port of src/lib/booking-review/__tests__/stage-categorization.test.ts: a blocked v1 categorization is staged with the
box it books. Whether the caller named that box or it was read off the underlag rides along, so the approval holds a named
box against the cost account's own box again. With the rest of what is staged, which the TS left untested. The dry run
(banking) and the staging (agent) are replaced, as the TS mocked them."""

from decimal import Decimal
from typing import Any

import pytest
from api.agent import service as operations
from api.bookkeeping.booking_review_stage import stage_blocked_categorization
from api.tests.bookkeeping.conftest import answers
from api.transactions import categorize_core
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PREVIEW: dict[str, Any] = {
  "transaction": {"amount": Decimal("-1000.50"), "currency": "SEK", "date": "2026-07-10", "merchant_name": "SaaS", "description": None},
  "category": "expense_software",
  "reverse_charge_kind": "non_eu_services",
  "mappingResult": {
    "debit_account": "5420",
    "credit_account": "1930",
    "vat_lines": [{"account_number": "2645", "debit_amount": Decimal("250.13"), "credit_amount": 0, "description": "Moms"}],
  },
  "lines": [{"account_number": "5420", "debit_amount": Decimal("1000.50"), "credit_amount": 0, "line_description": None, "currency": "SEK"}],
  "underlag": None,
}
BASE: dict[str, Any] = {"is_business": True, "category": "expense_software", "vat_treatment": "reverse_charge"}


async def stage(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, booking: dict[str, Any], dry: Any = None) -> tuple[Any, list[Any], list[Any]]:
  dry_runs = answers(monkeypatch, categorize_core, "categorize_transaction", dry or {"ok": True, "dryRun": True, "preview": PREVIEW})
  inserted = answers(monkeypatch, operations, "insert_staged_operation", {"row": {"id": "op-1"}})
  staged = await stage_blocked_categorization(
    session, company_id="company-1", user_id="user-1", transaction_id="tx-1", booking=booking, actor={"type": "api_key"}, log=None
  )
  return staged, dry_runs, inserted


async def test_marks_a_box_the_caller_named_as_stated(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  _, _, [(input_, _)] = await stage(monkeypatch, session, {**BASE, "reverse_charge_kind": "non_eu_services"})
  assert input_["params"]["reverse_charge_kind"] == "non_eu_services"
  assert input_["params"]["reverse_charge_box_param"] == "reverse_charge_kind"


async def test_does_not_mark_a_box_read_off_the_underlag_as_stated(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  _, _, [(input_, _)] = await stage(monkeypatch, session, BASE)
  assert input_["params"]["reverse_charge_kind"] == "non_eu_services"
  assert "reverse_charge_box_param" not in input_["params"]


async def test_stages_the_dry_run_as_the_approver_sees_it(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  booking = {
    **BASE,
    "vat_amount": Decimal("250.13"),
    "account_override": "5420",
    "notes": "  Licens  ",
    "dimensions": {"6": "P1"},
    "confirm_foreign_seller_vat": True,
    "proposal_id": "p" * 201,
  }
  staged, [dry_run], [(input_, _)] = await stage(monkeypatch, session, booking)
  assert staged == {"row": {"id": "op-1"}}
  assert dry_run[:4] == ("user-1", "company-1", "tx-1", booking)
  assert dry_run[4] == {
    "dry_run": True,
    "on_booked": "refuse",
    "invoice_match_intercept": False,
    "reverse_charge_box_param": "reverse_charge_kind",
    "log": None,
  }
  assert input_ == {
    "company_id": "company-1",
    "user_id": "user-1",
    "operation_type": "categorize_transaction",
    "title": "Kategorisera: SaaS -1000.5 SEK",
    "params": {
      "transaction_id": "tx-1",
      "category": "expense_software",
      "vat_treatment": "reverse_charge",
      "reverse_charge_kind": "non_eu_services",
      "vat_amount": 250.13,
      "account_override": "5420",
      "notes": "Licens",
      "dimensions": {"6": "P1"},
      "allow_duplicate": False,
      "confirm_foreign_seller_vat": True,
      "proposal_id": "p" * 200,
    },
    "preview_data": {
      "debit_account": "5420",
      "credit_account": "1930",
      "account_override": "5420",
      "amount": 1000.5,
      "currency": "SEK",
      "date": "2026-07-10",
      "lines": [{"account_number": "5420", "debit_amount": 1000.5, "credit_amount": 0, "description": ""}],
      "vat_lines": [{"account_number": "2645", "debit_amount": 250.13, "credit_amount": 0, "description": "Moms"}],
      "category": "expense_software",
      "underlag": None,
      "booking_review": {"staged_because": "booking_review_rule"},
    },
    "actor": {"type": "api_key"},
    "date_for_period_check": "2026-07-10",
  }


async def test_stages_a_private_booking_as_private(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  _, _, [(input_, _)] = await stage(monkeypatch, session, {"is_business": False, "category": "expense_software"})
  assert input_["params"]["category"] == "private"


@pytest.mark.parametrize("named", [{"template_id": "saas"}, {"counterparty_template_id": "cp-1"}])
async def test_stages_no_booking_by_a_named_template(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, named: dict[str, str]) -> None:
  assert await stage(monkeypatch, session, {**BASE, **named}) == (None, [], [])


async def test_stages_nothing_the_dry_run_refuses(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  staged, dry_runs, inserted = await stage(monkeypatch, session, BASE, {"ok": False, "code": "PERIOD_LOCKED"})
  assert (staged, len(dry_runs), inserted) == (None, 1, [])
