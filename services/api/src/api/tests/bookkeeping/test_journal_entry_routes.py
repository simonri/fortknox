"""Ports of the verifikat route tests that read and move single entries (bookkeeping.api.02):

- journal-entries/[id]/chain/__tests__/route.test.ts (6)
- journal-entries/[id]/commit/__tests__/route.test.ts (13)
- journal-entries/[id]/reverse/__tests__/route.test.ts (8)
- journal-entries/[id]/retag-log/__tests__/route.test.ts (4)
- journal-entries/rattelse-flags/__tests__/route.test.ts (5)
- journal-entry-lines/[lineId]/retag/__tests__/route.test.ts (9: the it.each is 4)
- voucher-gaps/__tests__/route.test.ts (9)
- voucher-sequences/next/__tests__/route.test.ts (14)
- no-doc-required/__tests__/route.test.ts (2)

The entries, logs, sequences and settings are real rows; where a TS test mocked the engine (commit, reverse) or an
RPC result, the Python test replaces the same function. A TS "query fails" is a malformed id here (Postgres refuses
the uuid cast, as PostgREST answered it).
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import engine, journal_entry_endpoints, journal_rpc, voucher_gaps, voucher_owner, voucher_plausibility
from api.bookkeeping.service import BookkeepingDatabaseError, EntryAlreadyReversedError, JournalEntryNotBalancedError
from api.dimensions import service as dimensions
from api.models.user import User
from api.reconciliation import voucher_bank_link
from api.tests.bookkeeping.conftest import anonymous
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.journal_fixtures import entry, ledger, replace
from api.tests.fixtures.pg import Line, Seeded, insert_cash_account, seed_company
from api.tests.tenancy.conftest import make_company, new_team
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/journal-entries"


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


@pytest_asyncio.fixture
async def s(session: AsyncSession, user: User, company: UUID) -> Seeded:
  return await ledger(session, user, company)


# ── chain ────────────────────────────────────────────────────────────────────────────────────────────────────


class TestChain:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "GET", f"{URL}/{uuid4()}/chain")
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_404_when_entry_not_found(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.get(f"{URL}/{uuid4()}/chain")
    assert res.status_code == 404
    assert res.json() == {"error": "Entry not found"}

  async def test_returns_entry_with_empty_chain_for_standalone_entry(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1)
    res = await client.get(f"{URL}/{entry_id}/chain")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["entry"]["id"] == str(entry_id)
    assert [line["account_number"] for line in data["entry"]["lines"]] == ["1930", "3001"]
    assert data["chain"] == []
    assert data["is_last_in_series"] is True

  async def test_returns_entry_with_chain_for_corrected_entry(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    original = await entry(session, s, number=1)
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, str(original))
    correction = await entry(session, s, number=3, source_type="correction", correction_of_id=original)

    res = await client.get(f"{URL}/{original}/chain")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["entry"]["id"] == str(original)
    assert data["entry"]["status"] == "reversed"
    assert {e["id"] for e in data["chain"]} == {storno["id"], str(correction)}
    assert len(data["chain"]) == 2
    # A reversed entry is not "posted": the last-in-series probe does not run.
    assert data["is_last_in_series"] is False
    assert data["delete_block"] is None

  # PH 212, crm#1438: "Radera verifikat" is offered on the last verifikat of a series, but the database never deletes
  # an SIE-imported one. The page reads delete_block and offers no delete then.
  async def test_flags_an_sie_imported_verifikat_that_is_last_in_its_series(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    batch = (
      await session.execute(
        text("""
          INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status)
          VALUES (:c, :u, 'chain.se', md5(gen_random_uuid()::text), 4, 'completed') RETURNING id
        """),
        {"c": s.company_id, "u": s.user_id},
      )
    ).scalar_one()
    sie_columns: dict[str, Any] = {"import_batch_id": batch, "source_ordinal": 0, "source_content_hash": "a" * 64}
    entry_id = await entry(session, s, number=1, source_type="import", **sie_columns)

    res = await client.get(f"{URL}/{entry_id}/chain")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["is_last_in_series"] is True
    assert data["delete_block"] == "sie_batch_entry"

  async def test_leaves_delete_block_empty_for_an_ordinary_last_verifikat(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1)
    res = await client.get(f"{URL}/{entry_id}/chain")
    data = res.json()["data"]
    assert data["is_last_in_series"] is True
    assert data["delete_block"] is None


# ── commit ───────────────────────────────────────────────────────────────────────────────────────────────────


class TestCommit:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", f"{URL}/{uuid4()}/commit")
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_403_when_the_caller_lacks_write_permission(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await make_company(session, user, role="viewer")
    calls = replace(monkeypatch, engine, "commit_entry", returns={})
    res = await client.post(f"{URL}/{uuid4()}/commit")
    assert res.status_code == 403
    assert calls.args == []

  async def test_returns_posted_entry_on_success(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    draft = await entry(session, s, number=0, status="draft")
    res = await client.post(f"{URL}/{draft}/commit")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["id"] == str(draft)
    assert data["status"] == "posted"
    assert (data["voucher_series"], data["voucher_number"]) == ("A", 1)
    method = (await session.execute(text("SELECT commit_method FROM journal_entries WHERE id = :id"), {"id": draft})).scalar_one()
    assert method == "user_accept"

  async def test_maps_a_typed_engine_error_to_the_canonical_structured_envelope(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, engine, "commit_entry", raises=JournalEntryNotBalancedError(1000, 900))
    res = await client.post(f"{URL}/{uuid4()}/commit")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "JOURNAL_ENTRY_NOT_BALANCED"

  async def test_answers_404_for_an_id_that_is_not_a_uuid_before_it_reads_or_commits(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """The draft read and the commit both filter a uuid column: Postgres refused `new` there (a 500)."""
    reads = replace(monkeypatch, journal_entry_endpoints, "_draft_for_commit", returns=None)
    calls = replace(monkeypatch, engine, "commit_entry", returns={})
    res = await client.post(f"{URL}/new/commit")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "JOURNAL_ENTRY_NOT_FOUND"
    assert reads.args == []
    assert calls.args == []

  async def test_refuses_a_periodisering_draft_with_409_and_the_swedish_reason(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    """A draft a killed accrual run left behind: the engine's generic commit refuses it (bookkeeping.delta.20 ports
    the error and the refusal)."""
    draft = await entry(session, s, number=0, status="draft", source_type="accrual", description="Periodisering 2026-03")
    res = await client.post(f"{URL}/{draft}/commit")
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "ACCRUAL_DRAFT_POSTED_BY_SCHEDULE"
    assert error["message"].startswith("Periodiseringens verifikat bokförs av periodiseringen själv")
    assert error["details"] == {"journal_entry_id": str(draft)}

  async def test_answers_a_bank_row_draft_without_its_bank_link_with_409_and_where_to_book_it(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """2026-11-16: guard_bank_booking_context refused it (23514) and the person read "Verifikationen kunde inte
    sparas. Försök igen.", twice."""
    draft = await entry(session, s, number=0, status="draft", source_type="bank_transaction", description="Kortköp")
    replace(monkeypatch, engine, "commit_entry", raises=BookkeepingDatabaseError("commit_entry", "BANK_BOOKING_CONTEXT_REQUIRED", "23514"))
    res = await client.post(f"{URL}/{draft}/commit")
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "BANK_BOOKING_CONTEXT_REQUIRED"
    assert error["message"] == (
      "Utkastet kommer från en banktransaktion men saknar kopplingen till den, så det kan inte bokföras härifrån. "
      + "Öppna transaktionen under Transaktioner och bokför den där. Är den redan bokförd behövs inte utkastet."
    )


