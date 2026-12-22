"""Port of src/lib/payments/__tests__/batch-attest.test.ts (9): the payment file path under the attest policy. An invoice
the policy requires attest for and has not got is left out (attest_required) of the preview and refused by the create, and
the unattested warning follows whether the company attests at all.

The policy, the settings and the invoices are rows. The attest gate's answers are purchasing's (stubs
api.supplier_invoices.attest_policy_read), faked with the TS's reads while they are. The batch service asks the gate from
banking.delta.10 (batch-service.ts), so until that row closes the cases are expected to fail."""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.supplier_invoices import attest_policy_read
from api.supplier_invoices import service as supplier_invoices_service
from api.tests.banking.cash_world import hidden
from api.tests.banking.test_payments_batch_service import insert_invoice, set_company
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.port_manifest import behind_pin
from api.transactions.payments.batch_service import create_supplier_payment_batch, plan_supplier_payment_batch, preview_supplier_payment_batch
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, behind_pin("files", "src/lib/payments/batch-service.ts", "the payment batch asks the attest gate")]


# src/lib/supplier-invoices/attest-policy-read.ts loadAttestPolicyOn / loadAttestPolicy, attest-policy.ts invoiceNeedsAttest
async def _policy(session: AsyncSession, company_id: Any) -> tuple[bool, Decimal | None]:
  row = (await session.execute(text("SELECT enabled, threshold_amount FROM company_attest_policies WHERE company_id = :c"), {"c": company_id})).one_or_none()
  return (row.enabled, row.threshold_amount) if row else (False, None)


