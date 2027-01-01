"""Ports of src/lib/agent/intents/__tests__/{registry,general-help,shared-rules,bokslut-step}.test.ts. Every prompt is compared
whole with Accounted's in tests/parity/agent/test_parity_agent_api05.py; Accounted's assertions on a select's column names are
the reads of real rows here."""

from datetime import date
from typing import Any

import pytest
from api.agent.intents import vat_review as vat_review_module
from api.agent.intents.bokslut_step import bokslut_step
from api.agent.intents.general_help import general_help
from api.agent.intents.invoice_draft import invoice_draft
from api.agent.intents.registry import get_intent
from api.agent.intents.shared_rules import AGENT_GROUND_RULES
from api.tests.agent.conftest import insert_row, second_company
from api.tests.agent.intent_rows import INCOMING, SV, capture, prompt
from api.tests.fixtures.pg import Seeded, insert_fiscal_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

LOCKED_AT = "2026-02-01T10:00:00+00:00"


class TestRegistry:
  def test_resolves_the_intents_the_chat_still_runs(self) -> None:
    for intent_id in ("general.help", "verifikation.draft"):
      found = get_intent(intent_id)
      assert found is not None
      assert found.id == intent_id

  def test_no_longer_knows_the_onboarding_interview(self) -> None:
    assert get_intent("onboarding.intake") is None


class TestGeneralHelp:
  @pytest.mark.parametrize(
    "tool",
    [
      "gnubok_categorize_transaction",
      "gnubok_create_invoice",
      "gnubok_create_voucher",
      "gnubok_correct_entry",
      "gnubok_reverse_journal_entry",
      "gnubok_approve_supplier_invoice",
      "gnubok_mark_invoice_as_paid",
      "gnubok_run_year_end",
      "gnubok_match_transaction_to_invoice",
    ],
  )
  def test_exposes_no_write_tools(self, tool: str) -> None:
    assert tool not in general_help.tools

  def test_refuses_to_propose_categorization_in_prose_and_invents_no_ui(self) -> None:
    out = prompt(general_help, {"route": "/transactions"})
    assert "Dokumentinkorgen" not in out
    assert '"Fråga …"-knappen' not in out
    assert "Hitta aldrig på knappar" in out
    assert "INTE per-transaktions-bokföringsförslag" in out
    assert "godkänner du dessa" in out

  def test_forbids_fabricating_that_it_staged_anything(self) -> None:
    assert "ALDRIG fabricera" in prompt(general_help, {"route": None})


class TestGroundRules:
  def test_keeps_the_bookkeeping_heuristics_it_owns(self) -> None:
    for rule in ("UNDERLAG FÖRST", "INGA BAS-KONTONUMMER", "KOLLA HISTORIK FÖRST", "REPRESENTATION", "KÄNDA MOTPARTER"):
      assert rule in AGENT_GROUND_RULES

  def test_is_a_block_of_rules(self) -> None:
    assert len(AGENT_GROUND_RULES.split("\n")) > 10

  def test_sends_a_missing_underlag_to_the_real_menu_entry(self) -> None:
    assert INCOMING in AGENT_GROUND_RULES
    assert "Dokumentinkorgen" not in AGENT_GROUND_RULES

  def test_describes_both_correction_tracks_with_the_pages_labels(self) -> None:
    assert "kan aldrig redigeras direkt" not in AGENT_GROUND_RULES
    assert 'knappen "Rätta"' not in AGENT_GROUND_RULES
    assert "ÖPPEN, OLÅST period" in AGENT_GROUND_RULES
    for key in (
      "correct_menu",
      "strike_lines",
      "correct_metadata",
      "correct_lines",
      "correct_date",
      "reverse_action",
      "delete_entry",
      "correct_opening_balances",
    ):
      assert f'"{SV["journal_detail"][key]}"' in AGENT_GROUND_RULES

  def test_leaves_the_epistemics_to_the_system_prompt(self) -> None:
    for rule in ("12 %→6 %", "GISSA INTE BOLAGETS VERKSAMHET", "är du säker?"):
      assert rule not in AGENT_GROUND_RULES


