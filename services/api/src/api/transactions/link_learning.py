"""A bank row linked onto ONE verifikat that already exists teaches its bank text as a counterparty template, from that
verifikat's lines (port of src/lib/transactions/link-learning.ts, crm#1746).

Before this, only two doors taught a counterpart: a categorize booking and ingest's confident auto-booking. Every door
that books a row by linking it to a posted verifikat taught nothing, so a migrated company whose rows were reconciled
onto imported vouchers, or an agent that creates the verifikat and then links the row, got no proposal for a counterpart
it pays every month. The SIE learner keys its templates on voucher text, which is rarely the bank's text.

Writes through insert_or_update_template, the one template store, with the SIE learner's multi-line reading of a
verifikat (verifikat_template_shape), so pension plus särskild löneskatt is learned as one template. Nothing is stored
before the evidence holds.

Who chose the pair decides the evidence:
  - explicit: a person or an agent named this verifikat for this row (the reconciliation page, a named pair, the
    duplicate dialog, v1 and MCP link, bulk booking onto an existing verifikat with one row). Taught at once, like a
    categorize booking.
  - automatic: the matcher chose it (run_reconciliation, a confirmed suggestion, the auto-link after an invoice is linked
    to its voucher, proposals applied in bulk). Taught only once the same bank text has been linked onto a verifikat of
    the same accounts and moms before: an earlier link that would have taught the same shape, or a template already
    holding that shape. Repetition is the evidence one system match lacks (accounted#36). An automatic link never changes
    a template's accounts.

Never taught, whoever linked:
  - a bank text that names no one (names_counterparty, crm#1707, PH 118), a bookkeeping routine ("Lön", "Moms": the SIE
    learner's skip list) or a payment to Skatteverket;
  - a verifikat that clears a receivable or a payable (151x, 244x) at all: its other side is an invoice's, and learned it
    proposes a clearing with no invoice behind it;
  - a verifikat an invoice or supplier invoice points at, or a row that settles one: in kontantmetoden that verifikat
    books the cost or the revenue itself, and learned it would book next month's row directly while next month's invoice
    is registered too (double cost);
  - a samlingsverifikat: a verifikat other rows hold too, or a row anchored to more than this verifikat (a split, a
    residual booking);
  - a verifikat not posted, or not one a person or an import made (manual, import): salary runs, invoice flows and the
    rest have their own door;
  - a verifikat whose bank side is not this row: several money ledgers, or a bank net other than the row's amount;
  - a verifikat with fiktiv moms its replay would book on other accounts (import VAT, domestic or 12 % reverse charge
    without a basis pair: #997).

Learning never fails a link: every read or write error is logged and the link stands. The link and the learning share one
transaction here, so the reads and each template write run in savepoints of their own. Existing links are not replayed
(no backfill).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.bank_leg import BANK_LEG_PLACEHOLDER, is_cash_ledger
from api.bookkeeping.counterparty_templates import (
  CategorizationTemplateSource,
  TemplateUpsertParams,
  calculate_confidence,
  find_template_by_key,
  insert_or_update_template,
  is_routine_voucher_text,
  learned_moms,
  learns_other_moms,
  names_counterparty,
  normalize_counterparty_name,
  same_pair_but_bank_ledger,
  template_account_set,
  verifikat_template_shape,
)
from api.bookkeeping.invoice_clearing import clears_an_invoice
from api.bookkeeping.ledger_line_amount import ledger_line_amount_in
from api.bookkeeping.skatteverket_payment import is_skatteverket_payment
from api.bookkeeping.vat_registration import read_vat_registration
from api.cash_accounts.card_ledger import is_card_ledger_account
from api.common.dates import add_months_iso
from api.money import round_ore
from api.transactions.voucher_bank_leg import read_bank_leg_holders

log = structlog.get_logger("transactions/link-learning")

type LinkTeaching = Literal["explicit", "automatic"]
"""Who chose the pair: a person or an agent (explicit), or the matcher (automatic)."""

type LinkLearningSkip = Literal[
  "transaction_not_found",
  "no_counterparty",
  "invoice_settlement",
  "several_verifikat",
  "samlingsverifikat",
  "entry_not_learnable",
  "clearing_account",
  "bank_leg_mismatch",
  "no_pattern",
]


class BankLinkToLearn(TypedDict):
  transactionId: str
  journalEntryId: str


class LinkLearningResult(TypedDict):
  """`reason` only when skipped."""

  outcome: Literal["learned", "reapproved", "awaiting_repetition", "conflicts_template", "write_failed", "failed", "skipped"]
  reason: NotRequired[LinkLearningSkip]


_LEARNABLE_SOURCES = frozenset({"manual", "import"})
"""Verifikat a person or an import made: the ones a link may learn from."""

_REPETITION_MONTHS = 24
"""How many months back an earlier link still counts as the repetition, the window the SIE learner reads history in."""

_REPETITION_SAMPLE = 1000
"""The earlier links read for the repetition: the most recent ones, one page. A sample by design: a monthly payment's
previous link is among a company's last thousand links unless it links more than that in a month."""

