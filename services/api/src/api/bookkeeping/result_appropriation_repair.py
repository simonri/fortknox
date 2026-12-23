"""Historical repair of a prior-year result left on 2099 (port of src/lib/core/bookkeeping/result-appropriation-repair.ts,
whole; bookkeeping.api.11).

Before the year-end flow moved the opening 2099 onto 2098 itself (result_appropriation), opened years kept the prior
result on "Årets resultat". This module classifies one such period without writing, and posts the omföring only when
the plan is unambiguous. The operator script (scripts/repair-result-appropriation.ts, closing.script.01) drives it.
Every journal write goes through api.bookkeeping.engine (PLAN 4.3).
"""

from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping.entry_lines import fetch_entry_lines
from api.bookkeeping.link_basis import scope_free_link_basis_columns
from api.bookkeeping.result_appropriation import PRIOR_RESULT_ACCOUNT, RESULT_ACCOUNT
from api.bookkeeping.rows import pg_error_message, pg_value
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.bookkeeping.year_end_business_events import result_appropriation_business_event
from api.companies.entity_type import is_entity_type, result_closing_accounts
from api.money import equal_ore, is_zero_ore, round_ore, sum_ore, to_double

type HistoricalResultRepairReason = Literal[
  "ready",
  "non_aktiebolag",
  "period_closed",
  "period_locked",
  "already_corrected",
  "missing_explicit_opening_balance",
  "invalid_opening_balance_entry",
  "missing_required_accounts",
  "no_result_to_move",
  "already_disposed",
  "current_balance_differs",
  "intervening_2099_activity",
]


@dataclass
class HistoricalResultRepairSnapshot:
  company_id: str
  period_id: str
  period_name: str
  period_start: str
  entity_type: str | None
  is_closed: bool
  locked_at: str | None
  opening_balance_entry_id: str | None
  opening_balance_entry_valid: bool
  # "A1"-style voucher label of the opening-balance entry, for the underlag reference.
  opening_balance_voucher_label: str | None
  required_accounts_active: bool
  existing_posted_appropriation: bool
  # {journal_entry_id, debit_amount, credit_amount}: every posted/reversed 2099 line of the period.
  result_account_lines: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class HistoricalResultRepairPlan:
  company_id: str
  period_id: str
  period_name: str
  period_start: str
  opening_net: Decimal
  current_net: Decimal
  amount: Decimal
  direction: Literal["profit", "loss"]
  lines: list[dict[str, Any]]
  # The validated opening-balance entry the repair reclassifies: the verifikat's underlag.
  opening_balance_entry_id: str
  opening_balance_voucher_label: str | None


@dataclass
class HistoricalResultRepairAssessment:
  company_id: str
  period_id: str
  period_name: str
  period_start: str
  opening_net: Decimal
  current_net: Decimal
  non_opening_activity_entries: int
  status: Literal["safe", "skipped", "manual_review"]
  reason: HistoricalResultRepairReason
  # Set exactly when status is 'safe' (reason 'ready').
  plan: HistoricalResultRepairPlan | None


def get_historical_result_repair_scope_error(
  *, commit: bool, company_id: str | None = None, period_id: str | None = None, user_id: str | None = None
) -> str | None:
  """getHistoricalResultRepairScopeError: the operator script's flag check (a dry run may sweep everything or one
  company; a commit names exactly one company, period and attributed user)."""
  if period_id and not company_id:
    return "--period-id requires --company-id"
  if commit and (not company_id or not period_id or not user_id):
    return "--commit requires --company-id, --period-id, and --user-id so one reviewed period is attributed deliberately"
  return None


def _result_lines(net: Decimal) -> list[dict[str, Any]]:
  amount = round_ore(abs(net))
  if net > 0:
    return [
      {"account_number": RESULT_ACCOUNT, "debit_amount": amount, "credit_amount": Decimal(0), "line_description": "Omföring av föregående års resultat"},
      {"account_number": PRIOR_RESULT_ACCOUNT, "debit_amount": Decimal(0), "credit_amount": amount, "line_description": "Föregående års resultat"},
    ]
  return [
    {"account_number": PRIOR_RESULT_ACCOUNT, "debit_amount": amount, "credit_amount": Decimal(0), "line_description": "Föregående års resultat"},
    {"account_number": RESULT_ACCOUNT, "debit_amount": Decimal(0), "credit_amount": amount, "line_description": "Omföring av föregående års resultat"},
  ]


