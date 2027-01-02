"""Evaluations of the auto-booking cascade (ports of scripts/backtest-categorize.ts and scripts/fit-categorize-calibration.ts).
Both are read-only: they print, and change nothing.

The backtest replays booked expense transactions: it rebuilds each one's candidates and underlag, runs the real selector on the
configured AI backend, and compares the proposed account with the one the human booked (the expense debit line). Next to overall
accuracy it prints the honest signal: accuracy where the top deterministic candidate was not the answer, so the model had to add
value.

Scope: it does NOT run on live customer books by default. It sends each transaction's description, merchant name and matched
underlag back through the model, which is identifiable bookkeeping content, not anonymous telemetry: the anonymised statistics
the customer agreement covers do not stretch to that, and the DPA limits us to the controller's documented instructions. So the
corpus is the sandbox companies (seed data we own), unless BACKTEST_COMPANY_IDS names companies. Only name one that has a written
agreement covering evaluation runs; the variable is the record that someone made that call deliberately.

Leakage caveat: a known vendor's counterparty template may already reflect the very booking under test, which inflates the
"deterministic nailed it" segment. The "model-decided" segment is the leakage-free measure.
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final

import typer
from sqlalchemy.ext.asyncio import AsyncSession

from api.reconciliation import db

CONCURRENCY: Final = 4

type Sessions = Callable[[], AbstractAsyncContextManager[AsyncSession]]


@asynccontextmanager
async def read_only_sessions(name: str) -> AsyncIterator[Sessions]:
  """Sessions on the settings' database, whose transactions may not write and are rolled back."""
  from sqlalchemy import text

  from api.common.db import DBContext, db_context
  from api.common.db.postgres import create_async_engine, create_async_sessionmaker
  from api.settings import settings

  engine = create_async_engine(
    dsn=str(settings.get_postgres_dsn("asyncpg")),
    application_name=f"{settings.ENV.value}.{name}",
    pool_size=CONCURRENCY,
    pool_recycle=settings.DATABASE_POOL_RECYCLE_SECONDS,
    command_timeout=settings.DATABASE_COMMAND_TIMEOUT_SECONDS,
  )
  maker = create_async_sessionmaker(engine)

  @asynccontextmanager
  async def one() -> AsyncIterator[AsyncSession]:
    async with maker() as session:
      await session.execute(text("SET TRANSACTION READ ONLY"))
      yield session

  try:
    with db_context(DBContext(actor_type="system", actor_label=f"api.cli agent {name}")):
      yield one
  finally:
    await engine.dispose()


# ── The backtest ────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BacktestResult:
  merchant: str
  truth: str
  proposed: str | None
  confidence: float
  from_candidate: bool
  top_candidate: str | None
  had_underlag: bool

  @property
  def correct(self) -> bool | None:
    return self.proposed == self.truth if self.proposed else None


async def _booked_expenses(session: AsyncSession, company_ids: Sequence[str], count: int) -> list[dict[str, Any]]:
  """The most recent booked expense transactions with a counterparty."""
  return await db.rows(
    session,
    """
    SELECT id, company_id, merchant_name, description, original_description, amount, date, currency, document_id, journal_entry_id, created_at
      FROM transactions
     WHERE company_id = ANY (CAST(:companies AS uuid[])) AND journal_entry_id IS NOT NULL AND amount < 0 AND is_business AND merchant_name IS NOT NULL
     ORDER BY created_at DESC LIMIT :count
    """,
    {"companies": list(company_ids), "count": count},
  )


async def _booked_accounts(session: AsyncSession, entry_ids: Sequence[str]) -> dict[str, str]:
  """The ground truth per verifikat: its first debit line that is neither cash (19xx) nor VAT (26xx)."""
  lines = await db.rows(
    session,
    """
    SELECT DISTINCT ON (journal_entry_id) journal_entry_id, account_number FROM journal_entry_lines
     WHERE journal_entry_id = ANY (CAST(:entries AS uuid[])) AND debit_amount > 0 AND account_number !~ '^(19|26)'
     ORDER BY journal_entry_id, sort_order
    """,
    {"entries": list(entry_ids)},
  )
  return {line["journal_entry_id"]: line["account_number"] for line in lines}


async def _replay(session: AsyncSession, row: dict[str, Any], truth: str) -> BacktestResult:
  from api.agent.categorize import gather, select_account

  company_id = row["company_id"]
  context = await db.rows(
    session,
    """
    SELECT c.entity_type, coalesce(s.vat_registered, false) AS vat_registered
      FROM companies c LEFT JOIN company_settings s ON s.company_id = c.id WHERE c.id = CAST(:c AS uuid)
    """,
    {"c": company_id},
  )
  candidates = await gather.gather_candidates(session, company_id, row)
  underlag = await gather.gather_underlag(session, company_id, row["id"], row["document_id"])
  selection = await select_account.select_account(
    company_id=company_id,
    transaction={
      "merchant_name": row["merchant_name"],
      "description": row["description"] if row["description"] is not None else row["original_description"] or "",
      "amount": row["amount"],
      "date": row["date"],
      "currency": row["currency"],
    },
    underlag=underlag,
    candidates=candidates,
    entity_type=context[0]["entity_type"] or "enskild_firma",
    vat_registered=context[0]["vat_registered"],
    samples=1,
  )
  return BacktestResult(
    merchant=row["merchant_name"][:22],
    truth=truth,
    proposed=selection.account,
    confidence=selection.confidence,
    from_candidate=selection.from_candidate,
    top_candidate=candidates[0]["account"] if candidates else None,
    had_underlag=bool(underlag),
  )


