"""Port of src/lib/reconciliation/__tests__/actions.test.ts (25 cases): matchPairs, unmatchLink, setItemIgnored.

The TS mocked the bank engine (manualLink, linkTransactionToVouchers, fetchJunctionLinkedTxIds, unlinkReconciliation),
getSkattekontoReconciliationStatus, skattekonto-link's four helpers and the event bus; those are replaced here the
same way. What it queued on the Supabase double (the cash_accounts lookup, the dry run's batched row and verifikat
reads, the bank row reads of unmatch/ignore) are real rows in the database. "Never sends a malformed id" is asserted
on the reads' parameters; the read-error case raises the TS's PostgREST error from the first read.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.events.bus import event_bus
from api.reconciliation import actions, db
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.skattekonto_reconciliation import SkattekontoReconciliationResult
from api.skatteverket import service as skatteverket
from api.skatteverket.service import SkattekontoLinkError
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_posted_journal_entry, scalar
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.fakes import install_fakes
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

R1 = "22222222-2222-4222-8222-222222222222"
R2 = "33333333-3333-4333-8333-333333333333"
E1 = "44444444-4444-4444-8444-444444444444"
E2 = "55555555-5555-4555-8555-555555555555"
TYPO = "ecb5d7ef-e0d1-4da6-ab18-5651c2c8ec9b"


class Mocks:
  def __init__(self) -> None:
    self.link = Recorder()
    self.link_group = Recorder()
    self.unlink = Recorder()
    self.set_ignored = Recorder()
    self.manual_link = Recorder()
    self.link_to_vouchers = Recorder()
    self.junction_linked = Recorder(set())
    self.unlink_reconciliation = Recorder()
    self.skv_status = Recorder()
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
  bind(bank, "fetch_junction_linked_tx_ids", "junction_linked")
  bind(bank, "unlink_reconciliation", "unlink_reconciliation")
  bind(skattekonto, "get_skattekonto_reconciliation_status", "skv_status")
  bind(event_bus, "emit", "emit")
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


async def bank_row(session: AsyncSession, s: Seeded, row_id: str, *, journal_entry_id: str | None = None, is_ignored: bool = False) -> str:
  await session.execute(
    text("""
      INSERT INTO transactions (id, company_id, user_id, currency, amount, date, description, journal_entry_id, is_ignored, category)
      VALUES (:id, :c, :u, 'SEK', 1000, DATE '2026-06-01', 'Bank', :je, :ign, 'uncategorized')
    """),
    {"id": row_id, "c": s.company_id, "u": s.user_id, "je": journal_entry_id, "ign": is_ignored},
  )
  return row_id


async def junction(session: AsyncSession, s: Seeded, tx: str, je: str, role: str = "bank_line") -> None:
  await session.execute(
    text("""
      INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
      VALUES (:u, :c, :t, :je, -100, :role)
    """),
    {"u": s.user_id, "c": s.company_id, "t": tx, "je": je, "role": role},
  )


async def posted(session: AsyncSession, s: Seeded, number: int) -> str:
  return str(await insert_posted_journal_entry(session, s, voucher_number=number))


async def reversed_entry(session: AsyncSession, s: Seeded, number: int) -> str:
  """correctEntry's end state: the original reversed by a storno."""
  original = await insert_posted_journal_entry(session, s, voucher_number=number)
  storno = await insert_posted_journal_entry(session, s, voucher_number=number + 1000, source_type="storno", reverses_id=original)
  await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :o"), {"s": storno, "o": original})
  return str(original)


async def skv_row(session: AsyncSession, s: Seeded, row_id: str, *, journal_entry_id: str | None = None) -> str:
  await session.execute(
    text("""
      INSERT INTO skattekonto_transactions (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status, journal_entry_id)
      VALUES (:id, :c, :k, DATE '2026-06-01', 'Inbetalning', 100, 'booked', :je)
    """),
    {"id": row_id, "c": s.company_id, "k": row_id, "je": journal_entry_id},
  )
  return row_id


