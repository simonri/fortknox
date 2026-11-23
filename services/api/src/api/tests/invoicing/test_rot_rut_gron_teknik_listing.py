"""Port of src/lib/invoices/__tests__/rot-rut-gron-teknik-listing.test.ts (14): a grön teknik invoice is listed
honestly on its own list, with the figures Skatteverkets e-tjänst asks for, and never enters a HUS (ROT/RUT) file;
ROT/RUT listings count it instead of repeating a pointer row per invoice.

The HUS-file cases are pure. The listing cases run list_rot_rut_candidates / list_gron_teknik_candidates over real
invoices, items, customers and begäran (the TS queued the three reads' rows); an invoice is named by its
invoice_number where the TS named it by id. The paging cases build the 1 001 decided invoices in SQL and record each
page the reads ask for, where the TS recorded `.range()` and `.order()`.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices import rot_rut_service
from api.invoices.drafts import insert_invoice_items
from api.invoices.rot_rut_file import build_rot_rut_file, evaluate_invoice_for_file
from api.invoices.rot_rut_service import list_gron_teknik_candidates, list_rot_rut_candidates
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.fixtures.accounted_rows import make_invoice
from api.tests.invoicing.conftest import insert_customer, insert_invoice
from api.tests.parties.owner_fakes import encrypt_personnummer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Synthetic test identity from Skatteverket's official example files.
PNR = "198406012388"
PNR_ENCRYPTED = encrypt_personnummer(PNR)
TODAY = "2026-09-30"


def item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "invoice-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Solceller med montage",
    "quantity": 1,
    "unit": "st",
    "unit_price": 40000,
    "line_total": 40000,
    "vat_rate": 25,
    "vat_amount": 10000,
    "deduction_type": "gron_teknik",
    "deduction_amount": 7500,
    "labor_hours": 16,
    "work_type": "INSTALLATION_SOLCELLER",
    "housing_designation": "Exempelby 1:1",
    "apartment_number": None,
    "brf_org_number": None,
    "created_at": "2026-09-01T00:00:00Z",
    **overrides,
  }


def rot_item() -> dict[str, Any]:
  return item(deduction_type="rot", work_type="EL", unit_price=10000, line_total=10000, vat_amount=2500, deduction_amount=3750)


def row(id_: str, items: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
  return {
    **make_invoice(
      id=id_,
      status="paid",
      paid_at="2026-09-20T10:00:00Z",
      deduction_total=sum(i["deduction_amount"] or 0 for i in items),
      deduction_personnummer_encrypted=PNR_ENCRYPTED,
      deduction_personnummer_last4=PNR[-4:],
      items=[{**i, "invoice_id": id_} for i in items],
    ),
    "customer": {"id": "customer-1", "name": "Kund"},
    **overrides,
  }


def gron(id_: str = "inv-gron") -> dict[str, Any]:
  return row(id_, [item()])


def rot(id_: str = "inv-rot") -> dict[str, Any]:
  return row(id_, [rot_item()])


class TestHusFile:
  def test_evaluating_a_gron_teknik_invoice_as_rot_or_rut_points_at_the_gron_teknik_e_tjanst(self) -> None:
    for type_ in ("rot", "rut"):
      result = evaluate_invoice_for_file(type_, gron(), TODAY)
      assert result["ok"] is False
      assert result["blocker"]["code"] == "NO_DEDUCTION_OF_TYPE"
      assert "e-tjänst för grön teknik" in result["blocker"]["message"]

  def test_build_rot_rut_file_produces_no_file_for_gron_teknik_invoices_even_alongside_a_rot_one(self) -> None:
    only_gron = build_rot_rut_file(type_="rot", name="ROT", invoices=[gron()], today=TODAY)
    assert only_gron["xml"] is None
    assert only_gron["arenden"] == []
    both = build_rot_rut_file(type_="rot", name="ROT", invoices=[gron(), rot()], today=TODAY)
    assert [a["invoice_id"] for a in both["arenden"]] == ["inv-rot"]
    assert [b["invoice_id"] for b in both["blockers"]] == ["inv-gron"]
    assert "INSTALLATION" not in both["xml"]

  def test_an_invoice_mixing_rot_and_gron_teknik_is_blocked_as_mixed_naming_gron_teknik(self) -> None:
    mixed = row("inv-mixed", [item(deduction_type="rot", work_type="EL"), item(id="item-2")])
    result = evaluate_invoice_for_file("rot", mixed, TODAY)
    assert result["ok"] is False
    assert result["blocker"]["code"] == "MIXED_DEDUCTION_TYPES"
    assert "grön teknik" in result["blocker"]["message"]

  def test_keeps_the_rot_rut_pointer_text_unchanged(self) -> None:
    result = evaluate_invoice_for_file("rut", rot(), TODAY)
    assert result["ok"] is False
    assert result["blocker"]["message"] == "Fakturans avdrag är ROT: fakturan hanteras under ROT, inte RUT."


# ── The listings, over rows ─────────────────────────────────────────────────────────────────────────────────────


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.customer: UUID | None = None

  async def invoice(self, number: str, items: list[dict[str, Any]], **columns: Any) -> UUID:
    """row(): a paid invoice of Kund carrying `items`, its deduction total the lines' sum."""
    if self.customer is None:
      self.customer = await insert_customer(self.session, self.company, self.user.id, name="Kund")
    total = sum(i["line_total"] + i["vat_amount"] for i in items)
    values: dict[str, Any] = {
      "status": "paid",
      "invoice_number": number,
      "customer_id": self.customer,
      "paid_at": "2026-09-20T10:00:00Z",
      "subtotal": sum(i["line_total"] for i in items),
      "vat_amount": sum(i["vat_amount"] for i in items),
      "total": total,
      "deduction_total": sum(i["deduction_amount"] or 0 for i in items),
      "deduction_personnummer_encrypted": PNR_ENCRYPTED,
      "deduction_personnummer_last4": PNR[-4:],
      **columns,
    }
    paid_at = values.pop("paid_at")
    invoice_id = await insert_invoice(self.session, self.company, self.user.id, **values)
    await self.session.execute(text("UPDATE invoices SET paid_at = CAST(CAST(:p AS text) AS timestamptz) WHERE id = :i"), {"p": paid_at, "i": invoice_id})
    await insert_invoice_items(self.session, str(invoice_id), [{**i, "discount_percent": 0, "dimensions": {}} for i in items])
    return invoice_id

  async def gron(self, number: str = "inv-gron", **columns: Any) -> UUID:
    return await self.invoice(number, [item()], **columns)

  async def rot(self, number: str = "inv-rot", **columns: Any) -> UUID:
    return await self.invoice(number, [rot_item()], **columns)


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


