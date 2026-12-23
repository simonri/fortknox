"""What the unexplained checks share (port of src/lib/unexplained/shared.ts, reconciliation.api.06, ported early by
reconciliation.api.05): the company facts they branch on (read once per queue), the refusal sentences, and the line
that turns a failed read into a cannot_check instead of a zero."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text

from api.accounts.account_roles import AccountRole, AccountRoleError, AccountRoleScope, resolve_account_role
from api.common.errors import get_structured_error
from api.common.format import format_amount
from api.common.js_json import js_number
from api.common.logger import create_logger
from api.money import Number, round_ore, to_double
from api.reconciliation import db
from api.reconciliation.unexplained.types import CheckContext, CheckItem, CheckRefusal, CheckRun, CheckSide, CheckSubject

log = create_logger("unexplained")


@dataclass(frozen=True, slots=True)
class CompanyFacts:
  # companies.jurisdiction: the account-role pack the company books in.
  jurisdiction: str
  # companies.ledger_currency: the currency every ledger balance is in.
  ledger_currency: str | None
  # company_settings.accounting_method; None defaults to faktureringsmetoden.
  accounting_method: Literal["accrual", "cash"]
  vat_registered: bool


async def company_facts(ctx: CheckContext) -> CompanyFacts:
  """companyFacts: the company facts, read once per context. Raises on a failed read."""
  if ctx.facts is None:
    company = await db.one(ctx.session, "SELECT jurisdiction, ledger_currency FROM companies WHERE id = CAST(:c AS uuid)", {"c": ctx.company_id}) or {}
    settings = (
      await db.one(ctx.session, "SELECT accounting_method, vat_registered FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": ctx.company_id})
      or {}
    )
    ctx.facts = CompanyFacts(
      jurisdiction=company.get("jurisdiction") or "",
      ledger_currency=company.get("ledger_currency"),
      accounting_method="cash" if settings.get("accounting_method") == "cash" else "accrual",
      vat_registered=settings.get("vat_registered") is True,
    )
  return ctx.facts


def role_accounts(facts: CompanyFacts, roles: Sequence[AccountRole]) -> tuple[list[str], None] | tuple[None, CheckRefusal]:
  """roleAccounts: the accounts the roles resolve to for the company, or the refusal that says which role is missing."""
  try:
    return [resolve_account_role(AccountRoleScope(jurisdiction=facts.jurisdiction), role) for role in roles], None
  except AccountRoleError as err:
    return None, {
      "code": "ACCOUNT_ROLE_UNAVAILABLE",
      "message_sv": f"Bolagets land ({err.jurisdiction or 'okänt'}) har inget konto för rollen {err.role}, så kontrollen kan inte köras.",
      "message_en": f"The company's jurisdiction ({err.jurisdiction or 'unknown'}) has no account for the role {err.role}, so the check cannot run.",
      "details": {"role": err.role, "jurisdiction": err.jurisdiction},
    }


def no_fiscal_period(on: str) -> CheckRefusal:
  return {
    "code": "NO_FISCAL_PERIOD",
    "message_sv": f"Inget räkenskapsår i bokföringen omfattar {on}, så det finns inget bokfört saldo att jämföra med.",
    "message_en": f"No fiscal period in the books covers {on}, so there is no booked balance to compare with.",
    "details": {"date": on},
  }


def source_failed(check_id: str, report: str, err: BaseException) -> CheckRefusal:
  """sourceFailed: a failed read as a refusal. A transient failure is marked retryable; any failure is logged. Never a
  zero: the check answers cannot_check."""
  retryable = get_structured_error(err).retryable
  log.warn("check source failed", {"checkId": check_id, "report": report, "retryable": retryable, "error": str(err)})
  return {
    "code": "SOURCE_FAILED",
    "message_sv": f"Underlaget ({report}) gick inte att läsa, så kontrollen kunde inte köras.{' Försök igen om en stund.' if retryable else ''}",
    "message_en": f"The source ({report}) could not be read, so the check could not run.{' Try again shortly.' if retryable else ''}",
    "retryable": retryable,
    "details": {"report": report},
  }


def cannot_check(subject: CheckSubject, as_of: str, refusal: CheckRefusal, sides: list[CheckSide] | None = None) -> CheckRun[Any]:
  """cannotCheck: a cannot_check run."""
  return {
    "subject": subject,
    "status": "cannot_check",
    "difference": None,
    "as_of": as_of,
    "summary_sv": refusal["message_sv"],
    "sides": sides or [],
    "refusal": refusal,
    "source": None,
  }


def status_for(difference: Decimal, tolerance: Decimal) -> Literal["ok", "unexplained"]:
  """statusFor: ok or unexplained for a difference against the tolerance."""
  return "ok" if abs(to_double(difference)) <= to_double(tolerance) + 1e-9 else "unexplained"


def kronor(amount: Number) -> str:
  """ "12 345,67 kr" for the Swedish summaries."""
  return f"{format_amount(round_ore(amount))} kr"


def sum_ore(values: Iterable[Decimal]) -> Decimal:
  """sumOre: the sum rounded to öre at the end, so many small addends do not drift."""
  return round_ore(sum(values, Decimal(0)))


def js_amount(amount: Decimal) -> str:
  """An amount inside an English note, as a template literal prints the number."""
  return js_number(to_double(amount))


async def sort_items(ctx: CheckContext, items: Iterable[CheckItem]) -> list[CheckItem]:
  """`(a.date ?? '').localeCompare(b.date ?? '') || a.label.localeCompare(b.label)`: the labels in the server's default
  locale (en-US), which Postgres' ICU collation ranks."""
  listed = list(items)
  labels = sorted({item["label"] for item in listed})
  if len(labels) > 1:
    rows = await ctx.session.execute(
      text('SELECT s, dense_rank() OVER (ORDER BY s COLLATE "en-US-x-icu") AS r FROM unnest(CAST(:labels AS text[])) AS s'), {"labels": labels}
    )
    rank = {row.s: int(row.r) for row in rows}
  else:
    rank = dict.fromkeys(labels, 0)
  return sorted(listed, key=lambda item: (item["date"] or "", rank[item["label"]]))
