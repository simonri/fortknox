"""An operation called as a door calls it: the input parsed, the run, and its answer as JSON, held to the output the operation declares."""

import json
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from api.common.zod import parse, zod_output
from api.operations.types import Operation, OperationContext, OperationOutcome
from sqlalchemy.ext.asyncio import AsyncSession


def _json(value: Any) -> Any:
  return float(value) if isinstance(value, Decimal) else str(value)


@dataclass
class Door:
  session: AsyncSession
  company_id: UUID
  user_id: UUID

  def context(self) -> OperationContext:
    return OperationContext(session=self.session, company_id=self.company_id, user_id=self.user_id, log=structlog.get_logger("test"))

  async def call(self, operation: Operation, body: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
    outcome = await operation.run(self.context(), zod_output(parse(operation.input, body)), dry_run=dry_run)
    if not outcome.ok or outcome.dry_run:
      return outcome
    data = json.loads(json.dumps(outcome.data, default=_json))
    # The parse drops a field the contract does not name, so it is told here.
    assert set(data) <= {field.alias or name for name, field in operation.output.model_fields.items()}, operation.id
    parse(operation.output, data)
    return replace(outcome, data=data)
