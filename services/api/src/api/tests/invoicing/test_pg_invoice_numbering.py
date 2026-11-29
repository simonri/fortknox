"""Ports of the invoice-numbering suites against the Python RPCs (api.invoices.numbering) on real Postgres:

- src/lib/invoices/__tests__/generate-invoice-number.pg.test.ts (8)
- src/lib/invoices/__tests__/invoice-number-authorization.pg.test.ts (5): withUserContext is `as_user`; a direct pool
  query (no JWT) is a session without an acting user, the trusted service path.
- src/lib/invoices/__tests__/ensure-invoice-number.test.ts (7): the mocked RPC is the real one, a queued `{ error }` is
  a refusal of the invoices row the RPC locks, and `{ data: null }` is the RPC patched to return nothing.
- src/lib/invoices/__tests__/peppol-failed-invoices.test.ts (3): the queued RPC answers are deliveries the test inserts.

The concurrent case needs two transactions that really overlap, so it runs on a scratch database of this module's own
where each call commits (the `session` fixture is one rolled-back transaction).
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices import numbering, peppol_failed_invoices
from api.invoices.numbering import ensure_invoice_number, generate_invoice_number, peek_next_invoice_number
from api.invoices.peppol_failed_invoices import PEPPOL_FAILED_INVOICE_LIMIT, list_peppol_failed_invoice_ids
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import Seeded, as_user, seed_company
from api.tests.fixtures.scratch import scratch_database
from api.tests.invoicing.conftest import refuse
from api.tests.invoicing.test_peppol_failed_route import insert_peppol_delivery
from sqlalchemy import text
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
  invoice_id = await insert_draft_invoice(session, c.user_id, c.company_id, "proforma")
  assert await generate_invoice_number(session, c.company_id, invoice_id, "proforma") == "PF-042"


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
  assert await ensure_invoice_number(session, c.company_id, invoice) == "PF-005"
  assert rpc_calls == [(c.company_id, str(invoice_id), "proforma")]
  assert invoice["invoice_number"] == "PF-005"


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


# ── peppol-failed-invoices.test.ts ───────────────────────────────────────────────────────────────────────────────


async def test_list_peppol_failed_asks_the_membership_checked_function_capped(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  c = await seed_company(session)
  calls: list[tuple[Any, ...]] = []
  real = peppol_failed_invoices.peppol_failed_invoice_ids

  async def spy(s: AsyncSession, company_id: Any, limit: Any = 200) -> Any:
    calls.append((company_id, limit))
    return await real(s, company_id, limit)

  monkeypatch.setattr(peppol_failed_invoices, "peppol_failed_invoice_ids", spy)
  from api.tests.invoicing.conftest import insert_invoice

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