def numbers(entries: list[dict[str, Any]]) -> list[str]:
  return [e["invoice_number"] for e in entries]


@pytest.mark.asyncio
class TestListRotRutCandidates:
  async def test_a_rot_list_counts_gron_teknik_invoices_in_other_type_counts_and_never_lists_them(self, world: World) -> None:
    await world.gron()
    await world.rot()
    await world.gron("inv-gron-2")
    result = await list_rot_rut_candidates(world.session, world.company, "rot", TODAY)
    assert result["ok"] is True
    assert numbers(result["eligible"]) == ["inv-rot"]
    assert result["blocked"] == []
    assert result["other_type_counts"] == {"gron_teknik": 2}


@pytest.mark.asyncio
class TestListGronTeknikCandidates:
  async def test_lists_a_paid_gron_teknik_invoice_with_the_e_tjanst_figures_and_counts_rot_rut_invoices(self, world: World) -> None:
    gron_id = await world.gron()
    await world.rot()
    result = await list_gron_teknik_candidates(world.session, world.company, TODAY)
    assert result["ok"] is True
    assert result["blocked"] == []
    assert result["other_type_counts"] == {"rot": 1}
    [entry] = result["eligible"]
    assert (entry["invoice_id"], entry["customer_name"], entry["personnummer_last4"], entry["betalnings_datum"]) == (
      str(gron_id),
      "Kund",
      PNR[-4:],
      "2026-09-20",
    )
    assert (entry["begart_belopp"], entry["ovrig_kostnad"]) == (7500, 0)
    assert entry["installations"] == [
      {
        "work_type": "INSTALLATION_SOLCELLER",
        "label": "Installation av solceller",
        "antal_timmar": 16,
        "kostnad": 50000,
        "begart_belopp": 7500,
        "betalt_belopp": 42500,
      }
    ]

  async def test_shows_why_an_invoice_cannot_be_requested_yet(self, world: World) -> None:
    await world.invoice("inv-unpaid", [item()], status="partially_paid", paid_at=None, paid_amount=1000)
    await world.invoice("inv-no-property", [item(housing_designation=None)])
    await world.invoice("inv-no-hours", [item(labor_hours=None)])
    await world.invoice("inv-no-pnr", [item()], deduction_personnummer_encrypted=None)
    result = await list_gron_teknik_candidates(world.session, world.company, TODAY)
    assert result["ok"] is True
    assert result["eligible"] == []
    assert {b["invoice_number"]: b["code"] for b in result["blocked"]} == {
      "inv-unpaid": "NOT_PAID",
      "inv-no-property": "MISSING_PROPERTY",
      "inv-no-hours": "MISSING_HOURS",
      "inv-no-pnr": "MISSING_PERSONNUMMER",
    }

  async def test_surfaces_a_database_error_instead_of_an_empty_list(self, world: World) -> None:
    await world.gron()
    await world.session.execute(text("ALTER TABLE invoice_items RENAME TO invoice_items_away"))
    try:
      result = await list_gron_teknik_candidates(world.session, world.company, TODAY)
    finally:
      await world.session.execute(text("ALTER TABLE invoice_items_away RENAME TO invoice_items"))
    assert result["ok"] is False


