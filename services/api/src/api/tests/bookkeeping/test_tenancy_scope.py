"""What Accounted's RLS policies on the bookkeeping tables guaranteed, asserted over every bookkeeping route
(PLAN 4.2 Tests; the policy rows of db_objects.csv name these cases).

- The write half (`current_user_can_write()` in the INSERT/UPDATE/DELETE policies): every mutating route of the
  bookkeeping router answers 403 to a viewer before its handler runs, and writes nothing.
- The company half (`company_id IN user_company_ids()` / `= current_active_company_id()`): a member of company A who
  names company B's verifikat, line, fiscal period, accrual schedule or rule by id in any bookkeeping route neither
  reads it (B's marker text never appears in the answer) nor changes anything of company B's.

The generic ORM-level cases (every CompanyScoped model's SELECT/UPDATE/DELETE carries the company predicate) are
tenancy's test_cross_tenant.py; these cases cover the bookkeeping routes, whose queries are mostly plain SQL.
"""

import re
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping.router import router as bookkeeping_router
from api.models.user import User
from api.tests.bookkeeping.conftest import insert_period
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.test_pg_accrual_schedules import insert_supplier, insert_supplier_invoice
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_posted_journal_entry, insert_user, seed_company
from api.tests.tenancy.conftest import make_company, new_team
from api.tests.tenancy.test_booking_template_routes import VALID_LINES, insert_template
from fastapi.routing import APIRoute
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_MARKER = "Bolag B hemlig"


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


def _routes(*, write: bool) -> list[tuple[str, str]]:
  out: list[tuple[str, str]] = []
  for route in bookkeeping_router.routes:
    if not isinstance(route, APIRoute):
      continue
    for method in sorted(route.methods - {"HEAD"}):
      if (method != "GET") == write:
        out.append((method, route.path))
  return out


# POSTs that write nothing and have no requireWrite in the TS: a viewer may ask for the K3 transition's preview and for the
# lines a booking proposal posts.
_READ_POSTS = {("POST", "/bookkeeping/k3-transition/preview"), ("POST", "/bookkeeping/proposal-preview")}

WRITE_ROUTES = [r for r in _routes(write=True) if r not in _READ_POSTS]
ID_ROUTES = [r for r in _routes(write=True) + _routes(write=False) if "{" in r[1]]


def test_the_route_tables_are_not_empty() -> None:
  assert len(WRITE_ROUTES) > 40
  assert len(ID_ROUTES) > 40


# ── The write half: current_user_can_write() ─────────────────────────────────────────────────────────────────


async def _company_snapshot(session: AsyncSession, company_id: UUID) -> tuple[Any, ...]:
  """Every bookkeeping row of one company, as text: unchanged means nothing of that company was written."""
  tables = (
    "journal_entries",
    "fiscal_periods",
    "accrual_schedules",
    "accrual_schedule_installments",
    "categorization_templates",
    "mapping_rules",
    "voucher_sequences",
    "voucher_gap_explanations",
    "journal_entry_no_doc_required",
    "journal_entry_rattelse_log",
    "fiscal_period_tax_adjustments",
    "booking_template_hidden",
    "booking_template_usage",
  )
  parts: list[Any] = []
  for table in tables:
    parts.append(
      (
        await session.execute(text(f"SELECT coalesce(string_agg(t::text, '|' ORDER BY t::text), '') FROM {table} t WHERE t.company_id = :c"), {"c": company_id})
      ).scalar_one()
    )
  parts.append(
    (
      await session.execute(
        text("""
          SELECT coalesce(string_agg(l::text, '|' ORDER BY l::text), '')
            FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
           WHERE e.company_id = :c
        """),
        {"c": company_id},
      )
    ).scalar_one()
  )
  return tuple(parts)


def _fill(path: str, ids: dict[str, UUID]) -> str:
  return re.sub(r"\{(\w+)\}", lambda m: str(ids.get(m.group(1), uuid4())), path)


@pytest.mark.parametrize(("method", "path"), WRITE_ROUTES, ids=lambda v: v)
async def test_every_write_route_answers_403_to_a_viewer(client: httpx.AsyncClient, session: AsyncSession, user: User, method: str, path: str) -> None:
  company = await make_company(session, user, role="viewer")
  owner = await insert_user(session)
  await insert_company_member(session, company, owner, "owner")
  period_id = await insert_period(session, company, owner, "2026-01-01", "2026-12-31", name="2026")
  entry_id = await insert_posted_journal_entry(session, Seeded(owner, company, period_id), voucher_number=1, user_id=owner)
  # The viewer's own company's rows, named by id: the refusal comes before any lookup, and nothing is written.
  ids = {"entry_id": entry_id, "period_id": period_id}
  before = await _company_snapshot(session, company)

  response = await client.request(method, _fill(path, ids), json={})

  assert response.status_code == 403, response.text
  assert await _company_snapshot(session, company) == before


