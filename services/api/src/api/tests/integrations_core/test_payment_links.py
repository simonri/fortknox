"""Port of src/lib/extensions/__tests__/payment-links.test.ts (15 cases; the it.each row is 5 cases here).

The TS mocked the Supabase client's company_settings read and invoices update; here they run against the migrated
database (a company_settings row models the opt-in, no row models a missing settings row, an invoices row receives
the persisted link). The read and persist failures are forced by an `execute` that raises for that statement, where
the TS mocked a throwing client or `{ error }`.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.integrations.payment_links import apply_payment_link_to_invoice, maybe_create_payment_link_for_invoice
from api.integrations.registry import extension_registry
from api.integrations.types import Extension
from api.models.user import User
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Log:
  def __init__(self) -> None:
    self.warnings: list[tuple[str, tuple[Any, ...]]] = []

  def warn(self, message: str, *args: Any) -> None:
    self.warnings.append((message, args))


class Provider:
  """The provider's createInvoicePaymentLink: records its calls, then returns `result` or raises `error`."""

  def __init__(self, result: Any = None, error: Exception | None = None) -> None:
    self.result = result
    self.error = error
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, *args: Any) -> Any:
    self.calls.append(args)
    if self.error is not None:
      raise self.error
    return self.result


LINK = {"url": "https://buy.stripe.com/test_abc", "externalId": "plink_1"}


@pytest.fixture
def log() -> Log:
  return Log()


@pytest.fixture(autouse=True)
def _unregister() -> Any:
  yield
  extension_registry.unregister("fake-psp")


def register_provider(create: Provider) -> None:
  extension_registry.register(Extension(id="fake-psp", name="Fake PSP", version="1.0.0", services={"createInvoicePaymentLink": create}))


async def set_enabled(session: AsyncSession, user: User, company: UUID, enabled: bool | None) -> None:
  """`enabled: None` models a missing settings row."""
  if enabled is None:
    return
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, invoice_payment_links_enabled) VALUES (:c, :u, :e)"),
    {"c": company, "u": user.id, "e": enabled},
  )


