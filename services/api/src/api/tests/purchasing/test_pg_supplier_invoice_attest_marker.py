"""Port of tests/pg/supplier-invoice-attest-marker.pg.test.ts: the attest marker (#124, migration 20261028214917).

supplier_invoices.approved_at is what payments read to decide whether an invoice the attest policy governs may be paid.
In Accounted a writing member could set it through PostgREST and skip the policy. Here:

  1. no door but the attest sets, changes or clears approved_at or approved_by (the case of the issue: a registrant who
     is no attester), while edits that leave the marker alone still work;
  2. every door that legitimately attests still does: the dashboard without a policy and below the policy's threshold,
     an attester under the policy, the mail's link, v1, the approved agent operation (MCP) and kontantmetoden;
  3. the agent's attest is priced by its key's unattended ceiling;
  4. policy changes are in audit_log and behandlingshistorik_sources;
  5. the attest trail cannot lose its attester.

The trigger guard_supplier_invoice_attest_marker refuses Supabase's client roles, which Fortknox does not have (PLAN 4.1
step 4; its refusal is a strict xfail in tests/integrity/test_pg_schema_04_functions.py). A session has the routes and no
SQL, so the refusals are asked of the routes that write an invoice, and of the source: one statement sets the marker.
The doors are attest_world's (v1 and commit_pending_operation stood in for).
"""

import json
import re
from datetime import datetime
from typing import Any
from uuid import UUID

import pytest
from api.agent import service as agent
from api.reports.behandlingshistorik import behandlingshistorik_sources
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, scalar, set_active_company, step
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.purchasing.attest_world import (
  Doors,
  World,
  add_policy,
  answers,
  approve_by_v1,
  blocked,
  commit_pending_operation,
  has,
  marker,
  registered_invoice,
  seed_world,
  trail,
)
from api.tests.purchasing.si_fakes import rows
from api.tests.purchasing.table_writers import api_sources
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UNATTESTED = ("registered", False, None)
MARKER = "approved_(?:at|by)"
SETS_MARKER = re.compile(rf"\bUPDATE\s+(?:public\.)?supplier_invoices\b(?:(?!\bWHERE\b|\"\"\")[\s\S])*?\b{MARKER}\s*=", re.IGNORECASE)
INSERTS_MARKER = re.compile(rf"\bINSERT\s+INTO\s+(?:public\.)?supplier_invoices\s*\([^)]*\b{MARKER}\b", re.IGNORECASE)


async def decisions(session: AsyncSession, invoice_id: str) -> list[tuple[str, str, str]]:
  """(user, decision, source) of every decision."""
  return [row[:3] for row in await trail(session, invoice_id)]