_TX_SELECT = """
  SELECT t.id::text AS id, t.date::text AS date, t.amount, t.currency, t.merchant_name, t.original_description, t.description,
         t.counterparty_account, t.journal_entry_id::text AS journal_entry_id, t.invoice_id, t.supplier_invoice_id,
         ARRAY(SELECT l.journal_entry_id::text FROM transaction_voucher_links l
                WHERE l.transaction_id = t.id AND l.company_id = t.company_id) AS linked_entry_ids
    FROM transactions t
   WHERE t.company_id = CAST(:c AS uuid)
"""


@dataclass(frozen=True, slots=True)
class _LearnableLink:
  """A link that would teach: its key, its bank text and the shape its verifikat teaches (verifikat_template_shape)."""

  transaction_id: str
  journal_entry_id: str
  date: str
  raw_name: str
  key: str
  shape: dict[str, Any]

  @property
  def order(self) -> tuple[str, str]:
    return (self.date, self.transaction_id)


async def learn_from_bank_links(
  session: AsyncSession, company_id: Any, links: Sequence[BankLinkToLearn], teaching: LinkTeaching
) -> dict[str, LinkLearningResult]:
  """learnFromBankLinks: learn from bank rows just linked onto existing verifikat, the result keyed by transaction id.
  Never raises: a failure is logged and every link not yet answered reads 'failed'."""
  results: dict[str, LinkLearningResult] = {}
  if not links:
    return results
  try:
    await _learn(session, company_id, links, teaching, results)
  except Exception as err:
    log.exception("learning from bank links failed; the links stand", companyId=str(company_id), teaching=teaching, links=len(links), error=str(err))
    for link in links:
      results.setdefault(str(link["transactionId"]), {"outcome": "failed"})
  return results


async def learn_from_bank_link(session: AsyncSession, company_id: Any, link: BankLinkToLearn, teaching: LinkTeaching) -> LinkLearningResult:
  """learnFromBankLink: learn_from_bank_links for one link."""
  results = await learn_from_bank_links(session, company_id, [link], teaching)
  return results.get(str(link["transactionId"]), {"outcome": "failed"})


