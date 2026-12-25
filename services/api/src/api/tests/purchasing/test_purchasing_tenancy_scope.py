"""What Accounted's RLS policies on the purchasing tables guaranteed, asserted over every purchasing route (PLAN 4.2
Tests; the policy rows of db_objects.csv for supplier_invoices, supplier_invoice_items, supplier_invoice_payments,
supplier_invoice_attestations, expense_payout_batches, mileage_trips, invoice_inbox_items and company_inboxes name these cases).

- The write half (`current_user_can_write()`, or the owner/admin/member role list, in the INSERT/UPDATE/DELETE
  policies): every mutating route of the supplier-invoice and expenses routers answers 403 to a viewer and writes
  nothing; so does every mutating route of the invoice-inbox integration. company_inboxes' owner/admin policies are the
  inbox address routes' admin gate (test_invoice_inbox_address_routes.py), and the rotate route is covered here.
- The company half (`company_id IN user_company_ids()` / `= current_active_company_id()`, and for
  supplier_invoice_items the EXISTS over its invoice): a member of company A who names company B's invoice, item,
  payment batch, expense claim, mileage trip or inbox item by id in any purchasing route neither reads it (B's marker
  text never appears in the answer) nor changes anything of company B's; the list reads never show B's rows.

The generic ORM-level cases are tenancy's test_cross_tenant.py; these cover the purchasing routes, whose queries are
mostly plain SQL the ORM hook never sees.
"""

import re
from typing import Any
from uuid import UUID, uuid4

import api.expenses.endpoints
import api.supplier_invoices.endpoints  # noqa: F401  (registers the supplier-invoice routes on their router)
import httpx
import pytest
from api.expenses.router import router as expenses_router
from api.models.user import User
from api.supplier_invoices.inbox_extension import invoice_inbox_extension
from api.supplier_invoices.router import router as supplier_invoices_router
from api.tests.fixtures.pg import seed_company
from api.tests.purchasing.inbox_harness import invoice_inbox_registered  # noqa: F401  (fixture)
from api.tests.tenancy.conftest import make_company
from fastapi.routing import APIRoute
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_MARKER = "Bolag B hemlig"
_INBOX = "/extensions/ext/invoice-inbox"


def _routes(*, write: bool) -> list[tuple[str, str]]:
  out: list[tuple[str, str]] = []
  for router in (supplier_invoices_router, expenses_router):
    for route in router.routes:
      if not isinstance(route, APIRoute):
        continue
      for method in sorted(route.methods - {"HEAD"}):
        if (method != "GET") == write:
          out.append((method, route.path))
  for definition in invoice_inbox_extension.api_routes or []:
    if definition.skip_auth:
      continue  # The inbound mail webhook: authenticated by its signature, no user and no company of the caller's.
    if (definition.method != "GET") == write:
      out.append((definition.method, _INBOX + re.sub(r":(\w+)", r"{\1}", definition.path)))
  return out


WRITE_ROUTES = _routes(write=True)
ID_ROUTES = [r for r in _routes(write=True) + _routes(write=False) if "{" in r[1]]
LIST_ROUTES = [path for method, path in _routes(write=False) if "{" not in path]

_TABLES = (
  "supplier_invoices",
  "supplier_invoice_payments",
  "supplier_invoice_attestations",
  "supplier_payment_batches",
  "expense_claims",
  "expense_payout_batches",
  "mileage_trips",
  "invoice_inbox_items",
  "company_inboxes",
  "journal_entries",
)


def test_the_route_tables_are_not_empty() -> None:
  assert len(WRITE_ROUTES) > 30
  assert len(ID_ROUTES) > 25
  assert {"/supplier-invoices", "/expense-claims", "/mileage/trips", f"{_INBOX}/items"} <= set(LIST_ROUTES)


async def _company_snapshot(session: AsyncSession, company_id: UUID) -> tuple[Any, ...]:
  """Every purchasing row of one company, as text: unchanged means nothing of that company was written."""
  parts: list[Any] = []
  for table in _TABLES:
    parts.append(
      (
        await session.execute(text(f"SELECT coalesce(string_agg(t::text, '|' ORDER BY t::text), '') FROM {table} t WHERE t.company_id = :c"), {"c": company_id})
      ).scalar_one()
    )
  parts.append(
    (
      await session.execute(
        text("""
          SELECT coalesce(string_agg(i::text, '|' ORDER BY i::text), '')
            FROM supplier_invoice_items i JOIN supplier_invoices si ON si.id = i.supplier_invoice_id
           WHERE si.company_id = :c
        """),
        {"c": company_id},
      )
    ).scalar_one()
  )
  return tuple(parts)