def _uses_ab_result_chain(entity_type: str | None) -> bool:
  """The repair is defined on the 2099 "Årets resultat" -> 2098 "Vinst eller förlust från föregående år" pair, which
  belongs to the aktiebolag and the ekonomisk förening (resultClosingAccounts); an enskild firma has no carry and an
  ideell förening carries 2069 -> 2068. An unknown form is not assumed to be an aktiebolag."""
  if not entity_type or not is_entity_type(entity_type):
    return False
  accounts = result_closing_accounts(entity_type)
  return accounts["closing"] == "2099" and accounts["priorYearCarry"] == "2098"


def _number(value: Any) -> float:
  """`Number(x) || 0`: null, '' and NaN read as 0."""
  if value is None or value == "":
    return 0.0
  try:
    f = to_double(value)
  except (ValueError, ArithmeticError, TypeError):
    return 0.0
  return 0.0 if f != f else f


def _net(lines: list[dict[str, Any]]) -> Decimal:
  return sum_ore(_number(line.get("credit_amount")) - _number(line.get("debit_amount")) for line in lines)


def classify_historical_result_repair(snapshot: HistoricalResultRepairSnapshot) -> HistoricalResultRepairAssessment:
  """classifyHistoricalResultRepair: classify one historical period without writing.

  The normal year-end flow knows that it just generated the opening balance, so it can move that opening 2099 onto
  2098 immediately. A historical sweep has no such certainty: users and SIE imports may already have disposed of the
  result. It is safe to automate only when the explicit opening-balance amount is still the complete current posted
  2099 balance and no other entry touched 2099 in the period. Everything else stays unchanged for manual review."""
  opening_entry_id = snapshot.opening_balance_entry_id
  opening_lines = [line for line in snapshot.result_account_lines if line["journal_entry_id"] == opening_entry_id] if opening_entry_id else []
  non_opening_entry_ids = {line["journal_entry_id"] for line in snapshot.result_account_lines if line["journal_entry_id"] != opening_entry_id}
  opening_net = _net(opening_lines)
  current_net = _net(snapshot.result_account_lines)

  def finish(status: Literal["skipped", "manual_review"], reason: HistoricalResultRepairReason) -> HistoricalResultRepairAssessment:
    return HistoricalResultRepairAssessment(
      company_id=snapshot.company_id,
      period_id=snapshot.period_id,
      period_name=snapshot.period_name,
      period_start=snapshot.period_start,
      opening_net=opening_net,
      current_net=current_net,
      non_opening_activity_entries=len(non_opening_entry_ids),
      status=status,
      reason=reason,
      plan=None,
    )

  if not _uses_ab_result_chain(snapshot.entity_type):
    return finish("skipped", "non_aktiebolag")
  if snapshot.is_closed:
    return finish("skipped", "period_closed")
  if snapshot.locked_at:
    return finish("skipped", "period_locked")
  if snapshot.existing_posted_appropriation:
    return finish("skipped", "already_corrected")
  if not opening_entry_id:
    return finish("manual_review", "missing_explicit_opening_balance")
  if not snapshot.opening_balance_entry_valid:
    return finish("manual_review", "invalid_opening_balance_entry")
  if not snapshot.required_accounts_active:
    return finish("manual_review", "missing_required_accounts")
  if is_zero_ore(opening_net) and is_zero_ore(current_net):
    return finish("skipped", "no_result_to_move")
  if not is_zero_ore(opening_net) and is_zero_ore(current_net):
    return finish("skipped", "already_disposed")
  if not equal_ore(current_net, opening_net):
    return finish("manual_review", "current_balance_differs")
  if non_opening_entry_ids:
    return finish("manual_review", "intervening_2099_activity")

  plan = HistoricalResultRepairPlan(
    company_id=snapshot.company_id,
    period_id=snapshot.period_id,
    period_name=snapshot.period_name,
    period_start=snapshot.period_start,
    opening_net=opening_net,
    current_net=current_net,
    amount=round_ore(abs(current_net)),
    direction="profit" if current_net > 0 else "loss",
    lines=_result_lines(current_net),
    opening_balance_entry_id=opening_entry_id,
    opening_balance_voucher_label=snapshot.opening_balance_voucher_label,
  )
  return replace(finish("skipped", "ready"), status="safe", plan=plan)