async def _learn(
  session: AsyncSession, company_id: Any, links: Sequence[BankLinkToLearn], teaching: LinkTeaching, results: dict[str, LinkLearningResult]
) -> None:
  pairs = [(str(link["transactionId"]), str(link["journalEntryId"])) for link in links]
  async with session.begin_nested():
    assessed = await _assess_links(session, company_id, pairs, await _read_transactions(session, company_id, [tx_id for tx_id, _ in pairs]))
    learnable: list[_LearnableLink] = []
    for tx_id, _ in pairs:
      assessment = assessed[tx_id]
      if isinstance(assessment, _LearnableLink):
        learnable.append(assessment)
      else:
        results[tx_id] = {"outcome": "skipped", "reason": assessment}
    # Oldest first, so a later row of the same run finds the template an earlier one taught, and an earlier link is the
    # repetition of a later one.
    learnable.sort(key=lambda link: link.order)

    earlier = await _read_earlier_links(session, company_id, learnable) if teaching == "automatic" and learnable else {}
    vat_registered = await read_vat_registration(session, company_id) if learnable else None

  for link in learnable:
    async with session.begin_nested():
      results[link.transaction_id] = await _teach(session, company_id, link, teaching, earlier, vat_registered)

  counts: dict[str, int] = {}
  for result in results.values():
    label = f"skipped:{result['reason']}" if "reason" in result else result["outcome"]
    counts[label] = counts.get(label, 0) + 1
  log.info("learned from bank links", companyId=str(company_id), teaching=teaching, links=len(links), **counts)


async def _teach(
  session: AsyncSession,
  company_id: Any,
  link: _LearnableLink,
  teaching: LinkTeaching,
  earlier: Mapping[str, list[_LearnableLink]],
  vat_registered: bool | None,
) -> LinkLearningResult:
  if teaching == "explicit":
    # As a categorize booking: one occurrence, a correction when the stored template books otherwise
    # (insert_or_update_template decides), the company's VAT registration read as categorize reads it.
    written = await insert_or_update_template(session, company_id, _upsert_params(link, 1, "user_approved", vat_registered))
    return {"outcome": "learned" if written else "write_failed"}

  existing = await find_template_by_key(session, company_id, link.key)
  if existing is not None:
    # A template already holding this shape is the earlier occurrence; one holding another is the person's or an earlier
    # booking's, and the matcher never overrides it. The same pair and the same moms too, the verifikat's whole moms read
    # off its own lines (learned_moms), so a verifikat with moms never counts for a template without.
    params = _upsert_params(link, 1, "auto_learned", vat_registered)
    if (
      template_account_set(existing) != link.shape["account_set"]
      or not same_pair_but_bank_ledger(existing, link.shape["debit_account"], link.shape["credit_account"])
      or learns_other_moms(existing, params)
    ):
      return {"outcome": "conflicts_template"}
    # insert_or_update_template then counts it and never reads it as a correction. The stored pattern stays.
    params.line_pattern = None
    params.line_pattern_set = False
    params.moms_as_template = True
    written = await insert_or_update_template(session, company_id, params, existing)
    return {"outcome": "reapproved" if written else "write_failed"}

  repeated = any(
    before.transaction_id != link.transaction_id
    and before.journal_entry_id != link.journal_entry_id
    and before.shape["account_set"] == link.shape["account_set"]
    # Two links with other moms are not a repetition.
    and learned_moms(before.shape) == learned_moms(link.shape)
    and before.order < link.order
    for before in earlier.get(link.key, [])
  )
  if not repeated:
    return {"outcome": "awaiting_repetition"}
  # Both links are the evidence.
  written = await insert_or_update_template(session, company_id, _upsert_params(link, 2, "auto_learned", vat_registered), None)
  return {"outcome": "learned" if written else "write_failed"}


def _upsert_params(link: _LearnableLink, occurrence_count: int, source: CategorizationTemplateSource, vat_registered: bool | None) -> TemplateUpsertParams:
  return TemplateUpsertParams(
    counterparty_name=link.key,
    aliases=[link.raw_name.lower()],
    debit_account=link.shape["debit_account"],
    credit_account=link.shape["credit_account"],
    vat_treatment=link.shape["vat_treatment"],
    vat_account=link.shape["vat_account"],
    category=None,
    occurrence_count=occurrence_count,
    confidence=calculate_confidence(occurrence_count),
    last_seen_date=link.date,
    source=source,
    line_pattern=link.shape["line_pattern"],
    line_pattern_set=True,
    vat_registered=vat_registered,
  )