def _fill(path: str, ids: dict[str, UUID]) -> str:
  return re.sub(r"\{(\w+)\}", lambda m: str(ids.get(m.group(1), uuid4())), path)


async def _seed_rows(session: AsyncSession, company_id: UUID, user_id: UUID, marker: str) -> dict[str, UUID]:
  """One row of every purchasing table for the company, each carrying `marker` in a text column."""
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, :m)"), {"id": supplier_id, "u": user_id, "c": company_id, "m": marker}
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
                                     status, subtotal, vat_amount, total, remaining_amount, notes)
      VALUES (:id, :u, :c, :s, 901, 'B-901', '2026-01-15', '2026-02-14', 'approved', 1000, 250, 1250, 1250, :m)
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "s": supplier_id, "m": marker},
  )
  item_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_items (id, supplier_invoice_id, description, quantity, unit_price, line_total, account_number, vat_rate, vat_amount)
      VALUES (:id, :si, :m, 1, 1000, 1000, '4010', 0.25, 250)
    """),
    {"id": item_id, "si": invoice_id, "m": marker},
  )
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, notes)
      VALUES (:u, :c, :si, '2026-02-01', 1, 'SEK', :m)
    """),
    {"u": user_id, "c": company_id, "si": invoice_id, "m": marker},
  )
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_attestations (company_id, supplier_invoice_id, user_id, decision, comment)
      VALUES (:c, :si, :u, 'approved', :m)
    """),
    {"c": company_id, "si": invoice_id, "u": user_id, "m": marker},
  )
  claim_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO expense_claims (id, company_id, user_id, claimant_name, description, expense_date, amount_sek, expense_account, liability_account, status)
      VALUES (:id, :c, :u, :m, :m, '2026-05-01', 100, '5410', '2820', 'registered')
    """),
    {"id": claim_id, "c": company_id, "u": user_id, "m": marker},
  )
  payout_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO expense_payout_batches (id, company_id, user_id, claimant_name, payout_date, cash_account, liability_account, total_sek, notes)
      VALUES (:id, :c, :u, :m, '2026-05-20', '1930', '2820', 100, :m)
    """),
    {"id": payout_id, "c": company_id, "u": user_id, "m": marker},
  )
  trip_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO mileage_trips (id, company_id, user_id, trip_date, distance_km, from_location, to_location, purpose)
      VALUES (:id, :c, :u, '2026-05-02', 12.5, :m, :m, :m)
    """),
    {"id": trip_id, "c": company_id, "u": user_id, "m": marker},
  )
  inbox_item_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoice_inbox_items (id, company_id, user_id, status, source, email_from, email_subject)
      VALUES (:id, :c, :u, 'received', 'email', 'b@example.se', :m)
    """),
    {"id": inbox_item_id, "c": company_id, "u": user_id, "m": marker},
  )
  # A company gets its inbox when it is created; mark it.
  marked = await session.execute(text("UPDATE company_inboxes SET slug_seed = :m WHERE company_id = :c"), {"c": company_id, "m": marker})
  if not marked.rowcount:  # type: ignore[attr-defined]
    await session.execute(
      text("INSERT INTO company_inboxes (company_id, local_part, slug_seed) VALUES (:c, :lp, :m)"),
      {"c": company_id, "lp": f"bolag-{str(company_id)[:8]}", "m": marker},
    )
  batch_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_payment_batches (id, company_id, user_id, format, total_amount, item_count, msg_id, debtor_snapshot)
      VALUES (:id, :c, :u, 'pain001', 1250, 1, :m, jsonb_build_object('name', CAST(:m AS text)))
    """),
    {"id": batch_id, "c": company_id, "u": user_id, "m": marker},
  )
  return {
    "company_id": company_id,
    "invoice_id": invoice_id,
    "item_id": item_id,
    "claim_id": claim_id,
    "trip_id": trip_id,
    "batch_id": batch_id,
    "id": inbox_item_id,
  }