async def _read(session: AsyncSession, message: str, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  """One read; a failed read raises `<message>: <pg message>` as the TS threw on `result.error`."""
  try:
    async with session.begin_nested():
      return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]
  except DBAPIError as e:
    raise RuntimeError(f"{message}: {pg_error_message(e)}") from e


async def assess_historical_result_repair(session: AsyncSession, company_id: UUID | str, period_id: UUID | str) -> HistoricalResultRepairAssessment:
  """assessHistoricalResultRepair: load and classify one historical period. This function never writes."""
  company, period = str(company_id), str(period_id)
  settings = await _read(
    session, "Failed to read company settings", "SELECT entity_type FROM company_settings WHERE company_id = CAST(CAST(:c AS text) AS uuid)", {"c": company}
  )
  if len(settings) > 1:
    raise RuntimeError("Failed to read company settings: JSON object requested, multiple (or no) rows returned")
  period_rows = await _read(
    session,
    "Failed to read fiscal period",
    """SELECT name, period_start, is_closed, locked_at, opening_balance_entry_id FROM fiscal_periods
        WHERE id = CAST(CAST(:p AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)""",
    {"p": period, "c": company},
  )
  if len(period_rows) != 1:
    # `.single()` on no row is an error, so the TS reported PostgREST's message.
    raise RuntimeError("Failed to read fiscal period: JSON object requested, multiple (or no) rows returned")
  existing = await _read(
    session,
    "Failed to check existing result appropriation",
    """SELECT id FROM journal_entries
        WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND fiscal_period_id = CAST(CAST(:p AS text) AS uuid)
          AND source_type = 'result_appropriation' AND status = 'posted' LIMIT 1""",
    {"c": company, "p": period},
  )

  row = period_rows[0]
  opening_id = str(row["opening_balance_entry_id"]) if row["opening_balance_entry_id"] is not None else None
  base = HistoricalResultRepairSnapshot(
    company_id=company,
    period_id=period,
    period_name=row["name"],
    period_start=pg_value(row["period_start"]),
    entity_type=settings[0]["entity_type"] if settings else None,
    is_closed=row["is_closed"],
    locked_at=pg_value(row["locked_at"]),
    opening_balance_entry_id=opening_id,
    opening_balance_entry_valid=False,
    opening_balance_voucher_label=None,
    required_accounts_active=False,
    existing_posted_appropriation=bool(existing),
    result_account_lines=[],
  )
  if not _uses_ab_result_chain(base.entity_type) or base.is_closed or base.locked_at or base.existing_posted_appropriation or not opening_id:
    return classify_historical_result_repair(base)

  opening = await _read(
    session,
    "Failed to read opening-balance entry",
    """SELECT id, status, source_type, voucher_series, voucher_number FROM journal_entries
        WHERE id = CAST(:id AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid) AND fiscal_period_id = CAST(CAST(:p AS text) AS uuid)""",
    {"id": opening_id, "c": company, "p": period},
  )
  accounts = await _read(
    session,
    "Failed to read required accounts",
    """SELECT account_number FROM chart_of_accounts
        WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND is_active = true AND account_number = ANY(CAST(:n AS text[]))""",
    {"c": company, "n": [RESULT_ACCOUNT, PRIOR_RESULT_ACCOUNT]},
  )
  lines = await fetch_entry_lines(
    session,
    line_columns="id, journal_entry_id, debit_amount, credit_amount",
    filter_entries=lambda q: q.eq("company_id", company).eq("fiscal_period_id", period).in_("status", ["posted", "reversed"]),
    filter_lines=lambda q: q.eq("account_number", RESULT_ACCOUNT),
    attach_entries_as=None,
  )

  active = {a["account_number"] for a in accounts}
  entry = opening[0] if opening else None
  return classify_historical_result_repair(
    replace(
      base,
      opening_balance_entry_valid=entry is not None and entry["status"] == "posted" and entry["source_type"] == "opening_balance",
      opening_balance_voucher_label=format_voucher(entry)
      if entry is not None and entry["voucher_series"] is not None and entry["voucher_number"] is not None
      else None,
      required_accounts_active=RESULT_ACCOUNT in active and PRIOR_RESULT_ACCOUNT in active,
      result_account_lines=[{**line, "journal_entry_id": str(line["journal_entry_id"])} for line in lines],
    )
  )