class TestASessionCannotSetTheAttestMarker:
  async def test_a_registrant_who_is_no_attester_sets_no_marker_and_payment_still_holds_the_invoice(self, doors: Doors, session: AsyncSession) -> None:
    w = await seed_world(session)
    await add_policy(session, w, attesters=[w.anna])
    invoice_id = await registered_invoice(session, w, 10000)
    forged = {"status": "approved", "approved_at": "2026-10-02T09:00:00Z", "approved_by": w.cilla}

    # Nothing in the body is a field of an invoice's edit.
    assert answers(await doors.request(w.cilla, "PUT", f"/supplier-invoices/{invoice_id}", json=forged), 400, {})
    assert await marker(session, invoice_id) == UNATTESTED
    # Beside a real edit, the edit is stored and the marker is not.
    edited = await doors.request(w.cilla, "PUT", f"/supplier-invoices/{invoice_id}", json={**forged, "notes": "Kollad"})
    assert answers(edited, 200, {"data": {"notes": "Kollad", "status": "registered", "approved_at": None, "approved_by": None}})
    assert await marker(session, invoice_id) == UNATTESTED
    assert await blocked(session, w, invoice_id)

  async def test_no_door_moves_the_marker_and_writes_that_leave_it_alone_go_through(self, doors: Doors, session: AsyncSession) -> None:
    w = await seed_world(session, accounting_method="cash")
    invoice_id = await registered_invoice(session, w, 10000)
    attested_id = await registered_invoice(session, w, 10000)
    assert answers(await doors.approve(w.anna, attested_id), 200, {})
    attested = ("approved", True, w.anna)

    # Clearing the marker, or giving it to someone else, is no more an edit than setting it is.
    for forged in ({"approved_at": None, "status": "registered"}, {"approved_by": w.cilla}):
      assert (await doors.request(w.cilla, "PUT", f"/supplier-invoices/{attested_id}", json=forged)).status_code == 400
      assert await marker(session, attested_id) == attested
    # A new invoice is registered without one, whatever the body says.
    new = {
      "supplier_id": w.supplier_id,
      "supplier_invoice_number": "F-INSERT",
      "invoice_date": "2026-10-01",
      "due_date": "2099-12-31",
      "items": [{"description": "Material", "quantity": 1, "unit_price": 80, "account_number": "4010", "vat_rate": 0.25}],
      "approved_at": "2026-10-02T09:00:00Z",
      "approved_by": w.cilla,
    }
    created = await doors.request(w.cilla, "POST", "/supplier-invoices", json=new)
    assert created.status_code == 200, created.text
    assert await marker(session, created.json()["data"]["id"]) == UNATTESTED

    # One statement in the API writes the marker: the attest service's own, under its rules.
    sources = api_sources()
    assert [module for module, source in sources.items() for _ in SETS_MARKER.finditer(source)] == ["supplier_invoices/attest_service.py"]
    assert [module for module, source in sources.items() if INSERTS_MARKER.search(source)] == []

    # Writes that leave the marker as it is: an edit, a status flip, and a statement that names the column with its own
    # value.
    async with as_user(session, UUID(w.cilla), w.company_id):
      for statement, written in (
        ("SET notes = 'Kollad'", attested_id),
        ("SET status = 'overdue'", invoice_id),
        ("SET approved_at = approved_at, approved_by = approved_by", attested_id),
      ):
        result = await session.execute(text(f"UPDATE supplier_invoices {statement} WHERE id = :id RETURNING id"), {"id": written})
        assert len(result.all()) == 1, statement
    assert await marker(session, attested_id) == attested

    # The attest service's own write: an overdue invoice is still attested.
    assert answers(await doors.approve(w.anna, invoice_id), 200, {})
    assert (await marker(session, invoice_id))[1:] == (True, w.anna)


