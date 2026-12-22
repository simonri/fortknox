"""Port of src/lib/reconciliation/__tests__/actions.test.ts (65 cases): matchPairs, unmatchLink, setItemIgnored.

The TS mocked the bank engine (manualLink, linkTransactionToVouchers, unlinkReconciliation),
getSkattekontoReconciliationStatus, skattekonto-link's four write helpers, the proposed bank rows, the two settlement
policies and the event bus; those are replaced here the same way. What it queued on the Supabase double (the
cash_accounts lookup, the dry run's batched row and verifikat reads, the bank row reads of unmatch/ignore) are real
rows in the database. "Never sends a malformed id" is asserted on the reads' parameters; the read-error cases raise the
TS's PostgREST error from the read.

The dry run's skattekonto amounts need skatteverket's evaluate_skattekonto_link and its siblings (needs_stub), and who
decided an ignore needs banking.delta.18's set_transaction_ignored (behind_pin).
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.db_error import DatabaseError
from api.events.bus import event_bus
from api.reconciliation import actions, db, items, ledger_settlement, skattekonto_split
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.skattekonto_reconciliation import SkattekontoReconciliationResult
from api.skatteverket import service as skatteverket
from api.skatteverket.service import SkattekontoLinkError
from api.tests.banking.conftest import replica
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_posted_journal_entry, scalar
from api.tests.port_manifest import behind_pin
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.fakes import install_fakes
from api.transactions.ignore import IgnoreDone
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

R1 = "22222222-2222-4222-8222-222222222222"
R2 = "33333333-3333-4333-8333-333333333333"
E1 = "44444444-4444-4444-8444-444444444444"
E2 = "55555555-5555-4555-8555-555555555555"
R3 = "77777777-7777-4777-8777-777777777777"
SETTLEMENT_ID = "66666666-6666-4666-8666-666666666666"
TYPO = "ecb5d7ef-e0d1-4da6-ab18-5651c2c8ec9b"

WHO_DECIDED = behind_pin("files", "src/lib/transactions/ignore.ts", "set_transaction_ignored does not take user_id")
DRY_RUN_AMOUNTS = pytest.mark.needs_stub("api.skatteverket.service.evaluate_skattekonto_link")


class Mocks:
  def __init__(self) -> None:
    self.link = Recorder()
    self.link_group = Recorder()
    self.unlink = Recorder()
    self.set_ignored = Recorder()
    self.manual_link = Recorder()
    self.link_to_vouchers = Recorder()
    self.unlink_reconciliation = Recorder()
    self.skv_status = Recorder()
    self.proposed_bank_rows = Recorder([])
    self.settle = Recorder()
    self.undo_settlement = Recorder()
    self.split = Recorder()
    self.release_skv_settlement = Recorder()
    self.undo_skv_settlement = Recorder()
    self.emit = Recorder()
    self.queue: dict[str, list[Any]] = {}

  def answer(self, name: str, *results: Any) -> None:
    """mockResolvedValueOnce / mockRejectedValueOnce, in order."""
    recorder: Recorder = getattr(self, name)
    pending = list(results)
    original = recorder.result

    async def call(*args: Any, **kwargs: Any) -> Any:
      recorder.calls.append((args, kwargs))
      value = pending.pop(0) if pending else original
      if isinstance(value, BaseException):
        raise value
      return value

    recorder.__call__ = call  # type: ignore[method-assign]
    setattr(self, f"_{name}_call", call)


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> Mocks:
  install_fakes(monkeypatch)
  m = Mocks()

  def bind(target: Any, attr: str, name: str) -> None:
    async def proxy(*args: Any, **kwargs: Any) -> Any:
      custom = getattr(m, f"_{name}_call", None)
      return await (custom(*args, **kwargs) if custom else getattr(m, name)(*args, **kwargs))

    monkeypatch.setattr(target, attr, proxy)

  bind(skatteverket, "link_skattekonto_row", "link")
  bind(skatteverket, "link_skattekonto_rows", "link_group")
  bind(skatteverket, "unlink_skattekonto_row", "unlink")
  bind(skatteverket, "set_skattekonto_row_ignored", "set_ignored")
  bind(bank, "manual_link", "manual_link")
  bind(bank, "link_transaction_to_vouchers", "link_to_vouchers")
  bind(bank, "unlink_reconciliation", "unlink_reconciliation")
  bind(skattekonto, "get_skattekonto_reconciliation_status", "skv_status")
  bind(event_bus, "emit", "emit")
  for module, attr, name in (
    (items, "read_proposed_bank_rows", "proposed_bank_rows"),
    (ledger_settlement, "settle_ledger_entries", "settle"),
    (ledger_settlement, "undo_ledger_settlement", "undo_settlement"),
    (skattekonto_split, "split_skattekonto_row", "split"),
    (skattekonto_split, "release_skattekonto_settlement_of", "release_skv_settlement"),
    (skattekonto_split, "undo_skattekonto_settlement", "undo_skv_settlement"),
  ):
    bind(module, attr, name)
  return m


def emitted(m: Mocks) -> list[tuple[str, dict[str, Any]]]:
  return [(call[0][0].type, call[0][0].payload.to_wire()) for call in m.emit.calls]


async def cash_account(session: AsyncSession, s: Seeded, ledger: str = "1930") -> str:
  cid = uuid4()
  await session.execute(
    text(
      "INSERT INTO cash_accounts (id, company_id, ledger_account, currency, is_primary, enabled, source) VALUES (:id, :c, :l, 'SEK', false, true, 'manual')"
    ),
    {"id": cid, "c": s.company_id, "l": ledger},
  )
  return str(cid)


async def bank_row(
  session: AsyncSession,
  s: Seeded,
  row_id: str,
  *,
  journal_entry_id: str | None = None,
  is_ignored: bool = False,
  amount: Any = 1000,
  cash_account_id: str | None = None,
) -> str:
  await session.execute(
    text("""
      INSERT INTO transactions (id, company_id, user_id, currency, amount, date, description, journal_entry_id, is_ignored, category, cash_account_id)
      VALUES (:id, :c, :u, 'SEK', :amount, DATE '2026-06-01', 'Bank', :je, :ign, 'uncategorized', :cash)
    """),
    {"id": row_id, "c": s.company_id, "u": s.user_id, "je": journal_entry_id, "ign": is_ignored, "amount": Decimal(str(amount)), "cash": cash_account_id},
  )
  return row_id


async def junction(session: AsyncSession, s: Seeded, tx: str, je: str, role: str = "bank_line") -> None:
  await session.execute(
    text("""
      INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
      VALUES (:u, :c, :t, :je, 100, :role)
    """),
    {"u": s.user_id, "c": s.company_id, "t": tx, "je": je, "role": role},
  )


async def posted(session: AsyncSession, s: Seeded, number: int, *lines: Line) -> str:
  """A posted verifikat A<number>; default lines put 1000 in on 1930."""
  return str(await insert_posted_journal_entry(session, s, voucher_number=number, **({"lines": lines} if lines else {})))


async def reversed_entry(session: AsyncSession, s: Seeded, number: int) -> str:
  """correctEntry's end state: the original reversed by a storno."""
  original = await insert_posted_journal_entry(session, s, voucher_number=number)
  storno = await insert_posted_journal_entry(session, s, voucher_number=number + 1000, source_type="storno", reverses_id=original)
  await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :o"), {"s": storno, "o": original})
  return str(original)


async def skv_row(session: AsyncSession, s: Seeded, row_id: str, amount: Any = 1000, *, journal_entry_id: str | None = None, status: str = "booked") -> str:
  await session.execute(
    text("""
      INSERT INTO skattekonto_transactions (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status, journal_entry_id)
      VALUES (:id, :c, :k, DATE '2026-06-01', 'Inbetalning', :amount, :status, :je)
    """),
    {"id": row_id, "c": s.company_id, "k": row_id, "amount": Decimal(str(amount)), "status": status, "je": journal_entry_id},
  )
  return row_id


def status_with(proposed: list[dict[str, Any]]) -> SkattekontoReconciliationResult:
  return SkattekontoReconciliationResult(status={}, items={"proposed": proposed})


def one_to_one(journal_entry_id: str, confidence: float) -> dict[str, Any]:
  return {
    "journal_entry_id": journal_entry_id,
    "voucher_number": None,
    "voucher_series": None,
    "entry_date": "2026-03-02",
    "description": "",
    "entry_status": "posted",
    "confidence": confidence,
    "reasons": ["auto_date_range"],
  }


def sum_set(journal_entry_ids: list[str], confidence: float, reason: str) -> dict[str, Any]:
  return {
    **one_to_one(journal_entry_ids[0], confidence),
    "reasons": [reason],
    "vouchers": [
      {"journal_entry_id": i, "voucher_number": n, "voucher_series": "A", "entry_date": "2026-03-05", "description": f"Verifikat {n}", "amount": 100}
      for n, i in enumerate(journal_entry_ids, 1)
    ],
  }


def proposed_row(transaction_id: str, date: str, method: str | None, proposal: dict[str, Any]) -> dict[str, Any]:
  return {"transaction_id": transaction_id, "date": date, "method": method, "proposal": proposal}


async def match(session: AsyncSession, s: Seeded, account_key: str, input_: dict[str, Any], *, dry_run: bool = False) -> actions.MatchPairsResult:
  result = await actions.match_pairs(session, s.company_id, s.user_id, account_key, input_, dry_run=dry_run)
  assert result is not None
  return result


