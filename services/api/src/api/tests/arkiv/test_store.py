"""Port of src/lib/arkiv/agreements/__tests__/store.test.ts, against the real tables and the real counterparty resolution."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.arkiv.agreements.derive import DeadlineDraft
from api.arkiv.agreements.store import WithdrawOutcome, derive_document, needs_rederivation, sync_agreement_deadlines, withdraw_derived_agreement
from api.corporate.system_deadlines import initial_deadline_status
from api.tests.arkiv.conftest import (
  break_table,
  insert,
  insert_agreement,
  insert_agreement_deadline,
  insert_extraction,
  insert_fact,
  insert_obligation,
  insert_party,
)
from api.tests.arkiv.test_derive import payload
from api.tests.documents.conftest import insert_doc, row, rows
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TODAY = "2026-09-15"
RENTAL = payload(
  {"monthly_rent": 2, "starts_on": 2, "ends_on": 3, "notice_months": 3},
  landlord_name="Fastighets AB Kvarnen",
  landlord_org_number="5595365064",
  premises_address="Vasagatan 12",
  monthly_rent=12500,
  starts_on="2026-01-01",
  ends_on="2028-12-31",
  notice_months=9,
)


async def rental(session: AsyncSession, tenant: Seeded, schema_type: str = "agreement.rental", **extraction: Any) -> UUID:
  """An admitted document with the rental's current record."""
  document = await insert_doc(session, tenant, admission_state="admitted")
  await insert_extraction(session, tenant, document, schema_type, RENTAL, **{"review_fields": [], "is_current": True, **extraction})
  return document


async def deadlines_of(session: AsyncSession, tenant: Seeded) -> dict[str, dict[str, Any]]:
  found = await rows(session, "SELECT *, due_date::text AS due FROM deadlines WHERE company_id = :c ORDER BY due_date", c=tenant.company_id)
  return {r["source_key"].rsplit(":", 1)[1]: r for r in found}


async def fail_deletes(session: AsyncSession, table: str) -> None:
  """Every delete of `table` fails, as a deadlock would, until `allow_deletes`."""
  await session.execute(text("CREATE OR REPLACE FUNCTION pg_temp.refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'deadlock'; END $$"))
  await session.execute(text(f"CREATE TRIGGER zz_refuse BEFORE DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse()"))


async def allow_deletes(session: AsyncSession, table: str) -> None:
  await session.execute(text(f"DROP TRIGGER zz_refuse ON {table}"))