@pytest.mark.asyncio
class TestOrderAndRowContents:
  async def test_lists_the_newest_payment_first(self, world: World) -> None:
    await world.gron("inv-older", paid_at="2026-03-02T10:00:00Z")
    await world.gron("inv-middle", paid_at="2026-06-02T10:00:00Z")
    await world.gron("inv-newer", paid_at="2026-09-02T10:00:00Z")
    result = await list_gron_teknik_candidates(world.session, world.company, TODAY)
    assert numbers(result["eligible"]) == ["inv-newer", "inv-middle", "inv-older"]

  async def test_carries_the_property_the_e_tjanst_asks_for(self, world: World) -> None:
    await world.gron()
    await world.invoice("inv-brf", [item(housing_designation=None, apartment_number="1201", brf_org_number="769600-1234")])
    result = await list_gron_teknik_candidates(world.session, world.company, TODAY)
    by_number = {e["invoice_number"]: e["property"] for e in result["eligible"]}
    assert by_number["inv-gron"] == {"fastighet": "Exempelby 1:1"}
    assert by_number["inv-brf"] == {"lagenhetsNr": "1201", "brfOrgNr": "167696001234"}


@pytest.mark.asyncio
class TestRequestWindow:
  async def test_marks_an_invoice_paid_before_last_year_as_past_the_31_january_deadline(self, world: World) -> None:
    await world.gron("inv-2024", paid_at="2024-11-20T10:00:00Z")
    await world.gron("inv-2025", paid_at="2025-12-20T10:00:00Z")
    await world.gron("inv-2026", paid_at="2026-01-10T10:00:00Z")
    in_january = await list_gron_teknik_candidates(world.session, world.company, "2026-01-31")
    in_february = await list_gron_teknik_candidates(world.session, world.company, "2026-02-01")

    def past_on(result: dict[str, Any]) -> dict[str, bool]:
      return {e["invoice_number"]: e["past_deadline"] for e in result["eligible"]}

    assert past_on(in_january) == {"inv-2024": True, "inv-2025": False, "inv-2026": False}
    assert past_on(in_february) == {"inv-2024": True, "inv-2025": True, "inv-2026": False}


# ── Paging: the newest paid invoices are never cut off at 1 000 rows ────────────────────────────────────────────

OLD_COUNT = 1001

# 1 001 old paid invoices (even: grön teknik, odd: ROT), each with its deduction line and all held by one decided
# begäran: the first page of each read is full of invoices both lists skip before any evaluation.
_OLD_INVOICES = """
  INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount,
                        total, vat_rate, vat_treatment, paid_at, deduction_total, deduction_personnummer_encrypted, deduction_personnummer_last4)
  SELECT gen_random_uuid(), :u, :c, :cu, 'old-' || lpad(n::text, 4, '0'), DATE '2026-01-01', DATE '2026-01-31', 'paid', 'SEK',
         40000, 10000, 50000, 25, 'standard_25', TIMESTAMPTZ '2026-01-15 10:00:00+00', CASE WHEN n % 2 = 0 THEN 7500 ELSE 3750 END,
         :pnr, :last4
    FROM generate_series(0, :count - 1) AS n
"""