async def insert_invoice(session: AsyncSession, user: User, company: UUID, invoice_number: str | None = "F-2024001") -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""INSERT INTO invoices (id, user_id, company_id, invoice_number, invoice_date, due_date, status)
            VALUES (:id, :u, :c, :n, '2024-06-15', '2024-07-15', 'draft')"""),
    {"id": invoice_id, "u": user.id, "c": company, "n": invoice_number},
  )
  return invoice_id


def eligible_invoice(invoice_id: UUID | None = None, **overrides: Any) -> dict[str, Any]:
  return {
    "id": str(invoice_id or uuid4()),
    "user_id": "user-1",
    "company_id": "company-1",
    "invoice_number": "F-2024001",
    "status": "draft",
    "payment_link_url": None,
    "document_type": "invoice",
    "credited_invoice_id": None,
    **overrides,
  }


def failing_on(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, fragment: str, message: str) -> list[str]:
  """Make every statement containing `fragment` raise `message`; returns the statements that ran."""
  real = session.execute
  seen: list[str] = []

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    sql = str(statement)
    seen.append(sql)
    if fragment in sql:
      raise OperationalError(sql, {}, Exception(message))
    return await real(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  return seen


def recording(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> list[str]:
  return failing_on(monkeypatch, session, "\0never\0", "")


class TestMaybeCreatePaymentLinkForInvoice:
  async def test_returns_none_when_no_provider_extension_is_registered(
    self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, user: User, company: UUID, log: Log
  ) -> None:
    await set_enabled(session, user, company, True)
    statements = recording(monkeypatch, session)
    result = await maybe_create_payment_link_for_invoice(session, str(company), "user-1", eligible_invoice(), log)
    assert result is None
    # Without a provider the settings query never runs (core build stays DB-free).
    assert statements == []

  @pytest.mark.parametrize(
    "overrides",
    [
      pytest.param({"payment_link_url": "https://buy.stripe.com/x"}, id="a manually pasted link exists"),
      pytest.param({"payment_link_auto": False}, id="the per-invoice toggle is off"),
      pytest.param({"document_type": "proforma"}, id="the document is a proforma"),
      pytest.param({"credited_invoice_id": "orig-1"}, id="the document is a credit note"),
      pytest.param({"total": -500}, id="the document is a credit note imported without a link"),
    ],
  )
  async def test_skips_the_provider_when(self, overrides: dict[str, Any], session: AsyncSession, user: User, company: UUID, log: Log) -> None:
    await set_enabled(session, user, company, True)
    create = Provider()
    register_provider(create)
    result = await maybe_create_payment_link_for_invoice(session, str(company), "user-1", eligible_invoice(**overrides), log)
    assert result is None
    assert create.calls == []

  async def test_skips_the_provider_when_the_company_has_not_enabled_payment_links(self, session: AsyncSession, user: User, company: UUID, log: Log) -> None:
    await set_enabled(session, user, company, False)
    create = Provider()
    register_provider(create)
    result = await maybe_create_payment_link_for_invoice(session, str(company), "user-1", eligible_invoice(), log)
    assert result is None
    assert create.calls == []

  async def test_treats_a_missing_settings_row_as_disabled(self, session: AsyncSession, user: User, company: UUID, log: Log) -> None:
    create = Provider()
    register_provider(create)
    result = await maybe_create_payment_link_for_invoice(session, str(company), "user-1", eligible_invoice(), log)
    assert result is None
    assert create.calls == []

  async def test_fails_closed_no_link_no_throw_when_the_settings_read_throws(
    self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, user: User, company: UUID, log: Log
  ) -> None:
    await set_enabled(session, user, company, True)
    create = Provider()
    register_provider(create)
    failing_on(monkeypatch, session, "company_settings", "db down")
    result = await maybe_create_payment_link_for_invoice(session, str(company), "user-1", eligible_invoice(), log)
    assert result is None
    assert create.calls == []

  async def test_returns_the_provider_link_on_success(self, session: AsyncSession, user: User, company: UUID, log: Log) -> None:
    await set_enabled(session, user, company, True)
    create = Provider(result=LINK)
    register_provider(create)
    invoice = eligible_invoice()
    result = await maybe_create_payment_link_for_invoice(session, str(company), "user-1", invoice, log)
    assert result == {"ok": True, "url": "https://buy.stripe.com/test_abc", "externalId": "plink_1"}
    assert create.calls == [(session, str(company), "user-1", invoice)]

  async def test_treats_a_provider_none_not_eligible_as_no_link(self, session: AsyncSession, user: User, company: UUID, log: Log) -> None:
    await set_enabled(session, user, company, True)
    register_provider(Provider(result=None))
    assert await maybe_create_payment_link_for_invoice(session, str(company), "user-1", eligible_invoice(), log) is None

  async def test_never_throws_a_provider_failure_becomes_ok_false_reason(self, session: AsyncSession, user: User, company: UUID, log: Log) -> None:
    await set_enabled(session, user, company, True)
    register_provider(Provider(error=Exception("stripe down")))
    result = await maybe_create_payment_link_for_invoice(session, str(company), "user-1", eligible_invoice(), log)
    assert result == {"ok": False, "reason": "stripe down"}
    assert log.warnings


class TestApplyPaymentLinkToInvoice:
  async def test_is_a_no_op_when_no_provider_is_registered(
    self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, user: User, company: UUID, log: Log
  ) -> None:
    await set_enabled(session, user, company, True)
    invoice = eligible_invoice()
    statements = recording(monkeypatch, session)
    result = await apply_payment_link_to_invoice(session, str(company), "user-1", invoice, log)
    assert result == {"failure": None}
    assert statements == []
    assert invoice["payment_link_url"] is None

  async def test_is_a_no_op_when_the_company_has_not_enabled_payment_links(
    self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, user: User, company: UUID, log: Log
  ) -> None:
    await set_enabled(session, user, company, False)
    create = Provider()
    register_provider(create)
    invoice = eligible_invoice()
    statements = recording(monkeypatch, session)
    result = await apply_payment_link_to_invoice(session, str(company), "user-1", invoice, log)
    assert result == {"failure": None}
    assert create.calls == []
    assert not any("UPDATE invoices" in s for s in statements)
    assert invoice["payment_link_url"] is None

  async def test_persists_the_link_then_mirrors_it_onto_the_invoice_object(self, session: AsyncSession, user: User, company: UUID, log: Log) -> None:
    await set_enabled(session, user, company, True)
    register_provider(Provider(result=LINK))
    invoice_id = await insert_invoice(session, user, company)
    invoice = eligible_invoice(invoice_id)

    result = await apply_payment_link_to_invoice(session, str(company), "user-1", invoice, log)

    assert result == {"failure": None}
    row = (
      await session.execute(
        text("SELECT payment_link_url, stripe_payment_link_id FROM invoices WHERE id = :id AND company_id = :c"), {"id": invoice_id, "c": company}
      )
    ).one()
    assert tuple(row) == ("https://buy.stripe.com/test_abc", "plink_1")
    assert invoice["payment_link_url"] == "https://buy.stripe.com/test_abc"
    assert invoice["stripe_payment_link_id"] == "plink_1"

  async def test_persist_failure_returns_failure_and_does_not_mutate_the_invoice(
    self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, user: User, company: UUID, log: Log
  ) -> None:
    await set_enabled(session, user, company, True)
    register_provider(Provider(result=LINK))
    invoice = eligible_invoice()
    failing_on(monkeypatch, session, "UPDATE invoices", "row is locked")

    result = await apply_payment_link_to_invoice(
      session, str(company), "user-1", invoice, log, {"logPrefix": "invoices.send: ", "logContext": {"invoiceId": invoice["id"]}}
    )

    assert result == {"failure": "row is locked"}
    assert invoice["payment_link_url"] is None
    assert "stripe_payment_link_id" not in invoice
    assert log.warnings == [
      ("invoices.send: payment link created but not persisted; sending without it", ({"invoiceId": invoice["id"], "err": {"message": "row is locked"}},))
    ]

  async def test_provider_failure_returns_failure_reason_without_touching_the_db(
    self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, user: User, company: UUID, log: Log
  ) -> None:
    await set_enabled(session, user, company, True)
    register_provider(Provider(error=Exception("stripe down")))
    invoice = eligible_invoice()
    statements = recording(monkeypatch, session)
    result = await apply_payment_link_to_invoice(session, str(company), "user-1", invoice, log)
    assert result == {"failure": "stripe down"}
    assert not any("UPDATE invoices" in s for s in statements)
    assert invoice["payment_link_url"] is None

  async def test_passes_the_invoice_number_override_to_the_provider_without_mutating_the_invoice(
    self, session: AsyncSession, user: User, company: UUID, log: Log
  ) -> None:
    await set_enabled(session, user, company, True)
    create = Provider(result=LINK)
    register_provider(create)
    invoice = eligible_invoice(invoice_number=None)
    await apply_payment_link_to_invoice(session, str(company), "user-1", invoice, log, {"invoiceNumber": "F-2026-0042"})
    assert len(create.calls) == 1
    passed = create.calls[0]
    assert passed[:3] == (session, str(company), "user-1")
    assert passed[3]["invoice_number"] == "F-2026-0042"
    assert invoice["invoice_number"] is None


# bookkeeping's is_credit_note_document carries the TS body while its stub stands (integrations_core.delta.05):
# `!!invoice.credited_invoice_id || Number(invoice.total ?? 0) < 0`.
@pytest.mark.parametrize(
  ("invoice", "expected"),
  [
    ({"total": None}, False),
    ({}, False),
    ({"total": 0}, False),
    ({"total": "-1"}, True),
    ({"total": ""}, False),
    ({"total": "abc"}, False),
    ({"total": Decimal("-0.01")}, True),
    ({"total": 100.5}, False),
    ({"credited_invoice_id": "orig-1", "total": 500}, True),
    ({"credited_invoice_id": "", "total": 500}, False),
  ],
)
async def test_is_credit_note_document_reads_total_as_js_number(invoice: dict[str, Any], expected: bool) -> None:
  assert is_credit_note_document(invoice) is expected