class TestEveryDoorThatAttestsStillDoes:
  async def test_the_dashboard_without_a_policy_the_member_attests_the_marker_and_the_trail_are_set(self, doors: Doors, session: AsyncSession) -> None:
    w = await seed_world(session)
    invoice_id = await registered_invoice(session, w, 10000)
    attested = {"id": invoice_id, "status": "approved", "attest": {"approved": True, "required": False}}
    assert answers(await doors.approve(w.cilla, invoice_id), 200, {"data": attested})
    assert await marker(session, invoice_id) == ("approved", True, w.cilla)
    assert await decisions(session, invoice_id) == [(w.cilla, "approved", "app")]

  async def test_the_dashboard_under_a_policy_below_the_threshold_anyone_attests_above_it_only_an_attester(self, doors: Doors, session: AsyncSession) -> None:
    w = await seed_world(session)
    await add_policy(session, w, attesters=[w.anna], threshold=50000)
    small = await registered_invoice(session, w, 10000)
    large = await registered_invoice(session, w, 80000)

    assert answers(await doors.approve(w.cilla, small), 200, {})
    assert await marker(session, small) == ("approved", True, w.cilla)

    assert answers(await doors.approve(w.cilla, large), 403, {"error": {"code": "ATTEST_NOT_ALLOWED"}})
    assert await marker(session, large) == UNATTESTED

    assert answers(await doors.approve(w.anna, large), 200, {})
    assert await marker(session, large) == ("approved", True, w.anna)
    assert await decisions(session, large) == [(w.anna, "approved", "app")]

  async def test_the_mails_link_the_attesters_godkann_attests_without_a_login_and_uses_up_the_link(self, doors: Doors, session: AsyncSession) -> None:
    w = await seed_world(session)
    await add_policy(session, w, attesters=[w.anna])
    invoice_id = await registered_invoice(session, w, 10000)
    assert answers(await doors.approve_by_link(w, w.anna, invoice_id), 200, {"data": {"decision": "approved", "attested": True}})
    assert await marker(session, invoice_id) == ("approved", True, w.anna)
    assert await decisions(session, invoice_id) == [(w.anna, "approved", "email_link")]
    links = await rows(session, "SELECT consumed_at IS NOT NULL AS used FROM supplier_invoice_attest_links WHERE supplier_invoice_id = :id", id=invoice_id)
    assert links == [{"used": True}]

  async def test_v1_the_keys_owner_an_attester_attests_through_the_api(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await add_policy(session, w, attesters=[w.owner])
    invoice_id = await registered_invoice(session, w, 10000)
    outcome = await approve_by_v1(session, w, w.owner, None, invoice_id)
    assert outcome.ok, outcome
    assert has(outcome.data, {"approved": True, "invoice": {"id": invoice_id, "status": "approved"}, "attest": {"required": True, "satisfied": True}})
    assert await marker(session, invoice_id) == ("approved", True, w.owner)
    assert await decisions(session, invoice_id) == [(w.owner, "approved", "api")]

  async def test_mcp_the_agents_attest_is_priced_by_its_keys_ceiling_and_attests_once_a_person_approves_it(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake_if_stubbed(monkeypatch, agent, "commit_pending_operation", commit_pending_operation)
    w = await seed_world(session)
    await add_policy(session, w, attesters=[w.owner])
    invoice_id = await registered_invoice(session, w, 10000)
    # What gnubok_approve_supplier_invoice stages (mcp.api.04).
    operation_id = await scalar(
      session,
      """
      INSERT INTO pending_operations (user_id, company_id, operation_type, title, params, preview_data)
      VALUES (:u, :c, 'approve_supplier_invoice', 'Godkänn leverantörsfaktura', CAST(:params AS jsonb), CAST(:preview AS jsonb)) RETURNING id
      """,
      u=w.owner,
      c=w.company_id,
      params=json.dumps({"supplier_invoice_id": invoice_id}),
      preview=json.dumps({"total": 10000, "currency": "SEK", "total_sek": 10000}),
    )

    async def commit(method: str, actor: dict[str, Any]) -> dict[str, Any]:
      [operation] = await rows(session, "SELECT * FROM pending_operations WHERE id = :id", id=operation_id)
      return await agent.commit_pending_operation(session, w.owner, w.company_id, operation, commit_method=method, actor=actor)

    # The agent approves its own staging: 10 000 kr is over its 5 000 kr ceiling.
    by_agent = await commit("api_key", {"type": "api_key", "label": "Claude", "unattendedCommitLimit": 5000})
    assert has(by_agent, {"status": "failed", "code": "UNATTENDED_COMMIT_LIMIT_EXCEEDED", "unattended_limit": {"attempted": 10000, "limit": 5000}})
    assert await scalar(session, "SELECT status FROM pending_operations WHERE id = :id", id=operation_id) == "pending"
    assert await marker(session, invoice_id) == UNATTESTED

    # The owner approves it in the app.
    by_owner = await commit("user_accept", {"type": "user", "label": "owner@example.se"})
    assert by_owner["status"] == "committed", by_owner
    assert await marker(session, invoice_id) == ("approved", True, w.owner)
    assert await decisions(session, invoice_id) == [(w.owner, "approved", "mcp")]

  async def test_kontantmetoden_no_attest_step_so_the_policy_does_not_hold_anyone_back(self, doors: Doors, session: AsyncSession) -> None:
    w = await seed_world(session, accounting_method="cash")
    await add_policy(session, w, attesters=[w.anna])
    invoice_id = await registered_invoice(session, w, 10000)
    assert answers(await doors.approve(w.cilla, invoice_id), 200, {"data": {"attest": {"approved": True, "required": False}}})
    assert await marker(session, invoice_id) == ("approved", True, w.cilla)


class TestPolicyChangesAreDatedInAuditLogAndBehandlingshistorik:
  async def _save_and_change(self, session: AsyncSession) -> tuple[World, UUID]:
    """A first save and one changed rule, each a write of its own, and a save that changes nothing."""
    w = await seed_world(session)
    admin = await insert_user(session)
    await insert_company_member(session, w.company_id, admin, "admin")
    await set_active_company(session, admin, w.company_id)
    # Saved without a session user: updated_by names the person.
    async with session.begin_nested():
      await add_policy(session, w, attesters=[w.anna], threshold=5000)
    async with as_user(session, admin, w.company_id):
      # An admin's own write that leaves updated_by as it was is still the admin's.
      change = text("UPDATE company_attest_policies SET threshold_amount = NULL, mode = 'all' WHERE company_id = :c")
      await step(session, change, {"c": w.company_id})
      # The settings page saves the whole row: nothing changed, nothing to date.
      await step(session, text("UPDATE company_attest_policies SET updated_by = :u WHERE company_id = :c"), {"c": w.company_id, "u": admin})
    return w, admin

  async def test_logs_the_first_save_and_each_change_of_a_rule_as_the_person_who_made_it_not_a_save_that_changes_nothing(self, session: AsyncSession) -> None:
    w, admin = await self._save_and_change(session)
    logged = await rows(
      session,
      """SELECT action, user_id::text, old_state->>'mode' AS old_mode, new_state->>'mode' AS new_mode
           FROM audit_log WHERE table_name = 'company_attest_policies' AND record_id = :c ORDER BY created_at, xmin::text::bigint""",
      c=w.company_id,
    )
    assert [tuple(row.values()) for row in logged] == [("INSERT", w.owner, None, "any"), ("UPDATE", str(admin), "any", "all")]

  @pytest.mark.needs_stub("api.reports.behandlingshistorik.behandlingshistorik_sources")
  async def test_behandlingshistorik_reads_them(self, session: AsyncSession) -> None:
    w, _admin = await self._save_and_change(session)
    period_id = await scalar(session, "SELECT id FROM fiscal_periods WHERE company_id = :c", c=w.company_id)
    now: datetime = await scalar(session, "SELECT now()")
    sources = await behandlingshistorik_sources(session, w.company_id, period_id, now.replace(year=now.year - 1), now.replace(year=now.year + 1), False)
    assert sorted(a["action"] for a in sources["audit"] if a["table_name"] == "company_attest_policies") == ["INSERT", "UPDATE"]


class TestTheAttestTrailOutlivesItsAttester:
  async def test_keeps_the_attestation_the_account_cannot_be_deleted_from_under_it(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    invoice_id = await registered_invoice(session, w, 10000)
    departed = await insert_user(session)
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_attestations (company_id, supplier_invoice_id, user_id, decision, source)
        VALUES (:c, :id, :u, 'approved', 'app')
      """),
      {"c": w.company_id, "id": invoice_id, "u": departed},
    )
    key = "supplier_invoice_attestations_user_id_fkey"
    assert await rows(session, "SELECT confdeltype::text AS on_delete FROM pg_constraint WHERE conname = :k", k=key) == [{"on_delete": "r"}]
    async with refused(session) as refusal:
      await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": departed})
    assert (refusal.sqlstate, refusal.constraint) == ("23503", key)
    assert await decisions(session, invoice_id) == [(str(departed), "approved", "app")]
