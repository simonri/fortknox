"""Link a ROT/RUT begäran to a payout verifikat that already exists (port of src/lib/invoices/rot-rut-link-voucher.ts,
ported early by invoicing.api.02, with the link_rot_rut_payout_voucher RPC ported in here).

The settle flow books the payout itself. A payout the user booked by hand (often 1930 / 3740 öresavrundning / 1513,
because the begäran file truncates to whole kronor) had no way to reach the begäran. This links the two without
booking anything: it writes only the begäran rows (settlement pointer, status, decided_total/decided_at) and the fully
paid items' decided_amount, never the journal. A preview (dry_run) and the real link are judged by the same checks.

Under kontantmetoden the two steps (rot_rut_payout_recognition) keep nothing on 1513 during the year: the payout is booked
as the share's försäljning and utgående moms. A payout booked by hand that way is a candidate too, but only in that exact
shape (two_step_payout_shape): every line on the bank, 1513, revenue, utgående moms or öresavrundning, the money in exactly
the begäran's expected payout, and a source a hand-booked payout has. A customer payment of the same amount carries its own
source and stays out.
"""

from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, NamedTuple

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.db import current_db_context
from api.common.invariants.account_number import account_class
from api.invoices.apply_invoice_payment import ROT_RUT_RECEIVABLE_ACCOUNT
from api.money import ORE_ROUNDING_ACCOUNT, from_double, round_ore, round_ore_double, to_double
from api.reports.service import VAT_OUTPUT_ACCOUNTS

_CANDIDATE_LIMIT = 50

# The sources a payout booked by hand carries; never a document's own verifikat.
TWO_STEP_PAYOUT_SOURCES = ("manual", "bank_transaction", "system", "correction")


class TwoStepPayoutShape(NamedTuple):
  money_in: float
  receivable: float
  share: float


def _is_bank_account(account: str) -> bool:
  """BAS 19xx, Kassa och bank. A set-off on the skattekonto is linked by the skattekonto booking itself; _link_rpc also
  accepts one booked there by hand (1630 / 2012)."""
  return account.startswith("19")


def _is_share_account(account: str) -> bool:
  """The share's own accounts: revenue (BAS class 3, but öresavrundning) and utgående moms."""
  return account in VAT_OUTPUT_ACCOUNTS or (account_class(account) == 3 and account != ORE_ROUNDING_ACCOUNT)


def two_step_payout_shape(lines: Sequence[Mapping[str, Any]]) -> TwoStepPayoutShape | None:
  """twoStepPayoutShape: a payout booked by hand under kontantmetodens two steps, or None: every line on a money-in account,
  1513, the share's revenue and moms, or 3740, and some revenue or moms credited. The amounts are _link_rpc's to judge."""
  money_in = receivable = share = 0.0
  for line in lines:
    net = to_double(line["debit_amount"]) - to_double(line["credit_amount"])
    account = line["account_number"]
    if _is_bank_account(account):
      money_in += net
    elif account == ROT_RUT_RECEIVABLE_ACCOUNT:
      receivable -= net
    elif _is_share_account(account):
      share -= net
    elif account != ORE_ROUNDING_ACCOUNT:
      return None
  shape = TwoStepPayoutShape(round_ore_double(money_in), round_ore_double(receivable), round_ore_double(share))
  return shape if shape.share > 0 else None


def _sql_round2(value: Decimal) -> Decimal:
  """`ROUND(x * 100) / 100` on numeric: half away from zero, as Postgres rounds numeric."""
  return (value * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP) / 100


async def link_rot_rut_payout_voucher(
  session: AsyncSession, company_id: Any, *, request_ids: list[str], journal_entry_id: str, dry_run: bool = False
) -> dict[str, Any]:
  """{ok: True, result} | {ok: False, kind: 'code', code, details?} | {ok: False, kind: 'error', error}."""
  try:
    async with session.begin_nested():
      result = await _link_rpc(session, str(company_id), request_ids, journal_entry_id, dry_run)
  except DBAPIError as e:
    return {"ok": False, "kind": "error", "error": e}
  if not result["ok"]:
    outcome: dict[str, Any] = {"ok": False, "kind": "code", "code": result["code"]}
    if "details" in result:
      outcome["details"] = result["details"]
    return outcome
  return {"ok": True, "result": result}


