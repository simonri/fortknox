"""Port of tests/pg/grants-supplier-invoices-exit-check.pg.test.ts: the exit check of grants slice 2, one walk through
production code against the real schema:

  "An agent stages a known supplier's invoice from the inbox five times the same way, each approved by the owner; the
   system proposes 'Godkänn <leverantör> automatiskt nästa gång, upp till X kr?'; the agent cannot accept it, the owner
   does, in the app; the next invoice from that supplier, staged by the agent, is registered and booked at once with the
   rule on its receipt; one above the limit, one on another account and one from another supplier wait for a person; the
   owner sees the posting under 'Bokfört enligt regel' with its invoice, revokes the rule and gets the postings it let
   through; behandlingshistorik dates the rule and its revocation."

Every staging goes through the MCP tool gnubok_create_supplier_invoice_from_inbox and the dispatcher's grant door, every
approval through commitPendingOperation, the detector is the bus subscription, switched on with GRANT_SUGGESTIONS. As in
slice 1 (test_pg_grants_exit_check.py) none of that is ported yet: the tool registry and the grant door are mcp's, commit,
the suggestions and the grant RPCs agent's and the behandlingshistorik reports'. The walk is written against their stubs
and waits for them (needs_stub). The PostgREST shim has no counterpart: the services take the session. GRANT_SUGGESTIONS is
read as the setting of the same name (env row GRANT_SUGGESTIONS, platform, not yet added).
"""

import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts.chart_seed import seed_chart_of_accounts
from api.agent.service import (
  commit_pending_operation,
  create_company_grant,
  list_open_suggestions,
  load_grant_review,
  run_event_detectors,
  stage_grant_revocation,
)
from api.mcp.service import apply_grant_door, execute_gnubok_tool
from api.money import js_round2
from api.reports.service import generate_behandlingshistorik
from api.settings import settings
from api.tests.fixtures.pg import scalar, seed_company
from api.tests.integrity.test_pg_grants_exit_check import World as Slice1World
from api.tests.integrity.test_pg_grants_exit_check import owner_approves, pending_operation, run
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.mcp.service.apply_grant_door")]

TOOL = "gnubok_create_supplier_invoice_from_inbox"
OPERATION = "create_supplier_invoice_from_inbox"
TELIA = "Telia Sverige AB"


@dataclass(frozen=True, slots=True)
class World(Slice1World):
  supplier_id: UUID