def _bank_text(tx: Mapping[str, Any]) -> str | None:
  """The bank text a template is keyed on: the immutable bank original first, as upsert_counterparty_template reads it."""
  return tx["merchant_name"] or tx["original_description"] or tx["description"] or None


async def _rows(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text(sql), params)).mappings()]


async def _read_transactions(session: AsyncSession, company_id: Any, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
  rows = await _rows(session, f"{_TX_SELECT} AND t.id = ANY(CAST(:ids AS uuid[]))", {"c": str(company_id), "ids": list(dict.fromkeys(ids))})
  return {row["id"]: row for row in rows}


async def _assess_links(
  session: AsyncSession, company_id: Any, pairs: Sequence[tuple[str, str]], tx_rows: Mapping[str, Mapping[str, Any]]
) -> dict[str, _LearnableLink | LinkLearningSkip]:
  """Every rule above for each (transaction id, verifikat id), on reads only: the verifikat, its lines, the rows holding
  it and the invoices pointing at it, each read once."""
  out: dict[str, _LearnableLink | LinkLearningSkip] = {}
  pending: list[tuple[str, Mapping[str, Any], str, str]] = []

  # Row-only rules first: most rows that teach nothing stop before a read.
  for tx_id, entry_id in pairs:
    tx = tx_rows.get(tx_id)
    if tx is None:
      out[tx_id] = "transaction_not_found"
      continue
    raw_name = _bank_text(tx)
    key = normalize_counterparty_name(raw_name) if raw_name and names_counterparty(raw_name) else ""
    if not raw_name or len(key) < 2 or is_routine_voucher_text(key) or is_skatteverket_payment(tx):
      out[tx_id] = "no_counterparty"
      continue
    if tx["invoice_id"] or tx["supplier_invoice_id"]:
      out[tx_id] = "invoice_settlement"
      continue
    anchors = {*tx["linked_entry_ids"], *([tx["journal_entry_id"]] if tx["journal_entry_id"] else [])}
    if anchors != {entry_id}:
      out[tx_id] = "several_verifikat"
      continue
    pending.append((entry_id, tx, raw_name, key))
  if not pending:
    return out

  entry_ids = list(dict.fromkeys(entry_id for entry_id, *_ in pending))
  params = {"c": str(company_id), "ids": entry_ids}
  entries = {
    row["id"]: row
    for row in await _rows(
      session,
      "SELECT id::text AS id, status, source_type FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
      params,
    )
  }
  lines: dict[str, list[dict[str, Any]]] = {}
  for row in await _rows(
    session,
    """
      SELECT l.journal_entry_id::text AS journal_entry_id, l.account_number, l.debit_amount, l.credit_amount, l.currency, l.amount_in_currency, l.dimensions
        FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
       WHERE je.company_id = CAST(:c AS uuid) AND l.journal_entry_id = ANY(CAST(:ids AS uuid[]))
       ORDER BY l.id
    """,
    params,
  ):
    lines.setdefault(row["journal_entry_id"], []).append(row)
  invoice_verifikat = await _read_invoice_verifikat(session, params)
  holders = await read_bank_leg_holders(session, company_id, entry_ids)
  if holders is None:
    raise RuntimeError("bank leg holders read failed")

  for entry_id, tx, raw_name, key in pending:
    tx_id = tx["id"]
    if entry_id in invoice_verifikat:
      out[tx_id] = "invoice_settlement"
      continue
    if any(holder.transaction_id != tx_id for holder in holders.get(entry_id, [])):
      out[tx_id] = "samlingsverifikat"
      continue
    entry = entries.get(entry_id)
    if entry is None or entry["status"] != "posted" or entry["source_type"] not in _LEARNABLE_SOURCES:
      out[tx_id] = "entry_not_learnable"
      continue
    verdict = _shape_of_link(tx, lines.get(entry_id, []))
    out[tx_id] = verdict if isinstance(verdict, str) else _LearnableLink(tx_id, entry_id, tx["date"], raw_name, key, verdict)
  return out


def _shape_of_link(tx: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]) -> dict[str, Any] | LinkLearningSkip:
  """The verifikat's lines as the shape this row teaches, or why they teach nothing."""
  if clears_an_invoice([line["account_number"] for line in lines]):
    return "clearing_account"

  # A ledger money moves on: 19xx, or a company card's ledger.
  money = [line for line in lines if is_cash_ledger(line["account_number"]) or is_card_ledger_account(line["account_number"])]
  if len({line["account_number"] for line in money}) != 1:
    return "bank_leg_mismatch"
  amounts = [ledger_line_amount_in(line, tx["currency"] or "SEK") for line in money]
  measured = [amount for amount in amounts if amount is not None]
  if len(measured) != len(amounts) or abs(round_ore(sum(measured, Decimal(0))) - tx["amount"]) > Decimal("0.005"):
    return "bank_leg_mismatch"

  shape = verifikat_template_shape(
    [
      {
        # A card row learns the bank placeholder on its bank leg, as a categorize booking does (learnable_bank_pair).
        "account": BANK_LEG_PLACEHOLDER if is_card_ledger_account(line["account_number"]) else line["account_number"],
        "amount": round_ore((line["debit_amount"] or Decimal(0)) - (line["credit_amount"] or Decimal(0))),
        **({"dimensions": line["dimensions"]} if line["dimensions"] else {}),
      }
      for line in lines
    ]
  )
  return "no_pattern" if shape is None else shape


