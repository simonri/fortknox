"""Port of src/lib/agent/intents/__tests__/verifikation-draft.test.ts. Accounted's assertions on a select's column names are the
reads of real rows here."""

from typing import Any

import pytest
from api.agent.intents import verifikation_draft as module
from api.agent.intents.verifikation_draft import verifikation_draft
from api.tests.agent.conftest import Calls, insert_row, second_company
from api.tests.agent.intent_rows import BOOKKEEPING_SETTINGS, FISCAL_YEARS, capture, make_unreadable, prompt
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_lines, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ENTRY = {"id": "e1", "entry_date": "2026-05-01", "description": "Inköp", "status": "draft"}


def render(**captured: Any) -> str:
  return prompt(verifikation_draft, {"entry": None, "current_lines": [], "period_status": None, "description_hint": None, "underlag": [], **captured})


class TestTools:
  def test_carries_the_tools_its_ground_rules_name(self) -> None:
    assert {
      "gnubok_get_document_content",
      "gnubok_list_inbox_items",
      "gnubok_get_inbox_item",
      "gnubok_list_unmatched_documents",
    } <= set(verifikation_draft.tools)

  def test_can_stage_the_voucher(self) -> None:
    assert "gnubok_create_voucher" in verifikation_draft.tools


class TestPrompt:
  def test_renders_the_shared_rules(self) -> None:
    assert "- UNDERLAG FÖRST: " in render()

  def test_reads_the_underlag_before_proposing_accounts(self) -> None:
    for words in ("1. UNDERLAG FÖRST.", "gnubok_list_inbox_items", "gnubok_get_document_content"):
      assert words in render()

  def test_stages_a_new_voucher_with_its_inbox_underlag(self) -> None:
    assert "gnubok_create_voucher" in render()
    assert "inbox_item_id" in render()

  def test_guards_against_duplicating_a_draft(self) -> None:
    assert "Staga INTE en ny verifikation för ett utkast som redan finns" in render(entry=ENTRY)

  def test_surfaces_what_was_read_off_the_underlag(self) -> None:
    underlag = {
      "document_id": "doc-1",
      "file_name": "kvitto.pdf",
      "merchant_name": "Clas Ohlson",
      "receipt_date": "2026-05-01",
      "total_amount": 499,
      "vat_amount": 99.8,
      "currency": "SEK",
      "raw_extraction": None,
    }
    out = render(entry=ENTRY, underlag=[underlag])
    assert "UNDERLAG kopplat till verifikationen" in out
    assert "document_id=doc-1, leverantör=Clas Ohlson, datum=2026-05-01, total=499 SEK, moms=99,8 SEK" in out

  def test_warns_of_a_locked_period(self) -> None:
    assert "PERIODEN ÄR LÅST" in render(entry=ENTRY, period_status={"period_id": "p1", "status": "locked", "lock_date": "2025-12-31"})

  def test_flags_lines_that_do_not_balance(self) -> None:
    lines = [
      {"account_number": "5410", "debit_amount": 500, "credit_amount": None, "description": "Förbrukning"},
      {"account_number": "1930", "debit_amount": None, "credit_amount": 400, "description": "Bank"},
    ]
    assert "⚠ Diff: 100: debet ≠ kredit" in render(entry=ENTRY, current_lines=lines)