@pytest.fixture
def grant_suggestions(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
  monkeypatch.setattr(settings, "GRANT_SUGGESTIONS", True, raising=False)
  return monkeypatch


async def insert_supplier(session: AsyncSession, user_id: UUID, company_id: UUID, name: str, org_number: str) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO suppliers (user_id, company_id, name, org_number, supplier_type, default_expense_account)
    VALUES (:u, :c, :n, :o, 'swedish_business', '6212') RETURNING id
    """,
    u=user_id,
    c=company_id,
    n=name,
    o=org_number,
  )


async def seed_world(session: AsyncSession) -> World:
  s = await seed_company(session)
  await seed_chart_of_accounts(session, s.company_id, "aktiebolag")
  await run(
    session,
    """
    INSERT INTO company_settings (company_id, entity_type, vat_registered, accounting_method)
    VALUES (:c, 'aktiebolag', true, 'accrual')
    ON CONFLICT (company_id) DO UPDATE SET entity_type = 'aktiebolag', vat_registered = true, accounting_method = 'accrual'
    """,
    c=s.company_id,
  )
  api_key_id = uuid4()
  await run(
    session,
    """
    INSERT INTO api_keys (id, user_id, company_id, key_hash, key_prefix, name, scopes)
    VALUES (:id, :u, :c, :h, 'gnubok_sk_test', 'Claude', NULL)
    """,
    id=api_key_id,
    u=s.user_id,
    c=s.company_id,
    h=uuid4().hex,
  )
  supplier_id = await insert_supplier(session, s.user_id, s.company_id, TELIA, "5561234567")
  actor = {"type": "api_key", "id": str(api_key_id), "label": "Claude", "unattendedCommitLimit": None, "oauthKey": False, "serviceAccountId": None}
  return World(s.user_id, s.company_id, s.fiscal_period_id, api_key_id, actor, supplier_id)


async def inbox_invoice(
  session: AsyncSession, w: World, on: str, amount: int = 1249, *, supplier_id: UUID | None = None, supplier_name: str = TELIA, reference: str | None = None
) -> UUID:
  """A supplier invoice in the inbox: its document in the archive and what extraction read off it."""
  net = js_round2(Decimal(amount) / Decimal("1.25"))
  vat = js_round2(amount - net)
  document_id = await scalar(
    session,
    """
    INSERT INTO document_attachments (user_id, company_id, storage_path, file_name, sha256_hash)
    VALUES (:u, :c, :p, 'faktura.pdf', :h) RETURNING id
    """,
    u=w.user_id,
    c=w.company_id,
    p=f"{w.company_id}/{uuid4()}.pdf",
    h=uuid4().hex.ljust(64, "0"),
  )
  extracted = {
    "documentKind": "supplier_invoice",
    "supplier": {"name": supplier_name},
    "invoice": {
      "invoiceNumber": f"F-{uuid4().hex[:8]}",
      "invoiceDate": on,
      "dueDate": "2026-12-31",
      "currency": "SEK",
      **({"paymentReference": reference} if reference else {}),
    },
    "totals": {"subtotal": float(net), "vat": float(vat), "total": amount},
    "lineItems": [{"description": "Mobilabonnemang", "quantity": 1, "unitPrice": float(net), "lineTotal": float(net), "vatRate": 25}],
  }
  return await scalar(
    session,
    """
    INSERT INTO invoice_inbox_items (user_id, company_id, document_id, matched_supplier_id, extracted_data, kind_hint)
    VALUES (:u, :c, :d, :s, CAST(:x AS jsonb), 'supplier_invoice') RETURNING id
    """,
    u=w.user_id,
    c=w.company_id,
    d=document_id,
    s=supplier_id or w.supplier_id,
    x=json.dumps(extracted),
  )


async def supplier_rule(session: AsyncSession, w: World) -> None:
  """A rule for Telia's invoices on 6212 at 25 %, up to 5 000 kr, accepted by the owner."""
  created = await create_company_grant(
    session,
    w.company_id,
    w.user_id,
    "user",
    "owner@example.se",
    None,
    OPERATION,
    None,  # type: ignore[arg-type]
    TELIA,
    "out",
    None,  # type: ignore[arg-type]
    "standard_25",
    None,
    None,  # type: ignore[arg-type]
    ["2440", "2641", "6212"],
    5000,
    None,
    "any",
    None,
    {},
    supplier_id=w.supplier_id,
    item_lines=["6212:25"],
  )
  assert created["ok"] is True


async def agent_stages(session: AsyncSession, w: World, inbox_item_id: UUID, **extra: Any) -> dict[str, Any]:
  """What the agent does: the MCP tool stages, the dispatcher's grant door decides."""
  args = {"inbox_item_id": str(inbox_item_id), **extra}
  staged = await execute_gnubok_tool(session, TOOL, args, str(w.company_id), str(w.user_id), w.actor)
  return await apply_grant_door(session, staged, tool_name=TOOL, tool_args=args, company_id=str(w.company_id), user_id=str(w.user_id), actor=w.actor)


async def operation_status(session: AsyncSession, staged: dict[str, Any]) -> str:
  return (await pending_operation(session, staged["operation_id"]))["status"]


def booked_under_the_rule(staged: dict[str, Any]) -> bool:
  return (staged.get("operation_status"), staged["grant"]["applied"], staged["grant"]["status"]) == ("committed", True, "committed")


def waits_because(staged: dict[str, Any]) -> str:
  """The reason the rule did not apply to a staged invoice."""
  assert staged["staged"] is True
  assert staged["grant"]["applied"] is False
  return staged["grant"]["reason"]


async def detectors_after(session: AsyncSession, w: World, supplier_invoice_id: str) -> None:
  """The detector, as the bus subscription runs it after a registration."""
  row = (await session.execute(text("SELECT * FROM supplier_invoices WHERE id = CAST(:id AS uuid)"), {"id": supplier_invoice_id})).one()
  await run_event_detectors(
    session,
    {
      "type": "supplier_invoice.registered",
      "payload": {"supplierInvoice": dict(row._mapping), "userId": str(w.user_id), "companyId": str(w.company_id)},
    },
  )


async def five_approved(session: AsyncSession, w: World) -> str:
  """Five invoices from the supplier, each staged by the agent and approved by the owner."""
  last = ""
  for i, amount in enumerate((1249, 1249, 1349, 1249, 1249)):
    staged = await agent_stages(session, w, await inbox_invoice(session, w, f"2026-0{i + 1}-03", amount))
    assert staged["staged"] is True
    assert isinstance(staged["operation_id"], str)
    assert "grant" not in staged
    assert await operation_status(session, staged) == "pending"
    approved = await owner_approves(session, w, staged["operation_id"])
    assert approved["status"] == "committed"
    assert approved["data"]["registration_journal_entry_id"]
    last = str(approved["data"]["supplier_invoice_id"])
  return last


class TestGrantsSupplierInvoicesExitCheck:
  async def test_walks_the_whole_slice(self, session: AsyncSession, grant_suggestions: pytest.MonkeyPatch) -> None:
    w = await seed_world(session)

    # 1. Five Telia invoices, each staged by the agent and approved by the owner. Nothing books on its own before a rule
    #    exists.
    last_invoice = await five_approved(session, w)

    # 2. The bus subscription proposed the rule on the fifth approval (its own registration counts); once more by hand
    #    changes nothing (staging is idempotent per key).
    assert len(await list_open_suggestions(session, w.company_id)) == 1
    await detectors_after(session, w, last_invoice)
    open_ = await list_open_suggestions(session, w.company_id)
    assert len(open_) == 1
    assert (open_[0]["detector"], open_[0]["operation_type"]) == ("grant-candidate", "create_grant")
    assert open_[0]["suggestion_key"] == f"create_grant:supplier-{w.supplier_id}"
    # Swedish grouping: a no-break space.
    assert open_[0]["title"] == "Godkänn Telia Sverige AB automatiskt nästa gång, upp till 1\u00a0500 kr?"
    assert re.match(r"^Samma leverantör bokförd på samma sätt 5 gånger \(konto 6212, moms 25 %\)\.", open_[0]["reason"])
    suggestion = await pending_operation(session, open_[0]["pending_operation_id"])
    assert (suggestion["actor_type"], suggestion["risk_level"], suggestion["status"]) == ("system", "high", "pending")
    params = suggestion["params"]
    assert (params["operation_type"], params["supplier_id"], params["amount_limit_sek"]) == (OPERATION, str(w.supplier_id), 1500)
    pattern = params["pattern"]
    assert (pattern["vat_treatment"], pattern["reverse_charge_kind"]) == ("standard_25", None)
    assert (pattern["item_lines"], pattern["line_accounts"]) == (["6212:25"], ["2440", "2641", "6212"])

    # 3. The agent cannot accept its own authority, through any key type.
    for actor_type in ("api_key", "mcp_oauth", "service_account", "agent_chat"):
      by_agent = await commit_pending_operation(
        session,
        w.user_id,
        w.company_id,
        suggestion,
        commit_method="user_accept" if actor_type == "agent_chat" else "api_key",
        actor={"type": actor_type, "label": "Claude"},
      )
      assert (by_agent["status"], by_agent["code"], by_agent["operation_status"]) == ("failed", "GRANT_NEEDS_PERSON", "pending"), actor_type
    assert (await pending_operation(session, str(suggestion["id"])))["status"] == "pending"

    #    The owner says yes in Att göra, approving it as a person in the app.
    accepted = await owner_approves(session, w, str(suggestion["id"]))
    assert accepted["status"] == "committed"
    assert (accepted["data"]["version"], accepted["data"]["amount_limit_sek"], accepted["data"]["superseded_grant_id"]) == (1, 1500, None)
    grant_id = accepted["data"]["grant_id"]
    assert await list_open_suggestions(session, w.company_id) == []

    # 4. The next Telia invoice, staged by the agent, is registered and booked at once under the rule.
    sixth_item = await inbox_invoice(session, w, "2026-06-03", 1299)
    booked = await agent_stages(session, w, sixth_item)
    assert booked["staged"] is True
    assert booked_under_the_rule(booked)
    grant = booked["grant"]
    assert (grant["grant_id"], grant["grant_version"], grant["amount_sek"]) == (grant_id, 1, 1299)
    assert booked["message"].startswith("Registered and booked without approval under the company's rule for this supplier")
    assert "approve" not in booked
    booked_op = await pending_operation(session, booked["operation_id"])
    assert booked_op["status"] == "committed"
    assert (booked_op["result_data"]["grant"]["grant_id"], booked_op["result_data"]["grant"]["grant_version"]) == (grant_id, 1)
    journal_entry_id = str(grant["journal_entry_id"])
    supplier_invoice_id = str(booked_op["result_data"]["supplier_invoice_id"])
    entry = (
      await session.execute(
        text("""
          SELECT je.status, je.committed_actor_type, je.committed_actor_label, je.commit_method, si.id::text, si.supplier_id,
                 (SELECT array_agg(DISTINCT account_number ORDER BY account_number) FROM journal_entry_lines WHERE journal_entry_id = je.id)
            FROM journal_entries je JOIN supplier_invoices si ON si.registration_journal_entry_id = je.id
           WHERE je.id = CAST(:id AS uuid)
        """),
        {"id": journal_entry_id},
      )
    ).one()
    assert tuple(entry) == ("posted", "api_key", "Claude", "api_key", supplier_invoice_id, w.supplier_id, ["2440", "2641", "6212"])
    created = await scalar(session, "SELECT created_supplier_invoice_id::text FROM invoice_inbox_items WHERE id = :id", id=sixth_item)
    assert created == supplier_invoice_id
    receipt = await session.execute(
      text("""
        SELECT policy_version, confidence_band, actor_type FROM suggestion_log
         WHERE company_id = :c AND pending_operation_id = :op AND kind = 'operation'
      """),
      {"c": w.company_id, "op": booked_op["id"]},
    )
    assert [tuple(r) for r in receipt] == [(f"grant.1;grant_id={grant_id};grant_version=1", "direct", "api_key")]
    use = await session.execute(
      text("SELECT status, pattern_verified, journal_entry_id::text, inbox_item_id FROM company_grant_uses WHERE pending_operation_id = :op"),
      {"op": booked_op["id"]},
    )
    assert [tuple(r) for r in use] == [("committed", True, journal_entry_id, sixth_item)]

    # 5. Above the limit, on another account, and from another supplier: each waits for a person, as today.
    above = await agent_stages(session, w, await inbox_invoice(session, w, "2026-06-10", 1999))
    assert waits_because(above) == "above_limit"
    assert isinstance(above["approve"], dict)
    assert await operation_status(session, above) == "pending"
    other_way = await agent_stages(session, w, await inbox_invoice(session, w, "2026-06-11"), line_overrides=[{"line_number": 1, "account_number": "6540"}])
    assert waits_because(other_way) == "pattern_mismatch"
    assert await operation_status(session, other_way) == "pending"
    tele2 = await insert_supplier(session, w.user_id, w.company_id, "Tele2 Sverige AB", "5569876543")
    other_supplier = await agent_stages(session, w, await inbox_invoice(session, w, "2026-06-12", supplier_id=tele2, supplier_name="Tele2 Sverige AB"))
    assert "grant" not in other_supplier
    assert await operation_status(session, other_supplier) == "pending"

    # 6. The owner sees it under "Bokfört enligt regel", with its invoice.
    review = await load_grant_review(session, w.company_id)
    assert (review["paused"], review["has_active_grants"]) == (False, True)
    expected_posting = {
      "grant_id": grant_id,
      "operation_type": OPERATION,
      "journal_entry_id": journal_entry_id,
      "amount_sek": 1299,
      "counterparty_label": TELIA,
      "supplier_invoice_id": supplier_invoice_id,
      "inbox_item_id": str(sixth_item),
      "transaction_id": None,
      "item_lines": ["6212:25"],
      "entry_status": "posted",
      "pattern_verified": True,
    }
    assert [{key: posting[key] for key in expected_posting} for posting in review["postings"]] == [expected_posting]

    # 7. The owner revokes the rule: a staged revoke_grant, approved, answering what it let through.
    revocation = await stage_grant_revocation(session, company_id=w.company_id, user_id=w.user_id, user_label="owner@example.se", grant_id=grant_id)
    assert revocation["ok"] is True
    revoked = await owner_approves(session, w, revocation["operationId"])
    assert revoked["status"] == "committed"
    data = revoked["data"]
    assert (data["grant_id"], data["operation_type"], data["changed"], data["postings_count"]) == (grant_id, OPERATION, True, 1)
    assert [(p["journal_entry_id"], p["supplier_invoice_id"], p["inbox_item_id"], p["amount_sek"]) for p in data["postings"]] == [
      (journal_entry_id, supplier_invoice_id, str(sixth_item), 1299)
    ]
    after_revoke = await agent_stages(session, w, await inbox_invoice(session, w, "2026-06-20"))
    assert "grant" not in after_revoke
    assert await operation_status(session, after_revoke) == "pending"

    # 8. Behandlingshistorik: the rule accepted and revoked as dated lines, the posting's decision naming the rule.
    report = await generate_behandlingshistorik(session, w.company_id, period_id=w.fiscal_period_id)
    assert report is not None
    accepted_line = next(e for e in report["events"] if e["code"] == "grant.accepted")
    assert (accepted_line["category"], accepted_line["event"]) == ("installningar", "Regel för automatisk bokföring godkänd")
    assert accepted_line["object"] == "Regel för automatisk bokföring av leverantörsfakturor: Telia Sverige AB, upp till 1\u00a0500 kr inklusive moms"
    assert accepted_line["actor"]["type"] == "user"
    assert {
      "Version: 1",
      f"Leverantör: Telia Sverige AB ({w.supplier_id})",
      "Fakturarader: konto 6212 moms 25 %",
      "Momsbehandling: moms 25 %",
      "Konton i verifikatet: 2440, 2641, 6212",
    } <= set(accepted_line["details"])
    revoked_line = next(e for e in report["events"] if e["code"] == "grant.revoked")
    assert revoked_line["event"] == "Regel för automatisk bokföring återkallad"
    assert any(e["event"] == "Bokfört automatiskt enligt regel" for e in report["events"])

  async def test_holds_an_invoice_whose_ocr_another_carries_and_one_in_a_filed_momsperiod_naming_each_reason(
    self, session: AsyncSession, grant_suggestions: pytest.MonkeyPatch
  ) -> None:
    """crm#2253"""
    w = await seed_world(session)
    await supplier_rule(session, w)

    # The first invoice with the OCR books under the rule: nothing else carries it.
    first = await agent_stages(session, w, await inbox_invoice(session, w, "2026-06-05", reference="7350 0123 4567 89"))
    assert booked_under_the_rule(first)
    assert "payment_reference_reused" not in (await pending_operation(session, first["operation_id"]))["preview_data"]

    # The next one with the same OCR (another number, date and amount) may be the same invoice again: it waits.
    again = await agent_stages(session, w, await inbox_invoice(session, w, "2026-07-03", 1299, reference="73500123456789"))
    assert waits_because(again) == "payment_reference_reused"
    assert isinstance(again["approve"], dict)
    assert "did not apply (the payment reference is already on another invoice of this supplier)" in again["message"]
    held = await pending_operation(session, again["operation_id"])
    assert held["status"] == "pending"
    reused = held["preview_data"]["payment_reference_reused"]
    assert (reused["count"], reused["twin"]) == (1, False)
    assert (reused["invoice"]["invoice_date"], reused["invoice"]["total"], reused["invoice"]["payment"]["state"]) == ("2026-06-05", 1249, "unpaid")
    assert reused["note"].startswith("The reference is already on invoice F-")
    assert "Referensen används redan på faktura F-" in held["preview_data"]["compliance_warning"]

    # A momsdeklaration on record as filed: an invoice dated in its quarter waits too.
    await run(
      session,
      """
      INSERT INTO deadlines (company_id, user_id, title, due_date, deadline_type, tax_deadline_type, tax_period, is_completed, completed_at, status)
      VALUES (:c, :u, 'Momsdeklaration 2026-Q2', :due, 'tax', 'moms_quarterly', '2026-Q2', true, '2026-08-10T10:00:00Z'::timestamptz, 'submitted')
      """,
      c=w.company_id,
      u=w.user_id,
      due=date(2026, 8, 12),
    )
    late = await agent_stages(session, w, await inbox_invoice(session, w, "2026-06-20"))
    assert waits_because(late) == "filed_vat_period"
    late_op = await pending_operation(session, late["operation_id"])
    assert late_op["status"] == "pending"
    [filed] = late_op["preview_data"]["filed_vat_periods"]
    assert (filed["tax_period"], filed["period_start"], filed["period_end"], filed["filed_on"]) == ("2026-Q2", "2026-04-01", "2026-06-30", "2026-08-10")
    assert (
      "Momsdeklarationen för 2026-Q2 är redan inlämnad (2026-08-10), och leverantörsfakturans verifikation ändrar underlaget för den."
      in late_op["preview_data"]["compliance_warning"]
    )
    assert "WARNING: Momsdeklarationen för 2026-Q2" in late["message"]

    # The control: the same kind of invoice after the quarter, without the OCR, still books under the rule.
    assert booked_under_the_rule(await agent_stages(session, w, await inbox_invoice(session, w, "2026-07-10")))

  async def test_turns_a_supplier_rule_that_exists_off_with_grant_suggestions_the_next_matching_invoice_waits_for_a_person(
    self, session: AsyncSession, grant_suggestions: pytest.MonkeyPatch
  ) -> None:
    w = await seed_world(session)
    await supplier_rule(session, w)
    grant_suggestions.setattr(settings, "GRANT_SUGGESTIONS", False, raising=False)
    staged = await agent_stages(session, w, await inbox_invoice(session, w, "2026-06-05"))
    assert "grant" not in staged
    assert await operation_status(session, staged) == "pending"
    assert await scalar(session, "SELECT count(*) FROM company_grant_uses WHERE company_id = :c", c=w.company_id) == 0

    # Back on, the same kind of invoice books under the rule.
    grant_suggestions.setattr(settings, "GRANT_SUGGESTIONS", True, raising=False)
    assert booked_under_the_rule(await agent_stages(session, w, await inbox_invoice(session, w, "2026-06-06")))

  async def test_stages_nothing_and_books_nothing_unattended_while_grant_suggestions_is_off_and_no_rule_exists(
    self, session: AsyncSession, grant_suggestions: pytest.MonkeyPatch
  ) -> None:
    grant_suggestions.setattr(settings, "GRANT_SUGGESTIONS", False, raising=False)
    w = await seed_world(session)
    await detectors_after(session, w, await five_approved(session, w))
    assert await list_open_suggestions(session, w.company_id) == []
    sixth = await agent_stages(session, w, await inbox_invoice(session, w, "2026-06-05"))
    assert "grant" not in sixth
    assert await operation_status(session, sixth) == "pending"
    assert await scalar(session, "SELECT count(*) FROM company_grants WHERE company_id = :c", c=w.company_id) == 0
