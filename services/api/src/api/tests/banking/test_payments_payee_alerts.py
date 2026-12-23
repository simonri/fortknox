"""Port of the loadPayeeHolds cases of src/lib/payments/__tests__/payee-alerts.test.ts (4 of its 15; the lists, the view, the
decision and assessRegisteredPayee come with banking.api.17): api.transactions.payments.payee_alerts.load_payee_holds over real
suppliers, invoices and decisions. The TS asserted which tables were read; the last case counts statements instead."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.test_payments_batch_service import insert_invoice
from api.transactions.payments.payee_alerts import hold_for, load_payee_holds
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CARD: dict[str, Any] = {
  "bankgiro": "5050-1055",
  "plusgiro": None,
  "bank_account": None,
  "clearing_number": None,
  "account_number": None,
  "iban": None,
}
IBAN = "SE4550000000058398257466"


class Suppliers:
  def __init__(self, session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
    self.session, self.company_id, self.user_id = session, company_id, user_id
    self.supplier_id = uuid4()

  async def invoice(self, **overrides: Any) -> dict[str, Any]:
    """A stored invoice of the supplier, as the callers pass it: it states bankgiro 9020-0007."""
    payee = {"payee_bankgiro": overrides.pop("payee_bankgiro", "9020-0007"), "payee_iban": overrides.pop("payee_iban", None)}
    invoice_id = await insert_invoice(
      self.session, self.company_id, self.user_id, supplier_id=self.supplier_id, supplier_invoice_number=f"F-{uuid4()}", **payee, **overrides
    )
    return {"id": invoice_id, "supplier_id": str(self.supplier_id), **payee}

  async def decide(self, payee_key: str, decision: str, decided_at: str) -> None:
    await self.session.execute(
      text("""
        INSERT INTO supplier_payee_confirmations (company_id, supplier_id, payee_key, decision, decided_by, decided_at)
        VALUES (:c, :s, :k, :d, :u, CAST(CAST(:at AS text) AS timestamptz))
      """),
      {"c": self.company_id, "s": self.supplier_id, "k": payee_key, "d": decision, "u": self.user_id, "at": decided_at},
    )

  async def holds(self, invoices: list[dict[str, Any]], card: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    return await load_payee_holds(self.session, self.company_id, invoices, {str(self.supplier_id): card or {}})


@pytest.fixture
def suppliers(session: AsyncSession, company: UUID, user: User) -> Suppliers:
  return Suppliers(session, company, user.id)


class TestLoadPayeeHolds:
  async def test_holds_a_changed_account_until_confirmed_and_the_latest_decision_wins(self, suppliers: Suppliers) -> None:
    a, b = await suppliers.invoice(), await suppliers.invoice(payee_bankgiro="5050-1055")
    states = await suppliers.holds([a, b], CARD)
    assert states[a["id"]] == {
      "alert": "changed",
      "decision": None,
      "hold": "payee_unconfirmed",
      "stated_key": "bankgiro:90200007",
      "card_key": "bankgiro:50501055",
    }
    assert hold_for(states, a["id"]) == "payee_unconfirmed"

    await suppliers.decide("bankgiro:90200007", "confirmed", "2026-10-14T10:00:00Z")
    await suppliers.decide("bankgiro:90200007", "rejected", "2026-10-13T10:00:00Z")
    states = await suppliers.holds([a, b], CARD)
    assert (states[a["id"]]["decision"], states[a["id"]]["hold"]) == ("confirmed", None)
    # The invoice that states the card's own account never alerts.
    assert b["id"] not in states
    assert hold_for(states, b["id"]) is None

  async def test_alerts_a_new_account_on_an_empty_card_only_for_a_supplier_paid_before(self, suppliers: Suppliers) -> None:
    # The invoice itself paid in part does not count as history, nor does an unpaid one.
    a = await suppliers.invoice(status="partially_paid")
    await suppliers.invoice()
    assert await suppliers.holds([a], None) == {}

    await suppliers.invoice(status="paid")
    state = (await suppliers.holds([a], None))[a["id"]]
    assert (state["alert"], state["hold"], state["card_key"]) == ("new_supplier_account", "payee_unconfirmed", None)

  async def test_never_holds_an_invoice_whose_iban_sits_beside_the_bankgiro_a_payment_uses(self, suppliers: Suppliers) -> None:
    """crm#1220, even after a rejection: the footer's IBAN, not the card's bankgiro it also printed."""
    a = await suppliers.invoice(payee_bankgiro=None, payee_iban=IBAN)
    await suppliers.decide(f"iban:{IBAN}", "rejected", "2026-10-15T08:40:00Z")
    assert await suppliers.holds([a], CARD) == {}

    # A card that pays only an IBAN still holds an invoice that states another.
    state = (await suppliers.holds([a], {**CARD, "bankgiro": None, "iban": "SE3550000000054910000003"}))[a["id"]]
    assert (state["alert"], state["hold"]) == ("changed", "payee_rejected")
    assert (state["stated_key"], state["card_key"]) == (f"iban:{IBAN}", "iban:SE3550000000054910000003")

  async def test_reads_nothing_when_no_invoice_states_an_account_the_card_lacks(self, suppliers: Suppliers, monkeypatch: pytest.MonkeyPatch) -> None:
    a = await suppliers.invoice(payee_bankgiro=None)

    async def never(*_: Any, **__: Any) -> None:
      raise AssertionError("nothing to read")

    monkeypatch.setattr(suppliers.session, "execute", never)
    assert await suppliers.holds([a], CARD) == {}
