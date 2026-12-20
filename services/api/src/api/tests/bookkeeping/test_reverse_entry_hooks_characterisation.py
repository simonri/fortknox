"""lib/bookkeeping/__tests__/reverse-entry-hooks-characterisation.test.ts with its snapshot file (new at f55bc8614):
what reverse_entry runs, in order, for every journal entry source type.

- Before-hooks run after the chain-depth guard and before the storno's target check and any write, so a refusal spends
  no voucher number. The salary run check is skipped on Korrigera lönekörning's own stornos (salary_run_correction),
  the expense claim check on the storno of Ta bort on the claim (expense_claim_removal).
- After-hooks run after the CAS to 'reversed', the bank-row release and the engine's own releases, and before the
  emits. Nothing catches a hook's raise: it propagates, the storno stands and the emits are skipped.
- The storno of a correction runs, for the source type of the verifikat it corrects, only the hooks marked
  follows_correction, with the correction's own id. The engine's own source-typed releases stay off for it.
- correct_entry (storno plus rättelse) runs none of the hooks.

The snapshot's statement list becomes the hook, RPC and emit calls with the ledger's state at each one
(reverse_entry_harness.py); which columns a statement names is engine.test.ts's and storno-service.test.ts's.
"""

from typing import Any, get_args
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import storno_service
from api.bookkeeping.service import CannotReverseStornoError, CorrectionChainTooDeepError
from api.common.shared_types import JournalEntrySourceType
from api.tests.bookkeeping.reverse_entry_harness import LINKS, Reversal, insert_entry, make_reversal, replica
from api.tests.fixtures.pg import scalar
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ENGINE_HEAD = behind_pin("files", "src/lib/bookkeeping/engine.ts", "reverseEntry selects and runs REVERSAL_HOOKS")
STORNO_SERVICE_HEAD = behind_pin("files", "src/lib/core/bookkeeping/storno-service.ts", "correctEntry announces both commits before the correction")

SOURCE_TYPES: tuple[str, ...] = get_args(JournalEntrySourceType.__value__)
PAYMENT_SYNC = "sync_invoice_status_from_payment_entry"

BEFORE = {
  "rot_rut_reclassification": ("assert_migrated_deduction_reversible", "<original>"),
  "supplier_invoice_registered": ("assert_supplier_invoice_registration_reversible", "<entry>"),
  "invoice_created": ("assert_invoice_verifikat_reversible", "<entry>"),
  "salary_payment": ("assert_salary_run_verifikat_reversible", "<original>"),
  "expense_claim": ("assert_expense_claim_verifikat_reversible", "<entry>"),
}
"""The before-hook of each source type that has one, and the entry argument it gets."""

AFTER = {
  "invoice_paid": (PAYMENT_SYNC, "<original>"),
  "invoice_cash_payment": (PAYMENT_SYNC, "<original>"),
  "supplier_invoice_paid": (PAYMENT_SYNC, "<original>"),
  "supplier_invoice_cash_payment": (PAYMENT_SYNC, "<original>"),
  "rot_rut_reclaim": ("sync_rot_rut_reclaim_after_reversal", "<entry>"),
  "rot_rut_reclassification": ("sync_migrated_deduction_after_reversal", "<original>"),
  "supplier_invoice_registered": ("release_supplier_invoice_registration_after_reversal", "<entry>"),
}

ENGINE_RELEASES = {
  "opening_balance": "fiscal_periods",
  "year_end": "depreciation_schedules",
  "tax_account": "skattekonto_transactions",
  "system": "skattekonto_transactions",
}

# What the engine at the previous pin already does: the payment and reclaim mirrors, the IB link, the depreciation row.
BEHIND = {*BEFORE, "tax_account", "system"}
PAYMENT_TYPES = [t for t, (hook, _) in AFTER.items() if hook == PAYMENT_SYNC]
BEHIND_CORRECTIONS = {*PAYMENT_TYPES, "supplier_invoice_registered", "invoice_created", "salary_payment", "expense_claim"}


def per_source_type(types: list[str], behind: set[str]) -> list[Any]:
  return [pytest.param(t, marks=[ENGINE_HEAD] if t in behind else []) for t in types]


