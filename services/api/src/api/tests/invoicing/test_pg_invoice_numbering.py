"""Ports of the invoice-numbering suites against the Python RPCs (api.invoices.numbering) on real Postgres:

- src/lib/invoices/__tests__/generate-invoice-number.pg.test.ts (8)
- src/lib/invoices/__tests__/invoice-number-authorization.pg.test.ts (5): withUserContext is `as_user`; a direct pool
  query (no JWT) is a session without an acting user, the trusted service path.
- tests/pg/invoice-number-series.pg.test.ts (20 of 21): the last case read EXECUTE grants, and there are no database
  roles to grant to (PLAN 4.1 step 4).
- src/lib/invoices/__tests__/ensure-invoice-number.test.ts (16): the mocked RPC is the real one, a queued `{ error }` is
  a refusal of the invoices row the RPC locks, and `{ data: null }` is the RPC patched to return nothing.
- src/lib/invoices/__tests__/peppol-failed-invoices.test.ts (3): the queued RPC answers are deliveries the test inserts.

The concurrent cases need two transactions that really overlap, so they run on a scratch database of this module's own
where each call commits (the `session` fixture is one rolled-back transaction).
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.dates import today_iso_stockholm
from api.invoices import numbering, peppol_failed_invoices
from api.invoices.numbering import (
  InvoiceNumberSeriesBehindError,
  NumberingFailure,
  SeriesBehind,
  ensure_invoice_number,
  generate_invoice_number,
  invoice_number_series_status,
  invoice_numbering_failure,
  peek_next_invoice_number,
)
from api.invoices.peppol_failed_invoices import PEPPOL_FAILED_INVOICE_LIMIT, list_peppol_failed_invoice_ids
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import Seeded, as_user, refused, seed_company
from api.tests.fixtures.scratch import scratch_database
from api.tests.invoicing.conftest import insert_invoice, refuse
from api.tests.invoicing.test_peppol_failed_route import insert_peppol_delivery
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio


async def insert_draft_invoice(session: AsyncSession, user_id: UUID, company_id: UUID, document_type: str = "invoice") -> UUID:
  customer_id, invoice_id = uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Test Customer')"), {"id": customer_id, "u": user_id, "c": company_id}
  )
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, document_type, invoice_date, due_date, currency, subtotal,
                            vat_amount, total, vat_treatment, vat_rate, moms_ruta, status)
      VALUES (:id, :u, :c, :cu, NULL, :dt, '2026-04-27', '2026-05-27', 'SEK', 1000, 250, 1250, 'standard_25', 25, '10', 'draft')
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "cu": customer_id, "dt": document_type},
  )
  return invoice_id


async def ensure_company_settings(session: AsyncSession, user_id: UUID, company_id: UUID, prefix: str | None = "F", next_number: int = 1) -> None:
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, invoice_prefix, next_invoice_number) VALUES (:u, :c, :p, :n)
      ON CONFLICT (company_id) DO UPDATE SET invoice_prefix = EXCLUDED.invoice_prefix, next_invoice_number = EXCLUDED.next_invoice_number
    """),
    {"u": user_id, "c": company_id, "p": prefix, "n": next_number},
  )