async def backtest(sessions: Sessions, count: int, company_ids: Sequence[str]) -> list[BacktestResult]:
  """main(): prints per row and in total, and returns the rows."""
  from api.ai import get_ai_status

  async with sessions() as session:
    if company_ids:
      typer.echo(f"Backtesting {len(company_ids)} explicitly named company(ies). Each must be covered by a written agreement.")
    else:
      company_ids = [row["company_id"] for row in await db.rows(session, "SELECT company_id FROM company_settings WHERE is_sandbox")]
      typer.echo(f"No BACKTEST_COMPANY_IDS set: backtesting {len(company_ids)} sandbox company(ies).")
    if not company_ids:
      typer.echo("\nNothing to backtest. Set BACKTEST_COMPANY_IDS to a company covered by a written agreement, or seed a sandbox company.")
      return []
    rows = await _booked_expenses(session, company_ids, count)
    truth = await _booked_accounts(session, [row["journal_entry_id"] for row in rows])

  typer.echo(f"\nBacktesting {len(rows)} booked transactions on {get_ai_status().models['assistant'] or 'the configured model'}…\n")
  gate = asyncio.Semaphore(CONCURRENCY)

  async def run(row: dict[str, Any]) -> BacktestResult | None:
    if row["journal_entry_id"] not in truth:
      return None
    async with gate:
      try:
        async with sessions() as session:
          result = await _replay(session, row, truth[row["journal_entry_id"]])
      except Exception as e:
        typer.echo(f"row failed {e}", err=True)
        return None
      typer.echo(".", nl=False)
      return result

  results = [result for result in await asyncio.gather(*map(run, rows)) if result]
  typer.echo("\n")
  for line in report(results):
    typer.echo(line)
  return results


def report(results: Sequence[BacktestResult]) -> list[str]:
  def percent(part: Sequence[BacktestResult]) -> str:
    return f"{(sum(1 for r in part if r.correct) / len(part) if part else 0) * 100:.1f}%"

  lines = [
    f"{'·' if r.correct is None else '✓' if r.correct else '✗'} {r.merchant:<22} truth={r.truth:<6} pick={r.proposed or 'review':<6} "
    + f"conf={r.confidence:.2f} {'cand' if r.from_candidate else 'cat '} {'underlag' if r.had_underlag else ' ' * 8} topcand={r.top_candidate or '-'}"
    for r in results
  ]
  scored = [r for r in results if r.correct is not None]
  decided = [r for r in scored if r.top_candidate != r.truth]
  with_underlag = [r for r in scored if r.had_underlag]
  sure, unsure = [r for r in scored if r.confidence >= 0.8], [r for r in scored if r.confidence < 0.5]
  unscored = (len(results) - len(scored)) / max(1, len(results)) * 100
  return [
    *lines,
    "\n──────── summary ────────",
    f"scored:                 {len(scored)} / {len(results)} (rest = needs_review)",
    f"overall accuracy:       {percent(scored)}",
    f"  model-decided (top candidate ≠ truth): {percent(decided)}  (n={len(decided)})  ← leakage-free",
    f"  with underlag:        {percent(with_underlag)}  (n={len(with_underlag)})",
    f"needs_review rate:      {unscored:.1f}%",
    f"reliability (conf ≥0.8): {percent(sure)}  (n={len(sure)})",
    f"reliability (conf <0.5): {percent(unsure)}  (n={len(unsure)})",
  ]


# ── The calibration ─────────────────────────────────────────────────────────────────────────────────────────────


async def calibration_report(session: AsyncSession) -> list[str]:
  """The reliability diagram and expected calibration error of categorize_calibration_samples, an isotonic fit, and the bands it
  would give. Worth running once a few hundred outcomes exist. A sample is anonymous (a model score, the proposed and booked BAS
  account, whether they matched), so there is no company to filter on and no consent to check."""
  from api.agent.categorize.calibration import Sample, band_for, calibrate, expected_calibration_error, fit_isotonic, reliability_by_bucket

  rows = await db.rows(session, "SELECT confidence, was_correct FROM categorize_calibration_samples ORDER BY id")
  samples = [Sample(confidence=float(row["confidence"]), correct=row["was_correct"]) for row in rows]
  out = [f"\nSamples: {len(samples)}"]
  if not samples:
    return [*out, "No calibration samples yet. Let people book AI proposals first."]

  overall = sum(1 for s in samples if s.correct) / len(samples)
  out += [
    f"Overall accuracy (proposal booked unedited): {overall * 100:.1f}%",
    f"Expected calibration error (ECE): {expected_calibration_error(samples):.4f}\n",
    "Reliability diagram (raw confidence bucket → empirical accuracy):",
  ]
  out += [
    f"  {b.lo:.1f}-{b.hi:.1f}  n={b.n:>5}  conf={b.mean_confidence:.2f}  acc={b.accuracy:.2f}  {'#' * int(b.accuracy * 20 + 0.5)}"
    for b in reliability_by_bucket(samples)
    if b.n
  ]
  calibrator = fit_isotonic(samples)
  if not calibrator:
    return [*out, "\nNot enough data to fit a calibrator yet (need >= 200). Bands stay uncalibrated (no auto-book)."]
  return [
    *out,
    f"\nFitted isotonic calibrator on {calibrator.fitted_on} samples.",
    "Raw → calibrated (and the band for a small, routine amount):",
    *(f"  {raw:.2f} → {calibrate(raw, calibrator):.2f}   {band_for(raw, calibrator, amount=499)}" for raw in (0.3, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 0.99)),
    "\nNext: store this calibrator (or its thresholds) where band_for reads it, then enable auto-book for the top band once the "
    + "empirical accuracy there is acceptable.",
  ]
