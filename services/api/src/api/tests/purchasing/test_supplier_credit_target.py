"""Port of src/lib/supplier-invoices/__tests__/credit-target.test.ts (15): which invoice an inbox credit note credits.

pickCreditTarget, normalizeInvoiceNumber, compareCreditToInvoice and creditNoteFromReading are pure. For
resolveInboxCreditTarget the TS mocked matchSupplierByIdentity and the supplier_invoices query and asserted the query's
filters; here match_supplier_by_identity is replaced where credit_target looks it up, the invoices are rows, and each
filter the TS asserted is pinned by a row it must keep out (another company's invoice, a non-positive one, a number
that only matches if `_` were a LIKE wildcard).
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.supplier_invoices import credit_target
from api.supplier_invoices.credit import compare_credit_to_invoice, credit_note_from_reading
from api.supplier_invoices.credit_target import CreditTargetCandidate, normalize_invoice_number, pick_credit_target, resolve_inbox_credit_target
from api.suppliers.match import SupplierMatch
from api.tests.purchasing.si_fakes import insert_si, insert_supplier
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def invoice(**overrides: Any) -> CreditTargetCandidate:
  return {  # type: ignore[return-value]
    "supplier_invoice_id": "si-1",
    "supplier_invoice_number": "10234",
    "arrival_number": 12,
    "supplier_id": "sup-1",
    "supplier_name": "Programvara AB",
    "invoice_date": "2026-09-01",
    "status": "approved",
    "currency": "SEK",
    "total": 10000,
    **overrides,
  }


def reading(**overrides: Any) -> dict[str, Any]:
  return {"supplierId": "sup-1", "referencedNumber": "10234", "total": -10000, "currency": "SEK", **overrides}


class TestPickCreditTargetByReferencedNumber:
  async def test_matches_the_one_invoice_it_references_for_its_whole_amount(self) -> None:
    result = pick_credit_target([invoice(), invoice(supplier_invoice_id="si-2", supplier_invoice_number="10235")], reading())
    assert (result["status"], result["matched_on"], result["credit_total"]) == ("matched", "invoice_number", 10000)
    assert result["invoice"] is not None and result["invoice"]["supplier_invoice_id"] == "si-1"

  async def test_reads_the_number_the_way_people_write_it(self) -> None:
    assert normalize_invoice_number(" #0010234 ") == "10234"
    assert normalize_invoice_number("f-2026 118") == "F-2026118"
    assert pick_credit_target([invoice()], reading(referencedNumber="#010234"))["status"] == "matched"

  async def test_flags_a_credit_note_for_less_than_the_invoice_as_partial(self) -> None:
    result = pick_credit_target([invoice()], reading(total=-2500))
    assert (result["status"], result["credit_total"]) == ("partial", 2500)
    assert result["invoice"] is not None and result["invoice"]["supplier_invoice_id"] == "si-1"

  async def test_flags_a_missing_larger_or_foreign_currency_amount_as_amount_differs(self) -> None:
    assert pick_credit_target([invoice()], reading(total=None))["status"] == "amount_differs"
    assert pick_credit_target([invoice()], reading(total=-12000))["status"] == "amount_differs"
    assert pick_credit_target([invoice()], reading(currency="EUR"))["status"] == "amount_differs"

  async def test_says_the_referenced_invoice_is_already_credited(self) -> None:
    result = pick_credit_target([invoice(status="credited")], reading())
    assert (result["status"], result["matched_on"]) == ("already_credited", "invoice_number")

  async def test_hands_back_several_open_invoices_with_the_number_as_ambiguous(self) -> None:
    result = pick_credit_target([invoice(), invoice(supplier_invoice_id="si-2", supplier_id="sup-2")], reading(supplierId=None))
    assert result["status"] == "ambiguous"
    assert [c["supplier_invoice_id"] for c in result["candidates"]] == ["si-1", "si-2"]


class TestPickCreditTargetBySupplierAndAmount:
  async def test_matches_the_suppliers_one_open_invoice_of_the_same_amount(self) -> None:
    result = pick_credit_target(
      [invoice(supplier_invoice_number="9001", total=4000), invoice(supplier_invoice_id="si-2", supplier_invoice_number="9002")],
      reading(referencedNumber=None),
    )
    assert (result["status"], result["matched_on"]) == ("matched", "supplier_amount")
    assert result["invoice"] is not None and result["invoice"]["supplier_invoice_id"] == "si-2"

  async def test_does_not_guess_between_two_invoices_of_the_same_amount(self) -> None:
    result = pick_credit_target(
      [invoice(supplier_invoice_number="9001"), invoice(supplier_invoice_id="si-2", supplier_invoice_number="9002")],
      reading(referencedNumber="unknown-ref"),
    )
    assert result["status"] == "ambiguous"
    assert len(result["candidates"]) == 2

  async def test_offers_the_suppliers_creditable_invoices_to_pick_from_when_nothing_fits(self) -> None:
    result = pick_credit_target([invoice(total=3000), invoice(supplier_invoice_id="si-2", status="credited", total=3000)], reading(referencedNumber=None))
    assert result["status"] == "none"
    assert [c["supplier_invoice_id"] for c in result["candidates"]] == ["si-1"]

  async def test_answers_none_with_nothing_to_pick_when_the_supplier_is_unknown(self) -> None:
    result = pick_credit_target([invoice()], reading(supplierId=None, referencedNumber=None))
    assert (result["status"], result["candidates"]) == ("none", [])


class TestCompareCreditToInvoice:
  async def test_compares_magnitudes_to_the_ore(self) -> None:
    assert compare_credit_to_invoice({"total": -1249.995, "currency": "SEK"}, {"total": 1250, "currency": "SEK"}) == "full"
    assert compare_credit_to_invoice({"total": 1249.5, "currency": None}, {"total": 1250, "currency": "SEK"}) == "partial"


class TestCreditNoteFromReading:
  async def test_trusts_magnitudes_not_signs_and_sums_net_and_vat_when_no_total_was_read(self) -> None:
    assert credit_note_from_reading({"totals": {"subtotal": -8000, "vatAmount": -2000, "total": None}})["total"] == 10000
    # The reported case: a positive total over a negative net and VAT.
    assert credit_note_from_reading({"totals": {"subtotal": -8000, "vatAmount": -2000, "total": 10000}})["total"] == 10000

  async def test_reads_the_credit_notes_own_number_and_date_and_the_invoice_it_references(self) -> None:
    result = credit_note_from_reading({"invoice": {"invoiceNumber": "K-778", "invoiceDate": "2026-09-18", "currency": "SEK", "creditedInvoiceNumber": "10234"}})
    assert {k: result[k] for k in ("creditNoteNumber", "creditNoteDate", "referencedNumber", "currency")} == {
      "creditNoteNumber": "K-778",
      "creditNoteDate": "2026-09-18",
      "referencedNumber": "10234",
      "currency": "SEK",
    }
    assert credit_note_from_reading({"invoice": {"invoiceDate": "18/9"}})["creditNoteDate"] is None


@pytest.fixture
def matched(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """matchSupplierByIdentity's answer (set by the case) and the identities it was asked about."""
  state: list[Any] = [None]

  async def match(_session: Any, _company: Any, identity: Any) -> SupplierMatch | None:
    state.append(identity)
    return state[0]

  monkeypatch.setattr(credit_target, "match_supplier_by_identity", match)
  return state