async def _read_invoice_verifikat(session: AsyncSession, params: Mapping[str, Any]) -> set[str]:
  """The verifikat an invoice or supplier invoice points at: its booking, its registration, its payment, or a payment
  row."""
  reads = (
    ("invoices", "journal_entry_id"),
    ("invoice_payments", "journal_entry_id"),
    ("supplier_invoices", "registration_journal_entry_id"),
    ("supplier_invoices", "payment_journal_entry_id"),
    ("supplier_invoice_payments", "journal_entry_id"),
  )
  union = " UNION ".join(
    f"SELECT {column}::text AS id FROM {table} WHERE company_id = CAST(:c AS uuid) AND {column} = ANY(CAST(:ids AS uuid[]))" for table, column in reads
  )
  return {row["id"] for row in await _rows(session, union, params)}


async def _read_earlier_links(session: AsyncSession, company_id: Any, learnable: Sequence[_LearnableLink]) -> dict[str, list[_LearnableLink]]:
  """Earlier links of the batch's bank texts that would have taught a shape themselves, by key. The most recent links
  within _REPETITION_MONTHS of the earliest row, one page; the batch's own rows are among them (they are linked already)
  and count for each other in date order. `learnable` is sorted by date."""
  keys = {link.key for link in learnable}
  rows = await _rows(
    session,
    f"""{_TX_SELECT} AND t.journal_entry_id IS NOT NULL AND t.reconciliation_method IS NOT NULL
      AND t.date >= CAST(CAST(:since AS text) AS date) AND t.date <= CAST(CAST(:until AS text) AS date)
      ORDER BY t.date DESC LIMIT :sample""",
    {
      "c": str(company_id),
      "since": add_months_iso(learnable[0].date, -_REPETITION_MONTHS),
      "until": learnable[-1].date,
      "sample": _REPETITION_SAMPLE,
    },
  )
  candidates = {row["id"]: row for row in rows if (raw_name := _bank_text(row)) and normalize_counterparty_name(raw_name) in keys}
  assessed = await _assess_links(session, company_id, [(tx_id, row["journal_entry_id"]) for tx_id, row in candidates.items()], candidates)
  out: dict[str, list[_LearnableLink]] = {}
  for assessment in assessed.values():
    if isinstance(assessment, _LearnableLink):
      out.setdefault(assessment.key, []).append(assessment)
  return out
