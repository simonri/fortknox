"""The timing check: bank transactions still without a verifikat after the latest date the books could have recorded them
(port of src/lib/unexplained/checks/unbooked-bank.ts).

"Unbooked" is the one definition behind every such figure (api.transactions.unbooked: not ignored, not private, anchored
to no verifikat), the same rows Att göra lists under att bokföra. The cut-off is BFNAR 2013:2 p. 3.6, the general
senareläggning: an affärshändelse may be booked up to 50 days after the end of the month it occurred in. A row dated in
a month whose 50th day after month end has passed is overdue.

Not a finding of breach for every company: p. 3.7 lets a company with a nettoomsättning normally at most 3 MSEK wait
until 50 days after the quarter, p. 3.8 and 3.9 longer still for the smallest, and kontanta in- och utbetalningar are
due the next working day (BFL 5 kap. 2 §). The check uses the general rule because the system cannot tell which of those
a company qualifies for, and says so.
"""

# ruff: noqa: E501 - the user-visible and agent-visible sentences are kept on one line, verbatim from the TS

from dataclasses import dataclass
from decimal import Decimal

from api.common.dates import add_days_iso, days_between_iso
from api.common.handles import to_handle
from api.reconciliation import db
from api.reconciliation.unexplained.shared import cannot_check, source_failed
from api.reconciliation.unexplained.types import CheckBreakdown, CheckContext, CheckDefinition, CheckItem, CheckRun, CheckSide, CheckSource, CheckSubject
from api.transactions import service as transactions

# BFNAR 2013:2 p. 3.6: booked at the latest 50 days after the end of the month of the affärshändelse.
BOOKING_DEADLINE_DAYS_AFTER_MONTH = 50

# Explanation rows read before the list stops and says so.
MAX_ROWS = 2000

UNBOOKED_SOURCE: CheckSource = {
  "report": "Banktransaktioner utan verifikat (Att göra, att bokföra)",
  "v1_path": "/transactions?status=unbooked",
  "mcp_tool": "gnubok_list_uncategorized_transactions",
  "screen": "/transactions",
}


@dataclass(frozen=True, slots=True)
class UnbookedSource:
  cutoff: str
  total: int


def _last_day_of_previous_month(iso: str) -> str:
  return add_days_iso(f"{iso[:7]}-01", -1)


def overdue_cutoff(today: str) -> str:
  """overdueCutoff: the last day of the latest month whose booking deadline (month end plus 50 days) has passed on
  `today`. The deadline day itself is still on time."""
  month_end = _last_day_of_previous_month(today)
  while add_days_iso(month_end, BOOKING_DEADLINE_DAYS_AFTER_MONTH) >= today:
    month_end = _last_day_of_previous_month(month_end)
  return month_end


def booking_deadline(date: str) -> str:
  """bookingDeadline: the booking deadline of a row dated `date`, 50 days after the end of its month."""
  next_month_first = f"{add_days_iso(f'{date[:7]}-28', 4)[:7]}-01"
  return add_days_iso(add_days_iso(next_month_first, -1), BOOKING_DEADLINE_DAYS_AFTER_MONTH)


def _sides_of(total: int | None, cutoff: str) -> list[CheckSide]:
  return [
    {
      "key": "overdue",
      "label_sv": f"Banktransaktioner utan verifikat daterade till och med {cutoff}",
      "label_en": f"Bank transactions without a verifikat dated through {cutoff}",
      "amount": None if total is None else Decimal(total),
      "source": UNBOOKED_SOURCE,
    }
  ]


async def _run(ctx: CheckContext) -> list[CheckRun[UnbookedSource]]:
  subject: CheckSubject = {"kind": "company"}
  cutoff = overdue_cutoff(ctx.today)
  try:
    async with ctx.session.begin_nested():
      counts = await transactions.count_unbooked_bank_transactions(ctx.session, ctx.company_id, to_date=cutoff)
  except Exception as err:
    return [cannot_check(subject, ctx.today, source_failed("unbooked_bank_lines_overdue", "Obokförda banktransaktioner", err), _sides_of(None, cutoff))]
  total = counts["total"]
  return [
    {
      "subject": subject,
      "status": "ok" if total == 0 else "unexplained",
      "difference": Decimal(total),
      "as_of": ctx.today,
      "summary_sv": f"Inga banktransaktioner daterade till och med {cutoff} saknar verifikat."
      if total == 0
      else f"{total} banktransaktion{'' if total == 1 else 'er'} daterade till och med {cutoff} saknar fortfarande verifikat, fler än {BOOKING_DEADLINE_DAYS_AFTER_MONTH} dagar efter utgången av sin månad.",
      "sides": _sides_of(total, cutoff),
      "refusal": None,
      "facts": {"cutoff_date": cutoff, "untriaged": counts["untriaged"], "business_unbooked": counts["business_unbooked"]},
      "source": UnbookedSource(cutoff, total),
    }
  ]