_OLD_ITEMS = """
  INSERT INTO invoice_items (invoice_id, sort_order, line_type, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount,
                             deduction_type, deduction_amount, labor_hours, work_type, housing_designation)
  SELECT i.id, 0, 'product', 'Arbete', 1, 'st', 40000, 40000, 25, 10000,
         CASE WHEN i.deduction_total = 7500 THEN 'gron_teknik' ELSE 'rot' END, i.deduction_total, 16,
         CASE WHEN i.deduction_total = 7500 THEN 'INSTALLATION_SOLCELLER' ELSE 'EL' END, 'Exempelby 1:1'
    FROM invoices i WHERE i.company_id = :c AND i.invoice_number LIKE 'old-%'
"""

_DECIDED_ITEMS = """
  INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount)
  SELECT :r, i.id, i.deduction_total FROM invoices i WHERE i.company_id = :c AND i.invoice_number LIKE 'old-%'
"""


class PageSpy:
  def __init__(self) -> None:
    self.pages: list[tuple[str, int, int, bool]] = []


@pytest_asyncio.fixture
async def paged(world: World, monkeypatch: pytest.MonkeyPatch) -> PageSpy:
  session, company, user = world.session, world.company, world.user
  customer = await insert_customer(session, company, user.id, name="Kund")
  world.customer = customer
  params = {"u": user.id, "c": company, "cu": customer, "pnr": PNR_ENCRYPTED, "last4": PNR[-4:], "count": OLD_COUNT}
  await session.execute(text(_OLD_INVOICES), params)
  await session.execute(text(_OLD_ITEMS), {"c": company})
  request_id = uuid4()
  async with replica(session):
    await session.execute(
      text("""
        INSERT INTO rot_rut_payout_requests (id, company_id, user_id, deduction_type, name, status, requested_total, decided_total, decided_at, file_name)
        VALUES (:id, :c, :u, 'rot', 'Begäran', 'paid', 1, 1, now(), 'begaran.xml')
      """),
      {"id": request_id, "c": company, "u": user.id},
    )
    await session.execute(text(_DECIDED_ITEMS), {"r": request_id, "c": company})
  await world.gron("inv-gron-newest")
  await world.rot("inv-rot-newest")

  spy = PageSpy()
  real = rot_rut_service._page

  async def recorded(session_: AsyncSession, sql: str, params_: dict[str, Any], from_: int, to: int) -> dict[str, Any]:
    table = "rot_rut_payout_request_items" if "FROM rot_rut_payout_request_items" in sql else "invoices"
    spy.pages.append((table, from_, to, bool(" ORDER BY " in sql and ".id ASC" in sql)))
    return await real(session_, sql, params_, from_, to)

  monkeypatch.setattr(rot_rut_service, "_page", recorded)
  return spy


@pytest.mark.asyncio
class TestPaging:
  async def test_lists_the_newest_gron_teknik_invoice_and_still_skips_every_decided_one(self, world: World, paged: PageSpy) -> None:
    result = await list_gron_teknik_candidates(world.session, world.company, TODAY)
    assert result["ok"] is True
    assert numbers(result["eligible"]) == ["inv-gron-newest"]
    assert result["blocked"] == []
    assert result["other_type_counts"] == {"rot": 1}

  async def test_lists_the_newest_rot_invoice_on_the_rot_list_and_counts_the_newest_gron_teknik_one(self, world: World, paged: PageSpy) -> None:
    result = await list_rot_rut_candidates(world.session, world.company, "rot", TODAY)
    assert result["ok"] is True
    assert numbers(result["eligible"]) == ["inv-rot-newest"]
    assert result["blocked"] == []
    assert result["other_type_counts"] == {"gron_teknik": 1}

  async def test_pages_every_read_on_a_stable_total_order(self, world: World, paged: PageSpy) -> None:
    await list_gron_teknik_candidates(world.session, world.company, TODAY)
    assert [(f, t) for table, f, t, _ in paged.pages if table == "invoices"] == [(0, 999), (1000, 1999), (0, 999), (1000, 1999)]
    assert [(f, t) for table, f, t, _ in paged.pages if table == "rot_rut_payout_request_items"] == [(0, 999), (1000, 1999)]
    assert all(by_id for *_, by_id in paged.pages)