async def _method(session: AsyncSession, company_id: Any) -> str | None:
  return (await session.execute(text("SELECT accounting_method FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one_or_none()


async def load_attest_blocked_invoice_ids(session: AsyncSession, company_id: Any, invoice_ids: Any) -> set[str]:
  enabled, threshold = await _policy(session, company_id)
  if not enabled or await _method(session, company_id) == "cash":
    return set()
  rows = await session.execute(
    text("SELECT id::text AS id, total FROM supplier_invoices WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[])) AND approved_at IS NULL"),
    {"c": company_id, "ids": [str(i) for i in invoice_ids]},
  )
  return {r.id for r in rows if threshold is None or r.total >= threshold}


async def load_company_attests_supplier_invoices(session: AsyncSession, company_id: Any) -> bool:
  try:
    async with session.begin_nested():
      return await _method(session, company_id) != "cash" and (await _policy(session, company_id))[0]
  except DBAPIError:
    return True


class World:
  def __init__(self, session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
    self.session, self.company_id, self.user_id = session, company_id, user_id
    self.unattested = self.attested = ""

  async def setup(self, *, policy: bool | None, threshold: int | None = None, method: str | None = "accrual") -> "World":
    if method is None:
      # A company without a setting: the column has a default, so "no setting" is its value read as None.
      await set_company(self.session, self.company_id)
    else:
      await set_company(self.session, self.company_id, accounting_method=method)
    if policy is not None:
      await self.session.execute(
        text("""INSERT INTO company_attest_policies (company_id, enabled, threshold_amount, attesters) VALUES (:c, :e, :t, ARRAY[CAST(:u AS uuid)])
                ON CONFLICT (company_id) DO UPDATE SET enabled = EXCLUDED.enabled, threshold_amount = EXCLUDED.threshold_amount"""),
        {"c": self.company_id, "e": policy, "t": threshold, "u": self.user_id},
      )
    if not self.unattested:
      self.unattested = await insert_invoice(self.session, self.company_id, self.user_id, status="registered", approved_at=None, supplier_invoice_number="F-1")
      self.attested = await insert_invoice(self.session, self.company_id, self.user_id, supplier_invoice_number="F-2")
    return self

  async def preview(self, *ids: str) -> dict[str, Any]:
    return await preview_supplier_payment_batch(self.session, self.company_id, {"ids": list(ids)})

  async def planned_warnings(self) -> list[list[str]]:
    planned = await plan_supplier_payment_batch(self.session, self.company_id, {"format": "pain001", "items": [{"supplier_invoice_id": self.unattested}]})
    assert planned["ok"], planned
    return planned["plan"]["warnings"]

  async def create(self) -> dict[str, Any]:
    return await create_supplier_payment_batch(
      self.session, self.company_id, self.user_id, {"format": "pain001", "items": [{"supplier_invoice_id": self.unattested}]}
    )

  def lines(self, preview: dict[str, Any]) -> list[tuple[str, list[str]]]:
    return [(line["id"], line["warnings"]) for line in preview["eligible"]]


@pytest.fixture
def w(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  fake_if_stubbed(monkeypatch, attest_policy_read, "load_attest_blocked_invoice_ids", load_attest_blocked_invoice_ids)
  fake_if_stubbed(monkeypatch, attest_policy_read, "load_company_attests_supplier_invoices", load_company_attests_supplier_invoices)
  return World(session, company, user.id)


@pytest.fixture
def no_rpc(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  calls: list[Any] = []

  async def rpc(*args: Any, **_kw: Any) -> None:
    calls.append(args)

  monkeypatch.setattr(supplier_invoices_service, "create_supplier_payment_batch", rpc)
  return calls


class TestPaymentFileUnderTheAttestPolicy:
  async def test_preview_leaves_out_the_invoice_that_waits_for_attest(self, w: World) -> None:
    await w.setup(policy=True)
    preview = await w.preview(w.unattested, w.attested)
    assert preview["excluded"] == [{"id": w.unattested, "reason": "attest_required"}]
    assert [line["id"] for line in preview["eligible"]] == [w.attested]

  async def test_create_refuses_the_invoice_that_waits_for_attest_before_the_rpc(self, w: World, no_rpc: list[Any]) -> None:
    await w.setup(policy=True)
    assert await w.create() == {"ok": False, "code": "ineligible", "details": [{"id": w.unattested, "reason": "attest_required"}]}
    assert no_rpc == []

  async def test_a_failed_policy_read_stops_the_preview_and_the_create(self, w: World, no_rpc: list[Any]) -> None:
    """It never reads as no policy."""
    await w.setup(policy=None)
    async with hidden(w.session, "company_attest_policies"):
      for call in (lambda: w.preview(w.unattested), w.create):
        with pytest.raises(DBAPIError, match="company_attest_policies"):
          async with w.session.begin_nested():
            await call()
    assert no_rpc == []

  async def test_policy_off_the_unattested_invoice_is_in_the_file_and_nothing_warns(self, w: World) -> None:
    for policy in (None, False):
      await w.setup(policy=policy)
      preview = await w.preview(w.unattested)
      assert preview["excluded"] == []
      assert "unattested" not in preview["eligible"][0]["warnings"]


# crm#1141: kontantmetoden has no attest step, so the warning sat on every one of its invoices in the betalfil dialog; the
# same holds for faktureringsmetoden without an attest policy on.
class TestTheUnattestedWarningFollowsTheAttestRule:
  async def test_kontantmetoden_preview_and_plan_carry_no_unattested_warning(self, w: World) -> None:
    await w.setup(policy=None, method="cash")
    preview = await w.preview(w.unattested, w.attested)
    assert preview["excluded"] == []
    assert w.lines(preview) == [(w.unattested, []), (w.attested, [])]
    assert await w.planned_warnings() == [[]]

  async def test_faktureringsmetoden_with_the_attest_policy_on_and_a_company_without_a_setting_the_warning_stays(self, w: World) -> None:
    """Below the policy's threshold the invoice is not held back, but the company still attests. The gate is asked: with
    the policy off the same line carries no warning."""
    for method in ("accrual", None):
      await w.setup(policy=True, threshold=10000, method=method)
      assert w.lines(await w.preview(w.unattested, w.attested)) == [(w.unattested, ["unattested"]), (w.attested, [])], method
      assert await w.planned_warnings() == [["unattested"]], method
    await w.setup(policy=False)
    assert w.lines(await w.preview(w.unattested)) == [(w.unattested, [])]

  async def test_kontantmetoden_with_the_attest_policy_on_nothing_is_left_out_and_nothing_warns(self, w: World) -> None:
    await w.setup(policy=True, method="cash")
    preview = await w.preview(w.unattested)
    assert preview["excluded"] == []
    assert preview["eligible"][0]["warnings"] == []

  async def test_faktureringsmetoden_without_an_attest_policy_preview_and_plan_carry_no_unattested_warning(self, w: World) -> None:
    await w.setup(policy=None)
    preview = await w.preview(w.unattested, w.attested)
    assert preview["excluded"] == []
    assert w.lines(preview) == [(w.unattested, []), (w.attested, [])]
    assert await w.planned_warnings() == [[]]

  async def test_a_failed_method_read_keeps_the_warning_it_never_blocks(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.setup(policy=None, method="cash")
    asked: list[Any] = []

    async def failed_read(_session: AsyncSession, company_id: Any) -> bool:
      asked.append(company_id)
      return True  # attestsSupplierInvoices' answer to a failed read (attest-policy-read.ts)

    monkeypatch.setattr(attest_policy_read, "load_company_attests_supplier_invoices", failed_read)
    preview = await w.preview(w.unattested)
    assert preview["eligible"][0]["warnings"] == ["unattested"]
    assert asked == [w.company_id]