class TestResolveInboxCreditTarget:
  async def test_resolves_the_supplier_from_the_reading_and_reads_that_suppliers_invoices(
    self, session: AsyncSession, company: UUID, user: User, matched: list[Any]
  ) -> None:
    supplier = await insert_supplier(session, company, user.id, supplier_id=str(uuid4()), name="Programvara AB")
    target = await insert_si(session, company, user.id, supplier_id=supplier, supplier_invoice_number="10234", status="approved", total=10000)
    # Never a target: a non-positive row carrying the same number as people write it (it would make the answer
    # ambiguous).
    await insert_si(session, company, user.id, supplier_id=supplier, supplier_invoice_number="010234", total=0, subtotal=0, vat_amount=0, remaining_amount=0)
    matched[0] = SupplierMatch(supplier_id=supplier, matched_on="org_number")

    result = await resolve_inbox_credit_target(
      session,
      company,
      {
        "matched_supplier_id": None,
        "extracted_data": {
          "supplier": {"name": "Programvara AB", "orgNumber": "5561234567"},
          "invoice": {"creditedInvoiceNumber": "10234", "currency": "SEK"},
          "totals": {"total": -10000},
        },
      },
    )

    assert (result["status"], result["matched_on"]) == ("matched", "invoice_number")
    assert result["invoice"] is not None
    assert (result["invoice"]["supplier_invoice_id"], result["invoice"]["supplier_name"], result["invoice"]["total"]) == (target, "Programvara AB", 10000)

  async def test_searches_the_company_by_the_referenced_number_when_the_supplier_is_unknown(
    self, session: AsyncSession, company: UUID, user: User, matched: list[Any]
  ) -> None:
    # A number that only matches if `_` were a LIKE wildcard, and another company's invoice with the exact number.
    await insert_si(session, company, user.id, supplier_invoice_number="10X234")
    other = await make_company(session, user, name="Annat AB", active=False)
    await insert_si(session, other, user.id, supplier_invoice_number="10_234")

    result = await resolve_inbox_credit_target(session, company, {"extracted_data": {"invoice": {"creditedInvoiceNumber": "10_234"}, "totals": {"total": -1}}})

    assert result["status"] == "none"