async def _explain(ctx: CheckContext, run: CheckRun[UnbookedSource]) -> CheckBreakdown:
  source, difference = run["source"], run["difference"]
  if source is None or difference is None:
    return {"parts": [], "items": [], "residual": None, "reconciles": False}
  rows = await db.rows(
    ctx.session,
    """
    SELECT id, date, description, amount, currency FROM open_bank_rows
    WHERE company_id = CAST(:c AS uuid) AND date <= CAST(CAST(:cutoff AS text) AS date)
    ORDER BY date, id LIMIT :max
    """,
    {"c": ctx.company_id, "cutoff": source.cutoff, "max": MAX_ROWS},
  )
  items: list[CheckItem] = []
  for row in rows:
    item: CheckItem = {
      "part": "overdue_transactions",
      "item_type": "transaction",
      "transaction_id": row["id"],
      "handle": to_handle("transaction", row["id"]),
      "date": row["date"],
      "label": row["description"] or "Banktransaktion",
      "amount": Decimal(1),
      "record_amount": db.num(row["amount"]),
      "days_past_deadline": max(0, int(days_between_iso(booking_deadline(row["date"]), ctx.today))),
    }
    if row["currency"]:
      item["currency"] = row["currency"]
    items.append(item)
  residual = difference - len(items)
  notes: list[str] = []
  if len(rows) >= MAX_ROWS:
    notes.append(f"Only the first {MAX_ROWS} rows were read.")
  elif residual != 0:
    notes.append("The count and the list were read a moment apart; a row was booked or added in between.")
  notes.append(
    "The cut-off is the general rule (BFNAR 2013:2 p. 3.6, 50 days after the month). A company with a nettoomsättning normally at most 3 MSEK may book up to 50 days after the quarter (p. 3.7); kontanta in- och utbetalningar are due the next working day (BFL 5 kap. 2 §)."
  )
  return {
    "parts": [
      {
        "key": "overdue_transactions",
        "label_sv": f"Banktransaktioner utan verifikat till och med {source.cutoff}",
        "label_en": f"Bank transactions without a verifikat through {source.cutoff}",
        "amount": Decimal(len(items)),
        "count": len(items),
      }
    ],
    "items": items,
    "residual": residual,
    "reconciles": residual == 0,
    "note": " ".join(notes),
  }


UNBOOKED_BANK_LINES_OVERDUE: CheckDefinition[UnbookedSource] = CheckDefinition(
  id="unbooked_bank_lines_overdue",
  name_sv="Obokförda banktransaktioner efter sista bokföringsdag",
  name_en="Unbooked bank transactions past the booking deadline",
  definition=f"The number of bank transactions with no verifikat (not ignored, not marked private, anchored to no verifikat: the Att göra \"att bokföra\" definition) dated on or before the last day of the latest month whose booking deadline has passed, the deadline being {BOOKING_DEADLINE_DAYS_AFTER_MONTH} days after the end of the month (BFNAR 2013:2 p. 3.6). Should be zero. A count, not an amount: the rows may be in several currencies.",
  definition_sv=f"Antal banktransaktioner utan verifikat (inte ignorerade, inte privata, inte kopplade till något verifikat) daterade senast sista dagen i den senaste månad vars sista bokföringsdag har passerat, {BOOKING_DEADLINE_DAYS_AFTER_MONTH} dagar efter månadens utgång (BFNAR 2013:2 p. 3.6). Ska vara noll. Ett antal, inte ett belopp.",
  basis="BFL 5 kap. 2 §: affärshändelser are booked as soon as possible, kontanta in- och utbetalningar by the next working day. BFNAR 2013:2 p. 3.6 allows senareläggning up to 50 days after the end of the month; p. 3.7 to 50 days after the quarter for a nettoomsättning normally at most 3 MSEK, p. 3.8 and 3.9 longer for the smallest (swedish-accounting-compliance). The check uses p. 3.6, the general rule.",
  unit="count",
  tolerance=Decimal(0),
  subject_kind="company",
  compares=(UNBOOKED_SOURCE,),
  next_action={
    "message_sv": "Bokför de äldsta banktransaktionerna först: hämta förslag och kategorisera dem, eller markera dem som privata eller ignorerade.",
    "tool": "gnubok_list_uncategorized_transactions",
    "screen": "/transactions",
  },
  run=_run,
  explain=_explain,
)
