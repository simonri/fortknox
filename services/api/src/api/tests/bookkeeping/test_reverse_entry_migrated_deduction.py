"""lib/bookkeeping/__tests__/reverse-entry-migrated-deduction.test.ts (new at f55bc8614): reverse_entry's two hooks for
a migrated invoice's deduction reclassification (source_type rot_rut_reclassification). The begäran check runs before
anything is written or a voucher number drawn, the invoice revert after the storno is posted. The hooks themselves are
invoicing's (lib/invoices/__tests__/migrated-deduction-reversal.test.ts) and spied on here.
"""

from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.service import MigratedDeductionHeldByRequestError
from api.tests.bookkeeping.reverse_entry_harness import Reversal, insert_entry, make_reversal
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ENGINE_HEAD = behind_pin("files", "src/lib/bookkeeping/engine.ts", "reverseEntry runs the migrated-deduction hooks from REVERSAL_HOOKS")


@pytest_asyncio.fixture
async def rec(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Reversal:
  return await make_reversal(session, monkeypatch, spy_hooks=True)


async def reclassification(rec: Reversal, source_type: str = "rot_rut_reclassification", source_id: str | None = None) -> str:
  return await insert_entry(rec.session, rec.s, source_type, number=12, source_id=source_id, lines=(("1513", 3750, 0), ("1510", 0, 3750)))


class TestReverseEntryRotRutReclassification:
  @ENGINE_HEAD
  async def test_checks_the_begaran_before_writing_the_storno_and_reverts_the_invoice_after_the_storno_is_posted(self, rec: Reversal) -> None:
    invoice_id = str(uuid4())
    entry_id = await reclassification(rec, source_id=invoice_id)
    await rec.run(entry_id)
    for hook in ("assert_migrated_deduction_reversible", "sync_migrated_deduction_after_reversal"):
      [(session, company_id, entry)] = rec.calls[hook]
      assert session is rec.session
      assert company_id == str(rec.s.company_id)
      assert (entry["id"], entry["source_id"]) == (entry_id, invoice_id)
    assert "sync_rot_rut_reclaim_after_reversal" not in rec.calls
    # Nothing is written at the check; the storno is posted and the original reversed at the revert.
    assert rec.trace[0] == "assert_migrated_deduction_reversible(<session>, <company>, <original>) [posted/-]"
    assert "sync_migrated_deduction_after_reversal(<session>, <company>, <original>) [reversed/posted]" in rec.trace

  @ENGINE_HEAD
  async def test_does_not_reverse_when_a_begaran_holds_the_invoice_no_voucher_number_no_storno_no_revert(self, rec: Reversal) -> None:
    entry_id = await reclassification(rec, source_id=str(uuid4()))
    rec.fail_once["assert_migrated_deduction_reversible"] = MigratedDeductionHeldByRequestError("inv-1")
    with pytest.raises(MigratedDeductionHeldByRequestError):
      await rec.run(entry_id)
    await rec.assert_nothing_written()
    assert "sync_migrated_deduction_after_reversal" not in rec.calls

  @ENGINE_HEAD
  async def test_does_not_reverse_when_the_check_itself_fails(self, rec: Reversal) -> None:
    entry_id = await reclassification(rec, source_id=str(uuid4()))
    rec.fail_once["assert_migrated_deduction_reversible"] = RuntimeError("connection reset")
    with pytest.raises(RuntimeError, match="^connection reset$"):
      await rec.run(entry_id)
    await rec.assert_nothing_written()
    assert "sync_migrated_deduction_after_reversal" not in rec.calls

  async def test_leaves_other_vouchers_alone(self, rec: Reversal) -> None:
    await rec.run(await reclassification(rec, "manual"))
    assert await rec.state() == "reversed/posted"
    assert rec.calls == {}
