"""Port of src/lib/payments/__tests__/payee-alerts.test.ts: api.transactions.payments.payee_alerts and payee_registration over
real suppliers, invoices and decisions. The TS asserted which tables were read; where nothing may be read, a session that
refuses every statement stands in."""

from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.conftest import refuse
from api.tests.banking.test_payments_batch_service import insert_invoice
from api.tests.tenancy.conftest import make_company
from api.transactions.operation_context import OperationContext
from api.transactions.payments.payee_alerts import decide_supplier_payee, hold_for, list_supplier_payee_alerts, load_payee_holds, read_invoice_payee
from api.transactions.payments.payee_registration import assess_registered_payee, payee_alert_warning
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
      self.session, self.company_id, self.user_id, supplier_id=self.supplier_id, **{"supplier_invoice_number": f"F-{uuid4()}", **payee, **overrides}
    )
    return {"id": invoice_id, "supplier_id": str(self.supplier_id), **payee}

  async def set_card(self, **card: Any) -> None:
    """The stored card of the supplier: CARD unless said otherwise."""
    values = {**CARD, "name": "Derome Bygg AB", **card}
    await self.session.execute(
      text(f"""
        INSERT INTO suppliers (id, user_id, company_id, supplier_type, {", ".join(values)})
        VALUES (:id, :u, :c, 'swedish_business', {", ".join(f":{k}" for k in values)})
        ON CONFLICT (id) DO UPDATE SET {", ".join(f"{k} = EXCLUDED.{k}" for k in values)}
      """),
      {"id": self.supplier_id, "u": self.user_id, "c": self.company_id, **values},
    )

  async def card(self) -> dict[str, Any]:
    row = await self.session.execute(text(f"SELECT {', '.join(CARD)} FROM suppliers WHERE id = :id"), {"id": self.supplier_id})
    return dict(row.mappings().one())

  async def decisions(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(
      text("""
        SELECT company_id, supplier_id, payee_key, decision, decided_by, source_supplier_invoice_id::text AS source_supplier_invoice_id,
               note, supplier_card_updated
        FROM supplier_payee_confirmations WHERE company_id = :c ORDER BY decided_at
      """),
      {"c": self.company_id},
    )
    return [dict(row) for row in rows.mappings()]

  def ctx(self) -> OperationContext:
    return OperationContext(session=self.session, company_id=self.company_id, user_id=self.user_id, log=Mock())

  async def assess(self, details: dict[str, Any] | None) -> Any:
    return await assess_registered_payee(self.session, self.company_id, self.supplier_id, details)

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


EMPTY = {"bankgiro": None}


class TestAssessRegisteredPayee:
  """At registration, before the card is touched."""

  async def test_keeps_what_the_document_states_and_lets_the_card_take_details_it_lacks_when_nothing_alerts(self, suppliers: Suppliers) -> None:
    await suppliers.set_card(**EMPTY)
    assert await suppliers.assess({"bankgiro": "9020-0007"}) == {
      "stated": {"payee_bankgiro": "9020-0007", "payee_plusgiro": None, "payee_iban": None, "payee_bic": None},
      "alert": None,
      "backfill": True,
      "stated_key": "bankgiro:90200007",
      "card_key": None,
    }

  async def test_alerts_and_leaves_the_card_alone_for_a_changed_account_and_a_new_one_at_a_supplier_paid_before(self, suppliers: Suppliers) -> None:
    await suppliers.set_card(bankgiro=None, plusgiro="1234566")
    changed = await suppliers.assess({"bankgiro": "9020-0007"})
    # Both accounts as keys, so a staging preview can name them (accounted#15).
    assert (changed["alert"], changed["backfill"]) == ("changed", False)
    assert (changed["stated_key"], changed["card_key"]) == ("bankgiro:90200007", "plusgiro:1234566")

    await suppliers.set_card(**EMPTY)
    await suppliers.invoice(status="paid")
    new = await suppliers.assess({"bankgiro": "9020-0007"})
    assert (new["alert"], new["backfill"]) == ("new_supplier_account", False)

  async def test_lets_the_card_take_an_iban_printed_beside_its_bankgiro_and_alerts_nothing(self, suppliers: Suppliers) -> None:
    """crm#1220."""
    await suppliers.set_card()
    assert await suppliers.assess({"bankgiro": "5050-1055", "iban": "SE45 5000 0000 0583 9825 7466", "bic": "ESSESESS"}) == {
      "stated": {"payee_bankgiro": "5050-1055", "payee_plusgiro": None, "payee_iban": IBAN, "payee_bic": "ESSESESS"},
      "alert": None,
      "backfill": True,
      "stated_key": "bankgiro:50501055",
      "card_key": "bankgiro:50501055",
    }
    # The scan read only the IBAN: a payment still uses the card's bankgiro.
    only_iban = await suppliers.assess({"iban": IBAN})
    assert (only_iban["alert"], only_iban["backfill"]) == (None, True)
    # Another bankgiro beside it alerts, and the card stays as it is.
    other = await suppliers.assess({"bankgiro": "9020-0007", "iban": IBAN})
    assert (other["alert"], other["backfill"]) == ("changed", False)
    # A card that pays only an IBAN: another IBAN alerts.
    await suppliers.set_card(bankgiro=None, iban="SE3550000000054910000003")
    other_iban = await suppliers.assess({"iban": IBAN})
    assert (other_iban["alert"], other_iban["backfill"]) == ("changed", False)
    assert (other_iban["stated_key"], other_iban["card_key"]) == (f"iban:{IBAN}", "iban:SE3550000000054910000003")

  async def test_never_reads_the_card_for_a_document_without_payment_details_and_never_fails_a_registration(
    self, suppliers: Suppliers, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def never(*_: Any, **__: Any) -> None:
      raise AssertionError("nothing to read")

    with monkeypatch.context() as m:
      m.setattr(session, "execute", never)
      unread = await suppliers.assess({"bankgiro": "not a giro"})
    assert (unread["alert"], unread["backfill"]) == (None, True)

    # A failed read, and a supplier the company does not have: nothing to compare with, and the transaction survives.
    for supplier_id in ("not-a-uuid", uuid4()):
      failed = await assess_registered_payee(session, suppliers.company_id, supplier_id, {"bankgiro": "9020-0007"})
      assert (failed["alert"], failed["backfill"], failed["stated_key"]) == (None, True, "bankgiro:90200007")
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1

  async def test_words_a_warning_for_the_person_booking_the_invoice(self) -> None:
    assert payee_alert_warning("changed")["code"] == "SUPPLIER_PAYEE_CHANGED"
    assert payee_alert_warning("new_supplier_account")["code"] == "SUPPLIER_PAYEE_NEW"


class TestListSupplierPayeeAlerts:
  async def test_lists_unpaid_invoices_whose_account_alerts_with_old_and_new_as_labels_under_the_company(
    self, suppliers: Suppliers, session: AsyncSession, user: User
  ) -> None:
    await suppliers.set_card()
    a = await suppliers.invoice(supplier_invoice_number="F-a", due_date="2026-10-31")
    await suppliers.invoice(payee_bankgiro="5050-1055")
    # Neither a paid invoice nor one that states no account (a credit note is never in a payable status, by its CHECK).
    await suppliers.invoice(status="paid", remaining_amount=0)
    await suppliers.invoice(payee_bankgiro=None)
    # Nor another company's.
    other = Suppliers(session, await make_company(session, user), user.id)
    await other.set_card()
    await other.invoice()

    arrival = (await session.execute(text("SELECT arrival_number FROM supplier_invoices WHERE id = :id"), {"id": a["id"]})).scalar_one()
    assert await list_supplier_payee_alerts(session, suppliers.company_id) == [
      {
        "supplier_invoice_id": a["id"],
        "supplier_id": str(suppliers.supplier_id),
        "supplier_name": "Derome Bygg AB",
        "supplier_invoice_number": "F-a",
        "arrival_number": arrival,
        "due_date": "2026-10-31",
        "alert": "changed",
        "decision": None,
        "hold": "payee_unconfirmed",
        "old_payee": "BG 5050-1055",
        "new_payee": "BG 9020-0007",
      }
    ]

  @pytest.mark.parametrize(("status", "listed"), [("registered", True), ("approved", True), ("partially_paid", True), ("overdue", True), ("disputed", False)])
  async def test_reads_the_payable_statuses(self, suppliers: Suppliers, status: str, listed: bool) -> None:
    await suppliers.set_card()
    await suppliers.invoice(status=status)
    assert len(await list_supplier_payee_alerts(suppliers.session, suppliers.company_id)) == int(listed)

  async def test_reads_at_most_cap_invoices_earliest_due_first(self, suppliers: Suppliers) -> None:
    await suppliers.set_card()
    await suppliers.invoice(due_date="2026-11-30")
    first = await suppliers.invoice(due_date="2026-10-31")
    rows = await list_supplier_payee_alerts(suppliers.session, suppliers.company_id, cap=1)
    assert [row["supplier_invoice_id"] for row in rows] == [first["id"]]


class TestDecideSupplierPayee:
  @pytest_asyncio.fixture
  async def invoice_id(self, suppliers: Suppliers) -> str:
    await suppliers.set_card()
    return (await suppliers.invoice())["id"]

  async def test_confirms_in_the_persons_name_and_makes_the_account_the_cards_payment_account(self, suppliers: Suppliers, invoice_id: str) -> None:
    outcome = await decide_supplier_payee(suppliers.ctx(), invoice_id, "confirmed", note=" ringde leverantören ")
    assert outcome.ok
    assert outcome.data == {
      "supplier_invoice_id": invoice_id,
      "supplier_id": str(suppliers.supplier_id),
      "decision": "confirmed",
      "payee": "BG 9020-0007",
      "supplier_card_updated": True,
    }
    assert await suppliers.card() == {**CARD, "bankgiro": "9020-0007"}
    assert await suppliers.decisions() == [
      {
        "company_id": suppliers.company_id,
        "supplier_id": suppliers.supplier_id,
        "payee_key": "bankgiro:90200007",
        "decision": "confirmed",
        "decided_by": suppliers.user_id,
        "source_supplier_invoice_id": invoice_id,
        "note": "ringde leverantören",
        "supplier_card_updated": True,
      }
    ]

  async def test_rejects_without_touching_the_card_and_confirms_without_it_when_asked(self, suppliers: Suppliers, invoice_id: str) -> None:
    rejected = await decide_supplier_payee(suppliers.ctx(), invoice_id, "rejected", update_supplier_card=True)
    assert (rejected.ok, rejected.data["decision"], rejected.data["supplier_card_updated"]) == (True, "rejected", False)
    confirmed = await decide_supplier_payee(suppliers.ctx(), invoice_id, "confirmed", update_supplier_card=False)
    assert (confirmed.ok, confirmed.data["supplier_card_updated"]) == (True, False)
    assert await suppliers.card() == CARD
    assert len(await suppliers.decisions()) == 2

  async def test_previews_on_a_dry_run_and_writes_nothing(self, suppliers: Suppliers, invoice_id: str) -> None:
    outcome = await decide_supplier_payee(suppliers.ctx(), invoice_id, "confirmed", dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview == {
      "supplier_invoice_id": invoice_id,
      "supplier_id": str(suppliers.supplier_id),
      "supplier_name": "Derome Bygg AB",
      "decision": "confirmed",
      "current_supplier_account": "BG 5050-1055",
      "invoice_account": "BG 9020-0007",
      "alert": "changed",
      "previous_decision": None,
      "updates_supplier_card": True,
    }
    assert await suppliers.decisions() == []
    assert await suppliers.card() == CARD

  async def test_refuses_an_invoice_with_nothing_to_decide_an_unknown_invoice_and_a_failed_card_write_before_deciding(
    self, suppliers: Suppliers, session: AsyncSession, invoice_id: str
  ) -> None:
    same = await suppliers.invoice(payee_bankgiro="5050-1055")
    nothing = await decide_supplier_payee(suppliers.ctx(), same["id"], "confirmed")
    assert (nothing.ok, nothing.code, nothing.details) == (False, "SUPPLIER_PAYEE_NOTHING_TO_DECIDE", {"kind": "same"})
    unknown = await decide_supplier_payee(suppliers.ctx(), uuid4(), "confirmed")
    assert (unknown.ok, unknown.code) == (False, "SI_NOT_FOUND")

    async with refuse(session, "suppliers", errcode="42501"):
      failed = await decide_supplier_payee(suppliers.ctx(), invoice_id, "confirmed")
    assert (failed.ok, failed.code) == (False, "SUPPLIER_PAYEE_DECISION_FAILED")
    assert await suppliers.decisions() == []

  async def test_a_failed_decision_insert_answers_the_same_refusal(self, suppliers: Suppliers, session: AsyncSession, invoice_id: str) -> None:
    async with refuse(session, "supplier_payee_confirmations", "INSERT"):
      failed = await decide_supplier_payee(suppliers.ctx(), invoice_id, "rejected")
    assert (failed.ok, failed.code) == (False, "SUPPLIER_PAYEE_DECISION_FAILED")

  @pytest.mark.parametrize(
    ("note", "kept"), [("x" * 501, "x" * 500), ("x" * 499 + "\U0001f600", "x" * 499), ("   ", None)], ids=["long", "split pair", "blank"]
  )
  async def test_keeps_500_characters_of_the_note_and_no_empty_one(self, suppliers: Suppliers, invoice_id: str, note: str, kept: str | None) -> None:
    assert (await decide_supplier_payee(suppliers.ctx(), invoice_id, "rejected", note=note)).ok
    assert (await suppliers.decisions())[0]["note"] == kept


class TestReadInvoicePayee:
  async def test_answers_the_view_with_the_latest_decision_and_whether_the_invoice_can_still_be_paid(self, suppliers: Suppliers) -> None:
    await suppliers.set_card()
    a = await suppliers.invoice(status="paid", remaining_amount=0)
    await suppliers.decide("bankgiro:90200007", "confirmed", "2026-10-13T10:00:00Z")
    await suppliers.decide("bankgiro:90200007", "rejected", "2026-10-14T10:00:00Z")
    assert await read_invoice_payee(suppliers.session, suppliers.company_id, a["id"]) == {
      "supplier_invoice_id": a["id"],
      "supplier_id": str(suppliers.supplier_id),
      "supplier_name": "Derome Bygg AB",
      "kind": "changed",
      "alert": "changed",
      "decision": "rejected",
      "hold": "payee_rejected",
      "old_payee": "BG 5050-1055",
      "new_payee": "BG 9020-0007",
      "new_payee_key": "bankgiro:90200007",
      "last_decision": {"decision": "rejected", "decided_at": "2026-10-14T10:00:00+00:00", "note": None},
      "payable": False,
    }

  async def test_an_unpaid_invoice_is_payable_and_another_companys_is_not_found(self, suppliers: Suppliers, session: AsyncSession, user: User) -> None:
    await suppliers.set_card()
    a = await suppliers.invoice()
    view = await read_invoice_payee(session, suppliers.company_id, a["id"])
    assert view is not None
    assert (view["payable"], view["last_decision"]) == (True, None)
    assert await read_invoice_payee(session, await make_company(session, user), a["id"]) is None
