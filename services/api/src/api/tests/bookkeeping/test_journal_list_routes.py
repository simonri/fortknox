"""Ports of the verifikat list/create and "Inget underlag krävs" route tests (bookkeeping.api.02):

- journal-entries/__tests__/route.test.ts (33: GET 20, missing_underlag 9, POST 3, source_type allowlist 3)
- journal-entries/[id]/no-document-required/__tests__/route.test.ts (8)
- no-doc-required/batch/__tests__/route.test.ts (6)
- no-doc-required/bulk-missing/__tests__/route.test.ts (11)

Accounted's tests asserted the PostgREST calls the route built (order/or/ilike filters, rpc vs from). Here every
case runs against real rows and asserts what those calls selected: the order, the filtered set, the count, and
whether the period query (the include_related RPC's port) served the page. The TS "driver error" cases fail a
lookup by replacing it, as the TS queued an error result.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import engine, journal_list_endpoints, missing_underlag
from api.bookkeeping.service import list_fiscal_period_entries_with_related
from api.invoices import service as invoicing
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous, insert_period
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.journal_fixtures import Calls, entry, ledger, replace
from api.tests.fixtures.pg import Line, Seeded, insert_document
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.conftest import fake_while_stubbed, make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/journal-entries"
COST = (Line("6110", debit_amount=100), Line("1930", credit_amount=100))


def escape_like_pattern(value: str) -> str:
  """duplicate-payment-guard.ts escapeLikePattern, line for line (invoicing owns it)."""
  units = value.encode("utf-16-le", "surrogatepass")
  truncated = units[:400].decode("utf-16-le", "surrogatepass") if len(units) > 400 else value
  return truncated.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)
  fake_while_stubbed(monkeypatch, invoicing, "escape_like_pattern", escape_like_pattern, "x")


@pytest_asyncio.fixture
async def s(session: AsyncSession, user: User, company: UUID) -> Seeded:
  return await ledger(session, user, company)


def spy_rpc(monkeypatch: pytest.MonkeyPatch) -> Calls:
  """Records the period query's calls and runs the real one."""
  calls = Calls()

  async def spy(*args: Any, **kwargs: Any) -> Any:
    calls.args.append(args)
    calls.kwargs.append(kwargs)
    return await list_fiscal_period_entries_with_related(*args, **kwargs)

  monkeypatch.setattr(journal_list_endpoints, "list_fiscal_period_entries_with_related", spy)
  return calls


def ids(res: httpx.Response) -> list[str]:
  return [e["id"] for e in res.json()["data"]]


async def numbered(session: AsyncSession, s: Seeded, specs: list[tuple[int, str, str, int]]) -> dict[int, UUID]:
  """Posted entries (number, date, description, amount), by number."""
  out = {}
  for number, day, description, amount in specs:
    out[number] = await entry(session, s, number=number, entry_date=day, description=description, amount=amount)
  return out


# ── GET ──────────────────────────────────────────────────────────────────────────────────────────────────────


