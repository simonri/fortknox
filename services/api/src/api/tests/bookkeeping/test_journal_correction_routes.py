"""Ports of the rättelse / references / transactions route tests (bookkeeping.api.02):

- journal-entries/[id]/correct/__tests__/route.test.ts (8)
- journal-entries/[id]/correct-metadata/__tests__/route.test.ts (7; the it.each is 1)
- journal-entries/[id]/strike-lines/__tests__/route.test.ts (7; the it.each is 1)
- journal-entries/[id]/recordate/__tests__/route.test.ts (6)
- journal-entries/[id]/rattelse-log/__tests__/route.test.ts (7)
- journal-entries/[id]/references/__tests__/route.test.ts (5)
- journal-entries/[id]/transactions/__tests__/route.test.ts (4)

correct/recordate run storno_service.correct_entry / recordate_entry (storno-service.ts, ported early) against real
rows, where the TS mocked correctEntry and recordateEntry. The metadata rättelse runs the
ported correct_entry_metadata against real rows; the RPC-result cases replace it with a refusal carrying the TS's
SQLSTATE, as the TS mocked supabase.rpc. strike-lines runs the ported correct_entry_lines_inline against real rows
(the BAS backfill, ledger's stub, is faked).
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.accounts import account_backfill
from api.bookkeeping import engine, journal_entry_corrections
from api.common.port_stub import PortStub
from api.models.user import User
from api.reports import service as reports
from api.tests.bookkeeping.conftest import anonymous, insert_period
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.bookkeeping.journal_fixtures import entry, ledger, replace
from api.tests.fixtures.pg import Line, Seeded, insert_document, insert_transaction
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/journal-entries"
LINES = [{"account_number": "1930", "debit_amount": 1000, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 1000}]


class Refusal(Exception):
  def __init__(self, message: str, sqlstate: str) -> None:
    super().__init__(message)
    self.message = message
    self.sqlstate = sqlstate


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


@pytest_asyncio.fixture
async def s(session: AsyncSession, user: User, company: UUID) -> Seeded:
  return await ledger(session, user, company)


# ── correct ──────────────────────────────────────────────────────────────────────────────────────────────────


CORRECTED = [{"account_number": "1510", "debit_amount": 1000, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 1000}]


async def entries_of(session: AsyncSession, s: Seeded) -> list[tuple[str, str]]:
  rows = await session.execute(
    text("SELECT source_type, status FROM journal_entries WHERE company_id = :c ORDER BY created_at, voucher_number"), {"c": s.company_id}
  )
  return [tuple(r) for r in rows]  # type: ignore[misc]


class TestCorrect:
  """correct_entry (storno_service) runs for real against the posted entry; the TS mocked correctEntry."""

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", f"{URL}/{uuid4()}/correct", json={"lines": LINES})
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_400_when_lines_are_missing(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1)
    res = await client.post(f"{URL}/{entry_id}/correct", json={})
    assert res.status_code == 400
    # `error` names the offending field, so a UI reading only `error` can show it.
    assert res.json()["error"].startswith("Valideringsfel: ")
    assert "Rader: Obligatoriskt fält saknas" in res.json()["error"]
    assert await entries_of(session, s) == [("manual", "posted")]

  async def test_returns_400_when_lines_array_is_empty(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1)
    res = await client.post(f"{URL}/{entry_id}/correct", json={"lines": []})
    assert res.status_code == 400
    assert res.json()["error"].startswith("Valideringsfel: ")
    assert "Rader: Minst 2 rader" in res.json()["error"]
    assert await entries_of(session, s) == [("manual", "posted")]

  async def test_returns_reversal_and_corrected_entries_on_success(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1, description="Försäljning")
    res = await client.post(f"{URL}/{entry_id}/correct", json={"lines": CORRECTED})
    assert res.status_code == 200
    data = res.json()["data"]
    reversal, corrected = data["reversal"], data["corrected"]
    assert (reversal["source_type"], reversal["status"], reversal["reverses_id"], reversal["description"]) == (
      "storno",
      "posted",
      str(entry_id),
      "Storno: Försäljning",
    )
    assert [(ln["account_number"], ln["debit_amount"], ln["credit_amount"]) for ln in reversal["lines"]] == [("1930", 0, 1000), ("3001", 1000, 0)]
    assert (corrected["source_type"], corrected["status"], corrected["correction_of_id"]) == ("correction", "posted", str(entry_id))
    assert corrected["description"] == "Rättelse: Försäljning"
    assert [(ln["account_number"], ln["debit_amount"], ln["credit_amount"]) for ln in corrected["lines"]] == [("1510", 1000, 0), ("3001", 0, 1000)]
    assert (reversal["voucher_number"], corrected["voucher_number"]) == (2, 3)
    assert "transactionRelinkError" not in data and "documentRelinkError" not in data
    original = (await session.execute(text("SELECT status, reversed_by_id::text FROM journal_entries WHERE id = :id"), {"id": entry_id})).one()
    assert tuple(original) == ("reversed", reversal["id"])

  async def test_moves_the_bank_row_and_the_underlag_to_the_correction(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    """Extra: relinkTransactionsToEntry / relinkDocumentsToEntry."""
    entry_id = await entry(session, s, number=1)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=1000, journal_entry_id=entry_id)
    doc = await insert_document(session, s, entry_id)
    # The bank side stays 1930 D 1000 (the bank-anchor trigger refuses moving a row onto a different settlement).
    lines = [
      {"account_number": "1930", "debit_amount": 1000, "credit_amount": 0},
      {"account_number": "3001", "debit_amount": 0, "credit_amount": 800},
      {"account_number": "2440", "debit_amount": 0, "credit_amount": 200},
    ]
    res = await client.post(f"{URL}/{entry_id}/correct", json={"lines": lines})
    assert res.status_code == 200
    corrected_id = res.json()["data"]["corrected"]["id"]
    tx_entry = (await session.execute(text("SELECT journal_entry_id::text FROM transactions WHERE id = :id"), {"id": tx})).scalar_one()
    doc_entry = (await session.execute(text("SELECT journal_entry_id::text FROM document_attachments WHERE id = :id"), {"id": doc})).scalar_one()
    assert (tx_entry, doc_entry) == (corrected_id, corrected_id)

  async def test_threads_an_optional_description_through_to_correct_entry(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1)
    description = "Rättelse: Skulder till närstående personer, kortfristig del"
    res = await client.post(f"{URL}/{entry_id}/correct", json={"lines": CORRECTED, "description": description})
    assert res.status_code == 200
    assert res.json()["data"]["corrected"]["description"] == description

  async def test_returns_400_when_description_is_blank(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1)
    res = await client.post(f"{URL}/{entry_id}/correct", json={"lines": CORRECTED, "description": "   "})
    assert res.status_code == 400
    assert res.json()["error"].startswith("Valideringsfel: ")
    assert "Beskrivning: Får inte vara tomt" in res.json()["error"]
    assert await entries_of(session, s) == [("manual", "posted")]

  async def test_maps_an_unbalanced_correction_engine_error_to_the_canonical_envelope(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    entry_id = await entry(session, s, number=1)
    unbalanced = [{"account_number": "1510", "debit_amount": 1000, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 500}]
    res = await client.post(f"{URL}/{entry_id}/correct", json={"lines": unbalanced})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "JOURNAL_ENTRY_NOT_BALANCED"
    assert await entries_of(session, s) == [("manual", "posted")]

  async def test_maps_a_not_posted_engine_error_to_the_canonical_envelope(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    draft = await entry(session, s, number=1, status="draft")
    res = await client.post(f"{URL}/{draft}/correct", json={"lines": CORRECTED})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "CANNOT_CORRECT_NON_POSTED"

  async def test_refuses_a_correction_identical_to_the_original(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    """Extra: isIdenticalToOriginal / netsToZeroPerAccount."""
    entry_id = await entry(session, s, number=1)
    res = await client.post(f"{URL}/{entry_id}/correct", json={"lines": LINES})
    assert res.status_code == 400
    assert res.json()["error"]["details"]["reason"] == "identical_to_original"
    same_account = [{"account_number": "1930", "debit_amount": 100, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 100}]
    res = await client.post(f"{URL}/{entry_id}/correct", json={"lines": same_account})
    assert res.json()["error"]["details"]["reason"] == "net_zero_per_account"
    assert await entries_of(session, s) == [("manual", "posted")]

  async def test_refuses_an_account_outside_the_chart_before_writing_anything(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    """Extra: step 0 resolves the accounts before the storno, so no voucher number is burned."""
    entry_id = await entry(session, s, number=1)
    lines = [{"account_number": "1510", "debit_amount": 1000, "credit_amount": 0}, {"account_number": "3999", "debit_amount": 0, "credit_amount": 1000}]
    res = await client.post(f"{URL}/{entry_id}/correct", json={"lines": lines})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ACCOUNTS_NOT_IN_CHART"
    assert await entries_of(session, s) == [("manual", "posted")]


# ── correct-metadata ─────────────────────────────────────────────────────────────────────────────────────────


class TestCorrectMetadata:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", f"{URL}/{uuid4()}/correct-metadata", json={"description": "Ny text"})).status_code == 401

  @pytest.mark.parametrize("body", [{}, {"description": "   "}, {"entry_date": "inte-ett-datum"}], ids=["empty body", "blank description", "bad date"])
  async def test_rejects_invalid_body_with_400(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]) -> None:
    calls = replace(monkeypatch, engine, "correct_entry_metadata", returns={})
    assert (await client.post(f"{URL}/{uuid4()}/correct-metadata", json=body)).status_code == 400
    assert calls.args == []

  async def test_passes_rule_violations_through_as_409_with_the_swedish_message(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})
    res = await client.post(f"{URL}/{entry_id}/correct-metadata", json={"description": "Ny text"})
    assert res.status_code == 409
    assert "låst" in res.json()["error"]["message"]

  async def test_maps_the_tenant_guard_42501_to_403(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, engine, "correct_entry_metadata", raises=Refusal("unauthorized: caller is not a member of company company-1", "42501"))
    assert (await client.post(f"{URL}/{uuid4()}/correct-metadata", json={"description": "Ny text"})).status_code == 403

  async def test_returns_500_on_unexpected_rpc_failure(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, engine, "correct_entry_metadata", raises=Refusal("connection refused", "57P01"))
    assert (await client.post(f"{URL}/{uuid4()}/correct-metadata", json={"description": "Ny text"})).status_code == 500

  async def test_corrects_description_and_date_with_the_caller_as_actor(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1)
    res = await client.post(f"{URL}/{entry_id}/correct-metadata", json={"description": "Rätt text", "entry_date": "2026-06-15"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["changed"] is True
    assert (data["new_description"], data["new_entry_date"]) == ("Rätt text", "2026-06-15")
    row = (await session.execute(text("SELECT description, entry_date::text, status FROM journal_entries WHERE id = :id"), {"id": entry_id})).one()
    assert tuple(row) == ("Rätt text", "2026-06-15", "posted")
    log = (await session.execute(text("SELECT rattelse_type, actor FROM journal_entry_rattelse_log WHERE journal_entry_id = :id"), {"id": entry_id})).one()
    assert tuple(log) == ("metadata", s.user_id)

  async def test_sends_null_for_omitted_fields(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, engine, "correct_entry_metadata", returns={"changed": True, "log_id": "log-2"})
    res = await client.post(f"{URL}/entry-1/correct-metadata", json={"description": "Bara texten"})
    assert res.status_code == 200
    assert calls.args[0][1:] == (s.company_id, "entry-1", "Bara texten", None, s.user_id)


# ── strike-lines ─────────────────────────────────────────────────────────────────────────────────────────────

LINE_ID = "11111111-1111-4111-8111-111111111111"


class TestStrikeLines:
  """Every case runs the ported correct_entry_lines_inline against real rows. The TS mocked supabase.rpc; its 42501 is
  a membership revoked between the route's check and the RPC, its unexpected failure a statement the RPC cannot run."""

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", f"{URL}/{uuid4()}/strike-lines", json={"strike_line_ids": [LINE_ID]})).status_code == 401

  @pytest.mark.parametrize(
    "body",
    [
      {"strike_line_ids": [], "lines": []},
      {"strike_line_ids": ["not-a-uuid"]},
      {"lines": [{"account_number": "19", "debit_amount": 100}]},
      {"lines": [{"account_number": "1930", "debit_amount": -5}]},
    ],
    ids=["empty rättelse", "bad line id", "bad account number", "negative amount"],
  )
  async def test_rejects_invalid_body_with_400(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, body: dict[str, Any]) -> None:
    entry_id = await entry(session, s, number=1)
    assert (await client.post(f"{URL}/{entry_id}/strike-lines", json=body)).status_code == 400
    assert await rattelse_count(session, entry_id) == 0

  async def test_passes_rule_violations_through_as_409_with_the_swedish_message(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1)
    revenue = (await line_ids(session, entry_id))["3001"]
    body = {"strike_line_ids": [revenue], "lines": [{"account_number": "3001", "debit_amount": 0, "credit_amount": 500}]}
    res = await client.post(f"{URL}/{entry_id}/strike-lines", json=body)
    assert res.status_code == 409
    assert res.json()["error"]["message"] == "Verifikationen balanserar inte efter rättelsen (debet 1000.00, kredit 500.00)."
    assert set((await line_ids(session, entry_id)).values()) >= {revenue}

  async def test_maps_the_tenant_guard_42501_to_403(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    entry_id = await entry(session, s, number=1)

    async def revoke_membership(sess: AsyncSession, company_id: Any, user_id: Any, numbers: list[str]) -> list[str]:
      await sess.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})
      return []

    monkeypatch.setattr(account_backfill, "backfill_standard_bas_accounts", revoke_membership)
    body = {"strike_line_ids": [(await line_ids(session, entry_id))["3001"]], "lines": [{"account_number": "3001", "debit_amount": 0, "credit_amount": 1000}]}
    assert (await client.post(f"{URL}/{entry_id}/strike-lines", json=body)).status_code == 403

  async def test_returns_500_on_unexpected_rpc_failure(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    entry_id = await entry(session, s, number=1)

    async def break_search_path(sess: AsyncSession, company_id: Any, user_id: Any, numbers: list[str]) -> list[str]:
      # The RPC's unqualified table names stop resolving: an error that is neither a rule nor the tenant guard.
      await sess.execute(text("SET LOCAL search_path TO pg_catalog"))
      return []

    monkeypatch.setattr(account_backfill, "backfill_standard_bas_accounts", break_search_path)
    body = {"strike_line_ids": [(await line_ids(session, entry_id))["3001"]], "lines": [{"account_number": "3001", "debit_amount": 0, "credit_amount": 1000}]}
    with capture_logs() as logs:
      res = await client.post(f"{URL}/{entry_id}/strike-lines", json=body)
    await session.execute(text("SET LOCAL search_path TO public"))
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "JOURNAL_RATTELSE_FAILED"
    assert any(rec.get("event") == "correct_entry_lines_inline failed" for rec in logs)

  async def test_strikes_and_replaces_via_the_rpc_backfilling_bas_accounts_first(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    entry_id = await entry(session, s, number=1, lines=(Line("6110", debit_amount=100), Line("1930", credit_amount=100)))
    cost = (await line_ids(session, entry_id))["6110"]
    seeded: list[list[str]] = []

    async def backfill(sess: AsyncSession, company_id: Any, user_id: Any, numbers: list[str]) -> list[str]:
      """account-backfill.ts seeds the standard BAS accounts the chart lacks (ledger's stub meanwhile)."""
      assert (company_id, user_id) == (s.company_id, s.user_id)
      seeded.append(numbers)
      await insert_accounts(sess, company_id, user_id, *numbers)
      return numbers

    monkeypatch.setattr(account_backfill, "backfill_standard_bas_accounts", backfill)
    body = {"strike_line_ids": [cost], "lines": [{"account_number": "5420", "debit_amount": 100, "credit_amount": 0}]}
    res = await client.post(f"{URL}/{entry_id}/strike-lines", json=body)
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["struck_count"], data["added_count"], data["total_debit"], data["total_credit"]) == (1, 1, 100, 100)
    assert seeded == [["5420"]]
    lines = (
      await session.execute(
        text(
          "SELECT account_number, debit_amount, credit_amount, account_id IS NOT NULL FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order"
        ),
        {"e": entry_id},
      )
    ).all()
    assert [(a, int(d), int(c)) for a, d, c, _ in lines] == [("1930", 0, 100), ("5420", 100, 0)]
    # The added line is linked to the chart row the backfill seeded.
    assert lines[-1][3] is True
    log = (
      await session.execute(
        text(
          "SELECT id::text, rattelse_type, actor, jsonb_array_length(struck_lines), added_lines -> 0 ->> 'account_number'"
          + " FROM journal_entry_rattelse_log WHERE journal_entry_id = :e"
        ),
        {"e": entry_id},
      )
    ).one()
    assert tuple(log) == (data["log_id"], "lines", s.user_id, 1, "5420")

  async def test_accepts_a_strike_only_rattelse_without_new_lines(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    backfill = replace(monkeypatch, account_backfill, "backfill_standard_bas_accounts", returns=[])
    entry_id = await entry(
      session,
      s,
      number=1,
      lines=(Line("6110", debit_amount=100), Line("1930", credit_amount=100), Line("6110", debit_amount=50), Line("6110", credit_amount=50)),
    )
    rows = (
      (await session.execute(text("SELECT id::text FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order"), {"e": entry_id})).scalars().all()
    )
    res = await client.post(f"{URL}/{entry_id}/strike-lines", json={"strike_line_ids": [rows[2], rows[3]]})
    assert res.status_code == 200
    assert (res.json()["data"]["struck_count"], res.json()["data"]["added_count"]) == (2, 0)
    assert backfill.args == []
    assert await rattelse_count(session, entry_id) == 1


async def line_ids(session: AsyncSession, entry_id: UUID) -> dict[str, str]:
  rows = await session.execute(text("SELECT account_number, id::text FROM journal_entry_lines WHERE journal_entry_id = :e"), {"e": entry_id})
  return dict(rows.all())


async def rattelse_count(session: AsyncSession, entry_id: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM journal_entry_rattelse_log WHERE journal_entry_id = :e"), {"e": entry_id})).scalar_one()


# ── recordate ────────────────────────────────────────────────────────────────────────────────────────────────


class TestRecordate:
  """recordate_entry (storno_service) runs for real; the TS mocked recordateEntry."""

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", f"{URL}/{uuid4()}/recordate", json={"new_entry_date": "2025-07-03"})
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_400_when_new_entry_date_is_missing(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.post(f"{URL}/entry-1/recordate", json={})
    assert res.status_code == 400
    assert res.json()["error"].startswith("Valideringsfel: ")
    assert "new_entry_date" in res.json()["error"]

  async def test_returns_400_when_new_entry_date_is_not_an_iso_date(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.post(f"{URL}/entry-1/recordate", json={"new_entry_date": "03/07/2025"})
    assert res.status_code == 400
    assert res.json()["error"].startswith("Valideringsfel: ")
    assert "new_entry_date" in res.json()["error"]

  async def test_returns_reversal_and_corrected_entries_on_success(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    period_2025 = await insert_period(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", name="2025")
    entry_id = await entry(
      session, s, number=1, entry_date="2026-07-03", lines=(Line("6110", debit_amount=250, dimensions={"6": "P1"}), Line("1930", credit_amount=250))
    )
    res = await client.post(f"{URL}/{entry_id}/recordate", json={"new_entry_date": "2025-07-03"})
    assert res.status_code == 200
    reversal, corrected = res.json()["data"]["reversal"], res.json()["data"]["corrected"]
    assert (reversal["entry_date"], reversal["fiscal_period_id"]) == ("2026-07-03", str(s.fiscal_period_id))
    assert (corrected["entry_date"], corrected["fiscal_period_id"], corrected["correction_of_id"]) == ("2025-07-03", str(period_2025), str(entry_id))
    # The lines are copied whole, dimensions bag included.
    assert [(ln["account_number"], ln["debit_amount"], ln["credit_amount"], ln["dimensions"]) for ln in corrected["lines"]] == [
      ("6110", 250, 0, {"6": "P1"}),
      ("1930", 0, 250, {}),
    ]

  async def test_maps_a_no_op_move_to_a_400_with_the_typed_reason(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1, entry_date="2026-07-03")
    res = await client.post(f"{URL}/{entry_id}/recordate", json={"new_entry_date": "2026-07-03"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MEANINGLESS_CORRECTION"
    assert res.json()["error"]["details"]["reason"] == "no_date_change"

  async def test_maps_a_locked_target_period_to_a_409_with_the_typed_code(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    await insert_period(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", name="2025")
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, DATE '2025-12-31')"),
      {"c": s.company_id, "u": s.user_id},
    )
    entry_id = await entry(session, s, number=1, entry_date="2026-07-03")
    res = await client.post(f"{URL}/{entry_id}/recordate", json={"new_entry_date": "2025-07-03"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TARGET_PERIOD_LOCKED"
    assert res.json()["error"]["details"]["lockDate"] == "2025-12-31"
    assert await entries_of(session, s) == [("manual", "posted")]

  async def test_refuses_a_date_no_period_covers(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    """Extra: NoOpenPeriodForDateError; a fix never creates a period."""
    entry_id = await entry(session, s, number=1, entry_date="2026-07-03")
    res = await client.post(f"{URL}/{entry_id}/recordate", json={"new_entry_date": "2024-07-03"})
    assert res.json()["error"]["code"] == "NO_OPEN_PERIOD_FOR_DATE"


# ── rattelse-log ─────────────────────────────────────────────────────────────────────────────────────────────


async def labels_from_users(session: AsyncSession, user_ids: list[str]) -> dict[str, str]:
  """behandlingshistorik.ts resolveUserLabelsFromProfiles, against Fortknox's users table (reports owns it)."""
  rows = await session.execute(text("SELECT id::text, email, email FROM users WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": user_ids})
  return {r[0]: r[1] or r[2] for r in rows if r[1] or r[2]}


async def log_row(session: AsyncSession, s: Seeded, entry_id: UUID, actor: UUID | None, kind: str, at: str) -> None:
  await session.execute(
    text("""
      INSERT INTO journal_entry_rattelse_log (company_id, journal_entry_id, rattelse_type, old_description, new_description, actor, created_at)
      VALUES (:c, :e, :k, 'Gammal', 'Ny', :a, CAST(CAST(:at AS text) AS timestamptz))
    """),
    {"c": s.company_id, "e": entry_id, "k": kind, "a": actor, "at": at},
  )


class TestRattelseLog:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{URL}/{uuid4()}/rattelse-log")).status_code == 401

  async def test_returns_404_when_the_entry_belongs_to_another_company(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    labels = replace(monkeypatch, reports, "resolve_user_labels_from_profiles", returns={})
    other = await ledger(session, user, await make_company(session, user, name="Annat AB", active=False))
    foreign = await entry(session, other, number=1)
    res = await client.get(f"{URL}/{foreign}/rattelse-log")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "JOURNAL_ENTRY_NOT_FOUND"
    assert "hittas" in res.json()["error"]["message"]
    assert labels.args == []

  async def test_returns_the_rows_newest_first_with_the_actor_resolved(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(reports, "resolve_user_labels_from_profiles", labels_from_users)
    entry_id = await entry(session, s, number=1)
    await log_row(session, s, entry_id, user.id, "metadata", "2026-07-22T12:00:00Z")
    await log_row(session, s, entry_id, user.id, "lines", "2026-07-23T12:00:00Z")
    res = await client.get(f"{URL}/{entry_id}/rattelse-log")
    assert res.status_code == 200
    data = res.json()["data"]
    assert [r["rattelse_type"] for r in data] == ["lines", "metadata"]
    assert data[0]["actor"] == str(user.id)
    assert data[0]["actor_label"] == user.email
    assert data[1]["actor_label"] == user.email

  async def test_leaves_actor_label_null_and_skips_the_lookup_when_no_row_has_an_actor(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    labels = replace(monkeypatch, reports, "resolve_user_labels_from_profiles", returns={})
    entry_id = await entry(session, s, number=1)
    await log_row(session, s, entry_id, None, "lines", "2026-07-23T12:00:00Z")
    res = await client.get(f"{URL}/{entry_id}/rattelse-log")
    assert res.status_code == 200
    assert [r["actor_label"] for r in res.json()["data"]] == [None]
    assert labels.args == []

  async def test_surfaces_a_missing_port_of_the_label_lookup_instead_of_a_null_label(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Extra: a PortStub is not a failed best-effort lookup; it propagates instead of reading as actor_label null."""
    replace(monkeypatch, reports, "resolve_user_labels_from_profiles", raises=PortStub("src/lib/reports/x.ts:resolveUserLabelsFromProfiles"))
    entry_id = await entry(session, s, number=1)
    await log_row(session, s, entry_id, user.id, "lines", "2026-07-23T12:00:00Z")
    with capture_logs() as logs:
      res = await client.get(f"{URL}/{entry_id}/rattelse-log")
    assert res.status_code == 500
    assert any("PortStub" in str(rec.get("error")) for rec in logs)

  async def test_still_returns_200_with_actor_label_null_when_the_lookup_fails(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, reports, "resolve_user_labels_from_profiles", raises=RuntimeError("permission denied"))
    entry_id = await entry(session, s, number=1)
    await log_row(session, s, entry_id, user.id, "lines", "2026-07-23T12:00:00Z")
    res = await client.get(f"{URL}/{entry_id}/rattelse-log")
    assert res.status_code == 200
    assert res.json()["data"][0]["actor"] == str(user.id)
    assert res.json()["data"][0]["actor_label"] is None

  async def test_returns_500_with_a_swedish_message_when_the_query_fails(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    entry_id = await entry(session, s, number=1)

    def fail(row: Any) -> Any:
      raise DBAPIError("SELECT", {}, Exception("boom"))

    monkeypatch.setattr(journal_entry_corrections, "pg_row", fail)
    await log_row(session, s, entry_id, None, "lines", "2026-07-23T12:00:00Z")
    res = await client.get(f"{URL}/{entry_id}/rattelse-log")
    assert res.status_code == 500
    assert "historik" in res.json()["error"]["message"]


# ── references ───────────────────────────────────────────────────────────────────────────────────────────────


class TestReferences:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{URL}/{uuid4()}/references")).status_code == 401

  async def test_returns_the_lonekorning_that_posted_the_entry_as_a_followable_reference(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    run_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date)
        VALUES (:id, :c, :u, 2026, 5, DATE '2026-05-25')
      """),
      {"id": run_id, "c": s.company_id, "u": s.user_id},
    )
    entry_id = await entry(session, s, number=1, source_type="salary_payment", source_id=run_id)
    res = await client.get(f"{URL}/{entry_id}/references")
    assert res.status_code == 200
    assert res.json()["data"]["references"] == [{"type": "salary_run", "id": str(run_id), "number": "2026-05"}]

  async def test_returns_a_customer_invoice_reference_unchanged(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    from api.tests.bookkeeping.test_journal_list_routes import invoice

    entry_id = await entry(session, s, number=1)
    invoice_id = await invoice(session, s, journal_entry_id=entry_id, number="003")
    res = await client.get(f"{URL}/{entry_id}/references")
    assert res.json()["data"]["references"] == [{"type": "invoice", "id": str(invoice_id), "number": "003"}]

  async def test_resolves_an_id_outside_the_active_company_to_no_references(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, user: User
  ) -> None:
    from api.tests.bookkeeping.test_journal_list_routes import invoice

    other = await ledger(session, user, await make_company(session, user, name="Annat AB", active=False))
    foreign = await entry(session, other, number=1)
    await invoice(session, other, journal_entry_id=foreign)
    res = await client.get(f"{URL}/{foreign}/references")
    assert res.status_code == 200
    assert res.json()["data"]["references"] == []

  async def test_marks_the_payload_private_no_store(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.get(f"{URL}/{uuid4()}/references")
    assert res.headers["Cache-Control"] == "private, no-store"


# ── transactions ─────────────────────────────────────────────────────────────────────────────────────────────


class TestTransactions:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{URL}/{uuid4()}/transactions")).status_code == 401

  async def test_returns_the_skattekonto_row_the_verifikat_was_booked_from(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1)
    row_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO skattekonto_transactions (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status, journal_entry_id)
        VALUES (:id, :c, 'k1', DATE '2026-05-12', 'Debiterad preliminärskatt', -4200, 'booked', :je)
      """),
      {"id": row_id, "c": s.company_id, "je": entry_id},
    )
    res = await client.get(f"{URL}/{entry_id}/transactions")
    assert res.status_code == 200
    assert res.json()["data"]["transactions"] == [
      {"kind": "skattekonto", "id": str(row_id), "date": "2026-05-12", "description": "Debiterad preliminärskatt", "amount": -4200, "currency": None}
    ]

  async def test_resolves_an_id_outside_the_active_company_to_an_empty_list(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, user: User
  ) -> None:
    other = await ledger(session, user, await make_company(session, user, name="Annat AB", active=False))
    foreign = await entry(session, other, number=1)
    await insert_transaction(session, other.company_id, user.id, amount=1000, journal_entry_id=foreign)
    res = await client.get(f"{URL}/{foreign}/transactions")
    assert res.status_code == 200
    assert res.json()["data"]["transactions"] == []

  async def test_marks_the_payload_private_no_store(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.get(f"{URL}/{uuid4()}/transactions")
    assert res.headers["Cache-Control"] == "private, no-store"