async def assert_repair_attribution_user(session: AsyncSession, company_id: UUID | str, user_id: UUID | str) -> None:
  """assertRepairAttributionUser: the posted entry is attributed to user_id, so require an actual membership row; a
  mistyped uuid must not attribute a financial journal entry to a user outside the company (an operator script runs
  unscoped, so nothing else would catch it)."""
  try:
    async with session.begin_nested():
      found = (
        await session.execute(
          text("SELECT user_id FROM company_members WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND user_id = CAST(CAST(:u AS text) AS uuid) LIMIT 1"),
          {"c": str(company_id), "u": str(user_id)},
        )
      ).first()
  except DBAPIError as e:
    raise RuntimeError(f"Failed to verify company membership: {pg_error_message(e)}") from e
  if found is None:
    raise RuntimeError(f"User {user_id} is not a member of company {company_id}: refusing to attribute the repair entry")


async def post_historical_result_repair(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, period_id: UUID | str
) -> tuple[HistoricalResultRepairAssessment, dict[str, Any] | None]:
  """postHistoricalResultRepair: re-assess immediately before posting and write only an unambiguous plan. Returns
  (assessment, entry); entry is None unless the plan was safe and posted."""
  await assert_repair_attribution_user(session, company_id, user_id)
  assessment = await assess_historical_result_repair(session, company_id, period_id)
  if assessment.status != "safe" or assessment.plan is None:
    return assessment, None

  plan = assessment.plan
  # BFL 5 kap 6-7 §§: the verifikat must reference its underlag. For this historical repair the underlag is the
  # validated opening-balance entry, linked machine-readably via source_id and human-readably in the note.
  underlag_label = f"verifikat {plan.opening_balance_voucher_label}" if plan.opening_balance_voucher_label else f"verifikat {plan.opening_balance_entry_id}"
  entry = await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: result_appropriation_business_event(
      fiscal_period_id=str(period_id), period_start=plan.period_start, amount=plan.amount, link_basis=scope_free_link_basis_columns("system_derived")
    ),
    input_={
      "fiscal_period_id": str(period_id),
      "entry_date": plan.period_start,
      "description": f"Omföring av föregående års resultat ({RESULT_ACCOUNT} → {PRIOR_RESULT_ACCOUNT})",
      "source_type": "result_appropriation",
      "source_id": plan.opening_balance_entry_id,
      "notes": (
        f"Underlag: ingående balans, {underlag_label} ({plan.opening_balance_entry_id}). "
        + f"Historisk rättelse av kvarliggande föregående års resultat på {RESULT_ACCOUNT}."
      ),
      "lines": plan.lines,
    },
  )
  return assessment, entry


__all__ = [
  "HistoricalResultRepairAssessment",
  "HistoricalResultRepairPlan",
  "HistoricalResultRepairReason",
  "HistoricalResultRepairSnapshot",
  "assert_repair_attribution_user",
  "assess_historical_result_repair",
  "classify_historical_result_repair",
  "get_historical_result_repair_scope_error",
  "post_historical_result_repair",
]