async def read_counter(session: AsyncSession, company_id: UUID) -> int:
  return (await session.execute(text("SELECT next_invoice_number FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one()


# ── generate-invoice-number.pg.test.ts ───────────────────────────────────────────────────────────────────────────


async def test_assigns_a_number_to_a_draft_and_persists_it_on_the_invoice_row(session: AsyncSession) -> None:
  c = await seed_company(session)
  await ensure_company_settings(session, c.user_id, c.company_id, "F", 1)
  invoice_id = await insert_draft_invoice(session, c.user_id, c.company_id)

  assigned = await generate_invoice_number(session, c.company_id, invoice_id, "invoice")
  assert assigned == "F001"
  persisted = (await session.execute(text("SELECT invoice_number FROM invoices WHERE id = :id"), {"id": invoice_id})).scalar_one()
  assert persisted == assigned


async def test_produces_a_pf_prefix_when_document_type_is_proforma(session: AsyncSession) -> None:
  c = await seed_company(session)
  await ensure_company_settings(session, c.user_id, c.company_id, "F", 42)
  await session.execute(text("UPDATE company_settings SET next_proforma_number = 42 WHERE company_id = :c"), {"c": c.company_id})
  invoice_id = await insert_draft_invoice(session, c.user_id, c.company_id, "proforma")
  assert await generate_invoice_number(session, c.company_id, invoice_id, "proforma") == "PF-042"
  # The invoice series is untouched: a proforma leaves no hole in it.
  assert await counters(session, c) == (42, 43)


async def test_is_idempotent_a_second_call_returns_the_same_number_without_bumping_the_counter(session: AsyncSession) -> None:
  c = await seed_company(session)
  await ensure_company_settings(session, c.user_id, c.company_id, "F", 10)
  invoice_id = await insert_draft_invoice(session, c.user_id, c.company_id)

  first = await generate_invoice_number(session, c.company_id, invoice_id, "invoice")
  counter_after_first = await read_counter(session, c.company_id)
  second = await generate_invoice_number(session, c.company_id, invoice_id, "invoice")
  assert second == first
  assert await read_counter(session, c.company_id) == counter_after_first


async def test_different_invoices_in_the_same_company_get_distinct_sequential_numbers(session: AsyncSession) -> None:
  c = await seed_company(session)
  await ensure_company_settings(session, c.user_id, c.company_id, "F", 200)
  invoice_a = await insert_draft_invoice(session, c.user_id, c.company_id)
  invoice_b = await insert_draft_invoice(session, c.user_id, c.company_id)
  assert await generate_invoice_number(session, c.company_id, invoice_a, "invoice") == "F200"
  assert await generate_invoice_number(session, c.company_id, invoice_b, "invoice") == "F201"


async def test_uses_the_bare_number_when_invoice_prefix_is_null(session: AsyncSession) -> None:
  # The C by Sea report: next_invoice_number=10159 with no prefix must give '10159', not a year-prefixed number.
  c = await seed_company(session)
  await ensure_company_settings(session, c.user_id, c.company_id, None, 10159)
  invoice_id = await insert_draft_invoice(session, c.user_id, c.company_id)
  assert await generate_invoice_number(session, c.company_id, invoice_id, "invoice") == "10159"


async def test_does_not_zero_pad_numbers_that_exceed_three_digits(session: AsyncSession) -> None:
  c = await seed_company(session)
  await ensure_company_settings(session, c.user_id, c.company_id, "F-", 10159)
  invoice_id = await insert_draft_invoice(session, c.user_id, c.company_id)
  assert await generate_invoice_number(session, c.company_id, invoice_id, "invoice") == "F-10159"


async def test_raises_when_the_invoice_id_does_not_belong_to_the_company(session: AsyncSession) -> None:
  c = await seed_company(session)
  await ensure_company_settings(session, c.user_id, c.company_id)
  other = await seed_company(session)
  invoice_id = await insert_draft_invoice(session, other.user_id, other.company_id)
  with pytest.raises(RpcError, match=r"Invoice .* not found"):
    await generate_invoice_number(session, c.company_id, invoice_id, "invoice")


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "invoice_numbering") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(scratch_url)
  yield eng
  await eng.dispose()


async def test_serializes_concurrent_calls_on_the_same_invoice(scratch_engine: AsyncEngine) -> None:
  """Both callers see the same number and the counter advances by exactly one (the invoice row's FOR UPDATE)."""
  sessions = async_sessionmaker(scratch_engine, expire_on_commit=False)
  async with sessions() as seed, seed.begin():
    c = await seed_company(seed)
    await ensure_company_settings(seed, c.user_id, c.company_id, "F", 100)
    invoice_id = await insert_draft_invoice(seed, c.user_id, c.company_id)
    counter_before = await read_counter(seed, c.company_id)

  first_locked = asyncio.Event()

  async def call(hold: bool) -> str:
    async with sessions() as s, s.begin():
      number = await generate_invoice_number(s, c.company_id, invoice_id, "invoice")
      if hold:
        # Keep the row lock while the other caller arrives, so the two calls really overlap.
        first_locked.set()
        await asyncio.sleep(0.3)
      return number

  async def second() -> str:
    await first_locked.wait()
    return await call(hold=False)

  result_a, result_b = await asyncio.gather(call(hold=True), second())
  async with sessions() as s:
    counter_after = await read_counter(s, c.company_id)
  assert result_a == result_b
  assert counter_after - counter_before == 1


# ── invoice-number-authorization.pg.test.ts ──────────────────────────────────────────────────────────────────────


async def test_peek_next_invoice_number_raises_when_the_caller_is_not_a_member(session: AsyncSession) -> None:
  intruder = await seed_company(session)
  target = await seed_company(session)
  await ensure_company_settings(session, target.user_id, target.company_id)
  async with as_user(session, intruder.user_id):
    with pytest.raises(RpcError, match="unauthorized") as raised:
      await peek_next_invoice_number(session, target.company_id, "invoice")
  assert raised.value.code == "42501"


async def test_peek_next_invoice_number_succeeds_for_a_member(session: AsyncSession) -> None:
  c = await seed_company(session)
  await ensure_company_settings(session, c.user_id, c.company_id, "F", 7)
  async with as_user(session, c.user_id):
    assert await peek_next_invoice_number(session, c.company_id, "invoice") == "F007"


async def test_generate_invoice_number_raises_when_the_caller_is_not_a_member(session: AsyncSession) -> None:
  intruder = await seed_company(session)
  target = await seed_company(session)
  await ensure_company_settings(session, target.user_id, target.company_id)
  invoice_id = await insert_draft_invoice(session, target.user_id, target.company_id)
  async with as_user(session, intruder.user_id):
    with pytest.raises(RpcError, match="unauthorized") as raised:
      await generate_invoice_number(session, target.company_id, invoice_id, "invoice")
  assert raised.value.code == "42501"
  # Nothing was consumed.
  assert await read_counter(session, target.company_id) == 1


async def test_generate_invoice_number_succeeds_for_a_member(session: AsyncSession) -> None:
  c = await seed_company(session)
  await ensure_company_settings(session, c.user_id, c.company_id, "G", 42)
  invoice_id = await insert_draft_invoice(session, c.user_id, c.company_id)
  async with as_user(session, c.user_id):
    assert await generate_invoice_number(session, c.company_id, invoice_id, "invoice") == "G042"


async def test_a_session_without_an_acting_user_bypasses_the_membership_check(session: AsyncSession) -> None:
  c = await seed_company(session)
  await ensure_company_settings(session, c.user_id, c.company_id, "F", 1)
  assert await peek_next_invoice_number(session, c.company_id, "invoice") == "F001"


# ── ensure-invoice-number.test.ts ────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def rpc_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  calls: list[tuple[Any, ...]] = []
  real = numbering.generate_invoice_number

  async def spy(session: AsyncSession, company_id: Any, invoice_id: Any, document_type: str = "invoice") -> str:
    calls.append((company_id, invoice_id, document_type))
    return await real(session, company_id, invoice_id, document_type)

  monkeypatch.setattr(numbering, "generate_invoice_number", spy)
  return calls


async def _numbered_draft(session: AsyncSession, prefix: str, next_number: int, document_type: str = "invoice") -> tuple[Seeded, UUID]:
  c = await seed_company(session)
  await ensure_company_settings(session, c.user_id, c.company_id, prefix, next_number)
  return c, await insert_draft_invoice(session, c.user_id, c.company_id, document_type)


async def test_ensure_returns_the_existing_number_without_the_rpc(session: AsyncSession, rpc_calls: list[tuple[Any, ...]]) -> None:
  invoice = {"id": str(uuid4()), "invoice_number": "F-2026001"}
  assert await ensure_invoice_number(session, uuid4(), invoice) == "F-2026001"
  assert rpc_calls == []
  assert invoice["invoice_number"] == "F-2026001"


async def test_ensure_calls_the_rpc_with_document_type_invoice_when_the_number_is_null(session: AsyncSession, rpc_calls: list[tuple[Any, ...]]) -> None:
  c, invoice_id = await _numbered_draft(session, "F2026", 5)
  invoice: dict[str, Any] = {"id": str(invoice_id), "invoice_number": None}
  assert await ensure_invoice_number(session, c.company_id, invoice) == "F2026005"
  assert rpc_calls == [(c.company_id, str(invoice_id), "invoice")]
  assert invoice["invoice_number"] == "F2026005"


async def test_ensure_passes_document_type_proforma_for_a_pf_prefix(session: AsyncSession, rpc_calls: list[tuple[Any, ...]]) -> None:
  c, invoice_id = await _numbered_draft(session, "F", 5, "proforma")
  invoice: dict[str, Any] = {"id": str(invoice_id), "invoice_number": None, "document_type": "proforma"}
  assert await ensure_invoice_number(session, c.company_id, invoice) == "PF-001"
  assert rpc_calls == [(c.company_id, str(invoice_id), "proforma")]
  assert invoice["invoice_number"] == "PF-001"


async def test_ensure_throws_when_the_rpc_fails(session: AsyncSession) -> None:
  c, invoice_id = await _numbered_draft(session, "F", 1)
  async with refuse(session, "invoices", "UPDATE", "RPC failed"):
    with pytest.raises(RuntimeError, match="Failed to assign invoice number"):
      await ensure_invoice_number(session, c.company_id, {"id": str(invoice_id), "invoice_number": None})


async def test_ensure_throws_when_the_rpc_returns_no_value(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  async def none(*_: Any, **__: Any) -> None:
    return None

  monkeypatch.setattr(numbering, "generate_invoice_number", none)
  with pytest.raises(RuntimeError, match="no value returned"):
    await ensure_invoice_number(session, uuid4(), {"id": str(uuid4()), "invoice_number": None})


async def test_ensure_returns_the_external_number_for_a_self_billed_invoice(session: AsyncSession, rpc_calls: list[tuple[Any, ...]]) -> None:
  # A received self-billing invoice carries the counterparty's number (BFL 5 kap 6§).
  invoice = {"id": str(uuid4()), "invoice_number": None, "is_self_billed": True, "external_invoice_number": "KUND-55012"}
  assert await ensure_invoice_number(session, uuid4(), invoice) == "KUND-55012"
  assert rpc_calls == []


async def test_ensure_throws_when_a_self_billed_invoice_is_missing_the_external_number(session: AsyncSession, rpc_calls: list[tuple[Any, ...]]) -> None:
  invoice = {"id": str(uuid4()), "invoice_number": None, "is_self_billed": True, "external_invoice_number": None}
  with pytest.raises(RuntimeError, match="missing external_invoice_number"):
    await ensure_invoice_number(session, uuid4(), invoice)
  assert rpc_calls == []


async def test_ensure_turns_the_rpcs_series_refusal_into_its_own_error_with_its_numbers(session: AsyncSession) -> None:
  c, invoice_id = await _numbered_draft(session, "", 1)
  await import_numbers(session, c, "1002")
  invoice: dict[str, Any] = {"id": str(invoice_id), "invoice_number": None}
  with pytest.raises(InvoiceNumberSeriesBehindError) as behind:
    await ensure_invoice_number(session, c.company_id, invoice)
  assert behind.value.code == "INVOICE_NUMBER_SERIES_BEHIND"
  assert behind.value.details == {"prefix": "", "highest_number": 1002, "first_allowed": 1003}
  assert "upp till 1002" in behind.value.message
  assert "1003 eller högre" in behind.value.message
  assert invoice["invoice_number"] is None


async def test_a_series_refusal_answers_with_its_own_code_and_sentence_anything_else_with_the_fallback() -> None:
  behind = InvoiceNumberSeriesBehindError({"prefix": "F-", "highest_number": 42, "first_allowed": 43})
  assert invoice_numbering_failure(behind, "INVOICE_CREATE_NUMBER_ASSIGN_FAILED") == NumberingFailure(
    code="INVOICE_NUMBER_SERIES_BEHIND",
    message_sv=behind.message,
    message_en=behind.message_en,
    details={"prefix": "F-", "highest_number": 42, "first_allowed": 43},
  )
  assert invoice_numbering_failure(RuntimeError("boom"), "INVOICE_SEND_NUMBER_ASSIGN_FAILED") == NumberingFailure(code="INVOICE_SEND_NUMBER_ASSIGN_FAILED")


class TestEnsureNeverGivesADeliveryNoteOrAQuoteAnInvoiceNumber:
  """accounted#58: an unnumbered följesedel issued through the invoice series left a permanent hole in it."""

  @staticmethod
  def fs(number: int) -> str:
    return f"FS-{today_iso_stockholm()[:4]}{number:03}"

  async def test_draws_the_number_from_the_fs_series(self, session: AsyncSession, rpc_calls: list[tuple[Any, ...]]) -> None:
    c, note_id = await _numbered_draft(session, "F", 5, "delivery_note")
    note: dict[str, Any] = {"id": str(note_id), "invoice_number": None, "document_type": "delivery_note"}
    assert await ensure_invoice_number(session, c.company_id, note) == self.fs(1)
    assert note["invoice_number"] == await number_of(session, note_id) == self.fs(1)
    assert rpc_calls == []
    assert (await counters(session, c))[0] == 5

  async def test_returns_the_number_a_concurrent_issue_wrote_when_it_lost_the_write(self, session: AsyncSession) -> None:
    c, note_id = await _numbered_draft(session, "F", 5, "delivery_note")
    await session.execute(text("UPDATE invoices SET invoice_number = 'FS-2026003' WHERE id = :i"), {"i": note_id})
    note: dict[str, Any] = {"id": str(note_id), "invoice_number": None, "document_type": "delivery_note"}
    assert await ensure_invoice_number(session, c.company_id, note) == "FS-2026003"
    assert note["invoice_number"] == "FS-2026003"

  async def test_throws_when_the_fs_number_cannot_be_drawn(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": c.company_id})
    note: dict[str, Any] = {"id": str(uuid4()), "invoice_number": None, "document_type": "delivery_note"}
    with pytest.raises(RuntimeError, match="Failed to assign delivery note number"):
      await ensure_invoice_number(session, c.company_id, note)
    assert note["invoice_number"] is None

  async def test_throws_when_the_write_fails(self, session: AsyncSession) -> None:
    c, note_id = await _numbered_draft(session, "F", 5, "delivery_note")
    note: dict[str, Any] = {"id": str(note_id), "invoice_number": None, "document_type": "delivery_note"}
    async with refuse(session, "invoices", "UPDATE", "permission denied"):
      with pytest.raises(RuntimeError, match="permission denied"):
        await ensure_invoice_number(session, c.company_id, note)
    assert note["invoice_number"] is None

  async def test_keeps_a_numbered_delivery_note_as_it_is(self, session: AsyncSession) -> None:
    note = {"id": str(uuid4()), "invoice_number": "FS-2026001", "document_type": "delivery_note"}
    assert await ensure_invoice_number(session, uuid4(), note) == "FS-2026001"

  async def test_refuses_a_quote_without_its_of_number(self, session: AsyncSession, rpc_calls: list[tuple[Any, ...]]) -> None:
    quote: dict[str, Any] = {"id": str(uuid4()), "invoice_number": None, "document_type": "quote"}
    with pytest.raises(RuntimeError, match="Failed to assign invoice number"):
      await ensure_invoice_number(session, uuid4(), quote)
    assert rpc_calls == []
    assert quote["invoice_number"] is None


# ── invoice-number-series.pg.test.ts: the invoices decide where the series stands ──────────────────────────────


async def import_numbers(session: AsyncSession, c: Seeded, *numbers: str, created_at: str | None = None) -> None:
  for number in numbers:
    invoice_id = await insert_draft_invoice(session, c.user_id, c.company_id)
    await session.execute(
      text("UPDATE invoices SET invoice_number = :n, created_at = COALESCE(CAST(CAST(:at AS text) AS timestamptz), created_at) WHERE id = :i"),
      {"n": number, "at": created_at, "i": invoice_id},
    )


async def number_of(session: AsyncSession, invoice_id: UUID) -> str | None:
  return (await session.execute(text("SELECT invoice_number FROM invoices WHERE id = :i"), {"i": invoice_id})).scalar_one()


async def counters(session: AsyncSession, c: Seeded) -> tuple[int, int]:
  row = (await session.execute(text("SELECT next_invoice_number, next_proforma_number FROM company_settings WHERE company_id = :c"), {"c": c.company_id})).one()
  return row[0], row[1]


@pytest.mark.parametrize(
  ("prefix", "counter", "imported", "issued"),
  [
    (None, 667, ["665", "666", "667", "668"], "669"),
    (None, 1, ["1"], "002"),
    ("F", 1003, ["F1001", "F1002"], "F1003"),
    ("F", 1, ["500", "501", "2025-17"], "F001"),
  ],
  ids=[
    "skips numbers an import already used at the end of the series",
    "reads numbers by value: an imported 1 is never issued again as 001",
    "continues the series once the company sets the next number past it",
    "reads only the company prefix series",
  ],
)
async def test_issues_the_first_unused_number_of_the_series(session: AsyncSession, prefix: str | None, counter: int, imported: list[str], issued: str) -> None:
  c, draft = await _numbered_draft(session, prefix or "", counter)
  await import_numbers(session, c, *imported)
  assert await generate_invoice_number(session, c.company_id, draft) == issued
  assert (await counters(session, c))[0] == int(issued.removeprefix("F")) + 1


@pytest.mark.parametrize(
  ("imported", "highest"),
  [(["65024", "65025", "65026"], 65026), (["1", "2", "3", "5"], 5), (["2026001", "2026002"], 2026002)],
  ids=["to issue under a higher number", "to fill a hole inside the series", "a year-like number imported later counts"],
)
async def test_refuses_and_uses_up_nothing(session: AsyncSession, imported: list[str], highest: int) -> None:
  c, draft = await _numbered_draft(session, "", 1)
  await import_numbers(session, c, *imported)
  with pytest.raises(SeriesBehind) as behind:
    await generate_invoice_number(session, c.company_id, draft)
  assert (behind.value.code, behind.value.message) == ("PT409", "INVOICE_NUMBER_SERIES_BEHIND")
  assert behind.value.series["highest_number"] == highest
  assert behind.value.series["first_allowed"] == highest + 1
  assert (await counters(session, c))[0] == 1
  assert await number_of(session, draft) is None


async def test_treats_year_style_numbers_from_before_2026_05_11_as_a_finished_series(session: AsyncSession) -> None:
  c, draft = await _numbered_draft(session, "", 386)
  await import_numbers(session, c, "2026383", created_at="2026-05-05T07:11:16Z")
  await import_numbers(session, c, "384", "385")
  assert await generate_invoice_number(session, c.company_id, draft) == "386"


async def test_gives_proformas_their_own_counter_so_the_invoice_series_keeps_no_hole(session: AsyncSession) -> None:
  c, proforma = await _numbered_draft(session, "F", 10, "proforma")
  assert await generate_invoice_number(session, c.company_id, proforma, "proforma") == "PF-001"
  assert await counters(session, c) == (10, 2)
  invoice = await insert_draft_invoice(session, c.user_id, c.company_id)
  assert await generate_invoice_number(session, c.company_id, invoice) == "F010"
  assert await generate_invoice_number(session, c.company_id, invoice) == "F010"
  assert await counters(session, c) == (11, 2)


async def test_status_previews_the_number_generate_would_issue(session: AsyncSession) -> None:
  c, _ = await _numbered_draft(session, "", 667)
  await import_numbers(session, c, "667", "668")
  status = await invoice_number_series_status(session, c.company_id)
  assert status is not None
  assert [status[k] for k in ("next_number", "highest_number", "behind", "first_allowed")] == ["669", 668, False, 669]
  assert await peek_next_invoice_number(session, c.company_id) == "669"


async def test_status_says_when_the_series_is_behind_and_judges_a_proposal_instead_of_the_stored_values(session: AsyncSession) -> None:
  c, _ = await _numbered_draft(session, "", 1)
  await import_numbers(session, c, "1001", "1002")

  async def judged(**proposal: Any) -> list[Any]:
    status = await invoice_number_series_status(session, c.company_id, **proposal)
    assert status is not None
    return [status[k] for k in ("next_number", "highest_number", "behind", "first_allowed")]

  assert await judged() == [None, 1002, True, 1003]
  assert await peek_next_invoice_number(session, c.company_id) is None
  assert await judged(next_number=1003) == ["1003", 1002, False, 1003]
  assert await judged(prefix="F", next_number=1) == ["F001", None, False, 1]


async def test_status_refuses_a_caller_that_is_not_a_member_of_the_company(session: AsyncSession) -> None:
  intruder = await seed_company(session)
  target, _ = await _numbered_draft(session, "", 1)
  async with as_user(session, intruder.user_id):
    with pytest.raises(RpcError, match="unauthorized") as raised:
      await invoice_number_series_status(session, target.company_id)
  assert raised.value.code == "42501"
  async with as_user(session, target.user_id):
    own = await invoice_number_series_status(session, target.company_id)
  assert own is not None
  assert own["next_number"] == "001"


class TestOneInvoicePerNumberValue:
  """trg_invoices_number_value_unique (guard_invoice_number_value)."""

  @staticmethod
  async def insert(session: AsyncSession, c: Seeded, number: str, document_type: str = "invoice") -> UUID:
    return await insert_invoice(session, c.company_id, c.user_id, invoice_number=number, document_type=document_type)

  async def test_refuses_1_when_001_exists_on_insert(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await self.insert(session, c, "001")
    with pytest.raises(DBAPIError) as raised:
      async with session.begin_nested():
        await self.insert(session, c, "1")
    # A unique violation like the index's, so callers that answer a taken number answer this one too.
    assert (pg_error_code(raised.value), pg_error_message(raised.value)) == ("23505", "INVOICE_NUMBER_TAKEN")
    assert raised.value.orig is not None
    detail = json.loads(getattr(raised.value.orig.__cause__, "detail", None) or "{}")
    assert (detail["invoice_number"], detail["existing_invoice_number"]) == ("1", "001")

  async def test_refuses_a_spelling_of_an_existing_number_on_update_with_a_prefix(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await self.insert(session, c, "F-7")
    draft = await insert_draft_invoice(session, c.user_id, c.company_id)
    async with refused(session, "INVOICE_NUMBER_TAKEN") as r:
      await session.execute(text("UPDATE invoices SET invoice_number = 'F-007' WHERE id = :i"), {"i": draft})
    assert r.sqlstate == "23505"

  async def test_leaves_an_exact_repeat_to_the_unique_index(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await self.insert(session, c, "042")
    async with refused(session) as r:
      await self.insert(session, c, "042")
    assert (r.sqlstate, r.constraint) == ("23505", "idx_invoices_company_invoice_number")

  async def test_allows_the_same_value_in_another_company_another_prefix_and_the_pf_series(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await self.insert(session, a, "7")
    await self.insert(session, b, "007")
    await self.insert(session, a, "F-007")
    await self.insert(session, a, "PF-007", "proforma")

  async def test_checks_only_the_row_being_written_an_existing_pair_stays_editable(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    # A pair from before the trigger existed.
    await session.execute(text("ALTER TABLE invoices DISABLE TRIGGER trg_invoices_number_value_unique"))
    older = await self.insert(session, c, "1")
    await self.insert(session, c, "001")
    await session.execute(text("ALTER TABLE invoices ENABLE TRIGGER trg_invoices_number_value_unique"))

    await session.execute(text("UPDATE invoices SET notes = 'betald' WHERE id = :i"), {"i": older})
    await session.execute(text("UPDATE invoices SET invoice_number = '1' WHERE id = :i"), {"i": older})
    assert await number_of(session, older) == "1"

  async def test_serializes_concurrent_writers_so_1_and_001_cannot_both_land(self, scratch_engine: AsyncEngine) -> None:
    sessions = async_sessionmaker(scratch_engine, expire_on_commit=False)
    async with sessions() as seed, seed.begin():
      c = await seed_company(seed)

    async def second_writer() -> str:
      async with sessions() as second:
        try:
          await self.insert(second, c, "001")
        except DBAPIError as e:
          return pg_error_message(e)
        return "inserted"

    async with sessions() as first:
      await self.insert(first, c, "1")
      pending = asyncio.create_task(second_writer())
      await asyncio.sleep(0.3)
      assert not pending.done()
      await first.commit()
      assert await asyncio.wait_for(pending, timeout=10) == "INVOICE_NUMBER_TAKEN"


# ── peppol-failed-invoices.test.ts ───────────────────────────────────────────────────────────────────────────────


async def test_list_peppol_failed_asks_the_membership_checked_function_capped(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  c = await seed_company(session)
  calls: list[tuple[Any, ...]] = []
  real = peppol_failed_invoices.peppol_failed_invoice_ids

  async def spy(s: AsyncSession, company_id: Any, limit: Any = 200) -> Any:
    calls.append((company_id, limit))
    return await real(s, company_id, limit)

  monkeypatch.setattr(peppol_failed_invoices, "peppol_failed_invoice_ids", spy)
  invoice_id = await insert_invoice(session, c.company_id, c.user_id, status="sent", invoice_number="F001")
  await insert_peppol_delivery(session, c.company_id, c.user_id, invoice_id, "failed")
  async with as_user(session, c.user_id):
    ids = await list_peppol_failed_invoice_ids(session, c.company_id)
  assert ids == [str(invoice_id)]
  assert calls == [(c.company_id, PEPPOL_FAILED_INVOICE_LIMIT)]


async def test_list_peppol_failed_returns_no_ids_when_the_function_has_none(session: AsyncSession) -> None:
  c = await seed_company(session)
  async with as_user(session, c.user_id):
    assert await list_peppol_failed_invoice_ids(session, c.company_id) == []


async def test_list_peppol_failed_throws_when_the_function_fails(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  async def fail(*_: Any, **__: Any) -> Any:
    raise RpcError("permission denied for function peppol_failed_invoice_ids", "42501")

  monkeypatch.setattr(peppol_failed_invoices, "peppol_failed_invoice_ids", fail)
  with pytest.raises(RuntimeError, match="permission denied"):
    await list_peppol_failed_invoice_ids(session, uuid4())
