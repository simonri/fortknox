"""Port of src/lib/invoices/__tests__/rot-rut-service.test.ts (15): list_rot_rut_candidates never drops an invoice
silently (#1884). Each historical drop path lands in blocked with a reason, or in eligible where the drop was wrong:
  1. deduction lines without a header deduction_total  -> DEDUCTION_TOTAL_MISSING
  2. partially_paid with the customer share settled    -> eligible
  3. deduction of the other type                       -> NO_DEDUCTION_OF_TYPE (kept, with pointer)
  4. held by an in-flight begäran                      -> ALREADY_REQUESTED

The TS queued the three reads' rows (by header, by lines, active request items); here the invoices, items, customer
and begäran are rows, and the reads find them. An invoice the TS named by id is named by its invoice_number. The
request status 'queued' is outside the table's CHECK, so that case rewrites the status the active-items read returns.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices import rot_rut_service
from api.invoices.drafts import insert_invoice_items
from api.invoices.rot_rut_service import list_rot_rut_candidates
from api.models.user import User
from api.tests.invoicing.conftest import encrypt_personnummer, insert_customer, insert_invoice
from api.tests.invoicing.test_rot_rut_payout_file_and_settle_routes import refuse_reads
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# Synthetic test identity from Skatteverket's official example files.
PNR = "198406012388"
TODAY = "2026-07-02"


def rot_item(**overrides: Any) -> dict[str, Any]:
  return {
    "sort_order": 0,
    "line_type": "product",
    "description": "Arbete",
    "quantity": 1,
    "unit": "tim",
    "unit_price": 10000,
    "line_total": 10000,
    "vat_rate": 25,
    "vat_amount": 2500,
    "discount_percent": 0,
    "dimensions": {},
    "deduction_type": "rot",
    "deduction_amount": 3000,
    "labor_hours": 25,
    "work_type": "BYGG",
    "housing_designation": "Stockholm Vasastan 1:23",
    "apartment_number": None,
    "brf_org_number": None,
    **overrides,
  }


def rut_item() -> dict[str, Any]:
  return rot_item(deduction_type="rut", work_type="STAD", deduction_amount=6250, labor_hours=10, housing_designation=None)


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.customer: UUID | None = None
    self.ids: dict[UUID, str] = {}

  async def invoice(self, number: str, items: list[dict[str, Any]] | None = None, **columns: Any) -> UUID:
    """makeRotRow: a paid invoice of Kund AB (makeInvoice's 10 000 + 2 500), paid 2026-06-20, deduction 3 000 kr,
    the buyer's personnummer encrypted, carrying `items` (one ROT line by default)."""
    if self.customer is None:
      self.customer = await insert_customer(self.session, self.company, self.user.id, name="Kund AB")
    values: dict[str, Any] = {
      "status": "paid",
      "invoice_number": number,
      "customer_id": self.customer,
      "paid_at": "2026-06-20T10:00:00Z",
      "remaining_amount": 12500,
      "deduction_total": 3000,
      "deduction_personnummer_encrypted": encrypt_personnummer(PNR),
      "deduction_personnummer_last4": PNR[-4:],
      **columns,
    }
    paid_at = values.pop("paid_at")
    invoice_id = await insert_invoice(self.session, self.company, self.user.id, **values)
    await self.session.execute(text("UPDATE invoices SET paid_at = CAST(CAST(:p AS text) AS timestamptz) WHERE id = :i"), {"p": paid_at, "i": invoice_id})
    await insert_invoice_items(self.session, str(invoice_id), items if items is not None else [rot_item()])
    self.ids[invoice_id] = number
    return invoice_id

  async def rut(self, number: str, **columns: Any) -> UUID:
    """makeRutRow: the same invoice with one RUT line of 6 250 kr."""
    return await self.invoice(number, [rut_item()], **{"deduction_total": 6250, **columns})

  async def hold(self, invoice_id: UUID, status: str, name: str = "ROT 2026-01-15") -> None:
    """activeItem: a begäran in `status` holding the invoice."""
    request_id = uuid4()
    decided = {"decided_total": 3000} if status in ("paid", "partially_paid") else {}
    values: dict[str, Any] = {
      "id": request_id,
      "company_id": self.company,
      "user_id": self.user.id,
      "deduction_type": "rot",
      "name": name,
      "status": status,
      "requested_total": 3000,
      "file_name": "begaran.xml",
      **decided,
    }
    await self.session.execute(text(f"INSERT INTO rot_rut_payout_requests ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
    await self.session.execute(
      text("INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount) VALUES (:r, :i, 3000)"), {"r": request_id, "i": invoice_id}
    )

  async def list(self, type_: str = "rot") -> dict[str, Any]:
    return await list_rot_rut_candidates(self.session, self.company, type_, TODAY)


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


def numbers(entries: list[dict[str, Any]], world: World) -> list[str]:
  return [world.ids[UUID(e["invoice_id"])] for e in entries]


class TestListRotRutCandidates:
  async def test_lists_a_paid_rot_invoice_as_eligible_with_the_file_amounts(self, world: World) -> None:
    invoice_id = await world.invoice("F-1")
    result = await world.list()
    assert result["ok"] is True
    assert result["blocked"] == []
    [entry] = result["eligible"]
    assert {k: entry[k] for k in ("invoice_id", "customer_name", "personnummer_last4", "betalnings_datum", "pris_for_arbete", "begart_belopp")} == {
      "invoice_id": str(invoice_id),
      "customer_name": "Kund AB",
      "personnummer_last4": PNR[-4:],
      "betalnings_datum": "2026-06-20",
      "pris_for_arbete": 12500,
      "begart_belopp": 3000,
    }

  async def test_keeps_a_paid_rut_invoice_visible_under_rot_as_blocked_with_a_pointer_to_rut(self, world: World) -> None:
    # Drop path 3: NO_DEDUCTION_OF_TYPE used to be filtered out entirely, so the ROT view showed nothing at all.
    await world.rut("F-1")
    result = await world.list("rot")
    assert result["ok"] is True
    assert result["eligible"] == []
    [blocked] = result["blocked"]
    assert blocked["code"] == "NO_DEDUCTION_OF_TYPE"
    assert "RUT" in blocked["message"]

  async def test_lists_the_same_rut_invoice_as_eligible_under_rut(self, world: World) -> None:
    await world.rut("F-1")
    result = await world.list("rut")
    assert result["ok"] is True
    assert result["blocked"] == []
    [entry] = result["eligible"]
    assert entry["begart_belopp"] == 6250

  async def test_lists_a_half_krona_rut_deduction_as_eligible_with_begart_floored(self, world: World) -> None:
    # 125 kr work incl moms -> 62,50 kr deduction: whole-kronor file amounts floor to 62 (the 50 % cap); half-up
    # rounding used to block this invoice as DEDUCTION_EXCEEDS_PAYMENT (63 > 62).
    item = rot_item(
      deduction_type="rut", work_type="STAD", unit_price=100, line_total=100, vat_amount=25, deduction_amount=62.5, labor_hours=1, housing_designation=None
    )
    await world.invoice("F-1", [item], deduction_total=62.5)
    result = await world.list("rut")
    assert result["ok"] is True
    assert result["blocked"] == []
    [entry] = result["eligible"]
    assert (entry["pris_for_arbete"], entry["begart_belopp"]) == (125, 62)

  async def test_accepts_partially_paid_with_remaining_0_and_blocks_a_genuine_partial_with_the_amount(self, world: World) -> None:
    # Drop path 2: the customer paid their share but the status never flipped to paid. remaining_amount decides.
    await world.invoice("inv-settled", status="partially_paid", remaining_amount=0, paid_amount=9500)
    await world.invoice("inv-partial", status="partially_paid", remaining_amount=4000, paid_amount=5500)
    result = await world.list()
    assert result["ok"] is True
    assert numbers(result["eligible"], world) == ["inv-settled"]
    [blocked] = result["blocked"]
    assert (world.ids[UUID(blocked["invoice_id"])], blocked["code"]) == ("inv-partial", "NOT_PAID")
    assert "delbetald" in blocked["message"]

  async def test_surfaces_header_less_deduction_invoices_from_the_line_query_as_deduction_total_missing(self, world: World) -> None:
    # Drop path 1: deduction lines but deduction_total NULL/0 on the header; the old query filtered on > 0.
    await world.invoice("F-1", deduction_total=0)
    result = await world.list()
    assert result["ok"] is True
    assert result["eligible"] == []
    [blocked] = result["blocked"]
    assert blocked["code"] == "DEDUCTION_TOTAL_MISSING"

  async def test_blocks_an_invoice_held_by_a_generated_begaran_as_already_requested_naming_the_request(self, world: World) -> None:
    # Drop path 4: generated-but-never-uploaded requests silently consumed the invoice.
    invoice_id = await world.invoice("F-1")
    await world.hold(invoice_id, "generated")
    result = await world.list()
    assert result["ok"] is True
    assert result["eligible"] == []
    [blocked] = result["blocked"]
    assert blocked["code"] == "ALREADY_REQUESTED"
    assert "ROT 2026-01-15" in blocked["message"]
    assert "inte uppladdad" in blocked["message"]

  async def test_says_a_submitted_begaran_awaits_skatteverket_instead_of_suggesting_cancellation(self, world: World) -> None:
    invoice_id = await world.invoice("F-1")
    await world.hold(invoice_id, "submitted")
    result = await world.list()
    assert result["ok"] is True
    [blocked] = result["blocked"]
    assert blocked["code"] == "ALREADY_REQUESTED"
    assert "väntar på Skatteverkets beslut" in blocked["message"]
    assert "avbryt" not in blocked["message"]

  async def test_blocks_not_drops_an_invoice_whose_request_carries_an_unknown_status(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # The decided set is enumerated (paid/partially_paid): an unexpected request status lands in blocked with the
    # generic ALREADY_REQUESTED message, never vanishing from both lists.
    invoice_id = await world.invoice("F-1")
    await world.hold(invoice_id, "generated")
    real = rot_rut_service._page

    async def queued(session: AsyncSession, sql: str, params: dict[str, Any], from_: int, to: int) -> dict[str, Any]:
      page = await real(session, sql, params, from_, to)
      if "FROM rot_rut_payout_request_items" in sql:
        return {"data": [{**row, "request": {**row["request"], "status": "queued"}} for row in page["data"]]}
      return page

    monkeypatch.setattr(rot_rut_service, "_page", queued)
    result = await world.list()
    assert result["ok"] is True
    assert result["eligible"] == []
    [blocked] = result["blocked"]
    assert blocked["code"] == "ALREADY_REQUESTED"
    assert "ingår redan i" in blocked["message"]

  async def test_omits_invoices_whose_begaran_is_decided(self, world: World) -> None:
    invoice_id = await world.invoice("F-1")
    await world.hold(invoice_id, "paid")
    result = await world.list()
    assert result["ok"] is True
    assert (result["eligible"], result["blocked"]) == ([], [])

  async def test_omits_decided_invoices_of_the_other_type_too(self, world: World) -> None:
    # A rut invoice whose begäran was decided years ago must not resurface forever as NO_DEDUCTION_OF_TYPE.
    invoice_id = await world.rut("F-1")
    await world.hold(invoice_id, "paid", "RUT gammal")
    result = await world.list("rot")
    assert result["ok"] is True
    assert (result["eligible"], result["blocked"]) == ([], [])

  async def test_lets_the_other_type_pointer_win_over_already_requested_under_the_wrong_type(self, world: World) -> None:
    invoice_id = await world.rut("F-1")
    await world.hold(invoice_id, "generated", "RUT jan")
    result = await world.list("rot")
    assert result["ok"] is True
    [blocked] = result["blocked"]
    assert blocked["code"] == "NO_DEDUCTION_OF_TYPE"

  async def test_merges_the_header_and_line_queries_without_duplicating_an_invoice(self, world: World) -> None:
    # Found by both reads: a header total and a deduction line.
    await world.invoice("F-1")
    result = await world.list()
    assert result["ok"] is True
    assert len(result["eligible"]) == 1
    assert result["blocked"] == []

  async def test_orders_merged_candidates_by_payment_date(self, world: World) -> None:
    # The TS handed the newer one to the header read and the older one to the line read; here both reads find both,
    # and the newer one is written first: the merged list still comes out oldest first.
    # The ids sort the other way, so an id order would put the newer one first.
    await world.invoice("inv-new", paid_at="2026-06-20T10:00:00Z", id=UUID("00000000-0000-4000-8000-000000000001"))
    await world.invoice("inv-old", paid_at="2026-03-01T10:00:00Z", id=UUID("ffffffff-0000-4000-8000-000000000001"))
    result = await world.list()
    assert result["ok"] is True
    assert numbers(result["eligible"], world) == ["inv-old", "inv-new"]

  async def test_propagates_a_database_error(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await refuse_reads(monkeypatch)
    result = await world.list()
    assert result["ok"] is False
    assert "division by zero" in str(result["dbError"])
