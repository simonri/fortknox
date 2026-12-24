"""src/lib/bokslut/accruals/__tests__/auto-detect.test.ts, against the invoice tables."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.closing import repository
from api.closing.service import detect_periodisering
from api.models.user import User
from api.tests.banking.match_fakes import insert_supplier, insert_supplier_invoice, insert_supplier_items
from api.tests.bookkeeping.conftest import insert_period
from api.tests.invoicing.conftest import insert_customer, insert_invoice
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass
class Books:
  session: AsyncSession
  user: User
  company: UUID
  periods: dict[int, str] = field(default_factory=dict)

  async def detect(self, year: int = 2025, **options: Any) -> list[Any]:
    return await detect_periodisering(self.session, self.company, self.periods[year], **options)

  async def supplier_invoice(
    self,
    notes: str,
    subtotal: int,
    *,
    day: str = "2025-12-15",
    items: Sequence[tuple[str, str]] = (("Tjänst", "6550"),),
    supplier: str = "Leverantör AB",
    status: str = "approved",
    **columns: Any,
  ) -> str:
    values = {"supplier_invoice_number": f"LF-{uuid4()}", "subtotal_sek": Decimal(subtotal), **columns}
    invoice = await insert_supplier_invoice(
      self.session,
      self.company,
      self.user.id,
      status=status,
      total=subtotal,
      supplier_name=supplier,
      subtotal=Decimal(subtotal),
      notes=notes,
      invoice_date=date.fromisoformat(day),
      **values,
    )
    await insert_supplier_items(self.session, invoice, [{"description": d, "account_number": a, "line_total": subtotal} for d, a in items])
    return str(invoice)

  async def customer_invoice(self, notes: str, subtotal: int, *, item: str = "Abonnemang", status: str = "sent", **columns: Any) -> str:
    customer = await insert_customer(self.session, self.company, self.user.id, "Kund AB")
    invoice = await insert_invoice(
      self.session,
      self.company,
      self.user.id,
      status=status,
      customer_id=customer,
      notes=notes,
      subtotal=Decimal(subtotal),
      vat_amount=Decimal(0),
      total=Decimal(subtotal),
      invoice_date=date(2025, 12, 1),
      due_date=date(2025, 12, 31),
      **{"invoice_number": f"F-{uuid4()}", **columns},
    )
    await self.session.execute(text("INSERT INTO invoice_items (invoice_id, description) VALUES (:i, :d)"), {"i": invoice, "d": item})
    return str(invoice)

  async def schedule(self, supplier_invoice: str, *, status: str = "active") -> None:
    await self.session.execute(
      text("""
        INSERT INTO accrual_schedules (user_id, company_id, direction, supplier_invoice_id, balance_account, target_account,
                                       total_amount, period_start, period_end, months, status)
        VALUES (:u, :c, 'expense', :i, '1730', '5800', 12000, '2025-07-01', '2026-06-30', 12, :s)
      """),
      {"u": self.user.id, "c": self.company, "i": supplier_invoice, "s": status},
    )

  async def framework(self, value: str) -> None:
    await self.session.execute(text("UPDATE companies SET accounting_framework = :f WHERE id = :c"), {"f": value, "c": self.company})


@pytest_asyncio.fixture
async def books(session: AsyncSession, user: User) -> Books:
  company = await make_company(session, user)
  periods = {year: str(await insert_period(session, company, user.id, f"{year}-01-01", f"{year}-12-31")) for year in (2025, 2026)}
  return Books(session, user, company, periods)


NEXT_YEAR = "period 2026-01-01 till 2026-12-31"
LICENCE = "Mjukvarulicens period: 2025-07-01 till 2026-06-30"


class TestDetectPeriodisering:
  async def test_an_unknown_period_gives_nothing(self, books: Books) -> None:
    assert await detect_periodisering(books.session, books.company, str(uuid4())) == []
    assert await detect_periodisering(books.session, books.company, "period-1") == []

  async def test_another_companys_period_gives_nothing(self, books: Books) -> None:
    other = await make_company(books.session, books.user, name="Annan AB", active=False)
    await books.supplier_invoice(LICENCE, 12000)
    assert await detect_periodisering(books.session, other, books.periods[2025]) == []

  async def test_the_period_is_read_by_company(self, books: Books) -> None:
    other = await make_company(books.session, books.user, name="Annan AB", active=False)
    assert await repository.fiscal_period(books.session, other, books.periods[2025]) is None

  async def test_a_supplier_invoice_that_spans_year_end_is_pro_rated(self, books: Books) -> None:
    invoice = await books.supplier_invoice(
      LICENCE, 12000, day="2025-07-01", items=[("Årslicens", "5800")], supplier="Acme SaaS AB", supplier_invoice_number="LF-100"
    )
    assert await books.detect() == [
      {
        "source_invoice_id": invoice,
        "source_type": "supplier_invoice",
        "original_amount": 12000,
        # 181 of 365 days fall after 2025-12-31.
        "periodisering_amount": Decimal("5950.68"),
        "parsed_start": "2025-07-01",
        "parsed_end": "2026-06-30",
        "confidence": "high",
        "reason": "Leverantörsfakturan löper 2025-07-01: 2026-06-30. 181 av 365 dagar avser nästa räkenskapsår.",
        "source_label": "Acme SaaS AB (lev.faktura LF-100)",
        "suggested_prepaid_account": "1710",
        "suggested_deferred_account": None,
      }
    ]

  @pytest.mark.parametrize("document_type", ["proforma", "delivery_note", "quote"])
  async def test_only_reads_fakturor(self, books: Books, document_type: str) -> None:
    """Proformas, delivery notes and quotes are never booked, so there is nothing to periodise."""
    await books.customer_invoice(NEXT_YEAR, 24000, document_type=document_type)
    assert await books.detect() == []

  @pytest.mark.parametrize("status", ["draft", "cancelled"])
  async def test_an_invoice_that_is_not_issued_is_not_read(self, books: Books, status: str) -> None:
    await books.customer_invoice(NEXT_YEAR, 24000, status=status)
    assert await books.detect() == []

  async def test_a_supplier_invoice_not_yet_approved_is_not_read(self, books: Books) -> None:
    await books.supplier_invoice(NEXT_YEAR, 24000, status="registered")
    assert await books.detect() == []

  async def test_a_customer_invoice_with_a_service_window_in_its_notes(self, books: Books) -> None:
    await books.customer_invoice("Årsabonnemang för period 2026-01-01 till 2026-12-31", 24000, invoice_number="F-2001")
    [suggestion] = await books.detect()
    assert suggestion["source_type"] == "invoice"
    assert suggestion["confidence"] == "high"
    # The whole amount belongs to the next year.
    assert suggestion["periodisering_amount"] == 24000
    assert (suggestion["suggested_deferred_account"], suggestion["suggested_prepaid_account"]) == ("2970", None)
    assert suggestion["source_label"] == "Kund AB (faktura F-2001)"
    assert suggestion["reason"].startswith("Kundfakturan löper ")

  async def test_a_range_from_a_line_item_is_medium_confidence(self, books: Books) -> None:
    await books.supplier_invoice("Försäkringspremie", 6000, items=[("Försäkring period 2026-01-01 till 2026-06-30", "6310")])
    [suggestion] = await books.detect()
    assert (suggestion["confidence"], suggestion["periodisering_amount"]) == ("medium", 6000)

  async def test_ignores_a_range_that_ends_within_the_period(self, books: Books) -> None:
    await books.supplier_invoice("Hyra perioden 2025-06-01 till 2025-08-31", 4000, day="2025-06-01")
    assert await books.detect() == []

  async def test_ignores_an_invoice_without_a_parseable_range(self, books: Books) -> None:
    await books.supplier_invoice("Tack för köpet hos oss!", 5000)
    assert await books.detect() == []

  async def test_sorts_by_confidence_then_by_amount_descending(self, books: Books) -> None:
    medium = await books.supplier_invoice("Försäkring", 9000, items=[("Period 2026-01-01 till 2026-12-31", "6310")])
    high = await books.supplier_invoice("Mjukvara perioden 2026-01-01 till 2026-12-31", 6000)
    higher = await books.supplier_invoice("Mjukvara perioden 2026-01-01 till 2026-12-31", 7000)
    assert [s["source_invoice_id"] for s in await books.detect()] == [higher, high, medium]

  async def test_excludes_an_invoice_a_lopande_schedule_already_covers(self, books: Books) -> None:
    """Suggesting it again would periodise the same amount twice."""
    invoice = await books.supplier_invoice(LICENCE, 12000)
    await books.schedule(invoice)
    assert await books.detect() == []

  async def test_a_cancelled_schedule_does_not_exclude(self, books: Books) -> None:
    invoice = await books.supplier_invoice(LICENCE, 12000)
    await books.schedule(invoice, status="cancelled")
    assert [s["source_invoice_id"] for s in await books.detect()] == [invoice]

  async def test_under_5_000_kr_is_low_confidence_citing_k2_by_default(self, books: Books) -> None:
    await books.supplier_invoice(f"Domänförnyelse {NEXT_YEAR}", 1200)
    [suggestion] = await books.detect()
    # Low, so the wizard does not pre-tick it.
    assert suggestion["confidence"] == "low"
    assert suggestion["reason"].endswith(" Under 5 000 kr: behöver normalt inte periodiseras (K2).")

  async def test_cites_k1_for_an_enskild_firma(self, books: Books) -> None:
    await books.supplier_invoice(f"Domänförnyelse {NEXT_YEAR}", 1200)
    [suggestion] = await books.detect(entity_type="enskild_firma")
    assert suggestion["confidence"] == "low"
    assert "Under 5 000 kr: behöver normalt inte periodiseras (K1)." in suggestion["reason"]

  async def test_at_or_above_5_000_kr_keeps_its_confidence(self, books: Books) -> None:
    await books.supplier_invoice(LICENCE, 12000)
    await books.supplier_invoice(NEXT_YEAR, 5000)
    for suggestion in await books.detect(entity_type="enskild_firma"):
      assert suggestion["confidence"] == "high"
      assert "Under 5 000 kr" not in suggestion["reason"]

  async def test_compares_the_sek_amount_of_a_foreign_currency_invoice(self, books: Books) -> None:
    # 460 EUR is numerically under 5 000, its 5 200 kr are not.
    await books.supplier_invoice(f"SaaS-licens {NEXT_YEAR}", 460, currency="EUR", subtotal_sek=Decimal(5200))
    [suggestion] = await books.detect()
    assert suggestion["confidence"] == "high"
    assert "Under 5 000 kr" not in suggestion["reason"]

  async def test_a_foreign_currency_invoice_under_the_limit_in_sek_is_low(self, books: Books) -> None:
    await books.supplier_invoice(f"SaaS-licens {NEXT_YEAR}", 6000, currency="JPY", subtotal_sek=Decimal(400))
    [suggestion] = await books.detect()
    assert suggestion["confidence"] == "low"

  async def test_skips_the_limit_for_a_foreign_currency_invoice_without_a_sek_amount(self, books: Books) -> None:
    await books.supplier_invoice(f"SaaS-licens {NEXT_YEAR}", 120, currency="EUR", subtotal_sek=None)
    [suggestion] = await books.detect()
    assert suggestion["confidence"] == "high"
    assert "Under 5 000 kr" not in suggestion["reason"]

  async def test_never_applies_the_limit_to_a_personnel_cost(self, books: Books) -> None:
    await books.supplier_invoice("Utbildning personal period 2026-01-01 till 2026-03-31", 1500, items=[("Kurs", "7610")])
    [suggestion] = await books.detect(entity_type="enskild_firma")
    assert suggestion["confidence"] == "high"
    assert "Under 5 000 kr" not in suggestion["reason"]

  async def test_applies_the_limit_to_a_79xx_line(self, books: Books) -> None:
    await books.supplier_invoice("Diverse kostnad period 2026-01-01 till 2026-03-31", 1500, items=[("Övrigt", "7990")])
    [suggestion] = await books.detect()
    assert suggestion["confidence"] == "low"
    assert "Under 5 000 kr" in suggestion["reason"]

  async def test_applies_the_limit_to_a_customer_invoice(self, books: Books) -> None:
    await books.customer_invoice("Supportavtal för period 2026-01-01 till 2026-12-31", 2400)
    [suggestion] = await books.detect()
    assert suggestion["confidence"] == "low"
    assert "Under 5 000 kr" in suggestion["reason"]

  async def test_reads_every_invoice_and_every_schedule_past_1_000_rows(self, books: Books) -> None:
    supplier = await insert_supplier(books.session, books.company, books.user.id)
    params = {"u": books.user.id, "c": books.company, "s": supplier}
    # Invoices 1..1000 of 2024 each have a schedule; 2025 has 1 001, whose first is covered too.
    await books.session.execute(
      text("""
        INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date,
                                       due_date, status, currency, subtotal, subtotal_sek, total, remaining_amount, notes)
        SELECT :u, :c, :s, 100000 + i, 'LF-' || i, CASE WHEN i <= 1000 THEN DATE '2024-07-01' ELSE DATE '2025-07-01' END,
               DATE '2025-07-31', 'approved', 'SEK', 12000, 12000, 12000, 12000,
               'Mjukvarulicens period: 2025-07-01 till 2026-06-30'
        FROM generate_series(1, 2001) AS i
      """),
      params,
    )
    await books.session.execute(
      text("""
        INSERT INTO accrual_schedules (user_id, company_id, direction, supplier_invoice_id, balance_account, target_account,
                                       total_amount, period_start, period_end, months)
        SELECT :u, :c, 'expense', id, '1730', '5800', 12000, DATE '2025-07-01', DATE '2026-06-30', 12
        FROM supplier_invoices WHERE company_id = :c AND supplier_id = :s AND arrival_number <= 101001
      """),
      params,
    )
    labels = {s["source_label"] for s in await books.detect()}
    assert len(labels) == 1000
    assert "Leverantor AB (lev.faktura LF-1001)" not in labels
    assert "Leverantor AB (lev.faktura LF-2001)" in labels


class TestTheLimitFollowsTheRulesForTheCompanyAndTheYear:
  async def one(self, books: Books, year: int, subtotal: int, window: tuple[str, str], entity_type: str = "aktiebolag") -> Any:
    await books.supplier_invoice(f"Tjänst period {window[0]} till {window[1]}", subtotal, day=f"{year}-12-31")
    [suggestion, *_] = await books.detect(year, entity_type=entity_type)
    return suggestion

  async def test_k2_from_a_year_starting_2026_7_000_kr(self, books: Books) -> None:
    await books.framework("k2")
    suggestion = await self.one(books, 2026, 6000, ("2027-01-01", "2027-12-31"))
    assert suggestion["confidence"] == "low"
    assert "Under 7 000 kr: behöver normalt inte periodiseras (K2)." in suggestion["reason"]

  async def test_k2_for_a_year_starting_2025_still_5_000_kr(self, books: Books) -> None:
    await books.framework("k2")
    suggestion = await self.one(books, 2025, 6000, ("2026-01-01", "2026-12-31"))
    assert suggestion["confidence"] == "high"
    assert "behöver normalt inte" not in suggestion["reason"]

  async def test_k3_never_calls_a_small_item_immaterial(self, books: Books) -> None:
    await books.framework("k3")
    suggestion = await self.one(books, 2026, 1200, ("2027-01-01", "2027-12-31"))
    assert suggestion["confidence"] == "high"
    assert "behöver normalt inte" not in suggestion["reason"]

  async def test_an_enskild_firma_keeps_the_k1_limit_in_2026(self, books: Books) -> None:
    await books.framework("k2")
    window = ("2027-01-01", "2027-12-31")
    assert (await self.one(books, 2026, 6000, window, "enskild_firma"))["confidence"] == "high"
    await books.supplier_invoice("Tjänst period 2027-01-01 till 2027-12-31", 4000, day="2026-12-31")
    small = (await books.detect(2026, entity_type="enskild_firma"))[1]
    assert "Under 5 000 kr: behöver normalt inte periodiseras (K1)." in small["reason"]

  async def test_the_invoice_amount_decides_not_the_periodiseringsbelopp(self, books: Books) -> None:
    """BFN's kommentar to K2 2.4. 31 of 396 days (about 1 879 kr) of a 24 000 kr invoice fall after the year end."""
    await books.framework("k2")
    suggestion = await self.one(books, 2026, 24000, ("2026-01-01", "2027-01-31"))
    assert suggestion["periodisering_amount"] < 7000
    assert suggestion["confidence"] == "high"

  async def test_an_unreadable_framework_counts_as_k2(self, books: Books) -> None:
    await books.supplier_invoice("Tjänst period 2027-01-01 till 2027-12-31", 6000, day="2026-12-31")
    await books.session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    await books.session.execute(text("ALTER TABLE companies RENAME COLUMN accounting_framework TO accounting_framework_gone"))
    [suggestion] = await books.detect(2026, entity_type="aktiebolag")
    assert "Under 7 000 kr" in suggestion["reason"]