def call(hook: tuple[str, str], state: str) -> str:
  name, entry = hook
  return f"{name}(<session>, <company>, {entry}) [{state}]"


def happy_path(*, before: str | None = None, engine_release: str | None = None, after: str | None = None) -> list[str]:
  steps = [
    before,
    "release_reversed_entry_transactions [reversed/posted]",
    f"release {engine_release}" if engine_release else None,
    after,
    "emit journal_entry.committed [reversed/posted]",
    "emit journal_entry.reversed [reversed/posted]",
  ]
  return [step for step in steps if step is not None]


def expected_trace(source_type: str) -> list[str]:
  return happy_path(
    before=call(BEFORE[source_type], "posted/-") if source_type in BEFORE else None,
    engine_release=ENGINE_RELEASES.get(source_type),
    after=call(AFTER[source_type], "reversed/posted") if source_type in AFTER else None,
  )


@pytest_asyncio.fixture
async def rec(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Reversal:
  return await make_reversal(session, monkeypatch, spy_hooks=True)


async def original_of(rec: Reversal, source_type: str, **cols: Any) -> str:
  return await insert_entry(rec.session, rec.s, source_type, **{"source_id": str(uuid4()), **cols})


async def correction_of(rec: Reversal, root_type: str) -> tuple[str, dict[str, Any]]:
  """A posted correction (source_type 'correction', no source_id) of a reversed verifikat of `root_type`, and that
  verifikat's {id, source_type, source_id}. A storno root also names what it reversed, which the walk to the corrected
  verifikat does not follow."""
  root = {"source_type": root_type, "source_id": str(uuid4())}
  reversed_by_root = await insert_entry(rec.session, rec.s, "manual", number=2, status="reversed") if root_type == "storno" else None
  root["id"] = await insert_entry(rec.session, rec.s, root_type, number=3, source_id=root["source_id"], status="reversed", reverses_id=reversed_by_root)
  return await insert_entry(rec.session, rec.s, "correction", correction_of_id=root["id"]), root


class TestReversalHooksPerSourceType:
  async def test_the_source_types_are_accounteds(self) -> None:
    assert len(SOURCE_TYPES) == len(set(SOURCE_TYPES)) == 36

  @pytest.mark.parametrize("source_type", per_source_type([t for t in SOURCE_TYPES if t != "storno"], BEHIND))
  async def test_runs_the_steps_of_the_source_type_in_order(self, rec: Reversal, source_type: str) -> None:
    """The it.each snapshots and 'runs at most one after-hook per source type': the trace is exact."""
    await rec.run_linked(await original_of(rec, source_type))
    assert rec.trace == expected_trace(source_type)
    # The engine's own releases touch nothing else.
    assert rec.linked == set(LINKS) - {ENGINE_RELEASES.get(source_type)}

  async def test_refuses_a_storno(self, rec: Reversal) -> None:
    with pytest.raises(CannotReverseStornoError, match="^Cannot reverse a storno entry$"):
      await rec.run(await original_of(rec, "storno"))
    assert rec.trace == []
    await rec.assert_nothing_written()

  @ENGINE_HEAD
  async def test_runs_the_migrated_deduction_check_after_the_chain_depth_guard(self, rec: Reversal) -> None:
    chain: list[str | None] = [None]
    for number in range(11, 15):
      chain.append(await original_of(rec, "rot_rut_reclassification", number=number, correction_of_id=chain[-1]))
    shallow, deep = chain[2], chain[4]
    assert shallow and deep
    with pytest.raises(CorrectionChainTooDeepError):
      await rec.run(deep)
    assert rec.trace == []
    await rec.run(shallow)
    assert rec.trace == expected_trace("rot_rut_reclassification")

  @ENGINE_HEAD
  @pytest.mark.parametrize("source_type", list(BEFORE))
  async def test_runs_the_check_before_the_storno_target_check_and_a_refusal_writes_nothing(self, rec: Reversal, source_type: str) -> None:
    hook = BEFORE[source_type][0]
    entry_id = await original_of(rec, source_type)
    rec.fail_once[hook] = RuntimeError("refused")
    with pytest.raises(RuntimeError, match="^refused$"):
      await rec.run(entry_id)
    assert rec.trace == [call(BEFORE[source_type], "posted/-")]
    await rec.assert_nothing_written()
    # A date outside the fiscal year is the target check's refusal: the hook ran before it, and still nothing is written.
    with pytest.raises(Exception):  # noqa: B017
      await rec.run(entry_id, reversal_date="2027-02-01")
    assert rec.trace == [call(BEFORE[source_type], "posted/-")]
    await rec.assert_nothing_written()

  @ENGINE_HEAD
  @pytest.mark.parametrize(
    ("source_type", "own_option", "other_options"),
    [("salary_payment", "salary_run_correction", "expense_claim_removal"), ("expense_claim", "expense_claim_removal", "salary_run_correction")],
  )
  async def test_skips_the_check_on_the_stornos_of_its_own_module_flow_and_only_there(
    self, rec: Reversal, source_type: str, own_option: str, other_options: str
  ) -> None:
    hook = BEFORE[source_type][0]
    await rec.run(await original_of(rec, source_type), **{own_option: True})
    assert rec.trace == happy_path()
    # The other storno options leave the check in place.
    await rec.run(await original_of(rec, source_type, number=8), allow_deep_chain=True, collections_rebook=True, **{other_options: True})
    assert len(rec.calls[hook]) == 1

  @pytest.mark.parametrize(
    "source_type",
    per_source_type(["invoice_paid", "supplier_invoice_cash_payment", "rot_rut_reclaim", "rot_rut_reclassification", "supplier_invoice_registered"], BEHIND),
  )
  async def test_propagates_a_raise_from_the_after_hook_the_storno_stands_and_the_emits_are_skipped(self, rec: Reversal, source_type: str) -> None:
    rec.fail_once[AFTER[source_type][0]] = RuntimeError("mirror failed")
    with pytest.raises(RuntimeError, match="^mirror failed$"):
      await rec.run(await original_of(rec, source_type))
    assert await rec.state() == "reversed/posted"
    assert rec.trace == expected_trace(source_type)[:-2]


class TestTheStornoOfACorrection:
  """It runs the rules of the verifikat the correction corrects."""

  @staticmethod
  def expected(root: dict[str, Any], entry_id: str) -> list[str]:
    root_type = root["source_type"]
    if root_type in PAYMENT_TYPES:
      # The correction's id with the corrected verifikat's source columns, acting only on rows that name the correction.
      entry = {"id": entry_id, "source_type": root_type, "source_id": root["source_id"]}
      return happy_path(after=f"{PAYMENT_SYNC}(<session>, <company>, {entry!r}, None, {{'require_payment_row': True}}) [reversed/posted]")
    if root_type == "salary_payment":
      # The run stays on the verifikat the correction corrects, so the check reads it by that verifikat.
      corrected = {"id": root["id"], "source_type": root_type, "source_id": root["source_id"]}
      return happy_path(before=f"assert_corrected_salary_run_verifikat_reversible(<session>, <company>, {corrected!r}) [posted/-]")
    if root_type == "supplier_invoice_registered":
      return happy_path(before=call(BEFORE[root_type], "posted/-"), after=call(AFTER[root_type], "reversed/posted"))
    if root_type in ("invoice_created", "expense_claim"):
      return happy_path(before=call(BEFORE[root_type], "posted/-"))
    return happy_path()

  @pytest.mark.parametrize("root_type", per_source_type([t for t in SOURCE_TYPES if t != "correction"], BEHIND_CORRECTIONS))
  async def test_runs_the_hooks_that_follow_a_correction_and_no_other(self, rec: Reversal, root_type: str) -> None:
    """The snapshots, the payment, salary and supplier registration argument cases, and the engine's own source-typed
    releases staying off: the IB link, the depreciation row and the tax account row still name the correction."""
    entry_id, root = await correction_of(rec, root_type)
    await rec.run_linked(entry_id)
    assert rec.trace == self.expected(root, entry_id)
    assert rec.linked == set(LINKS)

  @ENGINE_HEAD
  @pytest.mark.parametrize(("root_type", "option"), [("expense_claim", "expense_claim_removal"), ("salary_payment", "salary_run_correction")])
  async def test_skips_the_check_on_the_module_flows_own_storno_of_a_corrected_verifikat(self, rec: Reversal, root_type: str, option: str) -> None:
    entry_id, _ = await correction_of(rec, root_type)
    await rec.run(entry_id, **{option: True})
    assert rec.hook_calls() == []
    assert rec.trace == happy_path()

  @ENGINE_HEAD
  async def test_refuses_before_any_write_when_a_followed_before_hook_refuses(self, rec: Reversal) -> None:
    entry_id, _ = await correction_of(rec, "invoice_created")
    rec.fail_once["assert_invoice_verifikat_reversible"] = RuntimeError("refused")
    with pytest.raises(RuntimeError, match="^refused$"):
      await rec.run(entry_id)
    assert rec.trace == [call(BEFORE["invoice_created"], "posted/-")]
    await rec.assert_nothing_written()


class TestCorrectEntryRunsNoReversalHook:
  @staticmethod
  async def correct(rec: Reversal, source_type: str) -> tuple[str, str]:
    rec.entry_id = await original_of(rec, source_type)
    result = await storno_service.correct_entry(
      rec.session,
      str(rec.s.company_id),
      str(rec.s.user_id),
      rec.entry_id,
      [{"account_number": "1930", "debit_amount": 100, "credit_amount": 0}, {"account_number": "3002", "debit_amount": 0, "credit_amount": 100}],
    )
    return rec.entry_id, result["corrected"]["id"]

  @pytest.mark.parametrize("source_type", ["invoice_paid", "rot_rut_reclaim", *BEFORE])
  async def test_runs_none(self, rec: Reversal, source_type: str) -> None:
    await self.correct(rec, source_type)
    assert rec.calls == {}
    assert rec.trace[-1] == "emit journal_entry.corrected [reversed/posted]"

  @STORNO_SERVICE_HEAD
  async def test_announces_both_commits_before_the_correction_once_the_original_is_reversed(self, rec: Reversal) -> None:
    """The snapshots' last three steps, the same for every source type."""
    await self.correct(rec, "invoice_paid")
    assert rec.trace == [
      "emit journal_entry.committed [reversed/posted]",
      "emit journal_entry.committed [reversed/posted]",
      "emit journal_entry.corrected [reversed/posted]",
    ]

  @pytest.mark.needs_stub("api.bookkeeping.correction_payment_relink.relink_payment_rows_to_entry")
  async def test_moves_the_payment_rows_of_an_original_that_no_payment_source_type_names(self, rec: Reversal, monkeypatch: pytest.MonkeyPatch) -> None:
    """A privately paid supplier invoice is paid by the verifikat of its utlägg, source_type 'expense_claim': its rows
    used to stay on the reversed original."""
    session, s = rec.session, rec.s
    supplier_invoice = str(uuid4())
    pointers = {
      "invoice_payments": "journal_entry_id",
      "supplier_invoice_payments": "journal_entry_id",
      "supplier_invoices": "payment_journal_entry_id",
    }
    insert_original = insert_entry

    async def with_payment_rows(*args: Any, **kwargs: Any) -> str:
      entry_id = await insert_original(*args, **kwargs)
      ids = {"u": s.user_id, "c": s.company_id, "je": entry_id}
      await replica(
        session,
        "INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id)"
        + " VALUES (:u, :c, gen_random_uuid(), DATE '2026-03-10', 100, :je)",
        **ids,
      )
      await replica(
        session,
        "INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, invoice_date, due_date, payment_journal_entry_id)"
        + " VALUES (:si, :u, :c, gen_random_uuid(), 1, DATE '2026-03-01', DATE '2026-04-01', :je)",
        si=supplier_invoice,
        **ids,
      )
      await replica(
        session,
        "INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, journal_entry_id)"
        + " VALUES (:u, :c, :si, DATE '2026-03-10', 100, :je)",
        si=supplier_invoice,
        **ids,
      )
      return entry_id

    monkeypatch.setitem(globals(), "insert_entry", with_payment_rows)
    _, corrected = await self.correct(rec, "expense_claim")
    moved = {t: await scalar(session, f"SELECT {column}::text FROM {t} WHERE company_id = :c", c=s.company_id) for t, column in pointers.items()}
    assert moved == dict.fromkeys(pointers, corrected)