# ── The company half: user_company_ids() / current_active_company_id() ─────────────────────────────────────


async def _seed_other_company(session: AsyncSession) -> dict[str, UUID]:
  b = await seed_company(session)
  entry_id = await insert_posted_journal_entry(session, b, voucher_number=1, description=_MARKER)
  await session.execute(text("UPDATE fiscal_periods SET name = :n WHERE id = :id"), {"n": _MARKER, "id": b.fiscal_period_id})
  line_id = (await session.execute(text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e LIMIT 1"), {"e": entry_id})).scalar_one()
  supplier_invoice_id = await insert_supplier_invoice(session, b.company_id, b.user_id, await insert_supplier(session, b.company_id, b.user_id))
  schedule_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO accrual_schedules (id, user_id, company_id, direction, supplier_invoice_id, balance_account, target_account,
                                     total_amount, period_start, period_end, months, status, description)
      VALUES (:id, :u, :c, 'expense', :si, '1790', '5010', 3000, DATE '2026-01-01', DATE '2026-03-31', 3, 'active', :d)
    """),
    {"id": schedule_id, "u": b.user_id, "c": b.company_id, "si": supplier_invoice_id, "d": _MARKER},
  )
  rule_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO categorization_templates (id, user_id, company_id, counterparty_name, counterparty_aliases, debit_account, credit_account,
                                            vat_treatment, category, occurrence_count, confidence, source, mode)
      VALUES (:id, :u, :c, :n, ARRAY['B'], '6540', '1930', 'reverse_charge', 'expense_software', 3, 0.9, 'auto_learned', 'propose')
    """),
    {"id": rule_id, "u": b.user_id, "c": b.company_id, "n": _MARKER},
  )
  # Rows for B's lists: an explained voucher gap, an Inget underlag krävs mark and a sequence.
  await session.execute(
    text("""
      INSERT INTO voucher_gap_explanations (company_id, user_id, fiscal_period_id, voucher_series, gap_start, gap_end, explanation)
      VALUES (:c, :u, :fp, 'A', 5, 5, :m)
    """),
    {"c": b.company_id, "u": b.user_id, "fp": b.fiscal_period_id, "m": _MARKER},
  )
  await session.execute(
    text("INSERT INTO journal_entry_no_doc_required (company_id, journal_entry_id, reason, user_id) VALUES (:c, :e, :r, :u)"),
    {"c": b.company_id, "e": entry_id, "r": _MARKER, "u": b.user_id},
  )
  await session.execute(
    text("""
      INSERT INTO journal_entry_rattelse_log (company_id, journal_entry_id, rattelse_type, old_description, new_description, actor)
      VALUES (:c, :e, 'metadata', 'Gammal', :m, :u)
    """),
    {"c": b.company_id, "e": entry_id, "m": _MARKER, "u": b.user_id},
  )
  return {
    "company_id": b.company_id,
    "entry_id": entry_id,
    "period_id": b.fiscal_period_id,
    "line_id": line_id,
    "schedule_id": schedule_id,
    "rule_id": rule_id,
  }


# Bodies that pass validation, so a write route gets as far as looking the id up.
_BODIES: dict[tuple[str, str], dict[str, Any]] = {
  ("PATCH", "/bookkeeping/journal-entries/{entry_id}/notes"): {"notes": "Ändrad av bolag A"},
  ("PATCH", "/bookkeeping/fiscal-periods/{period_id}"): {"name": "Ändrad av bolag A"},
  ("POST", "/bookkeeping/journal-entry-lines/{line_id}/retag"): {"dimensions": {}, "reason": "Ändrad av bolag A"},
  ("POST", "/bookkeeping/journal-entries/{entry_id}/no-document-required"): {"reason": "Ändrad av bolag A"},
  ("PATCH", "/rules/{rule_id}"): {"mode": "auto"},
  ("POST", "/bookkeeping/journal-entries/{entry_id}/correct-metadata"): {"description": "Ändrad av bolag A", "reason": "Ändrad av bolag A"},
  ("POST", "/bookkeeping/journal-entries/{entry_id}/recordate"): {"entry_date": "2026-06-02", "reason": "Ändrad av bolag A"},
}