async def _link_rpc(session: AsyncSession, company_id: str, request_ids: list[str], journal_entry_id: str, dry_run: bool | None) -> dict[str, Any]:
  """link_rot_rut_payout_voucher (20260923100000, and 20261023012000 for kontantmetodens two steps)."""
  v_dry_run = True if dry_run is None else dry_run
  ids = sorted({str(x) for x in request_ids if x is not None})
  if not ids:
    return {"ok": False, "code": "ROT_RUT_REQUEST_NOT_FOUND"}

  # Serialise on the verifikat first, then the begäran rows in id order, so overlapping bundles cannot deadlock.
  await session.execute(
    text("SELECT pg_advisory_xact_lock(hashtextextended('rot-rut-payout-voucher:' || CAST(CAST(:je AS text) AS uuid)::text, 0))"), {"je": journal_entry_id}
  )
  # SECURITY INVOKER: under the own-company RLS (user_company_ids(), archived companies left out) a signed-in caller of
  # another or an archived company saw none of the begäran, so it neither locked nor counted them, even when it named
  # the right company id. A session without an acting user is the trusted server path.
  ctx = current_db_context(session)
  if ctx is not None and ctx.user_id is not None:
    member = await session.execute(
      text("""
        SELECT 1 FROM company_members AS m JOIN companies AS co ON co.id = m.company_id
         WHERE m.company_id = CAST(:c AS uuid) AND m.user_id = CAST(:u AS uuid) AND co.archived_at IS NULL
      """),
      {"c": company_id, "u": str(ctx.user_id)},
    )
    if member.first() is None:
      return {"ok": False, "code": "ROT_RUT_REQUEST_NOT_FOUND"}
  found = (
    await session.execute(
      text("""
        SELECT count(*) FROM (SELECT id FROM rot_rut_payout_requests WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))
                                ORDER BY id FOR UPDATE) AS locked
      """),
      {"c": company_id, "ids": ids},
    )
  ).scalar_one()
  if found != len(ids):
    return {"ok": False, "code": "ROT_RUT_REQUEST_NOT_FOUND"}

  voucher = (
    (
      await session.execute(
        text("""
          SELECT id, status, source_type, entry_date, voucher_series, voucher_number, description, reversed_by_id
            FROM journal_entries WHERE id = CAST(:je AS uuid) AND company_id = CAST(:c AS uuid)
        """),
        {"je": journal_entry_id, "c": company_id},
      )
    )
    .mappings()
    .first()
  )
  if voucher is None:
    return {"ok": False, "code": "ROT_RUT_LINK_VOUCHER_NOT_FOUND"}

  # Idempotency before every state check: the same link run twice answers ok, not "already settled".
  linked = (
    await session.execute(
      text("""
        SELECT count(*) FILTER (WHERE id = ANY(CAST(:ids AS uuid[]))) AS here, count(*) FILTER (WHERE NOT (id = ANY(CAST(:ids AS uuid[])))) AS others
          FROM rot_rut_payout_requests WHERE company_id = CAST(:c AS uuid) AND settlement_journal_entry_id = CAST(:je AS uuid)
      """),
      {"ids": ids, "c": company_id, "je": journal_entry_id},
    )
  ).one()
  if linked.here == len(ids) and linked.others == 0:
    return {"ok": True, "dry_run": v_dry_run, "already_linked": True, "journal_entry_id": journal_entry_id}
  if linked.others > 0:
    return {"ok": False, "code": "ROT_RUT_LINK_VOUCHER_IN_USE"}

  if voucher["status"] != "posted" or voucher["reversed_by_id"] is not None or voucher["source_type"] in ("storno", "opening_balance"):
    return {"ok": False, "code": "ROT_RUT_LINK_VOUCHER_NOT_ELIGIBLE", "details": {"status": voucher["status"], "source_type": voucher["source_type"]}}

  requests = (
    (
      await session.execute(
        text("""
          SELECT id, name, status, requested_total, decided_total, decided_at, settlement_journal_entry_id
            FROM rot_rut_payout_requests WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) ORDER BY id
        """),
        {"c": company_id, "ids": ids},
      )
    )
    .mappings()
    .all()
  )
  expected = Decimal(0)
  for request in requests:
    if request["settlement_journal_entry_id"] is not None:
      return {
        "ok": False,
        "code": "ROT_RUT_LINK_ALREADY_SETTLED",
        "details": {"request_id": str(request["id"]), "name": request["name"], "journal_entry_id": str(request["settlement_journal_entry_id"])},
      }
    if request["status"] in ("cancelled", "rejected"):
      return {
        "ok": False,
        "code": "ROT_RUT_SETTLE_INVALID_STATE",
        "details": {"request_id": str(request["id"]), "name": request["name"], "status": request["status"]},
      }
    expected += request["decided_total"] if request["decided_total"] is not None else request["requested_total"]
  expected = _sql_round2(expected)

  item_count = (
    await session.execute(text("SELECT count(*) FROM rot_rut_payout_request_items WHERE request_id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids})
  ).scalar_one()
  sums = (
    await session.execute(
      text("""
        SELECT COALESCE(SUM(credit_amount - debit_amount) FILTER (WHERE account_number = '1513'), 0) AS credit,
               COALESCE(SUM(debit_amount - credit_amount) FILTER (WHERE account_number LIKE '19%'), 0) AS bank
          FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid)
      """),
      {"je": journal_entry_id},
    )
  ).one()
  credit, bank = _sql_round2(sums.credit), _sql_round2(sums.bank)

  # At least what the begäran expect, and less than 1 kr more per invoice (the whole-kronor truncation of each
  # invoice in the begäran file).
  def covers(amount: Decimal) -> bool:
    return expected - Decimal("0.005") <= amount <= expected + Decimal("0.99") * max(item_count, 1) + Decimal("0.005")

  covered = credit
  share = Decimal(0)
  if not covers(credit):
    # Kontantmetodens two steps (#93): 1513 holds nothing during the year, so a payout booked by hand credits
    # Skatteverket's share as revenue (3xxx but 3740) and utgående moms (261x-263x) instead. Accepted only in exactly that
    # shape, from a hand-booked source, with the money in (19xx, or the skattekonto 1630 / 2012 on a set-off) exactly what
    # the begäran expect.
    two_step = (
      await session.execute(
        text("""
          WITH l AS (
            SELECT debit_amount - credit_amount AS net,
                   account_number LIKE '19%' OR account_number IN ('1630', '2012') AS money,
                   (account_number LIKE '3%' AND account_number <> '3740') OR account_number ~ '^26[123]' AS share,
                   account_number IN ('1513', '3740') AS neutral
              FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid)
          )
          SELECT (SELECT accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)) AS method,
                 COALESCE(SUM(net) FILTER (WHERE money), 0) AS money_in, COALESCE(-SUM(net) FILTER (WHERE share), 0) AS share,
                 count(*) FILTER (WHERE NOT (money OR share OR neutral)) AS other_lines
            FROM l
        """),
        {"je": journal_entry_id, "c": company_id},
      )
    ).one()
    share = _sql_round2(two_step.share)
    covered = _sql_round2(credit + share)
    if (
      two_step.method != "cash"
      or voucher["source_type"] not in TWO_STEP_PAYOUT_SOURCES
      or two_step.other_lines > 0
      or share <= 0
      or abs(_sql_round2(two_step.money_in) - expected) > Decimal("0.005")
      or not covers(covered)
    ):
      return {
        "ok": False,
        "code": "ROT_RUT_LINK_AMOUNT_MISMATCH",
        "details": {"expected_total": expected, "voucher_1513_credit": credit, "invoice_count": item_count},
      }

  linked_requests: list[dict[str, Any]] = []
  for request in requests:
    amount = request["decided_total"] if request["decided_total"] is not None else request["requested_total"]
    status = "paid" if amount >= request["requested_total"] else "partially_paid"
    if not v_dry_run:
      await session.execute(
        text("""
          UPDATE rot_rut_payout_requests
             SET settlement_journal_entry_id = CAST(:je AS uuid), status = :s, decided_total = :a, decided_at = COALESCE(decided_at, now())
           WHERE id = :id AND company_id = CAST(:c AS uuid)
        """),
        {"je": journal_entry_id, "s": status, "a": amount, "id": request["id"], "c": company_id},
      )
      # A fully paid begäran mirrors requested_amount onto every item, as the settle flow does.
      if amount >= request["requested_total"]:
        await session.execute(
          text("""
            UPDATE rot_rut_payout_request_items SET decided_amount = requested_amount
             WHERE request_id = :id AND decided_amount IS DISTINCT FROM requested_amount
          """),
          {"id": request["id"]},
        )
    linked_requests.append({"request_id": str(request["id"]), "name": request["name"], "amount": amount, "status": status})

  return {
    "ok": True,
    "dry_run": v_dry_run,
    "already_linked": False,
    "journal_entry_id": journal_entry_id,
    "voucher": {
      "entry_date": voucher["entry_date"].isoformat(),
      "voucher_series": voucher["voucher_series"],
      "voucher_number": voucher["voucher_number"],
      "description": voucher["description"],
    },
    "expected_total": expected,
    "voucher_1513_credit": credit,
    "share_credit": share,
    "bank_amount": bank,
    "rounding": _sql_round2(covered - expected),
    "requests": linked_requests,
  }


async def list_rot_rut_payout_voucher_candidates(session: AsyncSession, company_id: Any, since: str, *, two_step_amount: Any = None) -> list[dict[str, Any]]:
  """Posted, unreversed verifikat that credit 1513, dated on or after the day the begäran was created, and not yet
  the settlement verifikat of any begäran. Newest first; the RPC still makes the final call on amounts. A database
  error propagates.

  `two_step_amount` (a kontantmetod company: the begäran's expected payout): also the payouts booked by hand as the share's
  revenue and moms, found by a bank debit of exactly that amount and kept only in two_step_payout_shape from a hand-booked
  source."""
  expected = round_ore(two_step_amount) if two_step_amount is not None else Decimal(0)
  rows = (
    (
      await session.execute(
        text("""
          SELECT je.id, je.entry_date, je.voucher_series, je.voucher_number, je.description, je.source_type,
                 COALESCE((SELECT json_agg(json_build_object('account_number', jl.account_number, 'debit_amount', jl.debit_amount,
                                                             'credit_amount', jl.credit_amount))
                             FROM journal_entry_lines jl WHERE jl.journal_entry_id = je.id), '[]'::json) AS lines
            FROM journal_entries je
           WHERE je.company_id = CAST(:c AS uuid) AND je.status = 'posted' AND je.reversed_by_id IS NULL
             AND je.entry_date >= CAST(CAST(:since AS text) AS date)
             AND EXISTS (
               SELECT 1 FROM journal_entry_lines l
                WHERE l.journal_entry_id = je.id
                  AND ((l.account_number = :receivable AND l.credit_amount > 0)
                       OR (:expected > 0 AND l.account_number LIKE '19%' AND l.debit_amount = :expected))
             )
             AND NOT EXISTS (SELECT 1 FROM rot_rut_payout_requests r WHERE r.company_id = CAST(:c AS uuid) AND r.settlement_journal_entry_id = je.id)
        """),
        {"c": str(company_id), "since": since, "receivable": ROT_RUT_RECEIVABLE_ACCOUNT, "expected": expected},
      )
    )
    .mappings()
    .all()
  )
  candidates: list[dict[str, Any]] = []
  for entry in (pg_row(r) for r in rows):
    if entry["source_type"] in ("storno", "opening_balance"):
      continue
    lines = entry["lines"] or []
    bank = 0.0
    receivable = 0.0
    for line in lines:
      net = to_double(line["debit_amount"]) - to_double(line["credit_amount"])
      if line["account_number"] == ROT_RUT_RECEIVABLE_ACCOUNT:
        receivable -= net
      elif _is_bank_account(line["account_number"]):
        bank += net
    # The two steps: revenue and moms in place of 1513, money in exactly the expected payout.
    shape = two_step_payout_shape(lines) if two_step_amount is not None and entry["source_type"] in TWO_STEP_PAYOUT_SOURCES else None
    share = shape.share if shape is not None and abs(shape.money_in - to_double(expected)) < 0.005 else 0.0
    candidate = {
      "journal_entry_id": entry["id"],
      "entry_date": entry["entry_date"],
      "voucher_series": entry["voucher_series"],
      "voucher_number": entry["voucher_number"],
      "description": entry["description"],
      "bank_amount": from_double(round_ore_double(bank)),
      "receivable_credit": from_double(round_ore_double(receivable)),
      "share_credit": from_double(share),
    }
    if candidate["receivable_credit"] > 0 or candidate["share_credit"] > 0:
      candidates.append(candidate)
  # entry_date desc, voucher_series asc, voucher_number desc.
  candidates.sort(key=lambda c: c["voucher_number"], reverse=True)
  candidates.sort(key=lambda c: c["voucher_series"])
  candidates.sort(key=lambda c: c["entry_date"], reverse=True)
  return candidates[:_CANDIDATE_LIMIT]