@pytest.mark.asyncio
class TestCapture:
  async def draft(self, session: AsyncSession, tenant: Seeded) -> str:
    entry_id = await insert_draft_journal_entry(session, tenant, description="Inköp")
    await insert_lines(session, entry_id, [Line("5410", debit_amount=500)])
    await session.execute(text("UPDATE journal_entry_lines SET line_description = 'Förbrukningsinventarier' WHERE journal_entry_id = :e"), {"e": entry_id})
    return str(entry_id)

  async def rendered(self, session: AsyncSession, tenant: Seeded, entry_id: str) -> tuple[Any, str]:
    captured = await capture(verifikation_draft, session, tenant, journal_entry_id=entry_id)
    return captured, prompt(verifikation_draft, captured)

  async def lock_year(self, session: AsyncSession, tenant: Seeded) -> None:
    await session.execute(text("UPDATE fiscal_periods SET locked_at = '2026-06-01T09:00:00Z' WHERE id = :p"), {"p": tenant.fiscal_period_id})

  async def lock_through(self, session: AsyncSession, tenant: Seeded, day: str | None) -> None:
    await session.execute(
      text(f"""
        INSERT INTO company_settings (company_id, bookkeeping_locked_through) VALUES (:c, {"NULL" if day is None else f"'{day}'"})
        ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
      """),
      {"c": tenant.company_id},
    )

  async def test_reads_the_text_of_each_line(self, session: AsyncSession, tenant: Seeded) -> None:
    captured, _ = await self.rendered(session, tenant, await self.draft(session, tenant))
    assert captured["current_lines"] == [{"account_number": "5410", "debit_amount": 500, "credit_amount": 0, "description": "Förbrukningsinventarier"}]

  async def test_reads_the_documents_of_the_draft(self, session: AsyncSession, tenant: Seeded) -> None:
    entry_id = await self.draft(session, tenant)
    document_id = await insert_row(
      session,
      "document_attachments",
      company_id=tenant.company_id,
      user_id=tenant.user_id,
      storage_path="a",
      file_name="kvitto.pdf",
      sha256_hash="a",
      journal_entry_id=entry_id,
      extracted_data={"supplier": {"name": "Clas Ohlson"}, "totals": {"total": 499}},
    )
    [underlag] = (await self.rendered(session, tenant, entry_id))[0]["underlag"]
    assert (underlag["document_id"], underlag["merchant_name"], underlag["total_amount"], underlag["currency"]) == (document_id, "Clas Ohlson", 499, None)

  async def test_says_nothing_of_locks_in_an_open_period(self, session: AsyncSession, tenant: Seeded) -> None:
    captured, out = await self.rendered(session, tenant, await self.draft(session, tenant))
    assert captured["period_status"] == {"period_id": str(tenant.fiscal_period_id), "status": "open", "lock_date": None}
    for words in ("PERIODEN ÄR LÅST", "PERIODEN ÄR STÄNGD", "PERIODLÅSET KUNDE INTE LÄSAS"):
      assert words not in out

  async def test_refuses_a_locked_period(self, session: AsyncSession, tenant: Seeded) -> None:
    entry_id = await self.draft(session, tenant)
    await self.lock_year(session, tenant)
    captured, out = await self.rendered(session, tenant, entry_id)
    assert captured["period_status"]["status"] == "locked"
    for words in ("PERIODEN ÄR LÅST", FISCAL_YEARS, BOOKKEEPING_SETTINGS):
      assert words in out
    assert "redan BOKFÖRD" not in out

  async def test_refuses_a_date_behind_the_companys_lock_date(self, session: AsyncSession, tenant: Seeded) -> None:
    entry_id = await self.draft(session, tenant)
    await self.lock_through(session, tenant, "2026-06-30")
    captured, out = await self.rendered(session, tenant, entry_id)
    assert (captured["period_status"]["status"], captured["period_status"]["lock_date"]) == ("locked", "2026-06-30")
    assert "PERIODEN ÄR LÅST" in out

  async def test_refuses_a_closed_period_without_offering_to_unlock_it(self, session: AsyncSession, tenant: Seeded) -> None:
    entry_id = await self.draft(session, tenant)
    await self.lock_year(session, tenant)
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": tenant.fiscal_period_id})
    captured, out = await self.rendered(session, tenant, entry_id)
    assert captured["period_status"]["status"] == "closed"
    assert "låsa upp perioden" not in out
    for words in (
      "PERIODEN ÄR STÄNGD",
      "årsredovisningen för året är undertecknad, fastställd eller inskickad",
      f"företagets ägare kan öppna året igen under {FISCAL_YEARS}",
      "rättelse i det öppna räkenskapsåret",
    ):
      assert words in out

  async def test_fails_closed_when_the_lock_lookup_raises(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "resolve_period_status_for_date", Calls(RuntimeError("PostgREST 500")))
    captured, out = await self.rendered(session, tenant, await self.draft(session, tenant))
    assert captured["period_status"]["status"] == "unknown"
    assert "PERIODLÅSET KUNDE INTE LÄSAS" in out
    assert "utgå INTE från att perioden är öppen" in out

  async def test_a_lookup_that_failed_is_unknown_never_a_lock(self, session: AsyncSession, tenant: Seeded) -> None:
    entry_id = await self.draft(session, tenant)
    await make_unreadable(session, "company_settings", "bookkeeping_locked_through")
    captured, out = await self.rendered(session, tenant, entry_id)
    assert captured["period_status"]["status"] == "unknown"
    assert "PERIODLÅSET KUNDE INTE LÄSAS" in out
    for words in ("PERIODEN ÄR LÅST", "låsa upp perioden"):
      assert words not in out

  async def test_points_a_posted_entry_in_a_locked_period_at_storno(self, session: AsyncSession, tenant: Seeded) -> None:
    entry_id = str(await insert_posted_journal_entry(session, tenant, voucher_number=1))
    assert "Verifikationen är dessutom redan BOKFÖRD" not in (await self.rendered(session, tenant, entry_id))[1]
    await self.lock_year(session, tenant)
    _, out = await self.rendered(session, tenant, entry_id)
    assert "enligt BFL 5 kap 5 § är storno" in out

  async def test_reads_nothing_without_an_entry(self, tenant: Seeded) -> None:
    captured = await capture(verifikation_draft, None, tenant, description="Köp av router")  # type: ignore[arg-type]
    assert captured == {"entry": None, "current_lines": [], "period_status": None, "description_hint": "Köp av router", "underlag": []}

  async def test_another_companys_entry_is_not_read(self, session: AsyncSession, tenant: Seeded) -> None:
    entry_id = await self.draft(session, tenant)
    elsewhere = Seeded(tenant.user_id, await second_company(session, tenant), tenant.fiscal_period_id)
    captured, _ = await self.rendered(session, elsewhere, entry_id)
    assert (captured["entry"], captured["current_lines"]) == (None, [])