@pytest.mark.parametrize(("method", "path"), ID_ROUTES, ids=lambda v: v)
async def test_a_member_of_another_company_neither_reads_nor_changes_its_rows_by_id(
  client: httpx.AsyncClient, session: AsyncSession, user: User, method: str, path: str
) -> None:
  await make_company(session, user)
  b = await _seed_other_company(session)
  before = await _company_snapshot(session, b["company_id"])

  response = await client.request(method, _fill(path, b), json=_BODIES.get((method, path), {}))

  assert _MARKER not in response.text, response.text
  assert await _company_snapshot(session, b["company_id"]) == before
  if 200 <= response.status_code < 300 and method != "GET":
    # A write that answered 2xx must have acted on the caller's own company only (B is unchanged, above).
    assert str(b["company_id"]) not in response.text


LIST_ROUTES = [path for method, path in _routes(write=False) if "{" not in path]

# Query strings that name company B's own ids, so a list read that lost its company filter would show B's rows.
_QUERIES: dict[str, str] = {
  "/bookkeeping/journal-entries": "period_id={period_id}&include_drafts=true",
  "/bookkeeping/journal-entries/rattelse-flags": "ids={entry_id}",
  "/bookkeeping/voucher-gaps": "fiscal_period_id={period_id}",
  "/bookkeeping/voucher-sequences/next": "date=2026-06-01&period_id={period_id}",
  "/bookkeeping/fiscal-periods/period-status": "date=2026-06-01",
  "/bookkeeping/accruals": "status=all",
}


@pytest.mark.parametrize("path", LIST_ROUTES)
async def test_a_member_of_another_company_never_sees_its_rows_in_a_list(client: httpx.AsyncClient, session: AsyncSession, user: User, path: str) -> None:
  """The SELECT policies over the bookkeeping list reads (GET routes without an id in the path)."""
  await make_company(session, user)
  b = await _seed_other_company(session)
  query = _QUERIES.get(path, "").format(**{k: str(v) for k, v in b.items()})

  response = await client.get(f"{path}?{query}" if query else path)

  assert _MARKER not in response.text, response.text
  for key in ("entry_id", "period_id", "schedule_id", "rule_id", "company_id"):
    assert str(b[key]) not in response.text, (key, response.text)


def test_the_list_route_table_holds_the_main_reads() -> None:
  assert {"/bookkeeping/journal-entries", "/bookkeeping/fiscal-periods", "/bookkeeping/accruals", "/rules"} <= set(LIST_ROUTES)


# ── booking_template_library: btl_insert / btl_update / btl_delete (company or the caller's team, never system) ──


async def _is_active(session: AsyncSession, template_id: UUID) -> bool:
  return bool((await session.execute(text("SELECT is_active FROM booking_template_library WHERE id = :id"), {"id": template_id})).scalar_one())


class TestBookingTemplateLibraryWrites:
  async def test_create_refuses_a_team_the_caller_is_not_on_and_inserts_nothing(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user)
    other_team = await new_team(session, await insert_user(session))
    response = await client.post("/settings/booking-templates", json={"name": "Teammall", "team_id": str(other_team), "lines": VALID_LINES})
    assert response.status_code >= 400
    count = (await session.execute(text("SELECT count(*) FROM booking_template_library WHERE team_id = :t"), {"t": other_team})).scalar_one()
    assert count == 0

  async def test_create_lands_on_the_active_company_or_the_callers_own_team(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    own_team = await new_team(session, user)
    assert (await client.post("/settings/booking-templates", json={"name": "Bolagsmall", "lines": VALID_LINES})).status_code == 201
    response = await client.post("/settings/booking-templates", json={"name": "Teammall", "team_id": str(own_team), "lines": VALID_LINES})
    assert response.status_code == 201
    rows = (
      await session.execute(text("SELECT name, company_id, team_id FROM booking_template_library WHERE created_by = :u ORDER BY name"), {"u": user.id})
    ).all()
    assert [tuple(r) for r in rows] == [("Bolagsmall", company, None), ("Teammall", None, own_team)]

  async def test_delete_never_touches_a_system_template_or_another_companys_template(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    await make_company(session, user)
    b = await seed_company(session)
    foreign = await insert_template(session, company_id=b.company_id)
    system = await insert_template(session, is_system=True)
    for template_id in (foreign, system):
      response = await client.request("DELETE", "/settings/booking-templates", json={"id": str(template_id)})
      assert response.status_code == 200
      assert await _is_active(session, template_id) is True

  async def test_delete_soft_deletes_the_callers_own_company_template(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    own = await insert_template(session, company_id=company)
    assert (await client.request("DELETE", "/settings/booking-templates", json={"id": str(own)})).status_code == 200
    assert await _is_active(session, own) is False