def status_with(proposed: list[dict[str, Any]]) -> SkattekontoReconciliationResult:
  return SkattekontoReconciliationResult(status={}, items={"proposed": proposed})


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
          # 1:N is a bank-only shape (#1553): a skattekonto row never splits.
          {"external_ids": [R1], "journal_entry_ids": [E1, E2]},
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
    assert "skattekontot" in result.skipped[1]["message"]
    assert mocks.link_to_vouchers.calls == []
    args, _ = mocks.link_group.calls[0]
    assert (args[1], args[2], args[3]) == (tenant.company_id, [R1, R2], E2)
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

  async def test_dry_run_resolves_proposals_into_pairs_without_writing(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    e1 = await posted(session, tenant, 7)
    await skv_row(session, tenant, R1)
    mocks.skv_status.result = status_with(
      [{"item_id": R1, "proposal": {"journal_entry_id": e1, "confidence": 0.95}}, {"item_id": R2, "proposal": {"journal_entry_id": E2, "confidence": 0.8}}]
    )
    result = await actions.match_pairs(
      session, tenant.company_id, tenant.user_id, "skattekonto", {"use_proposals": True, "confidence_threshold": 0.9}, dry_run=True
    )
    assert result is not None
    assert (result.dry_run, result.considered) == (True, 1)
    assert result.applied == [{"external_id": R1, "journal_entry_id": e1}]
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
    args, _ = mocks.link_group.calls[0]
    assert (args[1], args[2], args[3]) == (tenant.company_id, [R1, R2], E1)
    assert mocks.link.calls == []
    assert [a["external_id"] for a in result.applied] == [R1, R2]

  async def test_links_bank_pairs_through_manual_link_with_the_account_ledger_number(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant, "1931")
    mocks.manual_link.result = {"success": True}
    result = await actions.match_pairs(
      session, tenant.company_id, tenant.user_id, f"bank:{cash}", {"pairs": [{"external_ids": [R1], "journal_entry_ids": [E1]}]}
    )
    args, _ = mocks.manual_link.calls[0]
    assert (args[1], args[2], args[3], args[4], args[5]) == (tenant.company_id, R1, E1, tenant.user_id, "1931")
    assert result is not None
    assert len(result.applied) == 1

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


class TestMatchPairsDryRunFacts:
  """Every pair is checked against the ledger before anything is staged."""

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
    assert len(reads.calls) == 2
    assert all(call[0][1]["c"] == str(tenant.company_id) for call in reads.calls)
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


class TestUnmatchAndIgnore:
  async def test_unlinks_a_skattekonto_row_and_emits_reconciliation_unmatched(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.unlink.result = {"skattekonto_transaction_id": R1, "previous_journal_entry_id": E1}
    result = await actions.unmatch_link(session, tenant.company_id, tenant.user_id, "skattekonto", R1)
    assert result == {"external_id": R1, "previous_journal_entry_id": E1}
    events = emitted(mocks)
    assert events[0][0] == "reconciliation.unmatched"
    assert events[0][1]["externalId"] == R1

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

  async def test_refuses_to_ignore_a_bank_transaction_anchored_only_through_junction_rows(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """1:N split, bulk-book."""
    cash = await cash_account(session, tenant)
    r1 = await bank_row(session, tenant, str(uuid4()))
    mocks.junction_linked.result = {r1}
    with pytest.raises(SkattekontoLinkError) as raised:
      await actions.set_item_ignored(session, tenant.company_id, f"bank:{cash}", r1, True)
    assert raised.value.code == "ALREADY_BOOKED"
    args, _ = mocks.junction_linked.calls[0]
    assert (args[1], args[2]) == (tenant.company_id, [r1])
    assert await scalar(session, "SELECT is_ignored FROM transactions WHERE id = :t", t=UUID(r1)) is False

  async def test_ignores_a_skattekonto_row_via_the_core_helper(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.set_ignored.result = {"skattekonto_transaction_id": R1, "is_ignored": True}
    assert await actions.set_item_ignored(session, tenant.company_id, "skattekonto", R1, True) == {"external_id": R1, "is_ignored": True}

  async def test_refuses_to_ignore_a_booked_bank_transaction(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant)
    e1 = await posted(session, tenant, 1)
    r1 = await bank_row(session, tenant, str(uuid4()), journal_entry_id=e1)
    with pytest.raises(SkattekontoLinkError) as raised:
      await actions.set_item_ignored(session, tenant.company_id, f"bank:{cash}", r1, True)
    assert raised.value.code == "ALREADY_BOOKED"

  async def test_ignores_an_unbooked_bank_transaction(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await cash_account(session, tenant)
    r1 = await bank_row(session, tenant, str(uuid4()))
    result = await actions.set_item_ignored(session, tenant.company_id, f"bank:{cash}", r1, True)
    assert result == {"external_id": r1, "is_ignored": True}
    assert await scalar(session, "SELECT is_ignored FROM transactions WHERE id = :t", t=UUID(r1)) is True
