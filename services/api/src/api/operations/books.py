"""The bookkeeping services' context and outcome, for the operations over them: the same shapes as an operation's own, of the types
api.bookkeeping.fiscal_year_service declares."""

from collections.abc import Callable
from dataclasses import fields
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext as BooksContext
from api.bookkeeping.fiscal_year_service import OperationOutcome as BooksOutcome
from api.operations.types import OperationContext, OperationOutcome


def books_context(ctx: OperationContext) -> BooksContext:
  return BooksContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, log=ctx.log)


def books_outcome(outcome: BooksOutcome, public: Callable[[Any], Any] | None = None) -> OperationOutcome:
  """`public` maps what a write or read answers to the operation's output; failures and previews pass through."""
  answer: dict[str, Any] = {field.name: getattr(outcome, field.name) for field in fields(outcome)}
  answer |= {"created": bool(outcome.created), "warnings": outcome.warnings or None}
  if public is not None and outcome.ok and not outcome.dry_run:
    answer["data"] = public(outcome.data)
  return OperationOutcome(**answer)