class TestDeriveDocument:
  async def test_skips_what_is_missing_held_not_an_agreement_or_not_yet_extracted(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await derive_document(session, uuid4(), TODAY) == {"status": "skipped", "reason": "not_found"}
    held = await insert_doc(session, tenant, admission_state="held")
    assert await derive_document(session, held, TODAY) == {"status": "skipped", "reason": "not_admitted"}
    unread = await insert_doc(session, tenant, admission_state="admitted")
    assert await derive_document(session, unread, TODAY) == {"status": "skipped", "reason": "no_extraction"}
    certificate = await rental(session, tenant, "registration.bolagsverket")
    assert await derive_document(session, certificate, TODAY) == {"status": "skipped", "reason": "not_agreement"}
    assert await rows(session, "SELECT id FROM parties WHERE company_id = :c", c=tenant.company_id) == []

  async def test_writes_the_agreement_the_links_the_obligations_and_the_deadlines_from_a_fresh_record(self, session: AsyncSession, tenant: Seeded) -> None:
    document = await rental(session, tenant)
    party = await insert_party(session, tenant, "Kvarnen", org_number="5595365064")

    out = await derive_document(session, document, TODAY)

    agreement = await row(session, "SELECT *, ends_on::text AS ends FROM agreements WHERE source_document_id = :d", d=document)
    assert agreement
    assert out == {
      "status": "derived",
      "agreementId": str(agreement["id"]),
      "obligations": 14,
      "deadlines": 2,
      "counterparty": "proven",
      "waitingOn": [],
    }
    extraction = await row(session, "SELECT id FROM document_extractions WHERE document_id = :d", d=document)
    assert extraction
    expected = {
      "company_id": tenant.company_id,
      "kind": "rental",
      "title": "Hyresavtal Vasagatan 12",
      "counterparty_party_id": party,
      "counterparty_name": "Fastighets AB Kvarnen",
      "amount": 12500,
      "period": "monthly",
      "ends": "2028-12-31",
      "notice_months": 9,
      "status": "active",
      "origin": "derived",
      "source_extraction_id": extraction["id"],
    }
    assert {k: agreement[k] for k in expected} == expected
    assert agreement["sources"]["ends_on"] == {"page": 3, "quote": None}

    activity = await row(session, "SELECT * FROM activities WHERE document_id = :d AND kind = 'derive'", d=document)
    assert activity
    assert (activity["outcome"], activity["schema_type"]) == ("settled", "agreement.rental")
    assert activity["detail"] == {"waiting_on": [], "counterparty": "proven"}
    agent = await row(session, "SELECT kind, name, version FROM agents WHERE id = :a", a=activity["agent_id"])
    assert agent == {"kind": "software", "name": "arkiv.derive", "version": "1"}

    links = await rows(session, "SELECT * FROM document_links WHERE document_id = :d ORDER BY target_kind DESC", d=document)
    assert [(link["target_kind"], link["target_id"], link["basis"], link["method"], link["activity_id"]) for link in links] == [
      ("party", party, "proven", "org_number", activity["id"]),
      ("agreement", agreement["id"], "proven", "derived", activity["id"]),
    ]
    assert [link["evidence"] for link in links] == [{"field": "landlord_org_number", "page": 1, "quote": None}, {}]

    obligations = await rows(session, "SELECT *, due_on::text AS due FROM agreement_obligations WHERE agreement_id = :a ORDER BY due_on", a=agreement["id"])
    assert len(obligations) == 14
    first = {k: obligations[0][k] for k in ("company_id", "kind", "due", "amount", "currency", "amount_is_estimate", "direction", "status", "evidence")}
    assert first == {
      "company_id": tenant.company_id,
      "kind": "payment",
      "due": "2026-08-01",
      "amount": 12500,
      "currency": "SEK",
      "amount_is_estimate": False,
      "direction": "out",
      "status": "expected",
      "evidence": {"fields": ["monthly_rent", "starts_on"]},
    }

    deadlines = await deadlines_of(session, tenant)
    assert list(deadlines) == ["notice", "end"]
    expected = {
      "user_id": None,
      "title": "Sista dag att säga upp hyresavtalet Vasagatan 12",
      "due": "2028-03-31",
      "deadline_type": "other",
      "priority": "important",
      "source": "system",
      "is_auto_generated": True,
      "status": "upcoming",
      "reminder_offsets": [14, 7, 1, 0],
      "source_document_id": document,
      "source_key": f"agreement:{agreement['id']}:notice",
      "notes": "Enligt hyresavtal.pdf, sida 3. Datumet räknas fram från ends_on, notice_months.",
    }
    assert {k: deadlines["notice"][k] for k in expected} == expected
    assert (deadlines["end"]["due"], deadlines["end"]["priority"]) == ("2028-12-31", "normal")

  async def test_labels_the_agreement_with_a_disputed_name_but_never_makes_a_party_from_it(self, session: AsyncSession, tenant: Seeded) -> None:
    document = await rental(session, tenant, review_fields=["landlord_name"])
    assert (await derive_document(session, document, TODAY))["status"] == "derived"
    # Identity comes from the settled organisation number only; the disputed name is display text on the agreement.
    parties = await rows(session, "SELECT id, display_name, legal_name, org_number FROM parties WHERE company_id = :c", c=tenant.company_id)
    assert [(p["display_name"], p["legal_name"], p["org_number"]) for p in parties] == [("5595365064", None, "5595365064")]
    agreement = await row(session, "SELECT title, counterparty_name FROM agreements WHERE source_document_id = :d", d=document)
    assert agreement == {"title": "Hyresavtal Vasagatan 12", "counterparty_name": "Fastighets AB Kvarnen"}

  async def test_on_a_rerun_updates_what_changed_and_leaves_settled_dismissed_and_completed_rows_alone(self, session: AsyncSession, tenant: Seeded) -> None:
    document = await rental(session, tenant)
    old_party = await insert_party(session, tenant, "Tidigare värden")
    by_hand = await insert_party(session, tenant, "Förvaltaren")
    link = {"company_id": tenant.company_id, "document_id": document, "target_kind": "party", "basis": "proven"}
    await insert(session, "document_links", **link, party_id=old_party, method="org_number")
    await insert(session, "document_links", **link, party_id=by_hand, method="person")
    first = await derive_document(session, document, TODAY)
    agreement = UUID(first["agreementId"])
    await session.execute(text("DELETE FROM agreement_obligations WHERE agreement_id = :a"), {"a": agreement})
    await session.execute(text("DELETE FROM deadlines WHERE company_id = :c"), {"c": tenant.company_id})
    matched = await insert_obligation(session, tenant, agreement, "2026-08-01", "matched", amount=12000)
    old_amount = await insert_obligation(session, tenant, agreement, "2026-09-01", "expected", amount=12000)
    stale = await insert_obligation(session, tenant, agreement, "2026-09-15", "expected", amount=12000)
    ancient = await insert_obligation(session, tenant, agreement, "2025-01-01", "expected", amount=12000)
    key = f"agreement:{agreement}"
    await insert_agreement_deadline(session, tenant, f"{key}:notice", "old", "2028-01-31")
    end = await insert_agreement_deadline(session, tenant, f"{key}:end", "x", "2028-11-30")
    await session.execute(text("UPDATE deadlines SET dismissed_at = now() WHERE id = :id"), {"id": end})
    await insert_agreement_deadline(session, tenant, f"{key}:amortisation_start", "y", "2027-01-01")
    links_before = await rows(session, "SELECT id FROM document_links WHERE document_id = :d", d=document)

    out = await derive_document(session, document, TODAY)

    assert (out["status"], out["agreementId"], out["obligations"], out["deadlines"]) == ("derived", str(agreement), 14, 2)
    live = await rows(
      session, "SELECT id, party_id, retired_at, retired_reason FROM document_links WHERE document_id = :d AND target_kind = 'party'", d=document
    )
    assert len(await rows(session, "SELECT id FROM document_links WHERE document_id = :d", d=document)) == len(links_before)
    retired = {r["party_id"]: r["retired_reason"] for r in live}
    assert (retired[old_party], retired[by_hand]) == ("counterparty changed on re-derivation", None)

    stored = await rows(session, "SELECT * FROM agreement_obligations WHERE agreement_id = :a", a=agreement)
    by_id = {o["id"]: o for o in stored}
    assert (by_id[matched]["amount"], by_id[matched]["status"]) == (12000, "matched")
    assert (by_id[old_amount]["amount"], by_id[old_amount]["evidence"]) == (Decimal(12500), {"fields": ["monthly_rent", "starts_on"]})
    assert stale not in by_id
    assert by_id[ancient]["amount"] == 12000
    assert len(stored) == 3 + 12

    deadlines = await deadlines_of(session, tenant)
    assert set(deadlines) == {"notice", "end"}
    notice = deadlines["notice"]
    assert (notice["title"], notice["due"], notice["status"]) == ("Sista dag att säga upp hyresavtalet Vasagatan 12", "2028-03-31", "upcoming")
    assert (deadlines["end"]["title"], deadlines["end"]["due"]) == ("x", "2028-11-30")

  async def test_reports_a_failed_write_as_an_error(self, session: AsyncSession, tenant: Seeded) -> None:
    document = await rental(session, tenant)
    await break_table(session, "agreements")
    out = await derive_document(session, document, TODAY)
    assert out == {"status": "error", "reason": 'agreement upsert failed: relation "agreements" does not exist'}


class TestDeadlineStatus:
  async def test_a_moved_date_keeps_the_status_a_person_is_working_on(self, session: AsyncSession, tenant: Seeded) -> None:
    agreement = str(await insert_agreement(session, tenant, None, origin="manual"))
    for key in ("notice", "end"):
      await insert_agreement_deadline(session, tenant, f"agreement:{agreement}:{key}", key, "2026-12-31")
    await session.execute(text("UPDATE deadlines SET status = 'in_progress' WHERE title = 'notice'"))
    drafts = [DeadlineDraft(key, key, "2026-09-20", "important", ["ends_on"]) for key in ("notice", "end")]
    synced = await sync_agreement_deadlines(session, tenant.company_id, agreement, drafts, TODAY, document_id=None, note_for=lambda d: f"om {d.key}")
    assert synced == 2
    found = await deadlines_of(session, tenant)
    assert {k: (d["due"], d["status"], d["priority"], d["notes"]) for k, d in found.items()} == {
      "notice": ("2026-09-20", "in_progress", "important", "om notice"),
      "end": ("2026-09-20", "action_needed", "important", "om end"),
    }


class TestWithdrawDerivedAgreement:
  REASON = "Dokumentet är supplier_invoice, inte ett avtal"

  async def agreement(self, session: AsyncSession, tenant: Seeded, kind: str = "subscription") -> tuple[UUID, UUID]:
    document = await insert_doc(session, tenant)
    return document, await insert_agreement(session, tenant, document, kind=kind)

  async def fact(self, session: AsyncSession, tenant: Seeded, agreement: UUID, predicate: str, **columns: Any) -> UUID:
    return await insert_fact(session, tenant, predicate, "x", subject_kind="agreement", subject_id=agreement, **columns)

  async def test_deprecates_the_facts_deletes_the_deadlines_and_the_agreement_and_marks_the_graph_stale(self, session: AsyncSession, tenant: Seeded) -> None:
    document, agreement = await self.agreement(session, tenant)
    _other_document, other = await self.agreement(session, tenant)
    facts = [await self.fact(session, tenant, agreement, predicate) for predicate in ("amount", "ends_on")]
    proposed = await self.fact(session, tenant, agreement, "currency", status="proposed")
    elsewhere = await self.fact(session, tenant, other, "amount")
    await insert_agreement_deadline(session, tenant, f"agreement:{agreement}:end", "Slut", "2027-01-01")
    await insert_agreement_deadline(session, tenant, f"agreement:{other}:end", "Annat", "2027-01-01")
    await session.execute(text("INSERT INTO arkiv_graph_snapshots (company_id, graph) VALUES (:c, '{}')"), {"c": tenant.company_id})

    out = await withdraw_derived_agreement(session, document, "supplier_invoice", self.REASON)

    assert out == WithdrawOutcome("withdrawn", agreement_id=str(agreement), facts=2, deadlines=1)
    ranks = {f["id"]: (f["rank"], f["deprecation_reason"]) for f in await rows(session, "SELECT id, rank, deprecation_reason FROM company_facts")}
    assert [ranks[f] for f in facts] == [("deprecated", self.REASON)] * 2
    assert ranks[proposed][0] != "deprecated"
    assert ranks[elsewhere][0] != "deprecated"
    assert [r["id"] for r in await rows(session, "SELECT id FROM agreements WHERE company_id = :c", c=tenant.company_id)] == [other]
    assert [r["title"] for r in await rows(session, "SELECT title FROM deadlines WHERE company_id = :c", c=tenant.company_id)] == ["Annat"]
    assert await row(session, "SELECT stale FROM arkiv_graph_snapshots WHERE company_id = :c", c=tenant.company_id) == {"stale": True}

  async def test_withdraws_nothing_when_the_document_made_no_agreement_or_the_new_type_is_the_same_kind(self, session: AsyncSession, tenant: Seeded) -> None:
    plain = await insert_doc(session, tenant)
    assert await withdraw_derived_agreement(session, plain, "receipt", "x") == WithdrawOutcome("skipped", reason="no_agreement")
    document, agreement = await self.agreement(session, tenant)
    fact = await self.fact(session, tenant, agreement, "amount")
    assert await withdraw_derived_agreement(session, document, "agreement.subscription", "x") == WithdrawOutcome("skipped", reason="same_kind")
    assert await row(session, "SELECT id FROM agreements WHERE id = :a", a=agreement)
    assert (await row(session, "SELECT rank FROM company_facts WHERE id = :f", f=fact) or {})["rank"] != "deprecated"

  async def test_finishes_on_a_retry_after_a_failure_part_way_every_step_is_idempotent(self, session: AsyncSession, tenant: Seeded) -> None:
    document, agreement = await self.agreement(session, tenant, "loan")
    await self.fact(session, tenant, agreement, "amount")
    await insert_agreement_deadline(session, tenant, f"agreement:{agreement}:end", "Slut", "2027-01-01")
    await fail_deletes(session, "agreements")
    out = await withdraw_derived_agreement(session, document, "other", "x")
    assert out == WithdrawOutcome("error", reason="agreement delete failed: deadlock")
    await allow_deletes(session, "agreements")
    # Nothing live to revert, no deadlines left, the delete goes through.
    out = await withdraw_derived_agreement(session, document, "other", "x")
    assert out == WithdrawOutcome("withdrawn", agreement_id=str(agreement), facts=0, deadlines=0)

  async def test_reports_a_failed_write_as_an_error(self, session: AsyncSession, tenant: Seeded) -> None:
    document, agreement = await self.agreement(session, tenant, "loan")
    await insert_agreement_deadline(session, tenant, f"agreement:{agreement}:end", "Slut", "2027-01-01")
    await fail_deletes(session, "deadlines")
    out = await withdraw_derived_agreement(session, document, "other", "x")
    assert out == WithdrawOutcome("error", reason="deadlines delete failed: deadlock")
    assert await row(session, "SELECT id FROM agreements WHERE id = :a", a=agreement)


class TestHelpers:
  async def test_sets_the_status_the_engine_would(self) -> None:
    days = ("2026-09-14", "2026-09-29", "2026-09-30")
    assert [initial_deadline_status(day, TODAY) for day in days] == ["overdue", "action_needed", "upcoming"]

  async def test_re_derives_after_a_week(self) -> None:
    now = datetime(2026, 9, 15, tzinfo=UTC)
    assert not needs_rederivation(datetime(2026, 9, 9, tzinfo=UTC), now)
    assert not needs_rederivation(datetime(2026, 9, 8, tzinfo=UTC), now)
    assert needs_rederivation(datetime(2026, 9, 7, tzinfo=UTC), now)