# ── The write half: current_user_can_write() / the owner/admin/member role lists ──────────────────────────────

# Mutating methods that Accounted did not refuse to a viewer up front; for these the case asserts only that a viewer
# writes nothing.
_NOT_WRITE_GATED = {
  # Read-only answers behind a POST.
  ("POST", "/expense-claims/suggest-template"),
  ("POST", f"{_INBOX}/items/{{id}}/suggest-booking"),
  # The upload paths: the document insert's writer-role trigger refuses a viewer (42501), which the routes answer
  # with INBOX_UPLOAD_NOT_PERMITTED, as Accounted's storage RLS did (test_invoice_inbox_upload_routes.py).
  ("POST", f"{_INBOX}/upload"),
  ("POST", f"{_INBOX}/upload/create"),
  ("POST", f"{_INBOX}/upload/complete"),
  ("POST", f"{_INBOX}/items/{{id}}/attach-document"),
  # A viewer the attest policy names may attest (crm#1569): the service refuses the others
  # (test_supplier_invoice_approve_route.py), after the check that answers this already attested invoice.
  ("POST", "/supplier-invoices/{invoice_id}/approve"),
  ("POST", "/supplier-invoices/{invoice_id}/reject"),
  # The user's own mail switch, and a substitute for oneself (an admin for anyone): test_supplier_invoice_attest_routes.py.
  ("PUT", "/supplier-invoices/attest-policy/mail"),
  ("POST", "/supplier-invoices/attest-policy/substitutes"),
  ("DELETE", "/supplier-invoices/attest-policy/substitutes/{substitute_id}"),
  # Public: the mail link's token is the only credential (test_attest_link_routes.py, test_attest_batch_routes.py).
  ("POST", "/attest/{token}/decision"),
  ("POST", "/attest/lista/{token}/decisions"),
  # company_inboxes' owner/admin policies: the address routes' admin gate (test_invoice_inbox_address_routes.py).
  ("POST", f"{_INBOX}/inbox/rotate"),
}


@pytest.mark.usefixtures("invoice_inbox_registered")
@pytest.mark.parametrize(("method", "path"), WRITE_ROUTES, ids=lambda v: v)
async def test_every_write_route_answers_403_to_a_viewer(client: httpx.AsyncClient, session: AsyncSession, user: User, method: str, path: str) -> None:
  company = await make_company(session, user, role="viewer")
  owner = (await seed_company(session)).user_id
  await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'owner')"), {"c": company, "u": owner})
  # The viewer's own company's rows, named by id: the refusal comes before any write.
  ids = await _seed_rows(session, company, owner, "Bolag A")
  before = await _company_snapshot(session, company)

  response = await client.request(method, _fill(path, ids), json={})

  if (method, path) not in _NOT_WRITE_GATED:
    assert response.status_code == 403, response.text
  assert await _company_snapshot(session, company) == before


# ── The company half: user_company_ids() / current_active_company_id() ─────────────────────────────────────


@pytest.mark.parametrize(("method", "path"), ID_ROUTES, ids=lambda v: v)
async def test_a_member_of_another_company_neither_reads_nor_changes_its_rows_by_id(
  client: httpx.AsyncClient, session: AsyncSession, user: User, method: str, path: str
) -> None:
  await make_company(session, user)
  b = await seed_company(session)
  ids = await _seed_rows(session, b.company_id, b.user_id, _MARKER)
  before = await _company_snapshot(session, b.company_id)

  response = await client.request(method, _fill(path, ids), json={})

  assert _MARKER not in response.text, response.text
  assert await _company_snapshot(session, b.company_id) == before
  assert str(b.company_id) not in response.text, response.text


@pytest.mark.parametrize("path", LIST_ROUTES)
async def test_a_member_of_another_company_never_sees_its_rows_in_a_list(client: httpx.AsyncClient, session: AsyncSession, user: User, path: str) -> None:
  """The SELECT policies over the purchasing list reads (GET routes without an id in the path)."""
  await make_company(session, user)
  b = await seed_company(session)
  ids = await _seed_rows(session, b.company_id, b.user_id, _MARKER)

  response = await client.get(path)

  assert _MARKER not in response.text, response.text
  for key in ("invoice_id", "item_id", "claim_id", "trip_id", "batch_id", "id", "company_id"):
    assert str(ids[key]) not in response.text, (key, response.text)