@pytest.mark.asyncio
class TestBokslutCapture:
  async def test_reads_the_period_and_its_state(self, session: AsyncSession, tenant: Seeded) -> None:
    captured = await capture(bokslut_step, session, tenant, step_id="accruals", fiscal_year_end=None)
    assert captured == {
      "step_id": "accruals",
      "period_lookup_failed": False,
      "fiscal_period": {
        "id": str(tenant.fiscal_period_id),
        "period_start": "2026-01-01",
        "period_end": "2026-12-31",
        "status": "open",
        "lock_date": None,
      },
      "entity_type": (await session.execute(text("SELECT entity_type::text FROM companies WHERE id = :c"), {"c": tenant.company_id})).scalar_one(),
    }

  async def test_takes_the_latest_year_or_the_one_asked_for(self, session: AsyncSession, tenant: Seeded) -> None:
    await insert_fiscal_period(session, tenant.user_id, tenant.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
    assert (await capture(bokslut_step, session, tenant))["fiscal_period"]["period_end"] == "2026-12-31"
    assert (await capture(bokslut_step, session, tenant, fiscal_year_end="2025-12-31"))["fiscal_period"]["period_end"] == "2025-12-31"

  async def test_maps_a_lock_to_locked_and_a_close_to_closed(self, session: AsyncSession, tenant: Seeded) -> None:
    await session.execute(text(f"UPDATE fiscal_periods SET locked_at = '{LOCKED_AT}' WHERE id = :p"), {"p": tenant.fiscal_period_id})
    locked = (await capture(bokslut_step, session, tenant))["fiscal_period"]
    assert (locked["status"], locked["lock_date"]) == ("locked", LOCKED_AT)
    # Closed wins over locked.
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": tenant.fiscal_period_id})
    assert (await capture(bokslut_step, session, tenant))["fiscal_period"]["status"] == "closed"

  async def test_fails_closed_when_the_period_lookup_errors(self, session: AsyncSession, tenant: Seeded) -> None:
    captured = await capture(bokslut_step, session, tenant, fiscal_year_end="inget datum")
    assert captured["fiscal_period"] is None
    assert captured["period_lookup_failed"] is True
    assert captured["entity_type"] is not None

  async def test_a_company_without_a_year_is_no_failed_lookup(self, session: AsyncSession, tenant: Seeded) -> None:
    bare = Seeded(tenant.user_id, await second_company(session, tenant), tenant.fiscal_period_id)
    captured = await capture(bokslut_step, session, bare)
    assert (captured["fiscal_period"], captured["period_lookup_failed"]) == (None, False)


def step(status: str | None = "open", lock_date: str | None = None, failed: bool = False) -> str:
  period: dict[str, Any] = {"id": "p", "period_start": "2025-01-01", "period_end": "2025-12-31", "status": status, "lock_date": lock_date}
  return prompt(bokslut_step, {"step_id": "accruals", "period_lookup_failed": failed, "fiscal_period": period if status else None, "entity_type": "aktiebolag"})


class TestBokslutPrompt:
  def test_states_an_open_period_without_a_warning(self) -> None:
    out = step()
    assert "Räkenskapsår: 2025-01-01 → 2025-12-31 (status: öppen)" in out
    for warning in ("VARNING", "Perioden är LÅST", "Perioden är STÄNGD"):
      assert warning not in out

  def test_tells_the_agent_not_to_propose_bookings_in_a_closed_period(self) -> None:
    out = step("closed")
    for words in ("(status: stängd)", "Perioden är STÄNGD", "BFL 5 kap 5 §", "Föreslå inga bokningar"):
      assert words in out

  def test_tells_the_agent_a_locked_period_must_be_unlocked_first(self) -> None:
    out = step("locked", LOCKED_AT)
    for words in ("(status: låst)", "Perioden är LÅST", LOCKED_AT):
      assert words in out

  def test_never_presents_an_unresolvable_year_as_open(self) -> None:
    failed, missing = step(None, failed=True), step(None)
    assert "uppslaget av räkenskapsåret misslyckades" in failed
    assert "OKÄND" in failed
    assert "inget räkenskapsår hittades" in missing
    for out in (failed, missing):
      assert "Anta INTE att året är öppet" in out
      assert "status: öppen" not in out

  def test_points_the_cash_method_cut_off_at_the_staging_tool(self) -> None:
    out = step()
    assert "använd gnubok_post_kontantmetod_cutoff" in out
    assert "egen verifikation på balansdagen (ingen vändning)" in out
    assert "Bokför aldrig avgränsningen manuellt" in out
    for words in ("tillfälligt avstängd", "KONTANTMETOD_CUTOFF_SUSPENDED", "visa alla föreslagna verifikat och vändningar"):
      assert words not in out

  def test_exposes_the_tools_its_instructions_name(self) -> None:
    assert {"gnubok_list_fiscal_periods", "gnubok_year_end_readiness", "gnubok_post_kontantmetod_cutoff"} <= set(bokslut_step.tools)


@pytest.mark.asyncio
async def test_invoice_draft_finds_the_customer_through_the_invoice(session: AsyncSession, tenant: Seeded) -> None:
  owner = {"company_id": tenant.company_id, "user_id": tenant.user_id}
  customer_id = await insert_row(session, "customers", **owner, name="Kund BV", country="NL", customer_type="eu_business", vat_number="NL1")
  invoice_id = await insert_row(
    session,
    "invoices",
    **owner,
    customer_id=customer_id,
    invoice_number="7",
    invoice_date=date(2026, 5, 12),
    due_date=date(2026, 6, 11),
    total=1250,
    status="draft",
  )
  await session.execute(
    text("INSERT INTO company_settings (company_id, moms_period) VALUES (:c, 'quarterly') ON CONFLICT (company_id) DO UPDATE SET moms_period = 'quarterly'"),
    {"c": tenant.company_id},
  )
  captured = await capture(invoice_draft, session, tenant, invoice_id=invoice_id)
  assert (captured["customer"]["id"], captured["customer"]["name"], captured["customer"]["vat_number"]) == (customer_id, "Kund BV", "NL1")
  assert captured["invoice"] == {"id": invoice_id, "invoice_number": "7", "status": "draft", "total": 1250, "currency": "SEK"}
  assert captured["recent_invoices"] == [{"invoice_number": "7", "invoice_date": "2026-05-12", "status": "draft", "total": 1250, "currency": "SEK"}]
  assert captured["company_invoice_context"]["moms_period"] == "quarterly"

  elsewhere = Seeded(tenant.user_id, await second_company(session, tenant), tenant.fiscal_period_id)
  captured = await capture(invoice_draft, session, elsewhere, invoice_id=invoice_id, customer_id=customer_id)
  assert (captured["customer"], captured["invoice"], captured["recent_invoices"]) == (None, None, [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("month", "moms_period", "label"), [(1, "monthly", "2027-00"), (1, None, "Q4 2027"), (5, "quarterly", "Q1 2027"), (12, "yearly", "2027")]
)
async def test_vat_review_takes_the_latest_period(
  session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch, month: int, moms_period: str | None, label: str
) -> None:
  """As Accounted picks it, January's slip to the new year included."""
  monkeypatch.setattr(vat_review_module, "stockholm_year_month", lambda: {"year": 2027, "month": month})
  await session.execute(
    text("INSERT INTO company_settings (company_id, moms_period) VALUES (:c, :m) ON CONFLICT (company_id) DO UPDATE SET moms_period = :m"),
    {"c": tenant.company_id, "m": moms_period},
  )
  captured = await capture(vat_review_module.vat_review, session, tenant)
  assert (captured["period"]["label"], captured["company_moms_period"]) == (label, moms_period)