class TestMatchPairs:
  async def test_returns_none_for_an_unknown_or_manual_account_key(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    assert await actions.match_pairs(session, tenant.company_id, tenant.user_id, "nope", {"pairs": []}) is None
    assert await actions.match_pairs(session, tenant.company_id, tenant.user_id, "manual:1910", {"pairs": []}) is None

  async def test_links_skattekonto_pairs_groups_n_to_1_and_emits_one_event_per_row(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.answer(
      "link", {"skattekonto_transaction_id": R1, "journal_entry_id": E1, "via": "line"}, SkattekontoLinkError("redan kopplat", "ENTRY_ALREADY_LINKED")
    )
    mocks.answer("link_group", {"journal_entry_id": E2, "via": "entry_total", "skattekonto_transaction_ids": [R1, R2]})
    result = await actions.match_pairs(
      session,
      tenant.company_id,
      tenant.user_id,
      "skattekonto",
      {
        "pairs": [
          {"external_ids": [R1], "journal_entry_ids": [E1]},
          {"external_ids": [R2], "journal_entry_ids": [E1]},
          {"external_ids": [R1, R2], "journal_entry_ids": [E2]},
          # N:M has no shape on any account.
          {"external_ids": [R1, R2], "journal_entry_ids": [E1, E2]},
        ]
      },
    )
    assert result is not None
    assert (result.dry_run, result.considered) == (False, 4)
    assert result.applied == [
      {"external_id": R1, "journal_entry_id": E1, "via": "line"},
      {"external_id": R1, "journal_entry_id": E2, "via": "entry_total"},
      {"external_id": R2, "journal_entry_id": E2, "via": "entry_total"},
    ]
    assert [s["code"] for s in result.skipped] == ["ALREADY_LINKED", "UNSUPPORTED_PAIR_SHAPE"]
    assert "en händelse mot flera verifikat" in result.skipped[1]["message"]
    assert mocks.split.calls == []
    assert mocks.link_to_vouchers.calls == []
    args, kwargs = mocks.link_group.calls[0]
    assert (args[1], args[2], args[3], kwargs) == (tenant.company_id, [R1, R2], E2, {"account": "1630"})
    events = emitted(mocks)
    assert len(events) == 3
    assert events[0][0] == "reconciliation.matched"
    assert {k: events[0][1][k] for k in ("accountKey", "externalId", "journalEntryId", "method")} == {
      "accountKey": "skattekonto",
      "externalId": R1,
      "journalEntryId": E1,
      "method": "manual",
    }

  async def test_links_a_bank_n_to_1_group_per_transaction_and_reports_partial_failures(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant, "1930")
    mocks.answer(
      "manual_link",
      {"success": True},
      {"success": False, "error": "Transaktionen är redan kopplad till en verifikation.", "code": "TRANSACTION_ALREADY_LINKED"},
    )
    result = await actions.match_pairs(
      session, tenant.company_id, tenant.user_id, f"bank:{cash}", {"pairs": [{"external_ids": [R1, R2], "journal_entry_ids": [E1]}]}
    )
    assert result is not None
    assert (result.dry_run, result.considered) == (False, 1)
    assert result.applied == [{"external_id": R1, "journal_entry_id": E1}]
    assert result.skipped == [
      {"pair": {"external_ids": [R2], "journal_entry_ids": [E1]}, "code": "ALREADY_LINKED", "message": "Transaktionen är redan kopplad till en verifikation."}
    ]
    assert len(mocks.emit.calls) == 1

  @DRY_RUN_AMOUNTS
  async def test_dry_run_resolves_proposals_into_pairs_without_writing(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    e1 = await posted(session, tenant, 7, Line("1630", debit_amount=5000), Line("1930", credit_amount=5000))
    await skv_row(session, tenant, R1, 5000)
    mocks.skv_status.result = status_with(
      [{"item_id": R1, "proposal": {"journal_entry_id": e1, "confidence": 0.95}}, {"item_id": R2, "proposal": {"journal_entry_id": E2, "confidence": 0.8}}]
    )
    result = await actions.match_pairs(
      session, tenant.company_id, tenant.user_id, "skattekonto", {"use_proposals": True, "confidence_threshold": 0.9}, dry_run=True
    )
    assert result is not None
    assert (result.dry_run, result.considered) == (True, 1)
    # Which pair; how it settles (via) is test_an_exact_pair_previews_how_it_settles_and_no_remainder's.
    assert [(a["external_id"], a["journal_entry_id"]) for a in result.applied] == [(R1, e1)]
    assert mocks.link.calls == []
    assert mocks.emit.calls == []

  async def test_turns_a_combined_skattekonto_proposal_into_one_group_pair(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """crm#128."""
    mocks.skv_status.result = status_with(
      [
        {"item_id": R1, "proposal": {"journal_entry_id": E1, "confidence": 0.9, "external_ids": [R1, R2]}},
        {"item_id": R2, "proposal": {"journal_entry_id": E1, "confidence": 0.9, "external_ids": [R1, R2]}},
      ]
    )
    mocks.link_group.result = {"journal_entry_id": E1, "via": "line", "skattekonto_transaction_ids": [R1, R2]}
    result = await actions.match_pairs(session, tenant.company_id, tenant.user_id, "skattekonto", {"use_proposals": True})
    assert result is not None
    assert result.considered == 1
    args, kwargs = mocks.link_group.calls[0]
    assert (args[1], args[2], args[3], kwargs) == (tenant.company_id, [R1, R2], E1, {"account": "1630"})
    assert mocks.link.calls == []
    assert [a["external_id"] for a in result.applied] == [R1, R2]

  async def test_links_bank_pairs_through_manual_link_with_the_account_ledger_number(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant, "1931")
    mocks.manual_link.result = {"success": True}
    result = await actions.match_pairs(
      session, tenant.company_id, tenant.user_id, f"bank:{cash}", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1]}]}
    )
    args, kwargs = mocks.manual_link.calls[0]
    assert (args[1], args[2], args[3], args[4], args[5]) == (tenant.company_id, R1, E1, tenant.user_id, "1931")
    # A pair the caller named takes the row's underlag onto the verifikat (crm#1101).
    assert kwargs == {"anchor_underlag": True, "link_basis": {"basis": "user_confirmed"}}
    assert result is not None
    assert len(result.applied) == 1

  async def test_anchors_the_underlag_on_named_bank_pairs_only_never_on_bulk_proposals(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """crm#1101: anchoring cannot be undone by Koppla bort, so a guessed pair leaves the receipt on the row."""
    cash = await cash_account(session, tenant)
    mocks.proposed_bank_rows.result = [proposed_row(R2, "2026-03-02", None, one_to_one(E2, 0.95))]
    mocks.manual_link.result = {"success": True}
    result = await match(session, tenant, f"bank:{cash}", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1]}], "use_proposals": True})
    assert result.applied == [{"external_id": R1, "journal_entry_id": E1}, {"external_id": R2, "journal_entry_id": E2}]
    (named, named_options), (bulk, bulk_options) = mocks.manual_link.calls
    assert (named[2], named[3], named_options) == (R1, E1, {"anchor_underlag": True, "link_basis": {"basis": "user_confirmed"}})
    # A proposal applied in bulk: the matcher chose it, its score is the evidence.
    assert (bulk[2], bulk[3], bulk_options) == (
      R2,
      E2,
      {"anchor_underlag": False, "link_basis": {"basis": "rule_amount_date", "evidence": {"rule_id": "reconciliation_proposal", "score": 0.95}}},
    )

  async def test_splits_one_bank_transaction_over_several_verifikat(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """1:N, #1553: no allocations given, so every slice is left None for the engine to default."""
    cash = await cash_account(session, tenant, "1930")
    mocks.link_to_vouchers.result = {"success": True, "allocations": [{"journal_entry_id": E1, "amount": -500}, {"journal_entry_id": E2, "amount": -300}]}
    result = await actions.match_pairs(
      session, tenant.company_id, tenant.user_id, f"bank:{cash}", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1, E2]}]}
    )
    args, kwargs = mocks.link_to_vouchers.calls[0]
    assert (args[1], args[2], args[4], args[5]) == (tenant.company_id, R1, tenant.user_id, "1930")
    assert args[3] == [{"journal_entry_id": E1, "amount": None}, {"journal_entry_id": E2, "amount": None}]
    assert kwargs == {"dry_run": False}
    assert mocks.manual_link.calls == []
    assert result is not None
    assert result.applied == [
      {"external_id": R1, "journal_entry_id": E1, "allocated_amount": -500},
      {"external_id": R1, "journal_entry_id": E2, "allocated_amount": -300},
    ]
    assert result.skipped == []
    events = emitted(mocks)
    assert len(events) == 2
    assert events[1][0] == "reconciliation.matched"
    assert (events[1][1]["accountKey"], events[1][1]["externalId"], events[1][1]["journalEntryId"]) == (f"bank:{cash}", R1, E2)

  async def test_hands_a_split_over_more_than_50_verifikat_to_the_engine_which_owns_the_cap(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """crm#1144."""
    cash = await cash_account(session, tenant)
    ids = [f"je-rut-{i}" for i in range(138)]
    mocks.link_to_vouchers.result = {"success": True, "allocations": [{"journal_entry_id": i, "amount": 500} for i in ids]}
    result = await match(session, tenant, f"bank:{cash}", {"pairs": [{"external_ids": [R1], "journal_entry_ids": ids}]})
    assert len(mocks.link_to_vouchers.calls) == 1
    assert len(mocks.link_to_vouchers.calls[0][0][3]) == 138
    assert result.skipped == []
    assert len(result.applied) == 138

  async def test_forwards_explicit_allocations_refuses_a_wrong_set_and_never_writes_on_dry_run(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    cash = await cash_account(session, tenant, "1931")
    mocks.link_to_vouchers.result = {"success": True, "allocations": [{"journal_entry_id": E1, "amount": -450}, {"journal_entry_id": E2, "amount": -350}]}
    result = await actions.match_pairs(
      session,
      tenant.company_id,
      tenant.user_id,
      f"bank:{cash}",
      {
        "pairs": [
          {
            "external_ids": [R1],
            "journal_entry_ids": [E1, E2],
            "allocations": [{"journal_entry_id": E1, "amount": -450}, {"journal_entry_id": E2, "amount": -350}],
          },
          # Names a verifikat outside the pair: refused before the engine.
          {"external_ids": [R2], "journal_entry_ids": [E1, E2], "allocations": [{"journal_entry_id": E1, "amount": -800}]},
          # N:M has no engine shape on either account kind.
          {"external_ids": [R1, R2], "journal_entry_ids": [E1, E2]},
        ]
      },
      dry_run=True,
    )
    assert len(mocks.link_to_vouchers.calls) == 1
    args, kwargs = mocks.link_to_vouchers.calls[0]
    assert args[3] == [{"journal_entry_id": E1, "amount": -450}, {"journal_entry_id": E2, "amount": -350}]
    assert (args[5], kwargs) == ("1931", {"dry_run": True})
    assert result is not None
    assert len(result.applied) == 2
    assert [s["code"] for s in result.skipped] == ["UNSUPPORTED_PAIR_SHAPE", "UNSUPPORTED_PAIR_SHAPE"]
    assert "allocations" in result.skipped[0]["message"]
    assert mocks.emit.calls == []

  async def test_a_refused_split_is_one_pair_not_closed_skip(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """All or nothing."""
    cash = await cash_account(session, tenant, "1930")
    mocks.link_to_vouchers.result = {"success": False, "error": "Fördelningen (-700) stämmer inte med transaktionens belopp (-800).", "code": "NOT_SETTLED"}
    result = await actions.match_pairs(
      session, tenant.company_id, tenant.user_id, f"bank:{cash}", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1, E2]}]}
    )
    assert result is not None
    assert result.applied == []
    assert result.skipped == [
      {
        "pair": {"external_ids": [R1], "journal_entry_ids": [E1, E2]},
        "code": "PAIR_NOT_CLOSED",
        "message": "Fördelningen (-700) stämmer inte med transaktionens belopp (-800).",
      }
    ]
    assert mocks.emit.calls == []

  async def test_a_failed_bank_link_is_a_skip_not_a_throw(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant, "1930")
    mocks.manual_link.result = {"success": False, "error": "Verifikationen saknar rad på 1930", "code": "NOT_SETTLED"}
    result = await actions.match_pairs(
      session, tenant.company_id, tenant.user_id, f"bank:{cash}", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1]}]}
    )
    assert result is not None
    assert (result.skipped[0]["code"], result.skipped[0]["message"]) == ("PAIR_NOT_CLOSED", "Verifikationen saknar rad på 1930")

  async def test_maps_every_manual_link_refusal_to_its_own_skip_code(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """Feedback seq 740266: a missing verifikat read as PAIR_NOT_CLOSED."""
    cash = await cash_account(session, tenant, "1930")
    cases = [
      ("TRANSACTION_NOT_FOUND", "NOT_FOUND"),
      ("TRANSACTION_OTHER_ACCOUNT", "NOT_FOUND"),
      ("TRANSACTION_IGNORED", "ROW_IGNORED"),
      ("TRANSACTION_ALREADY_LINKED", "ALREADY_LINKED"),
      ("ENTRY_NOT_FOUND", "ENTRY_NOT_FOUND"),
      ("ENTRY_NOT_POSTED", "ENTRY_NOT_FOUND"),
      ("ENTRY_REVERSED", "ENTRY_REVERSED"),
      ("NOT_SETTLED", "PAIR_NOT_CLOSED"),
      ("LINK_RACE", "LINK_RACE"),
      ("BANK_ANCHOR_REFUSED", "BANK_ANCHOR_REFUSED"),
      ("OVER_ALLOCATED", "PAIR_NOT_CLOSED"),
      # Its own code: the remedy is a verifikat of the row's own, not a residual (GitHub #3507).
      ("VOUCHER_BANK_LEG_CONSUMED", "VOUCHER_BANK_LEG_CONSUMED"),
      ("WRITE_FAILED", "UNKNOWN"),
    ]
    for engine_code, skip_code in cases:
      mocks.manual_link.result = {"success": False, "error": f"refused: {engine_code}", "code": engine_code}
      result = await actions.match_pairs(
        session, tenant.company_id, tenant.user_id, f"bank:{cash}", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1]}]}
      )
      assert result is not None
      assert result.skipped == [{"pair": {"external_ids": [R1], "journal_entry_ids": [E1]}, "code": skip_code, "message": f"refused: {engine_code}"}], (
        engine_code
      )
    # A refusal without a code (an older engine) is honest about not knowing.
    mocks.manual_link.result = {"success": False, "error": "något"}
    result = await actions.match_pairs(
      session, tenant.company_id, tenant.user_id, f"bank:{cash}", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1]}]}
    )
    assert result is not None
    assert result.skipped[0]["code"] == "UNKNOWN"

  async def test_a_split_the_bank_anchor_guard_refused_is_bank_anchor_refused_not_unknown(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """Agent feedback seq 853921, 877706."""
    cash = await cash_account(session, tenant)
    mocks.link_to_vouchers.result = {
      "success": False,
      "error": "Kopplingen nekades: verifikationen bokför inte beloppet på bankkontot åt samma håll som transaktionen.",
      "code": "BANK_ANCHOR_REFUSED",
    }
    pair = {
      "external_ids": [R1],
      "journal_entry_ids": [E1, E2],
      "allocations": [{"journal_entry_id": E1, "amount": -120}, {"journal_entry_id": E2, "amount": 20}],
    }
    result = await match(session, tenant, f"bank:{cash}", {"pairs": [pair]})
    assert result.applied == []
    assert [s["code"] for s in result.skipped] == ["BANK_ANCHOR_REFUSED"]
    assert result.skipped[0]["message"].startswith("Kopplingen nekades")

  async def test_maps_a_refused_split_the_same_way(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """A missing verifikat is ENTRY_NOT_FOUND, a bank row already matched ALREADY_LINKED."""
    cash = await cash_account(session, tenant, "1930")
    mocks.answer(
      "link_to_vouchers",
      {"success": False, "error": f"Verifikationen {E2} kunde inte hittas.", "code": "ENTRY_NOT_FOUND"},
      {"success": False, "error": "Transaktionen är redan matchad mot en faktura.", "code": "TRANSACTION_ALREADY_LINKED"},
    )
    result = await actions.match_pairs(
      session,
      tenant.company_id,
      tenant.user_id,
      f"bank:{cash}",
      {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1, E2]}, {"external_ids": [R2], "journal_entry_ids": [E1, E2]}]},
      dry_run=True,
    )
    assert result is not None
    assert result.applied == []
    assert [s["code"] for s in result.skipped] == ["ENTRY_NOT_FOUND", "ALREADY_LINKED"]
    assert E2 in result.skipped[0]["message"]

  async def test_links_the_sum_matched_proposals_as_one_1_to_n_pair_each_at_the_same_threshold(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    """crm#1668: the proposals list_reconciliation_items shows."""
    cash = await cash_account(session, tenant)
    mocks.proposed_bank_rows.result = [
      proposed_row(R2, "2026-03-05", "exact_sum_same_date", sum_set([E2, R3], 0.95, "exact_sum_same_date")),
      proposed_row(R1, "2026-03-02", "auto_date_range", one_to_one(E1, 0.95)),
      proposed_row("tx-window", "2026-03-04", "exact_sum_within_window", sum_set([E1, R3], 0.85, "exact_sum_within_window")),
    ]
    mocks.manual_link.result = {"success": True}
    mocks.link_to_vouchers.result = {"success": True, "allocations": [{"journal_entry_id": E2, "amount": 600}, {"journal_entry_id": R3, "amount": 400}]}
    result = await match(session, tenant, f"bank:{cash}", {"use_proposals": True, "confidence_threshold": 0.9})
    args, _ = mocks.proposed_bank_rows.calls[0]
    assert (args[1], str(args[2])) == (tenant.company_id, cash)
    # 0.85 is below the threshold, as list_reconciliation_items shows it.
    assert result.considered == 2
    args, kwargs = mocks.manual_link.calls[0]
    assert (args[2], args[3], args[5]) == (R1, E1, "1930")
    assert kwargs == {"anchor_underlag": False, "link_basis": {"basis": "rule_amount_date", "evidence": {"rule_id": "auto_date_range", "score": 0.95}}}
    args, kwargs = mocks.link_to_vouchers.calls[0]
    assert (args[2], args[3], args[5], kwargs) == (
      R2,
      [{"journal_entry_id": E2, "amount": None}, {"journal_entry_id": R3, "amount": None}],
      "1930",
      {"dry_run": False},
    )
    assert result.applied == [
      {"external_id": R1, "journal_entry_id": E1},
      {"external_id": R2, "journal_entry_id": E2, "allocated_amount": 600},
      {"external_id": R2, "journal_entry_id": R3, "allocated_amount": 400},
    ]
    assert result.skipped == []

  async def test_takes_a_sum_matched_proposal_below_the_floor_when_the_threshold_lets_it_in(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant)
    mocks.proposed_bank_rows.result = [proposed_row(R1, "2026-03-04", "exact_sum_within_window", sum_set([E1, E2], 0.85, "exact_sum_within_window"))]
    mocks.link_to_vouchers.result = {"success": True, "allocations": [{"journal_entry_id": E1, "amount": 1}, {"journal_entry_id": E2, "amount": 2}]}
    none = await match(session, tenant, f"bank:{cash}", {"use_proposals": True, "confidence_threshold": 0.9}, dry_run=True)
    assert none.considered == 0
    some = await match(session, tenant, f"bank:{cash}", {"use_proposals": True, "confidence_threshold": 0.8})
    assert some.considered == 1
    assert len(mocks.link_to_vouchers.calls) == 1

  async def test_set_confidence_threshold_floors_only_the_sum_matched_sets(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """The page button, crm#1668: a weak 1:1 proposal still links."""
    cash = await cash_account(session, tenant)
    mocks.proposed_bank_rows.result = [
      proposed_row(R1, "2026-03-02", "auto_date_range", one_to_one(E1, 0.75)),
      proposed_row(R2, "2026-03-05", "exact_sum_same_date", sum_set([E2, R3], 0.95, "exact_sum_same_date")),
      proposed_row("tx-window", "2026-03-04", "exact_sum_within_window", sum_set([E1, R3], 0.85, "exact_sum_within_window")),
    ]
    mocks.manual_link.result = {"success": True}
    mocks.link_to_vouchers.result = {"success": True, "allocations": [{"journal_entry_id": E2, "amount": 600}, {"journal_entry_id": R3, "amount": 400}]}
    result = await match(session, tenant, f"bank:{cash}", {"use_proposals": True, "set_confidence_threshold": 0.9})
    assert result.considered == 2
    assert len(mocks.manual_link.calls) == 1
    assert [call[0][2] for call in mocks.link_to_vouchers.calls] == [R2]
    assert "tx-window" not in [a["external_id"] for a in result.applied]

  async def test_answers_nothing_to_link_for_an_account_that_is_not_the_companys(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.proposed_bank_rows.result = None
    result = await match(session, tenant, f"bank:{uuid4()}", {"use_proposals": True}, dry_run=True)
    assert (result.considered, result.applied, result.skipped) == (0, [], [])


SETTLEMENT = {
  "settlement_id": SETTLEMENT_ID,
  "account_number": "1930",
  "entries": [
    {"journal_entry_id": E1, "voucher_series": "A", "voucher_number": 12, "entry_date": "2026-03-18", "amount": -1250},
    {"journal_entry_id": E2, "voucher_series": "A", "voucher_number": 31, "entry_date": "2026-04-21", "amount": 1250},
  ],
}
LEDGER_ONLY: dict[str, Any] = {"external_ids": [], "journal_entry_ids": [E1, E2]}


class TestMatchPairsLedgerOnly:
  """crm#1074: verifikat with no outside row, settled against each other."""

  async def test_hands_a_pair_without_outside_rows_to_the_settlement_policy(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """Reported in settled, not applied: nothing was linked to a bank row and no link event went out."""
    cash = await cash_account(session, tenant)
    mocks.settle.result = {"ok": True, "settlement": SETTLEMENT}
    result = await match(session, tenant, f"bank:{cash}", {"pairs": [LEDGER_ONLY]})
    args, kwargs = mocks.settle.calls[0]
    assert (args[1:], kwargs) == ((tenant.company_id, tenant.user_id, f"bank:{cash}", [E1, E2]), {"dry_run": False})
    assert result.as_dict() == {"dry_run": False, "considered": 1, "applied": [], "settled": [SETTLEMENT], "skipped": []}
    assert mocks.manual_link.calls == []
    assert mocks.link_to_vouchers.calls == []
    assert mocks.emit.calls == []

  async def test_previews_through_the_same_policy_on_a_dry_run_without_the_pair_fact_reads(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    cash = await cash_account(session, tenant)
    mocks.settle.result = {"ok": True, "settlement": {**SETTLEMENT, "settlement_id": None}}
    reads = Recorder([])
    monkeypatch.setattr(db, "rows", reads)
    result = await match(session, tenant, f"bank:{cash}", {"pairs": [LEDGER_ONLY]}, dry_run=True)
    assert mocks.settle.calls[0][1] == {"dry_run": True}
    assert result.settled == [{**SETTLEMENT, "settlement_id": None}]
    assert reads.calls == []

  async def test_reports_a_refusal_as_a_skipped_pair_and_keeps_linking_the_other_pairs(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant)
    mocks.settle.result = {"ok": False, "code": "PAIR_NOT_CLOSED", "message": "Verifikaten tar inte ut varandra."}
    mocks.manual_link.result = {"success": True}
    result = await match(session, tenant, f"bank:{cash}", {"pairs": [LEDGER_ONLY, {"external_ids": [R1], "journal_entry_ids": [E1]}]})
    assert result.settled == []
    assert result.skipped == [{"pair": LEDGER_ONLY, "code": "PAIR_NOT_CLOSED", "message": "Verifikaten tar inte ut varandra."}]
    assert result.applied == [{"external_id": R1, "journal_entry_id": E1}]

  async def test_refuses_allocations_on_a_pair_without_an_outside_row_before_the_policy_runs(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant)
    pair = {**LEDGER_ONLY, "allocations": [{"journal_entry_id": E1, "amount": -1250}, {"journal_entry_id": E2, "amount": 1250}]}
    result = await match(session, tenant, f"bank:{cash}", {"pairs": [pair]})
    assert [s["code"] for s in result.skipped] == ["UNSUPPORTED_PAIR_SHAPE"]
    assert mocks.settle.calls == []

  async def test_forwards_the_skattekonto_key_too(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """The policy, not the door, decides which accounts can settle."""
    mocks.settle.result = {"ok": False, "code": "UNSUPPORTED_PAIR_SHAPE", "message": "Bara på ett bankkonto."}
    result = await match(session, tenant, "skattekonto", {"pairs": [LEDGER_ONLY]})
    args, kwargs = mocks.settle.calls[0]
    assert (args[1:], kwargs) == ((tenant.company_id, tenant.user_id, "skattekonto", [E1, E2]), {"dry_run": False})
    assert [s["code"] for s in result.skipped] == ["UNSUPPORTED_PAIR_SHAPE"]
    assert mocks.link.calls == []

  async def test_a_thrown_read_error_is_a_skip_not_a_500_for_the_whole_request(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant)
    mocks.settle.result = Exception("Kunde inte läsa verifikaten: timeout")
    result = await match(session, tenant, f"bank:{cash}", {"pairs": [LEDGER_ONLY]})
    assert [(s["code"], s["message"]) for s in result.skipped] == [("UNKNOWN", "Kunde inte läsa verifikaten: timeout")]


class TestMatchPairsDryRunFacts:
  """Every pair is checked against the ledger before anything is staged."""

  async def test_refuses_the_rows_the_bank_leg_has_no_room_for_counting_the_runs_own_rows(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """GitHub #3507. E1 books 2 800 out on 1930: two instalments of 1 400 fit and a third does not. On E2 (2 800 in)
    another row already holds the whole leg."""
    cash = await cash_account(session, tenant)
    e1 = await posted(session, tenant, 105, Line("2440", debit_amount=2800), Line("1930", credit_amount=2800))
    e2 = await posted(session, tenant, 17, Line("1930", debit_amount=2800), Line("3001", credit_amount=2800))
    r1, r2, r3 = [await bank_row(session, tenant, str(uuid4()), amount=-1400, cash_account_id=cash) for _ in range(3)]
    r4 = await bank_row(session, tenant, str(uuid4()), amount=2800, cash_account_id=cash)
    await bank_row(session, tenant, str(uuid4()), amount=2800, cash_account_id=cash, journal_entry_id=e2)
    result = await match(
      session,
      tenant,
      f"bank:{cash}",
      {"pairs": [{"external_ids": [r1, r2, r3], "journal_entry_ids": [e1]}, {"external_ids": [r4], "journal_entry_ids": [e2]}]},
      dry_run=True,
    )
    assert result.applied == [{"external_id": r1, "journal_entry_id": e1}, {"external_id": r2, "journal_entry_id": e1}]
    assert [(s["pair"]["external_ids"][0], s["code"]) for s in result.skipped] == [
      (r3, "VOUCHER_BANK_LEG_CONSUMED"),
      (r4, "VOUCHER_BANK_LEG_CONSUMED"),
    ]
    assert "Verifikat A17 bokför 2800 på 1930" in result.skipped[1]["message"]
    assert await scalar(session, "SELECT journal_entry_id FROM transactions WHERE id = :t", t=UUID(r1)) is None
    assert mocks.manual_link.calls == []

  async def test_refuses_a_row_the_verifikat_books_nothing_for_in_its_direction(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """crm#1583: two deposits and six fee rows on 1686 against A2, which moves the balance over net (639.31 in
    debet, nothing in kredit). The approval linked 595 and the bank-anchor guard refused every row the preview staged."""
    cash = await cash_account(session, tenant, "1686")
    e1 = await posted(session, tenant, 2, Line("1686", debit_amount="639.31"), Line("3001", credit_amount="639.31"))
    r1 = await bank_row(session, tenant, str(uuid4()), amount=595, cash_account_id=cash)
    r2 = await bank_row(session, tenant, str(uuid4()), amount=129, cash_account_id=cash)
    fees = [await bank_row(session, tenant, str(uuid4()), amount=a, cash_account_id=cash) for a in ("-64.5", "-10.73", "-4.17", "-3.74", "-0.9", "-0.65")]
    result = await match(session, tenant, f"bank:{cash}", {"pairs": [{"external_ids": [r1, r2, *fees], "journal_entry_ids": [e1]}]}, dry_run=True)
    assert result.applied == [{"external_id": r1, "journal_entry_id": e1}]
    assert [(s["pair"]["external_ids"][0], s["code"]) for s in result.skipped] == [
      (r2, "VOUCHER_BANK_LEG_CONSUMED"),
      *((i, "BANK_ANCHOR_REFUSED") for i in fees),
    ]
    assert "Verifikat A2 bokför inget uttag (kredit) på 1686" in result.skipped[1]["message"]
    assert mocks.manual_link.calls == []

  async def test_skips_a_pair_whose_verifikat_is_not_in_the_company(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    cash = await cash_account(session, tenant)
    r1 = await bank_row(session, tenant, str(uuid4()))
    r2 = await bank_row(session, tenant, str(uuid4()))
    e2 = await posted(session, tenant, 22)
    reads = Recorder()
    real_rows = db.rows

    async def spy(s: Any, sql: str, params: Any = None) -> Any:
      await reads(sql, params)
      return await real_rows(s, sql, params)

    monkeypatch.setattr(db, "rows", spy)
    result = await actions.match_pairs(
      session,
      tenant.company_id,
      tenant.user_id,
      f"bank:{cash}",
      {"pairs": [{"external_ids": [r1], "journal_entry_ids": [TYPO]}, {"external_ids": [r2], "journal_entry_ids": [e2]}]},
      dry_run=True,
    )
    assert result is not None
    assert (result.dry_run, result.considered) == (True, 2)
    assert result.applied == [{"external_id": r2, "journal_entry_id": e2}]
    assert result.skipped == [
      {
        "pair": {"external_ids": [r1], "journal_entry_ids": [TYPO]},
        "code": "ENTRY_NOT_FOUND",
        "message": f"Verifikationen {TYPO} finns inte i företaget. Kontrollera id:t.",
      }
    ]
    # Two batched reads, both company-scoped; nothing linked or written.
    assert all(call[0][1]["c"] == str(tenant.company_id) for call in reads.calls[:2])
    assert len([call for call in reads.calls if "FROM journal_entries" in call[0][0]]) == 1
    assert "FROM transactions" in reads.calls[0][0][0]
    assert reads.calls[1][0][1]["ids"] == [TYPO, e2]
    assert not any("UPDATE" in call[0][0] for call in reads.calls)
    assert mocks.manual_link.calls == []
    assert mocks.emit.calls == []

  async def test_checks_each_bank_row_on_its_own(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """Missing, ignored, linked to a live verifikat or through a junction row; a stale pointer at a reversed entry
    stays linkable (#988)."""
    cash = await cash_account(session, tenant)
    e1 = await posted(session, tenant, 21)
    e2 = await posted(session, tenant, 5)
    e3 = await reversed_entry(session, tenant, 6)
    r1 = str(uuid4())  # not in the company
    r2 = await bank_row(session, tenant, str(uuid4()), is_ignored=True)
    r3 = await bank_row(session, tenant, str(uuid4()), journal_entry_id=e2)
    r4 = await bank_row(session, tenant, str(uuid4()), journal_entry_id=e3)
    r5 = await bank_row(session, tenant, str(uuid4()))
    await junction(session, tenant, r5, e2, "bank_line")
    result = await actions.match_pairs(
      session, tenant.company_id, tenant.user_id, f"bank:{cash}", {"pairs": [{"external_ids": [r1, r2, r3, r4, r5], "journal_entry_ids": [e1]}]}, dry_run=True
    )
    assert result is not None
    assert result.applied == [{"external_id": r4, "journal_entry_id": e1}]
    assert [(s["pair"]["external_ids"][0], s["code"]) for s in result.skipped] == [
      (r1, "NOT_FOUND"),
      (r2, "ROW_IGNORED"),
      (r3, "ALREADY_LINKED"),
      (r5, "ALREADY_LINKED"),
    ]
    assert result.skipped[0]["message"] == f"Transaktionen {r1} finns inte i företaget. Kontrollera id:t."

  async def test_refuses_a_reversed_verifikat_and_a_draft(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant)
    r1 = await bank_row(session, tenant, str(uuid4()))
    r2 = await bank_row(session, tenant, str(uuid4()))
    e1 = await reversed_entry(session, tenant, 12)
    e2 = str(await insert_draft_journal_entry(session, tenant))
    result = await actions.match_pairs(
      session,
      tenant.company_id,
      tenant.user_id,
      f"bank:{cash}",
      {"pairs": [{"external_ids": [r1], "journal_entry_ids": [e1]}, {"external_ids": [r2], "journal_entry_ids": [e2]}]},
      dry_run=True,
    )
    assert result is not None
    assert result.applied == []
    assert result.skipped == [
      {
        "pair": {"external_ids": [r1], "journal_entry_ids": [e1]},
        "code": "ENTRY_REVERSED",
        "message": f"Verifikat A12 ({e1}) är makulerat och kan inte kopplas.",
      },
      {"pair": {"external_ids": [r2], "journal_entry_ids": [e2]}, "code": "ENTRY_NOT_FOUND", "message": f"Verifikationen {e2} är inte bokförd."},
    ]

  @DRY_RUN_AMOUNTS
  async def test_skips_a_skattekonto_group_as_a_whole_when_one_row_cannot_be_linked(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    e1 = await posted(session, tenant, 21)
    e2 = await posted(session, tenant, 22)
    await skv_row(session, tenant, R1)
    await skv_row(session, tenant, R2, journal_entry_id=e2)
    result = await actions.match_pairs(
      session, tenant.company_id, tenant.user_id, "skattekonto", {"pairs": [{"external_ids": [R1, R2], "journal_entry_ids": [e1]}]}, dry_run=True
    )
    assert result is not None
    assert result.applied == []
    assert result.skipped == [
      {
        "pair": {"external_ids": [R1, R2], "journal_entry_ids": [e1]},
        "code": "ALREADY_LINKED",
        "message": f"Skattekonto-transaktionen {R2} är redan kopplad till en verifikation.",
      }
    ]
    assert mocks.link.calls == []
    assert mocks.link_group.calls == []

  async def test_never_sends_a_malformed_id_to_the_database(self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch) -> None:
    cash = await cash_account(session, tenant)
    r1 = await bank_row(session, tenant, str(uuid4()))
    reads = Recorder()
    real_rows = db.rows

    async def spy(s: Any, sql: str, params: Any = None) -> Any:
      await reads(sql, params)
      return await real_rows(s, sql, params)

    monkeypatch.setattr(db, "rows", spy)
    result = await actions.match_pairs(
      session, tenant.company_id, tenant.user_id, f"bank:{cash}", {"pairs": [{"external_ids": [r1], "journal_entry_ids": ["A21"]}]}, dry_run=True
    )
    assert result is not None
    assert result.skipped[0]["code"] == "ENTRY_NOT_FOUND"
    # No verifikat id survived the shape check, so no verifikat query ran.
    assert not any("FROM journal_entries" in call[0][0] for call in reads.calls)

  async def test_fails_the_dry_run_on_a_read_error(self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed read raises (keeping the SQLSTATE) instead of staging unchecked pairs."""
    cash = await cash_account(session, tenant)

    class StatementTimeout(Exception):
      code = "57014"
      message = "canceling statement due to statement timeout"

    async def failing(*args: Any, **kwargs: Any) -> Any:
      raise StatementTimeout()

    monkeypatch.setattr(db, "rows", failing)
    with pytest.raises(Exception) as raised:
      await actions.match_pairs(
        session, tenant.company_id, tenant.user_id, f"bank:{cash}", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1]}]}, dry_run=True
      )
    assert getattr(raised.value, "code", None) == "57014"


SUMMARISED = (
  # Net on 1630: 300 000 - 180 000.50 - 82 500.25 = 37 499.25
  Line("1630", debit_amount=300000),
  Line("1630", credit_amount="180000.50"),
  Line("1630", credit_amount="82500.25"),
  Line("1930", credit_amount=300000),
  Line("2710", debit_amount="180000.50"),
  Line("2510", debit_amount="82500.25"),
)
THREE_ROWS: dict[str, Any] = {"external_ids": [R1, R2, R3], "journal_entry_ids": [E1]}


async def three_rows(session: AsyncSession, s: Seeded, *, second_status: str = "booked") -> None:
  await skv_row(session, s, R1, 100000)
  await skv_row(session, s, R2, "-60000.50", status=second_status)
  await skv_row(session, s, R3, -20000)


async def linked_skv_rows(session: AsyncSession, s: Seeded) -> int:
  return await scalar(session, "SELECT count(*) FROM skattekonto_transactions WHERE company_id = :c AND journal_entry_id IS NOT NULL", c=s.company_id)


def ore(value: Any) -> Decimal:
  return Decimal(str(value))


class TestMatchPairsAllowRemainder:
  """crm#1043: skattekonto rows against one summarised verifikat (the year booked as one voucher, part of it from
  before the fetched history). All figures made up."""

  async def test_live_without_the_flag_the_helpers_refusal_is_pair_not_closed(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.link_group.result = SkattekontoLinkError("motsvarar inte summan", "INVALID_CANDIDATE")
    result = await match(session, tenant, "skattekonto", {"pairs": [THREE_ROWS]})
    args, kwargs = mocks.link_group.calls[0]
    assert (args[1:], kwargs) == ((tenant.company_id, [R1, R2, R3], E1), {"account": "1630"})
    assert result.applied == []
    assert [s["code"] for s in result.skipped] == ["PAIR_NOT_CLOSED"]
    assert mocks.emit.calls == []

  async def test_live_allow_remainder_reaches_the_helper_and_every_link_carries_what_stays(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.link_group.result = {
      "journal_entry_id": E1,
      "via": "partial",
      "skattekonto_transaction_ids": [R1, R2, R3],
      "remainder": Decimal("17499.75"),
    }
    result = await match(session, tenant, "skattekonto", {"pairs": [{**THREE_ROWS, "allow_remainder": True}]})
    assert mocks.link_group.calls[0][1] == {"allow_remainder": True, "account": "1630"}
    assert result.applied == [{"external_id": i, "journal_entry_id": E1, "via": "partial", "remainder_amount": Decimal("17499.75")} for i in (R1, R2, R3)]
    assert result.skipped == []
    assert len(mocks.emit.calls) == 3

  async def test_live_one_row_with_allow_remainder_goes_through_the_single_row_helper(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.link.result = {"skattekonto_transaction_id": R1, "journal_entry_id": E1, "via": "partial", "remainder": Decimal("-62500.75")}
    result = await match(session, tenant, "skattekonto", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1], "allow_remainder": True}]})
    args, kwargs = mocks.link.calls[0]
    assert (args[1:], kwargs) == ((tenant.company_id, R1, E1), {"allow_remainder": True, "account": "1630"})
    assert result.applied == [{"external_id": R1, "journal_entry_id": E1, "via": "partial", "remainder_amount": Decimal("-62500.75")}]

  async def test_live_an_exact_link_reports_no_remainder_amount(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.link.result = {"skattekonto_transaction_id": R1, "journal_entry_id": E1, "via": "line", "remainder": Decimal(0)}
    result = await match(session, tenant, "skattekonto", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1]}]})
    assert mocks.link.calls[0][1] == {"account": "1630"}
    assert result.applied == [{"external_id": R1, "journal_entry_id": E1, "via": "line"}]

  @DRY_RUN_AMOUNTS
  async def test_dry_run_refuses_the_pair_at_stage_time_naming_allow_remainder(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    e1 = await posted(session, tenant, 1, *SUMMARISED)
    await three_rows(session, tenant)
    pair = {**THREE_ROWS, "journal_entry_ids": [e1]}
    result = await match(session, tenant, "skattekonto", {"pairs": [pair]}, dry_run=True)
    assert result.applied == []
    assert [(s["pair"], s["code"]) for s in result.skipped] == [(pair, "PAIR_NOT_CLOSED")]
    assert "motsvarar inte summan av de valda händelserna" in result.skipped[0]["message"]
    assert "allow_remainder" in result.skipped[0]["message"]
    assert await linked_skv_rows(session, tenant) == 0
    assert mocks.link_group.calls == []

  @DRY_RUN_AMOUNTS
  async def test_dry_run_with_allow_remainder_previews_the_remainder_and_writes_nothing(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    e1 = await posted(session, tenant, 1, *SUMMARISED)
    await three_rows(session, tenant)
    result = await match(session, tenant, "skattekonto", {"pairs": [{**THREE_ROWS, "journal_entry_ids": [e1], "allow_remainder": True}]}, dry_run=True)
    assert result.skipped == []
    assert [(a["external_id"], a["journal_entry_id"], a["via"], ore(a["remainder_amount"])) for a in result.applied] == [
      (i, e1, "partial", Decimal("17499.75")) for i in (R1, R2, R3)
    ]
    assert await linked_skv_rows(session, tenant) == 0
    assert mocks.link_group.calls == []
    assert mocks.emit.calls == []

  @DRY_RUN_AMOUNTS
  async def test_dry_run_counts_the_rows_already_linked_and_a_second_pair_sees_the_first(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    e1 = await posted(session, tenant, 1, *SUMMARISED)
    await skv_row(session, tenant, R3, 100000, journal_entry_id=e1)
    await skv_row(session, tenant, R1, "-60000.50")
    await skv_row(session, tenant, R2, -20000)
    pairs = [{"external_ids": [i], "journal_entry_ids": [e1], "allow_remainder": True} for i in (R1, R2)]
    result = await match(session, tenant, "skattekonto", {"pairs": pairs}, dry_run=True)
    assert [(a["external_id"], a["via"], ore(a["remainder_amount"])) for a in result.applied] == [
      # 37 499.25 - 100 000 + 60 000.50
      (R1, "partial", Decimal("-2500.25")),
      # ... + 20 000
      (R2, "partial", Decimal("17499.75")),
    ]

  @DRY_RUN_AMOUNTS
  async def test_dry_run_guard_rails_hold_with_the_flag(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """No 1630 line; a kommande row."""
    no_line = await posted(session, tenant, 1, Line("2510", debit_amount=5000), Line("1930", credit_amount=5000))
    e1 = await posted(session, tenant, 2, *SUMMARISED)
    await three_rows(session, tenant)
    refused = await match(session, tenant, "skattekonto", {"pairs": [{**THREE_ROWS, "journal_entry_ids": [no_line], "allow_remainder": True}]}, dry_run=True)
    assert refused.applied == []
    assert refused.skipped[0]["code"] == "PAIR_NOT_CLOSED"
    assert "ingen rad på 1630" in refused.skipped[0]["message"]

    await session.execute(text("UPDATE skattekonto_transactions SET status = 'upcoming' WHERE id = :id"), {"id": UUID(R2)})
    upcoming = await match(session, tenant, "skattekonto", {"pairs": [{**THREE_ROWS, "journal_entry_ids": [e1], "allow_remainder": True}]}, dry_run=True)
    assert upcoming.applied == []
    assert (upcoming.skipped[0]["code"], upcoming.skipped[0]["message"]) == ("PAIR_NOT_CLOSED", "En kommande händelse kan inte kopplas ännu.")

  @DRY_RUN_AMOUNTS
  @pytest.mark.parametrize("allow_remainder", [False, True])
  async def test_dry_run_a_row_the_verifikat_books_nothing_for_on_its_side_is_wrong_direction(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, allow_remainder: bool
  ) -> None:
    """crm#1846: with or without allow_remainder. All figures made up."""
    e1 = await posted(session, tenant, 1, Line("1630", debit_amount=10000), Line("1930", credit_amount=10000))
    await skv_row(session, tenant, R1, -10000)
    pair = {"external_ids": [R1], "journal_entry_ids": [e1], "allow_remainder": allow_remainder}
    result = await match(session, tenant, "skattekonto", {"pairs": [pair]}, dry_run=True)
    assert result.applied == []
    assert [s["code"] for s in result.skipped] == ["WRONG_DIRECTION"]
    assert "Riktningen stämmer inte" in result.skipped[0]["message"]
    assert "står då kvar" not in result.skipped[0]["message"]

  async def test_live_the_helpers_wrong_direction_keeps_its_own_code(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.link.result = SkattekontoLinkError("Riktningen stämmer inte", "WRONG_DIRECTION")
    result = await match(session, tenant, "skattekonto", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1], "allow_remainder": True}]})
    assert result.applied == []
    assert [s["code"] for s in result.skipped] == ["WRONG_DIRECTION"]

  @DRY_RUN_AMOUNTS
  async def test_dry_run_a_verifikat_held_by_other_rows_names_the_rows_that_hold_it(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    e1 = await posted(session, tenant, 1, Line("2710", debit_amount=12225), Line("1630", credit_amount=12225))
    held_1 = await skv_row(session, tenant, "a0000000-0000-4000-8000-000000000001", -4521, journal_entry_id=e1)
    held_2 = await skv_row(session, tenant, "a0000000-0000-4000-8000-000000000002", -7704, journal_entry_id=e1)
    await skv_row(session, tenant, R1, -4521)
    await skv_row(session, tenant, R2, -7704)
    result = await match(session, tenant, "skattekonto", {"pairs": [{"external_ids": [R1, R2], "journal_entry_ids": [e1]}]}, dry_run=True)
    assert result.applied == []
    assert result.skipped[0]["code"] == "ALREADY_LINKED"
    assert sorted(result.skipped[0]["linked_external_ids"]) == [held_1, held_2]
    message = result.skipped[0]["message"]
    assert held_1 in message
    assert held_2 in message
    assert "Inget står kvar på verifikatet" in message
    assert "allow_remainder" not in message

  async def test_live_the_rows_that_hold_the_verifikat_ride_on_the_skip(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.link.result = SkattekontoLinkError("redan kopplat", "ENTRY_ALREADY_LINKED", ["held-1"])
    pair = {"external_ids": [R1], "journal_entry_ids": [E1]}
    result = await match(session, tenant, "skattekonto", {"pairs": [pair]})
    assert result.skipped == [{"pair": pair, "code": "ALREADY_LINKED", "message": "redan kopplat", "linked_external_ids": ["held-1"]}]

  @DRY_RUN_AMOUNTS
  async def test_an_exact_pair_previews_how_it_settles_and_no_remainder(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    e1 = await posted(session, tenant, 1, Line("2710", debit_amount=12225), Line("1630", credit_amount=12225))
    await skv_row(session, tenant, R1, -4521)
    await skv_row(session, tenant, R2, -7704)
    result = await match(session, tenant, "skattekonto", {"pairs": [{"external_ids": [R1, R2], "journal_entry_ids": [e1]}]}, dry_run=True)
    assert result.skipped == []
    assert result.applied == [{"external_id": i, "journal_entry_id": e1, "via": "line"} for i in (R1, R2)]

  async def test_dry_run_a_refused_pair_names_only_the_rows_linked_when_it_was_checked(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Not an original case: a later accepted pair on the same verifikat must not leak into an earlier refusal."""
    entry = await posted(session, tenant, 1, Line("1630", debit_amount=1000), Line("1930", credit_amount=1000))
    await skv_row(session, tenant, R1, 700, journal_entry_id=entry)
    await skv_row(session, tenant, R2, 500)
    await skv_row(session, tenant, R3, 300)
    linked_seen: list[list[Any]] = []

    def evaluate(lines: Any, linked: list[Any], new: list[Any], **_: Any) -> dict[str, Any]:
      linked_seen.append([ore(a) for a in linked])
      closes = sum(map(ore, [*linked, *new])) == 1000
      return {"ok": closes, "via": "group" if closes else None, "remainder": Decimal(0), "reason": None if closes else "amount"}

    async def rows_linked(*_: Any) -> list[dict[str, Any]]:
      return [{"id": R1, "journal_entry_id": entry, "amount": Decimal(700)}]

    monkeypatch.setattr(skatteverket, "evaluate_skattekonto_link", evaluate)
    monkeypatch.setattr(skatteverket, "skattekonto_link_refusal", lambda *_, **__: {"message": "redan kopplat", "code": "ENTRY_ALREADY_LINKED"})
    monkeypatch.setattr(skatteverket, "skattekonto_entry_net", lambda *_: {"net": Decimal(1000), "has_line": True})
    monkeypatch.setattr(skatteverket, "fetch_rows_linked_to_entries", rows_linked)

    pairs = [{"external_ids": [i], "journal_entry_ids": [entry]} for i in (R2, R3, R2)]
    result = await match(session, tenant, "skattekonto", {"pairs": pairs}, dry_run=True)
    assert result.applied == [{"external_id": R3, "journal_entry_id": entry, "via": "group"}]
    assert [s["code"] for s in result.skipped] == ["ALREADY_LINKED", "ALREADY_LINKED"]
    assert [s["linked_external_ids"] for s in result.skipped] == [[R1], [R1, R3]]
    assert linked_seen == [[700], [700], [700, 300]]


class TestMatchPairsSkattekontoSplit:
  """crm#1183: one skattekonto event over several verifikat."""

  async def test_hands_a_1_to_n_pair_to_the_split_policy_and_reports_one_link_per_verifikat(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    slices = [{"journal_entry_id": E1, "amount": 37}, {"journal_entry_id": E2, "amount": -8}]
    mocks.split.result = {"ok": True, "slices": slices, "primary_journal_entry_id": E1, "settlement_id": "set-1"}
    result = await match(session, tenant, "skattekonto", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1, E2], "allocations": slices}]})
    args, kwargs = mocks.split.calls[0]
    assert args[1:] == (tenant.company_id, tenant.user_id, R1, [E1, E2])
    assert kwargs == {"dry_run": False, "allocations": slices, "account": "1630"}
    assert result.applied == [
      {"external_id": R1, "journal_entry_id": E1, "via": "split", "allocated_amount": 37},
      {"external_id": R1, "journal_entry_id": E2, "via": "split", "allocated_amount": -8},
    ]
    assert result.skipped == []
    assert len(mocks.emit.calls) == 2

  async def test_a_dry_run_passes_dry_run_through_and_emits_nothing(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    slices = [{"journal_entry_id": E1, "amount": 37}, {"journal_entry_id": E2, "amount": -8}]
    mocks.split.result = {"ok": True, "slices": slices, "primary_journal_entry_id": E1, "settlement_id": None}
    result = await match(session, tenant, "skattekonto", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1, E2]}]}, dry_run=True)
    assert mocks.split.calls[0][1] == {"dry_run": True, "account": "1630"}
    assert len(result.applied) == 2
    assert mocks.emit.calls == []

  async def test_reports_the_split_policys_refusal_and_refuses_allow_remainder_on_a_1_to_n_pair(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    mocks.split.result = {"ok": False, "code": "PAIR_NOT_CLOSED", "message": "summerar inte"}
    result = await match(
      session,
      tenant,
      "skattekonto",
      {
        "pairs": [
          {"external_ids": [R1], "journal_entry_ids": [E1, E2]},
          {"external_ids": [R2], "journal_entry_ids": [E1, E2], "allow_remainder": True},
        ]
      },
    )
    assert result.applied == []
    assert [s["code"] for s in result.skipped] == ["PAIR_NOT_CLOSED", "UNSUPPORTED_PAIR_SHAPE"]
    assert len(mocks.split.calls) == 1


class TestUnmatchAndIgnore:
  async def test_unlinks_a_skattekonto_row_and_emits_reconciliation_unmatched(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.unlink.result = {"skattekonto_transaction_id": R1, "previous_journal_entry_id": E1}
    result = await actions.unmatch_link(session, tenant.company_id, tenant.user_id, "skattekonto", R1)
    assert result == {"external_id": R1, "previous_journal_entry_id": E1}
    events = emitted(mocks)
    assert events[0][0] == "reconciliation.unmatched"
    assert events[0][1]["externalId"] == R1

  async def test_a_splits_settlement_goes_with_the_row_link(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """crm#1183 (the last assertion of the TS's case above)."""
    mocks.unlink.result = {"skattekonto_transaction_id": R1, "previous_journal_entry_id": E1}
    await actions.unmatch_link(session, tenant.company_id, tenant.user_id, "skattekonto", R1)
    assert mocks.release_skv_settlement.calls[0][0][1:] == (tenant.company_id, tenant.user_id, E1)

  async def test_an_id_that_is_no_skattekonto_row_is_tried_as_a_1630_settlement(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """And refused as before when it is none."""
    mocks.unlink.result = SkattekontoLinkError("saknas", "TRANSACTION_NOT_FOUND")
    mocks.undo_skv_settlement.result = {"settlement_id": R2, "journal_entry_ids": [E1, E2]}
    assert await actions.unmatch_link(session, tenant.company_id, tenant.user_id, "skattekonto", R2) == {
      "external_id": R2,
      "previous_journal_entry_id": None,
      "settlement_id": R2,
      "journal_entry_ids": [E1, E2],
    }
    mocks.undo_skv_settlement.result = None
    with pytest.raises(SkattekontoLinkError) as raised:
      await actions.unmatch_link(session, tenant.company_id, tenant.user_id, "skattekonto", R2)
    assert raised.value.code == "TRANSACTION_NOT_FOUND"

  async def test_unlinks_a_bank_transaction_through_the_bank_engine(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant)
    e1 = await posted(session, tenant, 1)
    r1 = await bank_row(session, tenant, str(uuid4()), journal_entry_id=e1)
    mocks.unlink_reconciliation.result = {"success": True}
    result = await actions.unmatch_link(session, tenant.company_id, tenant.user_id, f"bank:{cash}", r1)
    args, _ = mocks.unlink_reconciliation.calls[0]
    assert (args[1], args[2], args[3]) == (tenant.company_id, r1, tenant.user_id)
    assert result == {"external_id": r1, "previous_journal_entry_id": e1}

  async def test_reports_the_first_junction_verifikat_for_a_split_row(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """A split row (no pointer) reports the first junction verifikat as previous_journal_entry_id."""
    cash = await cash_account(session, tenant)
    r1 = await bank_row(session, tenant, str(uuid4()))
    mocks.unlink_reconciliation.result = {"success": True, "previousJournalEntryIds": [E1, E2]}
    result = await actions.unmatch_link(session, tenant.company_id, tenant.user_id, f"bank:{cash}", r1)
    assert result == {"external_id": r1, "previous_journal_entry_id": E1}
    events = emitted(mocks)
    assert events[0][0] == "reconciliation.unmatched"
    assert (events[0][1]["externalId"], events[0][1]["previousJournalEntryId"]) == (r1, E1)

  async def test_undoes_a_ledger_only_settlement_when_the_id_is_no_bank_transaction(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """crm#1074: no bank row was unlinked, so the bank engine and its event stay out of it."""
    cash = await cash_account(session, tenant)
    mocks.undo_settlement.result = {"settlement_id": SETTLEMENT_ID, "journal_entry_ids": [E1, E2]}
    result = await actions.unmatch_link(session, tenant.company_id, tenant.user_id, f"bank:{cash}", SETTLEMENT_ID)
    assert mocks.undo_settlement.calls[0][0][1:] == (tenant.company_id, tenant.user_id, f"bank:{cash}", SETTLEMENT_ID)
    assert result == {
      "external_id": SETTLEMENT_ID,
      "previous_journal_entry_id": None,
      "settlement_id": SETTLEMENT_ID,
      "journal_entry_ids": [E1, E2],
    }
    assert mocks.unlink_reconciliation.calls == []
    assert mocks.emit.calls == []

  async def test_falls_through_to_the_bank_engine_when_the_id_is_neither(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """Neither a transaction nor a settlement; and a real bank row is never tried as a settlement."""
    cash = await cash_account(session, tenant)
    mocks.unlink_reconciliation.result = {"success": False, "code": "TRANSACTION_NOT_FOUND", "error": "Transaction not found"}
    with pytest.raises(SkattekontoLinkError) as raised:
      await actions.unmatch_link(session, tenant.company_id, tenant.user_id, f"bank:{cash}", R1)
    assert (raised.value.code, raised.value.message) == ("TRANSACTION_NOT_FOUND", "Transaktionen hittades inte.")
    assert mocks.unlink_reconciliation.calls[0][0][1:] == (tenant.company_id, R1, tenant.user_id)

    mocks.undo_settlement.calls.clear()
    linked = await bank_row(session, tenant, str(uuid4()), journal_entry_id=await posted(session, tenant, 1))
    mocks.unlink_reconciliation.result = {"success": True}
    await actions.unmatch_link(session, tenant.company_id, tenant.user_id, f"bank:{cash}", linked)
    assert mocks.undo_settlement.calls == []

  async def test_a_bank_row_whose_verifikat_is_its_booking_is_refused_typed_with_the_storno_way_out(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    """PH 194: the engine's refusals were thrown as a bare Error, which every door answered 500."""
    cash = await cash_account(session, tenant)
    r1 = await bank_row(session, tenant, str(uuid4()), journal_entry_id=await posted(session, tenant, 1))
    mocks.unlink_reconciliation.result = {"success": False, "code": "LINK_IS_BOOKING", "error": "Cannot unlink"}
    with pytest.raises(SkattekontoLinkError) as raised:
      await actions.unmatch_link(session, tenant.company_id, tenant.user_id, f"bank:{cash}", r1)
    assert raised.value.code == "LINK_IS_BOOKING"
    assert "storno" in raised.value.message
    assert actions.reconciliation_refusal_code(raised.value) == "RECONCILIATION_UNLINK_IS_BOOKING"
    assert mocks.emit.calls == []

  async def test_a_bank_row_with_no_link_is_not_linked_and_a_failed_write_stays_a_database_error(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    cash = await cash_account(session, tenant)
    r1 = await bank_row(session, tenant, str(uuid4()))
    mocks.unlink_reconciliation.result = {"success": False, "code": "NOT_LINKED", "error": "not linked"}
    with pytest.raises(SkattekontoLinkError) as refused:
      await actions.unmatch_link(session, tenant.company_id, tenant.user_id, f"bank:{cash}", r1)
    assert refused.value.code == "NOT_LINKED"
    assert actions.reconciliation_refusal_code(refused.value) == "RECONCILIATION_NOT_LINKED"

    mocks.unlink_reconciliation.result = {
      "success": False,
      "code": "DB_ERROR",
      "error": "Failed to unlink transaction",
      "cause": {"code": "57014", "message": "canceling statement due to statement timeout"},
    }
    with pytest.raises(DatabaseError) as failed:
      await actions.unmatch_link(session, tenant.company_id, tenant.user_id, f"bank:{cash}", r1)
    assert failed.value.code == "57014"

  async def test_reconciliation_refusal_code_maps_the_surface_refusals_to_registered_codes(self) -> None:
    assert actions.reconciliation_refusal_code(SkattekontoLinkError("x", "TRANSACTION_NOT_FOUND")) == "NOT_FOUND"
    assert actions.reconciliation_refusal_code(SkattekontoLinkError("x", "ALREADY_BOOKED")) == "TX_IGNORE_ALREADY_BOOKED"
    assert actions.reconciliation_refusal_code(SkattekontoLinkError("x", "LINK_RACE")) is None

  async def test_ignores_a_skattekonto_row_via_the_core_helper(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.set_ignored.result = {"skattekonto_transaction_id": R1, "is_ignored": True}
    assert await actions.set_item_ignored(session, tenant.company_id, "skattekonto", R1, True) == {"external_id": R1, "is_ignored": True}


async def is_ignored(session: AsyncSession, transaction_id: str) -> bool:
  return await scalar(session, "SELECT is_ignored FROM transactions WHERE id = :t", t=UUID(transaction_id))


class TestIgnoreBankRow:
  """crm#1183: a bank row goes through the one ignore rule the dashboard, v1 and MCP doors use, which refuses a row
  booked through ANY of its three anchors."""

  @pytest.mark.parametrize("anchor", ["voucher_link", "payment_allocation"])
  async def test_refuses_a_row_booked_with_no_pointer_and_writes_nothing(self, session: AsyncSession, tenant: Seeded, mocks: Mocks, anchor: str) -> None:
    cash = await cash_account(session, tenant)
    r1 = await bank_row(session, tenant, str(uuid4()))
    if anchor == "voucher_link":
      await junction(session, tenant, r1, await posted(session, tenant, 1))
    else:
      async with replica(session):
        await session.execute(
          text("""
            INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, transaction_id)
            VALUES (:u, :c, :si, '2026-03-01', 100, 'SEK', :t)
          """),
          {"u": tenant.user_id, "c": tenant.company_id, "si": uuid4(), "t": UUID(r1)},
        )
    with pytest.raises(SkattekontoLinkError) as raised:
      await actions.set_item_ignored(session, tenant.company_id, f"bank:{cash}", r1, True, tenant.user_id)
    assert raised.value.code == "ALREADY_BOOKED"
    assert await is_ignored(session, r1) is False

  async def test_refuses_a_row_booked_on_its_journal_entry_id(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant)
    r1 = await bank_row(session, tenant, str(uuid4()), journal_entry_id=await posted(session, tenant, 1))
    with pytest.raises(SkattekontoLinkError) as raised:
      await actions.set_item_ignored(session, tenant.company_id, f"bank:{cash}", r1, True)
    assert raised.value.code == "ALREADY_BOOKED"

  async def test_fails_closed_when_the_read_of_the_rows_anchors_fails(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """Where the copy this door had read a failed read as unbooked."""
    cash = await cash_account(session, tenant)
    r1 = await bank_row(session, tenant, str(uuid4()))
    await session.execute(text("ALTER TABLE transactions RENAME COLUMN journal_entry_id TO journal_entry_id_gone"))
    with pytest.raises(DatabaseError):
      await actions.set_item_ignored(session, tenant.company_id, f"bank:{cash}", r1, True)
    assert await is_ignored(session, r1) is False

  async def test_reports_an_unknown_row_as_transaction_not_found(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant)
    with pytest.raises(SkattekontoLinkError) as raised:
      await actions.set_item_ignored(session, tenant.company_id, f"bank:{cash}", R1, True)
    assert raised.value.code == "TRANSACTION_NOT_FOUND"

  async def test_ignores_an_unbooked_row(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant)
    r1 = await bank_row(session, tenant, str(uuid4()))
    result = await actions.set_item_ignored(session, tenant.company_id, f"bank:{cash}", r1, True, tenant.user_id)
    assert result == {"external_id": r1, "is_ignored": True}
    assert await is_ignored(session, r1) is True

  @WHO_DECIDED
  async def test_passes_on_who_decided(self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch) -> None:
    """The other half of the TS's "ignores an unbooked row and records the dismissed suggestions with who decided": the
    recording is set_transaction_ignored's own (src/lib/transactions/ignore.ts, banking.delta.18)."""
    ignore = Recorder(IgnoreDone(transaction_id=R1, is_ignored=True, changed=True, dry_run=False))
    monkeypatch.setattr(actions, "set_transaction_ignored", ignore)
    await actions.set_item_ignored(session, tenant.company_id, f"bank:{uuid4()}", R1, True, tenant.user_id)
    assert ignore.calls[0][1] == {"user_id": tenant.user_id}

  async def test_restores_an_ignored_row_and_is_a_no_op_when_already_in_that_state(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant)
    r1 = await bank_row(session, tenant, str(uuid4()), is_ignored=True)
    assert await actions.set_item_ignored(session, tenant.company_id, f"bank:{cash}", r1, True) == {"external_id": r1, "is_ignored": True}
    assert await is_ignored(session, r1) is True
    assert await actions.set_item_ignored(session, tenant.company_id, f"bank:{cash}", r1, False) == {"external_id": r1, "is_ignored": False}
    assert await is_ignored(session, r1) is False