TYPED_LINES = (Line("5460", debit_amount="195.7"), Line("2641", debit_amount="135.3"), Line("1930", credit_amount=331))
INPUT_VAT_ABOVE_RATE = {
  "code": "INPUT_VAT_ABOVE_RATE",
  "message_sv": "Ingående moms överstiger 25 %.",
  "message_en": "Input VAT exceeds 25 %.",
  "details": {},
}


class TestCommitVoucherWarnings:
  """Booking-time voucher warnings on a typed draft. check_voucher_plausibility is bookkeeping.api.16's (a stub
  answering none): the cases fake its answer for these lines, INPUT_VAT_ABOVE_RATE, as the TS computed it."""

  @pytest.fixture(autouse=True)
  def _plausibility(self, monkeypatch: pytest.MonkeyPatch) -> None:
    def check(lines: Any) -> list[dict[str, Any]]:
      return [dict(INPUT_VAT_ABOVE_RATE)] if any(ln["account_number"] == "2641" for ln in lines) else []

    monkeypatch.setattr(voucher_plausibility, "check_voucher_plausibility", check)

  async def test_refuses_with_the_warnings_and_commits_nothing(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    draft = await entry(session, s, number=0, status="draft", entry_date="2026-07-05", description="Dryck till kontoret", lines=TYPED_LINES)
    res = await client.post(f"{URL}/{draft}/commit")
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "VOUCHER_NEEDS_CONFIRMATION"
    assert [w["code"] for w in error["details"]["warnings"]] == ["INPUT_VAT_ABOVE_RATE"]
    status = (await session.execute(text("SELECT status FROM journal_entries WHERE id = :id"), {"id": draft})).scalar_one()
    assert status == "draft"

  async def test_commits_once_the_warnings_are_confirmed_and_records_it(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    draft = await entry(session, s, number=0, status="draft", entry_date="2026-07-05", description="Dryck till kontoret", lines=TYPED_LINES)
    res = await client.post(f"{URL}/{draft}/commit", json={"acknowledged_warnings": ["INPUT_VAT_ABOVE_RATE"]})
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "posted"
    recorded = (
      await session.execute(
        text("SELECT event_type, aggregate_id::text, payload FROM processing_history WHERE company_id = :c AND aggregate_id = :id"),
        {"c": s.company_id, "id": draft},
      )
    ).one()
    assert recorded[0] == "VoucherWarningsAcknowledged"
    assert recorded[1] == str(draft)
    assert recorded[2]["door"] == "dashboard_draft_commit"
    assert recorded[2]["codes"] == ["INPUT_VAT_ABOVE_RATE"]

  async def test_leaves_a_draft_another_flow_generated_to_its_own_checks(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    draft = await entry(session, s, number=0, status="draft", source_type="system", lines=TYPED_LINES)
    res = await client.post(f"{URL}/{draft}/commit")
    assert res.status_code == 200

  async def test_answers_400_to_a_body_that_is_not_json(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, engine, "commit_entry", returns={})
    res = await client.post(f"{URL}/{uuid4()}/commit", content=b"{nope", headers={"Content-Type": "application/json"})
    assert res.status_code == 400
    assert res.json()["error"]["message"] == "Ogiltig JSON i förfrågan."
    assert calls.args == []


BANK_PAYMENT = (Line("1930", credit_amount="61.25"), Line("2890", debit_amount="61.25"))


class TestCommitMeetsItsBankRow:
  """A committed typed draft meets its open bank row (crm#1958). The matcher is reconciliation's; the
  cases watch what the route hands it, as the TS mocked it."""

  async def test_hands_the_posted_verifikat_its_date_and_its_lines_to_the_bank_matcher(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await ledger(session, user, company, "2890")
    link = replace(monkeypatch, voucher_bank_link, "link_open_bank_rows_to_voucher", returns={"linked": 0, "suggested": 0})
    draft = await entry(session, s, number=0, status="draft", entry_date="2026-09-01", description="Bank till kortskuld", lines=BANK_PAYMENT)
    res = await client.post(f"{URL}/{draft}/commit")
    assert res.status_code == 200
    assert len(link.args) == 1
    _, company_id, user_id, voucher, _ = link.args[0]
    assert (str(company_id), str(user_id)) == (str(s.company_id), str(s.user_id))
    assert voucher["journal_entry_id"] == str(draft)
    assert voucher["entry_date"] == "2026-09-01"
    assert sorted((ln["account_number"], ln["debit_amount"], ln["credit_amount"]) for ln in voucher["lines"]) == [("1930", 0, 61.25), ("2890", 61.25, 0)]

  async def test_leaves_a_draft_another_flow_generated_alone(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """That flow anchors its own bank row."""
    s = await ledger(session, user, company, "2890")
    link = replace(monkeypatch, voucher_bank_link, "link_open_bank_rows_to_voucher", returns={"linked": 0, "suggested": 0})
    draft = await entry(session, s, number=0, status="draft", source_type="system", lines=BANK_PAYMENT)
    res = await client.post(f"{URL}/{draft}/commit")
    assert res.status_code == 200
    assert link.args == []


# ── reverse ──────────────────────────────────────────────────────────────────────────────────────────────────


class TestReverse:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", f"{URL}/{uuid4()}/reverse")
    assert res.status_code == 401

  async def test_returns_reversed_entry_on_success(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    original = await entry(session, s, number=1)
    res = await client.post(f"{URL}/{original}/reverse")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["source_type"] == "storno"
    assert data["reverses_id"] == str(original)
    status = (await session.execute(text("SELECT status FROM journal_entries WHERE id = :id"), {"id": original})).scalar_one()
    assert status == "reversed"

  async def test_returns_400_for_malformed_json_instead_of_silently_reversing_without_the_override(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = replace(monkeypatch, engine, "reverse_entry", returns={})
    res = await client.post(f"{URL}/{uuid4()}/reverse", content=b"{ allow_deep_chain: tru", headers={"Content-Type": "application/json"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert calls.args == []

  async def test_returns_400_for_a_non_boolean_allow_deep_chain(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, engine, "reverse_entry", returns={})
    res = await client.post(f"{URL}/{uuid4()}/reverse", json={"allow_deep_chain": "yes"})
    assert res.status_code == 400
    body = res.json()["error"]
    assert body["code"] == "VALIDATION_ERROR"
    assert body["details"]["issues"][0]["field"] == "allow_deep_chain"
    assert calls.args == []

  async def test_rejects_null_and_unknown_keys_as_the_strict_schema_did(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    """Extra: z.boolean().optional() refuses null, and .strict() refuses a key it does not know."""
    calls = replace(monkeypatch, engine, "reverse_entry", returns={})
    for body in ({"allow_deep_chain": None}, {"allow_deep_chain": True, "reason": "x"}):
      res = await client.post(f"{URL}/{uuid4()}/reverse", json=body)
      assert res.status_code == 400
      assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert calls.args == []

  async def test_forwards_allow_deep_chain_true_from_the_body(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, engine, "reverse_entry", returns={"id": "reversal-1", "source_type": "storno"})
    entry_id = str(uuid4())
    res = await client.post(f"{URL}/{entry_id}/reverse", json={"allow_deep_chain": True})
    assert res.status_code == 200
    assert calls.args[0][1:] == (s.company_id, s.user_id, entry_id, None)
    assert calls.kwargs[0] == {"allow_deep_chain": True}

  async def test_tests_an_empty_body_with_the_js_whitespace_set(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fortknox-only: JS .trim() keeps \\x1c (not JSON: 400) and strips U+FEFF (empty body: reverse)."""
    calls = replace(monkeypatch, engine, "reverse_entry", returns={"id": "reversal-1", "source_type": "storno"})
    res = await client.post(f"{URL}/{uuid4()}/reverse", content=b"\x1c")
    assert res.status_code == 400
    assert calls.args == []
    res = await client.post(f"{URL}/{uuid4()}/reverse", content="\ufeff\ufeff".encode())
    assert res.status_code == 200
    assert calls.kwargs[0] == {"allow_deep_chain": False}

  # Advice, never a refusal: an agent or a bulk flow may mean to reverse an invoice's verifikat on its own, so the storno
  # is posted and the answer names the invoice and its own action.
  async def test_reverses_an_owned_verifikat_and_names_its_owner_in_owned_by(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, engine, "reverse_entry", returns={"id": "reversal-1", "reverses_id": "entry-1", "source_type": "storno"})
    owner = replace(
      monkeypatch, voucher_owner, "voucher_owner_or_null", returns={"kind": "supplier_invoice", "owner_id": "si-1", "action": "credit_supplier_invoice"}
    )
    res = await client.post(f"{URL}/entry-1/reverse")
    assert res.status_code == 200
    body = res.json()
    assert body["data"]["id"] == "reversal-1"
    assert body["owned_by"]["kind"] == "supplier_invoice"
    assert body["owned_by"]["owner_id"] == "si-1"
    assert [a[1:] for a in owner.args] == [(s.company_id, {"id": "entry-1"})]

  async def test_answers_owned_by_null_for_a_verifikat_no_object_owns(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, engine, "reverse_entry", returns={"id": "reversal-1", "reverses_id": "entry-1", "source_type": "storno"})
    replace(monkeypatch, voucher_owner, "voucher_owner_or_null", returns=None)
    res = await client.post(f"{URL}/entry-1/reverse")
    assert res.status_code == 200
    assert res.json()["owned_by"] is None

  async def test_maps_a_typed_concurrent_reversal_error_to_the_canonical_envelope_409(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, engine, "reverse_entry", raises=EntryAlreadyReversedError())
    res = await client.post(f"{URL}/{uuid4()}/reverse")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ENTRY_ALREADY_REVERSED"


# ── retag-log ────────────────────────────────────────────────────────────────────────────────────────────────


class TestRetagLog:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{URL}/{uuid4()}/retag-log")).status_code == 401

  async def test_returns_the_log_rows_newest_first(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1)
    line_id = (await session.execute(text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :id LIMIT 1"), {"id": entry_id})).scalar_one()
    for old, new, reason, at in (("P000", "P001", "Första", "2026-07-01T12:00:00Z"), ("P001", "P002", "Bytt projekt", "2026-07-02T12:00:00Z")):
      await session.execute(
        text("""
          INSERT INTO dimension_retag_log (company_id, journal_entry_id, line_id, old_dimensions, new_dimensions, actor, reason, created_at)
          VALUES (:c, :e, :l, CAST(:o AS jsonb), CAST(:n AS jsonb), :a, :r, CAST(CAST(:at AS text) AS timestamptz))
        """),
        {"c": s.company_id, "e": entry_id, "l": line_id, "o": f'{{"6": "{old}"}}', "n": f'{{"6": "{new}"}}', "a": s.user_id, "r": reason, "at": at},
      )
    res = await client.get(f"{URL}/{entry_id}/retag-log")
    assert res.status_code == 200
    data = res.json()["data"]
    assert [r["reason"] for r in data] == ["Bytt projekt", "Första"]
    assert set(data[0]) == {"id", "line_id", "old_dimensions", "new_dimensions", "actor", "reason", "created_at"}
    assert data[0]["new_dimensions"] == {"6": "P002"}

  async def test_answers_404_for_an_id_that_is_not_a_uuid_before_any_query(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    """/bookkeeping/new opened by hand: Postgres refused the id with a uuid parse error, which the route answered as a
    500."""
    queried: list[str] = []
    real_text = journal_entry_endpoints.text

    def watch(sql: str) -> Any:
      queried.append(sql)
      return real_text(sql)

    monkeypatch.setattr(journal_entry_endpoints, "text", watch)
    res = await client.get(f"{URL}/new/retag-log")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "JOURNAL_ENTRY_NOT_FOUND"
    assert queried == []

  async def test_returns_500_with_a_swedish_message_when_the_query_fails(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    real_text = journal_entry_endpoints.text
    # The query fails: its table stops resolving, as the TS mocked a query error.
    monkeypatch.setattr(journal_entry_endpoints, "text", lambda sql: real_text(sql.replace("dimension_retag_log", "no_such_retag_log")))
    res = await client.get(f"{URL}/{uuid4()}/retag-log")
    assert res.status_code == 500
    assert "historik" in res.json()["error"]


# ── rattelse-flags ───────────────────────────────────────────────────────────────────────────────────────────


class TestRattelseFlags:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{URL}/rattelse-flags?ids=a")).status_code == 401

  async def test_returns_an_empty_list_without_querying_when_no_ids_are_given(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.get(f"{URL}/rattelse-flags?ids=")
    assert res.status_code == 200
    assert res.json() == {"data": []}

  async def test_rejects_more_than_200_ids_with_400(self, client: httpx.AsyncClient, s: Seeded) -> None:
    ids = ",".join(str(uuid4()) for _ in range(201))
    res = await client.get(f"{URL}/rattelse-flags?ids={ids}")
    assert res.status_code == 400

  async def test_returns_the_distinct_entry_ids_that_have_rattelser(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    e1 = await entry(session, s, number=1)
    e2 = await entry(session, s, number=2)
    for _ in range(2):
      await session.execute(
        text("""
          INSERT INTO journal_entry_rattelse_log (company_id, journal_entry_id, rattelse_type, old_description, new_description, actor)
          VALUES (:c, :e, 'metadata', 'Test entry', 'Fel text', :u)
        """),
        {"c": s.company_id, "e": e1, "u": s.user_id},
      )
    res = await client.get(f"{URL}/rattelse-flags?ids={e1},{e2}")
    assert res.status_code == 200
    assert res.json() == {"data": [str(e1)]}

  async def test_returns_500_with_a_swedish_message_when_the_query_fails(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.get(f"{URL}/rattelse-flags?ids=e1,e2")
    assert res.status_code == 500
    assert "rättelse" in res.json()["error"]

  async def test_trims_ids_with_the_js_whitespace_set(self, client: httpx.AsyncClient, s: Seeded) -> None:
    """Fortknox-only: JS .trim() keeps \\x1c, so the id reaches the query and the invalid uuid fails it (500)."""
    res = await client.get(f"{URL}/rattelse-flags", params={"ids": "\x1c"})
    assert res.status_code == 500


# ── GET /{id} ────────────────────────────────────────────────────────────────────────────────────────────────


class TestGetEntry:
  """Extra cases (the route had no TS test of its own): the entry with its lines, and the Swedish 404."""

  async def test_returns_the_entry_with_its_lines(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1)
    res = await client.get(f"{URL}/{entry_id}")
    assert res.status_code == 200
    assert res.json()["data"]["id"] == str(entry_id)
    assert len(res.json()["data"]["lines"]) == 2

  async def test_answers_404_with_the_swedish_message_for_another_company_or_a_malformed_id(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    for entry_id in (str(uuid4()), "entry-1"):
      res = await client.get(f"{URL}/{entry_id}")
      assert res.status_code == 404
      assert res.json() == {"error": "Verifikationen kunde inte hittas."}


# ── POST /journal-entry-lines/{lineId}/retag ─────────────────────────────────────────────────────────────────


class _Refused(Exception):
  def __init__(self, message: str, sqlstate: str) -> None:
    super().__init__(message)
    self.message = message
    self.sqlstate = sqlstate


LINE_URL = "/bookkeeping/journal-entry-lines/{}/retag"


class TestRetagLine:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, dimensions, "retag_line_dimensions", returns={})
    res = await anonymous(app, "POST", LINE_URL.format("line-1"), json={"dimensions": {"6": "P001"}, "reason": "Rätt projekt"})
    assert res.status_code == 401
    assert calls.args == []

  @pytest.mark.parametrize(
    "body",
    [
      pytest.param({"dimensions": {"6": "P001"}}, id="missing reason"),
      pytest.param({"dimensions": {"6": "P001"}, "reason": "ab"}, id="short reason"),
      pytest.param({"dimensions": {"6": "P{1}"}, "reason": "Testar"}, id="SIE-breaking code"),
      pytest.param({"dimensions": {"projekt": "P001"}, "reason": "Testar"}, id="non-numeric dim key"),
    ],
  )
  async def test_rejects_invalid_body_with_400(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]) -> None:
    calls = replace(monkeypatch, dimensions, "retag_line_dimensions", returns={})
    res = await client.post(LINE_URL.format("line-1"), json=body)
    assert res.status_code == 400
    assert calls.args == []

  async def test_passes_rule_violations_through_as_409_with_the_swedish_message(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    refusal = _Refused("Perioden är stängd: använd rättelseverifikat (storno) för att ändra dimensioner.", "P0001")
    replace(monkeypatch, dimensions, "retag_line_dimensions", raises=refusal)
    res = await client.post(LINE_URL.format("line-1"), json={"dimensions": {"6": "P001"}, "reason": "Rätt projekt"})
    assert res.status_code == 409
    assert "stängd" in res.json()["error"]

  async def test_classifies_a_database_error_by_its_sqlstate(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fortknox-only: a P0001/42501 raised by SQL arrives as a DBAPIError whose .code is SQLAlchemy's doc code."""
    from sqlalchemy.exc import DBAPIError

    class _Orig(Exception):
      def __init__(self, sqlstate: str) -> None:
        super().__init__("refused")
        self.sqlstate = sqlstate

    for sqlstate, status in (("P0001", 409), ("42501", 403), ("57P01", 500)):
      replace(monkeypatch, dimensions, "retag_line_dimensions", raises=DBAPIError("SELECT 1", None, _Orig(sqlstate)))
      res = await client.post(LINE_URL.format("line-1"), json={"dimensions": {"6": "P001"}, "reason": "Rätt projekt"})
      assert res.status_code == status, sqlstate

  async def test_returns_500_on_unexpected_rpc_failure(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, dimensions, "retag_line_dimensions", raises=_Refused("connection refused", "57P01"))
    res = await client.post(LINE_URL.format("line-1"), json={"dimensions": {"6": "P001"}, "reason": "Rätt projekt"})
    assert res.status_code == 500

  async def test_retags_via_the_rpc_with_the_caller_as_explicit_actor(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(
      monkeypatch, dimensions, "retag_line_dimensions", returns={"changed": True, "log_id": "log-1", "old_dimensions": {}, "new_dimensions": {"6": "P001"}}
    )
    res = await client.post(LINE_URL.format("line-1"), json={"dimensions": {"6": "P001"}, "reason": "Rätt projekt"})
    assert res.status_code == 200
    assert res.json()["data"]["changed"] is True
    assert calls.args[0][1:] == (s.company_id, "line-1", {"6": "P001"}, "Rätt projekt", s.user_id)

  async def test_accepts_an_empty_bag(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, dimensions, "retag_line_dimensions", returns={"changed": True, "log_id": "log-2"})
    res = await client.post(LINE_URL.format("line-1"), json={"dimensions": {}, "reason": "Feltaggad rad"})
    assert res.status_code == 200
    assert calls.args[0][3] == {}


# ── voucher-gaps ─────────────────────────────────────────────────────────────────────────────────────────────

GAPS = "/bookkeeping/voucher-gaps"


async def sequence(session: AsyncSession, s: Seeded, series: str = "A", last_number: int = 7) -> None:
  await session.execute(
    text("""
      INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number)
      VALUES (:c, :u, :fp, :s, :n)
      ON CONFLICT (company_id, fiscal_period_id, voucher_series) DO UPDATE SET last_number = EXCLUDED.last_number
    """),
    {"c": s.company_id, "u": s.user_id, "fp": s.fiscal_period_id, "s": series, "n": last_number},
  )


def failing_read(monkeypatch: pytest.MonkeyPatch, marker: str) -> None:
  """The voucher_gaps read whose SQL holds `marker` fails in the database, as the TS queued an error result for it."""

  def fake(sql: str) -> Any:
    return text("SELECT 1 / 0") if marker in sql else text(sql)

  monkeypatch.setattr(voucher_gaps, "text", fake)


async def cancelled_entry(session: AsyncSession, s: Seeded, number: int, description: str) -> UUID:
  """A numbered verifikat later made cancelled (cancel_orphaned_entry's end state), written past the triggers."""
  entry_id = await entry(session, s, number=number, entry_date="2026-05-12", description=description)
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id"), {"id": entry_id})
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  return entry_id


class TestVoucherGapsList:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{GAPS}?fiscal_period_id={uuid4()}")).status_code == 401

  async def test_returns_400_when_fiscal_period_id_is_missing(self, client: httpx.AsyncClient, s: Seeded) -> None:
    assert (await client.get(GAPS)).status_code == 400

  async def test_checks_series_a_when_the_year_has_no_voucher_sequence(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    # A year with vouchers but no voucher_sequences row was reported as having no gaps without being checked.
    detect = replace(monkeypatch, journal_rpc, "detect_voucher_gaps", returns=[{"gap_start": 2, "gap_end": 2}])
    res = await client.get(f"{GAPS}?fiscal_period_id={s.fiscal_period_id}")
    assert res.status_code == 200
    assert detect.args[0][3] == "A"
    assert res.json()["data"]["totalGaps"] == 1
    assert res.json()["data"]["unexplainedGaps"] == 1

  async def test_returns_500_when_the_explanations_cannot_be_read_instead_of_calling_every_gap_unexplained(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await sequence(session, s)
    replace(monkeypatch, journal_rpc, "detect_voucher_gaps", returns=[{"gap_start": 5, "gap_end": 7}])
    failing_read(monkeypatch, "FROM voucher_gap_explanations")
    res = await client.get(f"{GAPS}?fiscal_period_id={s.fiscal_period_id}")
    assert res.status_code == 500

  async def test_returns_500_when_gap_detection_fails(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await sequence(session, s)
    replace(monkeypatch, journal_rpc, "detect_voucher_gaps", raises=journal_rpc.RpcError("statement timeout", "57014"))
    res = await client.get(f"{GAPS}?fiscal_period_id={s.fiscal_period_id}")
    assert res.status_code == 500

  async def test_returns_gaps_with_explanations(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await sequence(session, s)
    replace(monkeypatch, journal_rpc, "detect_voucher_gaps", returns=[{"gap_start": 3, "gap_end": 3}])
    await session.execute(
      text("""
        INSERT INTO voucher_gap_explanations (company_id, user_id, fiscal_period_id, voucher_series, gap_start, gap_end, explanation)
        VALUES (:c, :u, :fp, 'A', 3, 3, 'Transient error')
      """),
      {"c": s.company_id, "u": s.user_id, "fp": s.fiscal_period_id},
    )
    res = await client.get(f"{GAPS}?fiscal_period_id={s.fiscal_period_id}")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["totalGaps"] == 1
    assert data["unexplainedGaps"] == 0
    assert data["gaps"][0]["explanation"]["explanation"] == "Transient error"

  async def test_returns_unexplained_gaps(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    # The real gap detection: A1, A2 and A6 posted leave 3-5 unaccounted for.
    for number in (1, 2, 6):
      await entry(session, s, number=number)
    await sequence(session, s, last_number=6)
    res = await client.get(f"{GAPS}?fiscal_period_id={s.fiscal_period_id}")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["totalGaps"] == 1
    assert data["unexplainedGaps"] == 1
    assert data["gaps"] == [{"series": "A", "gap_start": 3, "gap_end": 5, "explanation": None}]
    assert data["cancelled"] == []

  async def test_returns_the_numbers_held_by_a_cancelled_verifikat_apart_from_the_gaps(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    # A cancelled numbered verifikat is no gap (the detection counts its number as used) and the journal list hides it.
    await entry(session, s, number=97)
    cancelled = await cancelled_entry(session, s, 98, "Betalning")
    await entry(session, s, number=0, status="draft")
    for number in range(1, 97):
      await entry(session, s, number=number)
    await sequence(session, s, last_number=98)
    res = await client.get(f"{GAPS}?fiscal_period_id={s.fiscal_period_id}")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["totalGaps"] == 0
    assert data["cancelled"] == [
      {"id": str(cancelled), "series": "A", "voucher_number": 98, "entry_date": "2026-05-12", "description": "Betalning", "explanation": None}
    ]

  async def test_returns_500_when_the_cancelled_verifikat_cannot_be_read(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await sequence(session, s)
    replace(monkeypatch, journal_rpc, "detect_voucher_gaps", returns=[])
    failing_read(monkeypatch, "status = 'cancelled'")
    res = await client.get(f"{GAPS}?fiscal_period_id={s.fiscal_period_id}")
    assert res.status_code == 500


@pytest_asyncio.fixture
async def admin_s(session: AsyncSession, user: User) -> Seeded:
  """The user's active company in a team where they are an owner (the explanations' write policy)."""
  team = await new_team(session, user, role="owner")
  company = await make_company(session, user, team_id=team)
  return await ledger(session, user, company)


GAP_BODY = {"gap_start": 5, "gap_end": 7, "explanation": "Failed commit during bank sync"}


async def explanations(session: AsyncSession, s: Seeded) -> list[Any]:
  return list((await session.execute(text("SELECT explanation FROM voucher_gap_explanations WHERE company_id = :c"), {"c": s.company_id})).all())


class TestVoucherGapsExplain:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", GAPS, json={"fiscal_period_id": str(uuid4()), **GAP_BODY})
    assert res.status_code == 401

  async def test_returns_400_when_explanation_is_empty(self, client: httpx.AsyncClient, admin_s: Seeded) -> None:
    res = await client.post(GAPS, json={"fiscal_period_id": str(admin_s.fiscal_period_id), **GAP_BODY, "explanation": ""})
    assert res.status_code == 400

  async def test_saves_gap_explanation_successfully(self, client: httpx.AsyncClient, admin_s: Seeded) -> None:
    res = await client.post(GAPS, json={"fiscal_period_id": str(admin_s.fiscal_period_id), **GAP_BODY})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["explanation"] == "Failed commit during bank sync"
    assert (data["fiscal_period_id"], data["voucher_series"], data["gap_start"], data["gap_end"]) == (str(admin_s.fiscal_period_id), "A", 5, 7)

  async def test_returns_403_when_user_lacks_permission(self, client: httpx.AsyncClient, s: Seeded) -> None:
    # A company member who is not an owner/admin of the company's team (here: the company has no team).
    res = await client.post(GAPS, json={"fiscal_period_id": str(s.fiscal_period_id), **GAP_BODY})
    assert res.status_code == 403
    assert "owners and admins" in res.json()["error"]

  async def test_returns_409_for_a_gap_that_already_has_an_explanation_and_never_upserts(
    self, client: httpx.AsyncClient, admin_s: Seeded, session: AsyncSession
  ) -> None:
    # Förklara is write-once (DECISIONS 2026-10-01): the route used to upsert, overwriting a saved explanation.
    first = await client.post(GAPS, json={"fiscal_period_id": str(admin_s.fiscal_period_id), **GAP_BODY})
    assert first.status_code == 200
    res = await client.post(GAPS, json={"fiscal_period_id": str(admin_s.fiscal_period_id), **GAP_BODY, "explanation": "A second explanation"})
    assert res.status_code == 409
    assert res.json()["code"] == "VOUCHER_GAP_ALREADY_EXPLAINED"
    assert await explanations(session, admin_s) == [("Failed commit during bank sync",)]

  async def test_returns_400_for_a_series_outside_a_z_or_a_reversed_range_before_any_write(
    self, client: httpx.AsyncClient, admin_s: Seeded, session: AsyncSession
  ) -> None:
    for patch in ({"voucher_series": "a1"}, {"gap_start": 9, "gap_end": 7}):
      res = await client.post(GAPS, json={"fiscal_period_id": str(admin_s.fiscal_period_id), "voucher_series": "A", **GAP_BODY, **patch})
      assert res.status_code == 400, patch
    assert await explanations(session, admin_s) == []

  async def test_returns_404_for_a_year_that_is_not_the_company_s(self, client: httpx.AsyncClient, admin_s: Seeded, session: AsyncSession) -> None:
    """Extra: the year's ownership, checked before the write (the foreign key alone accepted another company's year)."""
    other = await seed_company(session)
    res = await client.post(GAPS, json={"fiscal_period_id": str(other.fiscal_period_id), **GAP_BODY})
    assert res.status_code == 404
    assert res.json()["code"] == "NOT_FOUND"


# ── voucher-sequences/next ───────────────────────────────────────────────────────────────────────────────────

NEXT = "/bookkeeping/voucher-sequences/next"


async def settings(session: AsyncSession, s: Seeded, default: str = "A", per_source: dict[str, str] | None = None) -> None:
  import json

  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, default_voucher_series, default_voucher_series_per_source_type)
      VALUES (:c, :u, :d, CAST(:m AS jsonb))
      ON CONFLICT (company_id) DO UPDATE
        SET default_voucher_series = EXCLUDED.default_voucher_series,
            default_voucher_series_per_source_type = EXCLUDED.default_voucher_series_per_source_type
    """),
    {"c": s.company_id, "u": s.user_id, "d": default, "m": json.dumps(per_source or {})},
  )


async def cash_account(session: AsyncSession, s: Seeded, series: str | None) -> UUID:
  account_id = await insert_cash_account(session, s.company_id, "1930")
  await session.execute(text("UPDATE cash_accounts SET voucher_series = :s WHERE id = :id"), {"s": series, "id": account_id})
  return account_id


class TestVoucherSequenceList:
  """Fortknox-only: the voucher_sequences read VoucherSeriesManager made in the browser, as a route."""

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/bookkeeping/voucher-sequences")).status_code == 401

  async def test_lists_the_active_companys_sequences_ordered_by_series(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    await sequence(session, s, "B", last_number=2)
    await sequence(session, s, "A", last_number=9)
    other = await seed_company(session)
    await sequence(session, other, "C", last_number=1)
    res = await client.get("/bookkeeping/voucher-sequences")
    assert res.status_code == 200
    fp = str(s.fiscal_period_id)
    assert res.json() == {
      "data": [
        {"voucher_series": "A", "last_number": 9, "fiscal_period_id": fp},
        {"voucher_series": "B", "last_number": 2, "fiscal_period_id": fp},
      ]
    }

  async def test_answers_a_failed_read_with_an_error_not_an_empty_list(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    # The series filter offers A-Z only when this read fails (series-filter-letters.ts); an empty list would hide the failure.
    real_text = journal_entry_endpoints.text
    monkeypatch.setattr(journal_entry_endpoints, "text", lambda sql: real_text(sql.replace("SELECT voucher_series", "SELECT 1 / 0")))
    res = await client.get("/bookkeeping/voucher-sequences")
    assert res.status_code == 500
    assert "data" not in res.json()
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"


class TestVoucherSequenceNext:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", NEXT)).status_code == 401

  async def test_returns_last_number_plus_1_when_sequence_exists(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    await sequence(session, s, last_number=41)
    res = await client.get(f"{NEXT}?date=2026-03-01")
    assert res.status_code == 200
    assert res.json() == {"data": {"next": 42, "series": "A", "fiscal_period_id": str(s.fiscal_period_id)}}

  async def test_returns_1_when_no_sequence_row_exists_yet(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.get(f"{NEXT}?date=2026-03-01")
    assert res.json()["data"]["next"] == 1

  async def test_returns_next_null_when_no_fiscal_period_covers_the_date(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    # The series still resolves from company_settings when no period covers the date.
    await settings(session, s, default="V")
    res = await client.get(f"{NEXT}?date=2019-03-01")
    assert res.status_code == 200
    assert res.json() == {"data": {"next": None, "series": "V", "fiscal_period_id": None}}

  async def test_honors_a_non_default_voucher_series_from_company_settings(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    await settings(session, s, default="V")
    await sequence(session, s, "V", last_number=9)
    res = await client.get(f"{NEXT}?date=2026-03-01")
    assert res.json()["data"] == {"next": 10, "series": "V", "fiscal_period_id": str(s.fiscal_period_id)}

  async def test_resolves_the_series_per_source_type_matching_the_booking_engine(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    await settings(session, s, per_source={"invoice_cash_payment": "V"})
    await sequence(session, s, "V", last_number=4)
    res = await client.get(f"{NEXT}?date=2026-03-01&source_type=invoice_cash_payment")
    assert res.json()["data"]["series"] == "V"
    assert res.json()["data"]["next"] == 5

  async def test_prefers_the_cash_accounts_own_series_over_the_per_source_type_map(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    await settings(session, s, per_source={"bank_transaction": "B"})
    account = await cash_account(session, s, "K")
    await sequence(session, s, "K", last_number=2)
    res = await client.get(f"{NEXT}?date=2026-03-01&source_type=bank_transaction&cash_account_id={account}")
    assert res.json()["data"]["series"] == "K"
    assert res.json()["data"]["next"] == 3

  async def test_falls_through_to_the_per_source_type_map_when_the_cash_account_has_no_override(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    await settings(session, s, per_source={"bank_transaction": "B"})
    account = await cash_account(session, s, None)
    res = await client.get(f"{NEXT}?date=2026-03-01&source_type=bank_transaction&cash_account_id={account}")
    assert res.json()["data"]["series"] == "B"

  async def test_ignores_the_cash_account_override_for_source_types_other_than_bank_transaction(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    await settings(session, s, per_source={"manual": "V"})
    account = await cash_account(session, s, "K")
    res = await client.get(f"{NEXT}?date=2026-03-01&source_type=manual&cash_account_id={account}")
    assert res.json()["data"]["series"] == "V"

  async def test_rejects_a_malformed_cash_account_id_with_400(self, client: httpx.AsyncClient, s: Seeded) -> None:
    assert (await client.get(f"{NEXT}?source_type=bank_transaction&cash_account_id=nope")).status_code == 400

  async def test_falls_back_to_a_when_the_source_type_has_no_per_source_type_mapping(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    await settings(session, s, default="V", per_source={"invoice_paid": "B"})
    res = await client.get(f"{NEXT}?date=2026-03-01&source_type=invoice_cash_payment")
    # Engine-matching fallback of 'A': the global default is intentionally not used here.
    assert res.json()["data"]["series"] == "A"

  async def test_rejects_an_unknown_source_type_with_400(self, client: httpx.AsyncClient, s: Seeded) -> None:
    assert (await client.get(f"{NEXT}?source_type=not_a_source_type")).status_code == 400

  async def test_rejects_a_malformed_date_with_400(self, client: httpx.AsyncClient, s: Seeded) -> None:
    assert (await client.get(f"{NEXT}?date=2026-13-99x")).status_code == 400

  async def test_rejects_a_malformed_series_with_400(self, client: httpx.AsyncClient, s: Seeded) -> None:
    assert (await client.get(f"{NEXT}?series=AB")).status_code == 400