class TestList:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "GET", URL)
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_entries_list(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    e = await numbered(session, s, [(1, "2026-02-01", "Hyra", 100), (2, "2026-03-01", "El", 200)])
    res = await client.get(URL)
    assert res.status_code == 200
    assert ids(res) == [str(e[1]), str(e[2])]
    assert res.json()["count"] == 2
    assert len(res.json()["data"][0]["lines"]) == 2

  async def test_passes_filters_to_query(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = spy_rpc(monkeypatch)
    e = await numbered(session, s, [(n, f"2026-0{n}-01", f"V{n}", 100) for n in range(1, 8)])
    draft = await entry(session, s, number=0, status="draft", entry_date="2026-04-15")
    res = await client.get(
      URL,
      params={
        "period_id": str(s.fiscal_period_id),
        "status": "posted",
        "date_from": "2026-02-01",
        "date_to": "2026-06-30",
        "limit": "2",
        "offset": "1",
        "include_related": "false",
      },
    )
    assert res.status_code == 200
    # Posted, Feb..Jun = A2..A6 (5 rows), page 2 of size 2 from offset 1.
    assert ids(res) == [str(e[3]), str(e[4])]
    assert res.json()["count"] == 5
    assert str(draft) not in ids(res)
    assert rpc.args == []

  async def test_uses_rpc_with_include_related_when_period_id_is_set(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy_rpc(monkeypatch)
    e = await numbered(session, s, [(1, "2026-02-01", "Hyra", 100), (2, "2026-03-01", "El", 200)])
    res = await client.get(URL, params={"period_id": str(s.fiscal_period_id)})
    assert res.status_code == 200
    assert rpc.args[0][1:] == (s.company_id, str(s.fiscal_period_id))
    assert rpc.kwargs[0]["include_related"] is True
    # Date desc by default; every row says whether it is a follow-up from another period.
    assert ids(res) == [str(e[2]), str(e[1])]
    assert [d["out_of_period"] for d in res.json()["data"]] == [False, False]
    assert res.json()["count"] == 2

  async def test_forwards_explicit_status_cancelled_to_the_rpc(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = spy_rpc(monkeypatch)
    res = await client.get(URL, params={"period_id": str(s.fiscal_period_id), "status": "cancelled"})
    assert res.status_code == 200
    assert rpc.kwargs[0]["status"] == "cancelled"

  async def test_uses_the_direct_query_path_when_a_search_term_is_set(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy_rpc(monkeypatch)
    e = await numbered(session, s, [(1, "2026-02-01", "Luftfyllning däck", 100), (2, "2026-03-01", "El", 200)])
    res = await client.get(URL, params={"period_id": str(s.fiscal_period_id), "search": "luftfyllning"})
    assert res.status_code == 200
    assert ids(res) == [str(e[1])]
    assert rpc.args == []

  async def test_keeps_a_pure_storno_visible_under_collapse_corrections_and_folds_only_corrected_groups(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    corrected = await entry(session, s, number=1)
    corrected_storno = await engine.reverse_entry(session, s.company_id, s.user_id, str(corrected))
    correction = await entry(session, s, number=3, source_type="correction", correction_of_id=corrected)
    duplicate = await entry(session, s, number=4)
    pure_storno = await engine.reverse_entry(session, s.company_id, s.user_id, str(duplicate))
    res = await client.get(URL, params={"period_id": str(s.fiscal_period_id), "include_related": "false", "collapse_corrections": "true"})
    assert res.status_code == 200
    got = set(ids(res))
    assert got == {str(correction), str(duplicate), pure_storno["id"]}
    assert str(corrected) not in got and corrected_storno["id"] not in got
    assert res.json()["count"] == 3

  async def test_applies_no_collapse_filter_when_the_company_has_no_posted_correction(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    duplicate = await entry(session, s, number=1)
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, str(duplicate))
    res = await client.get(URL, params={"period_id": str(s.fiscal_period_id), "include_related": "false", "collapse_corrections": "true"})
    assert set(ids(res)) == {str(duplicate), storno["id"]}

  async def test_matches_a_voucher_label_like_a209_on_series_number_as_well_as_description(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    labelled = await entry(session, s, number=209, description="Kontorsmaterial")
    mentions = await entry(session, s, number=210, description="Rättar A209")
    await entry(session, s, number=211, description="Annat")
    res = await client.get(URL, params={"period_id": str(s.fiscal_period_id), "search": "A209"})
    assert set(ids(res)) == {str(labelled), str(mentions)}

  async def test_ignores_a_series_filter_with_a_trailing_newline(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    """Extra: /^[A-Z]$/.test('A\\n') is false in JS, so the filter is dropped and every series is listed (Python's `$`
    would also match before the newline)."""
    a = await entry(session, s, number=1, series="A")
    b = await entry(session, s, number=1, series="B")
    res = await client.get(URL, params={"period_id": str(s.fiscal_period_id), "series": "A\n"})
    assert res.status_code == 200
    assert set(ids(res)) == {str(a), str(b)}

  async def test_accepts_a_209_and_a_dash_209_as_voucher_labels(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    labelled = await entry(session, s, number=209, description="Kontorsmaterial")
    for needle in ("a 209", "A-209"):
      res = await client.get(URL, params={"period_id": str(s.fiscal_period_id), "search": needle})
      assert ids(res) == [str(labelled)], needle

  async def test_keeps_the_plain_description_ilike_for_non_label_needles(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    literal = await entry(session, s, number=1, description="Hyra, kvartal 1 (50%)")
    await entry(session, s, number=2, description="Hyra, kvartal 1 (500)")
    res = await client.get(URL, params={"period_id": str(s.fiscal_period_id), "search": "hyra, kvartal 1 (50%)"})
    # % is escaped: it matches literally, never as a wildcard.
    assert ids(res) == [str(literal)]

  async def test_orders_by_the_total_amount_on_amount_sort_bypassing_the_rpc(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy_rpc(monkeypatch)
    e = await numbered(session, s, [(1, "2026-02-01", "a", 300), (2, "2026-02-02", "b", 900), (3, "2026-02-03", "c", 100)])
    res = await client.get(URL, params={"period_id": str(s.fiscal_period_id), "sort_by": "total_desc"})
    assert res.status_code == 200
    assert ids(res) == [str(e[2]), str(e[1]), str(e[3])]
    assert rpc.args == []

  async def test_orders_by_description_on_description_sort_bypassing_the_rpc(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy_rpc(monkeypatch)
    e = await numbered(session, s, [(1, "2026-02-01", "Moms", 100), (2, "2026-02-02", "Arvode", 100), (3, "2026-02-03", "Hyra", 100)])
    res = await client.get(URL, params={"period_id": str(s.fiscal_period_id), "sort_by": "description_asc"})
    assert ids(res) == [str(e[2]), str(e[3]), str(e[1])]
    assert rpc.args == []

  async def test_chains_stacked_sort_keys_in_priority_order(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    # total desc, then description asc, then the voucher tiebreak (asc, the last key's direction).
    e = await numbered(session, s, [(1, "2026-02-01", "B", 500), (2, "2026-02-02", "A", 500), (3, "2026-02-03", "A", 500), (4, "2026-02-04", "Z", 900)])
    res = await client.get(URL, params={"period_id": str(s.fiscal_period_id), "sort_by": "total_desc,description_asc"})
    assert ids(res) == [str(e[4]), str(e[2]), str(e[3]), str(e[1])]

  async def test_dedupes_repeated_sort_columns_and_caps_the_stack_at_three_keys(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    # date desc (the first date token wins), voucher desc, total asc; description never makes it in.
    e = await numbered(session, s, [(1, "2026-02-01", "Z", 100), (2, "2026-02-01", "A", 100), (3, "2026-03-01", "M", 100)])
    res = await client.get(URL, params={"include_related": "false", "sort_by": "date_desc,date_asc,nonsense,voucher_desc,total_asc,description_asc"})
    assert ids(res) == [str(e[3]), str(e[2]), str(e[1])]

  async def test_appends_the_id_tiebreak_on_the_all_years_scope(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    # A1 exists once per fiscal year: equal (date, series, number) rows fall back to the id order (desc here).
    s26 = await ledger(session, user, company)
    s27 = Seeded(user.id, company, await insert_period(session, company, user.id, "2027-01-01", "2027-12-31", name="2027"))
    a = await entry(session, s26, number=1, entry_date="2026-12-31")
    b = await entry(session, s27, number=1, entry_date="2027-01-01")
    res = await client.get(URL, params={"include_related": "false", "sort_by": "date_desc"})
    assert ids(res) == [str(b), str(a)]
    same_key = await client.get(URL, params={"include_related": "false", "sort_by": "voucher_desc"})
    assert ids(same_key) == sorted([str(a), str(b)], reverse=True)

  async def test_still_serves_a_single_date_sort_key_through_the_rpc(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = spy_rpc(monkeypatch)
    res = await client.get(URL, params={"period_id": str(s.fiscal_period_id), "sort_by": "date_asc"})
    assert res.status_code == 200
    assert rpc.kwargs[0]["sort_date"] == "asc"

  async def test_accepts_a_large_limit_and_a_negative_offset_without_erroring(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    e = await numbered(session, s, [(1, "2026-02-01", "a", 100), (2, "2026-02-02", "b", 100)])
    res = await client.get(URL, params={"limit": "999999", "offset": "-5", "include_related": "false"})
    assert res.status_code == 200
    assert ids(res) == [str(e[1]), str(e[2])]


# ── GET ?missing_underlag=true ───────────────────────────────────────────────────────────────────────────────


async def supplier_invoice(
  session: AsyncSession, s: Seeded, *, document_id: UUID | None, registration: UUID | None = None, payment: UUID | None = None
) -> UUID:
  """A supplier invoice row with the links the predicate reads (its supplier is not part of it: FKs off)."""
  si = uuid4()
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(
    text("""
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
                                     document_id, registration_journal_entry_id, payment_journal_entry_id)
      VALUES (:id, :u, :c, :sup, (SELECT coalesce(max(arrival_number), 0) + 1 FROM supplier_invoices WHERE company_id = :c), 'F-1',
              DATE '2026-06-01', DATE '2026-07-01', :doc, :reg, :pay)
    """),
    {"id": si, "u": s.user_id, "c": s.company_id, "sup": uuid4(), "doc": document_id, "reg": registration, "pay": payment},
  )
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  return si


async def invoice(session: AsyncSession, s: Seeded, *, journal_entry_id: UUID | None = None, status: str = "sent", number: str = "1001") -> UUID:
  invoice_id = uuid4()
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, invoice_number, invoice_date, due_date, status, journal_entry_id)
      VALUES (:id, :u, :c, :n, DATE '2026-06-01', DATE '2026-07-01', :st, :je)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "n": number, "st": status, "je": journal_entry_id},
  )
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  return invoice_id


async def invoice_payment(session: AsyncSession, s: Seeded, invoice_id: UUID, journal_entry_id: UUID) -> None:
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(
    text("""
      INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id)
      VALUES (:u, :c, :i, DATE '2026-06-10', 100, :je)
    """),
    {"u": s.user_id, "c": s.company_id, "i": invoice_id, "je": journal_entry_id},
  )
  await session.execute(text("SET LOCAL session_replication_role = origin"))


async def exempt(session: AsyncSession, s: Seeded, entry_id: UUID) -> None:
  await session.execute(
    text("INSERT INTO journal_entry_no_doc_required (journal_entry_id, company_id, user_id) VALUES (:e, :c, :u)"),
    {"e": entry_id, "c": s.company_id, "u": s.user_id},
  )


async def three(session: AsyncSession, s: Seeded, order: tuple[int, ...] = (1, 2, 3)) -> dict[int, UUID]:
  return {n: await entry(session, s, number=n, lines=COST, description="test") for n in order}


MISSING = {"missing_underlag": "true", "exclude_draft": "true"}


class TestMissingUnderlag:
  async def test_returns_only_entries_without_documents_exemption_aware_with_the_full_set_count(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    e = await three(session, s)
    await insert_document(session, s, e[1])
    await exempt(session, s, e[3])
    res = await client.get(URL, params=MISSING)
    assert res.status_code == 200
    assert ids(res) == [str(e[2])]
    assert res.json()["count"] == 1
    assert len(res.json()["data"][0]["lines"]) == 2

  async def test_takes_this_path_instead_of_the_rpc_when_a_period_is_selected(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy_rpc(monkeypatch)
    res = await client.get(URL, params={**MISSING, "period_id": str(s.fiscal_period_id)})
    assert res.status_code == 200
    assert res.json() == {"data": [], "count": 0}
    assert rpc.args == []

  async def test_paginates_over_the_missing_set_with_count_spanning_all_pages(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    e = await three(session, s, order=(3, 1, 2))
    res = await client.get(URL, params={**MISSING, "limit": "1", "offset": "1"})
    # Page 2 of size 1 under voucher-asc = A2.
    assert ids(res) == [str(e[2])]
    assert res.json()["count"] == 3

  async def test_treats_an_anchored_supplier_invoice_reference_as_underlag(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    e = await three(session, s)
    anchored = await insert_document(session, s, e[1])
    await session.execute(text("UPDATE document_attachments SET is_current_version = false WHERE id = :id"), {"id": anchored})
    await supplier_invoice(session, s, document_id=anchored, registration=e[1])
    # An unanchored document is no underlag: e[3]'s reference does not count.
    floating = await insert_document(session, s, None)
    await supplier_invoice(session, s, document_id=floating, registration=e[3])
    res = await client.get(URL, params=MISSING)
    assert ids(res) == [str(e[2]), str(e[3])]
    assert res.json()["count"] == 2

  @behind_pin("files", "src/lib/core/bookkeeping/journal-entry-references.ts", "invoices_draft_has_no_verifikat refuses a draft with a verifikat")
  async def test_treats_a_customer_invoice_pointing_at_the_entry_as_underlag(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    e = await three(session, s)
    await invoice_payment(session, s, await invoice(session, s), e[1])
    # A draft invoice is no document: e[3] stays missing.
    await invoice(session, s, journal_entry_id=e[3], status="draft", number="1002")
    res = await client.get(URL, params=MISSING)
    assert ids(res) == [str(e[2]), str(e[3])]

  async def test_matches_a_voucher_label_search_against_series_number(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    labelled = await entry(session, s, number=209, lines=COST, description="Kontorsmaterial")
    await entry(session, s, number=210, lines=COST, description="Annat")
    res = await client.get(URL, params={**MISSING, "search": "A209"})
    assert ids(res) == [str(labelled)]
    assert res.json()["count"] == 1

  async def test_logs_the_driver_error_and_answers_with_the_swedish_text_when_a_lookup_fails(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await three(session, s)
    driver_error = DBAPIError("SELECT", {}, Exception("Request-URI Too Large"))
    replace(monkeypatch, missing_underlag, "list_verifikat_missing_underlag", raises=driver_error)
    with capture_logs() as logs:
      res = await client.get(URL, params=MISSING)
    assert res.status_code == 500
    assert res.json() == {"error": "Verifikationerna kunde inte hämtas. Försök igen."}
    # The operator gets the driver error, not only the user text (#2395).
    failed = [entry for entry in logs if entry["event"] == "failed to resolve missing-underlag entries"]
    assert len(failed) == 1
    assert "Request-URI Too Large" in failed[0]["cause"]

  async def test_is_ignored_for_the_drafts_view(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, missing_underlag, "list_missing_underlag_page", returns=None)
    draft = await entry(session, s, number=0, status="draft")
    res = await client.get(URL, params={"missing_underlag": "true", "status": "draft"})
    assert res.status_code == 200
    assert ids(res) == [str(draft)]
    assert calls.args == []


# ── POST ─────────────────────────────────────────────────────────────────────────────────────────────────────


def body(s: Seeded, **overrides: Any) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-06-15",
    "description": "Test entry",
    "source_type": "manual",
    "lines": [
      {"account_number": "1930", "debit_amount": 1000, "credit_amount": 0},
      {"account_number": "3001", "debit_amount": 0, "credit_amount": 1000},
    ],
    **overrides,
  }


class TestCreate:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", URL, json={})
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_creates_journal_entry_and_returns_it(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.post(URL, json=body(s))
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["status"], data["voucher_series"], data["voucher_number"], data["description"]) == ("posted", "A", 1, "Test entry")
    assert sorted(line["account_number"] for line in data["lines"]) == ["1930", "3001"]
    draft = await client.post(f"{URL}?as_draft=true", json=body(s, description="Utkast"))
    assert draft.json()["data"]["status"] == "draft"

  async def test_returns_400_when_engine_throws(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, engine, "create_journal_entry", raises=Exception("Unbalanced entry"))
    res = await client.post(URL, json=body(s))
    assert res.status_code == 400
    # Untyped engine errors map to the Swedish context fallback (#337).
    assert res.json() == {"error": "Kunde inte hantera verifikationen. Försök igen."}

  async def test_maps_a_typed_engine_error_to_its_structured_response(self, client: httpx.AsyncClient, s: Seeded) -> None:
    """Extra: the real engine's unbalanced refusal through bookkeepingErrorResponse."""
    res = await client.post(
      URL,
      json=body(
        s, lines=[{"account_number": "1930", "debit_amount": 1000, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 500}]
      ),
    )
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "JOURNAL_ENTRY_NOT_BALANCED"
    assert error["details"] == {"totalDebit": 1000, "totalCredit": 500, "kind": "draft"}


class TestSourceTypeAllowlist:
  @pytest.mark.parametrize("source_type", ["system", "accrual", "storno", "correction", "year_end", "import", "opening_balance", "credit_note", "invoice_paid"])
  async def test_rejects_the_engine_owned_source_type_with_400_before_the_engine_runs(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch, source_type: str
  ) -> None:
    calls = replace(monkeypatch, engine, "create_journal_entry", returns={})
    res = await client.post(URL, json=body(s, source_type=source_type))
    assert res.status_code == 400
    assert [e["field"] for e in res.json()["errors"]] == ["source_type"]
    assert '"manual" eller "vat_settlement"' in res.json()["error"]
    assert calls.args == []

  async def test_books_the_reviewed_vat_settlement_with_source_type_vat_settlement(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.post(URL, json=body(s, source_type="vat_settlement"))
    assert res.status_code == 200
    assert res.json()["data"]["source_type"] == "vat_settlement"

  async def test_defaults_an_omitted_source_type_to_manual(self, client: httpx.AsyncClient, s: Seeded) -> None:
    payload = body(s)
    del payload["source_type"]
    res = await client.post(URL, json=payload)
    assert res.status_code == 200
    assert res.json()["data"]["source_type"] == "manual"


# ── POST / DELETE /{id}/no-document-required ─────────────────────────────────────────────────────────────────


class TestNoDocumentRequired:
  async def test_post_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", f"{URL}/{uuid4()}/no-document-required", json={"reason": "Bankavgift"})
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_post_returns_403_when_the_user_only_has_read_access(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user, role="viewer")
    assert (await client.post(f"{URL}/{uuid4()}/no-document-required", json={})).status_code == 403

  async def test_post_returns_404_when_the_entry_does_not_belong_to_the_active_company(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.post(f"{URL}/{uuid4()}/no-document-required", json={"reason": "Bankavgift"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "JOURNAL_ENTRY_NOT_FOUND"
    assert "hittas" in res.json()["error"]["message"]

  async def test_post_rejects_a_reason_longer_than_200_chars(self, client: httpx.AsyncClient, s: Seeded) -> None:
    assert (await client.post(f"{URL}/{uuid4()}/no-document-required", json={"reason": "x" * 201})).status_code == 400

  async def test_post_upserts_the_exemption_and_returns_exempted_true(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1, lines=COST)
    for reason in ("Bankavgift", "  Ränta  "):
      res = await client.post(f"{URL}/{entry_id}/no-document-required", json={"reason": reason})
      assert res.status_code == 200
      assert res.json() == {"data": {"exempted": True}}
    stored = (await session.execute(text("SELECT reason FROM journal_entry_no_doc_required WHERE journal_entry_id = :e"), {"e": entry_id})).scalar_one()
    assert stored == "Ränta"

  async def test_post_accepts_an_empty_body(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1, lines=COST)
    res = await client.post(f"{URL}/{entry_id}/no-document-required", json={})
    assert res.json() == {"data": {"exempted": True}}

  async def test_delete_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", f"{URL}/{uuid4()}/no-document-required")).status_code == 401

  async def test_delete_returns_exempted_false_on_successful_delete(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    entry_id = await entry(session, s, number=1, lines=COST)
    await exempt(session, s, entry_id)
    res = await client.delete(f"{URL}/{entry_id}/no-document-required")
    assert res.status_code == 200
    assert res.json() == {"data": {"exempted": False}}
    assert (await session.execute(text("SELECT count(*) FROM journal_entry_no_doc_required WHERE journal_entry_id = :e"), {"e": entry_id})).scalar_one() == 0


# ── POST /no-doc-required/batch ──────────────────────────────────────────────────────────────────────────────

BATCH = "/bookkeeping/no-doc-required/batch"


class TestBatch:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", BATCH, json={"journal_entry_ids": [str(uuid4())]})).status_code == 401

  async def test_returns_403_for_read_only_members(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user, role="viewer")
    assert (await client.post(BATCH, json={"journal_entry_ids": [str(uuid4())]})).status_code == 403

  async def test_returns_400_for_an_empty_id_list(self, client: httpx.AsyncClient, s: Seeded) -> None:
    assert (await client.post(BATCH, json={"journal_entry_ids": []})).status_code == 400

  async def test_returns_400_for_non_uuid_ids(self, client: httpx.AsyncClient, s: Seeded) -> None:
    assert (await client.post(BATCH, json={"journal_entry_ids": ["nope"]})).status_code == 400

  async def test_exempts_only_owned_posted_entries(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, user: User) -> None:
    owned = await entry(session, s, number=1, lines=COST)
    draft = await entry(session, s, number=0, status="draft", lines=COST)
    other = await ledger(session, user, await make_company(session, user, name="Annat AB", active=False))
    foreign = await entry(session, other, number=1, lines=COST)
    res = await client.post(BATCH, json={"journal_entry_ids": [str(owned), str(draft), str(foreign), str(uuid4())], "reason": "SIE-import"})
    assert res.status_code == 200
    assert res.json() == {"data": {"exempted": 1}}
    rows = (await session.execute(text("SELECT journal_entry_id, reason FROM journal_entry_no_doc_required"))).all()
    assert [(r[0], r[1]) for r in rows] == [(owned, "SIE-import")]

  async def test_returns_exempted_0_without_writing_when_no_ids_are_owned(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    res = await client.post(BATCH, json={"journal_entry_ids": [str(uuid4())]})
    assert res.json() == {"data": {"exempted": 0}}
    assert (await session.execute(text("SELECT count(*) FROM journal_entry_no_doc_required"))).scalar_one() == 0


# ── POST /no-doc-required/bulk-missing ───────────────────────────────────────────────────────────────────────

BULK = "/bookkeeping/no-doc-required/bulk-missing"


def spy_missing_rpc(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """The list_verifikat_missing_underlag calls, passed through to the real RPC port."""
  calls: list[dict[str, Any]] = []
  real = missing_underlag.list_verifikat_missing_underlag

  async def spy(*args: Any, **kwargs: Any) -> Any:
    calls.append(kwargs)
    return await real(*args, **kwargs)

  monkeypatch.setattr(missing_underlag, "list_verifikat_missing_underlag", spy)
  return calls


class TestBulkMissing:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", BULK, json={})).status_code == 401

  async def test_returns_403_for_read_only_members(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user, role="viewer")
    assert (await client.post(BULK, json={})).status_code == 403

  async def test_returns_400_for_a_non_uuid_period_id(self, client: httpx.AsyncClient, s: Seeded) -> None:
    assert (await client.post(BULK, json={"period_id": "nope"})).status_code == 400

  async def test_returns_400_for_a_shaped_but_invalid_date(self, client: httpx.AsyncClient, s: Seeded) -> None:
    # 0050-01-01 too: Date.UTC maps years 0-99 to 1900+y, so the TS refine's getUTCFullYear() check refused them.
    for value in ("2026-02-30", "9999-99-99", "0050-01-01", "0099-12-31"):
      res = await client.post(BULK, json={"date_from": value})
      assert res.status_code == 400
      assert "Ogiltigt datum" in res.json()["error"]

  async def test_returns_400_for_a_null_dry_run(self, client: httpx.AsyncClient, s: Seeded) -> None:
    """Extra: dry_run is z.boolean().optional(), which refuses null."""
    assert (await client.post(BULK, json={"dry_run": None})).status_code == 400

  async def test_returns_400_for_an_invalid_series_filter(self, client: httpx.AsyncClient, s: Seeded) -> None:
    assert (await client.post(BULK, json={"series": "AB"})).status_code == 400

  async def test_dry_run_reads_only_the_total_in_one_rpc_call_with_no_writes(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    e = await three(session, s)
    await insert_document(session, s, e[1])
    await exempt(session, s, e[2])
    calls = spy_missing_rpc(monkeypatch)
    res = await client.post(BULK, json={"period_id": str(s.fiscal_period_id), "series": "A", "dry_run": True})
    assert res.json() == {"data": {"count": 1}}
    assert len(calls) == 1
    assert (calls[0]["period_id"], calls[0]["series"], calls[0]["limit"]) == (str(s.fiscal_period_id), "A", 1)
    assert (await session.execute(text("SELECT count(*) FROM journal_entry_no_doc_required"))).scalar_one() == 1

  async def test_dry_run_excludes_entries_covered_by_a_supplier_invoice_reference_with_an_anchored_doc(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    """Extra (a case before the head moved the predicate into the RPC): the RPC's supplier-invoice exclusion."""
    e = {n: await entry(session, s, number=n, lines=COST) for n in (1, 2, 3, 4)}
    # a: the registration link with an anchored doc; b: a payment row of an invoice with an anchored doc.
    anchored = await insert_document(session, s, e[1])
    await session.execute(text("UPDATE document_attachments SET is_current_version = false WHERE id = :id"), {"id": anchored})
    await supplier_invoice(session, s, document_id=anchored, registration=e[1])
    paid = await supplier_invoice(session, s, document_id=anchored)
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, journal_entry_id)
        VALUES (:u, :c, :si, DATE '2026-06-10', 100, :je)
      """),
      {"u": s.user_id, "c": s.company_id, "si": paid, "je": e[2]},
    )
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    res = await client.post(BULK, json={"dry_run": True})
    assert res.json() == {"data": {"count": 2}}

  async def test_dry_run_excludes_entries_a_customer_invoice_points_at(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    """Extra (a case before the head moved the predicate into the RPC): the RPC's customer-invoice exclusion."""
    e = await three(session, s)
    await invoice(session, s, journal_entry_id=e[1])
    await invoice_payment(session, s, await invoice(session, s, number="1002"), e[2])
    res = await client.post(BULK, json={"dry_run": True})
    assert res.json() == {"data": {"count": 1}}

  async def test_marks_every_missing_entry_across_rpc_pages_and_returns_the_count(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    e = await three(session, s)
    await exempt(session, s, e[1])
    monkeypatch.setattr(missing_underlag, "MISSING_UNDERLAG_PAGE_MAX", 1)
    calls = spy_missing_rpc(monkeypatch)
    res = await client.post(BULK, json={"reason": "Migrering"})
    assert res.json() == {"data": {"exempted": 2}}
    rows = dict((await session.execute(text("SELECT journal_entry_id, reason FROM journal_entry_no_doc_required"))).all())
    assert rows == {e[1]: None, e[2]: "Migrering", e[3]: "Migrering"}
    assert [c["offset"] for c in calls] == [0, 1]

  async def test_logs_the_driver_error_and_answers_with_the_mapped_text_when_the_rpc_fails(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await three(session, s)
    replace(monkeypatch, missing_underlag, "list_verifikat_missing_underlag", raises=DBAPIError("SELECT", {}, Exception("Request-URI Too Large")))
    with capture_logs() as logs:
      res = await client.post(BULK, json={"dry_run": True})
    assert res.status_code == 400
    assert isinstance(res.json()["error"], str)
    assert "Request-URI" not in res.json()["error"]
    assert any(r["event"] == "failed to resolve missing-underlag entries" and "Request-URI" in r["cause"] for r in logs)

  async def test_writes_nothing_when_nothing_matches_the_filters(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    await three(session, s)
    res = await client.post(BULK, json={"reason": "Importerad", "date_from": "2027-01-01"})
    assert res.json() == {"data": {"exempted": 0}}
    assert (await session.execute(text("SELECT count(*) FROM journal_entry_no_doc_required"))).scalar_one() == 0
