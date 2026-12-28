"""invoicing.api.23 against Node (fixtures from docs/port/tools/parity/record_invoicing_delivery.py): the delivery family of
packages/connect-contract and lib/invoices/distribution's fake adapter."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from api.common.zod import zod_output
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_port import CollectionsCallContext
from api.invoices.distribution_adapters.fake import FakeDeliveryAdapter
from api.mcp import connect_delivery_contract as contract

START = datetime(2026, 10, 4, 8, 0, 0, 250_000, tzinfo=UTC)


def _table() -> dict[str, Any]:
  return {
    "operations": {name: {"method": op["method"], "path": op["path"], "company": op["company"]} for name, op in contract.DELIVERY_OPERATIONS.items()},
    "startOperations": contract.DELIVERY_START_OPERATIONS,
  }


def _parse(operation: contract.DeliveryOperation, side: Any, body: Any) -> dict[str, Any]:
  result = contract.safe_parse_delivery(operation, side, body)
  if result.success:
    return {"success": True, "data": zod_output(result.data)}
  assert result.error is not None
  return {"success": False, "issues": [{"code": i.code, "path": list(i.path), "message": i.message} for i in result.error.issues]}


def _walk(steps: list[tuple[Any, str, dict[str, Any]]]) -> list[Any]:
  now = START
  adapter = FakeDeliveryAdapter(now=lambda: now, sent={})
  ctx = CollectionsCallContext("company-1", "fake-connection-company-1")

  async def run() -> list[Any]:
    nonlocal now
    refs: list[str] = []
    answers: list[Any] = []
    for minutes, operation, body in steps:
      now = START + timedelta(minutes=float(minutes))
      if "sent" in body:
        body = {"deliveryRef": refs[int(body["sent"]) % len(refs)] if refs else "nope"}
      try:
        answer = await getattr(adapter, operation)(ctx, body)
        if operation == "send":
          refs.append(answer["deliveryRef"])
        answers.append(answer)
      except CollectionsError as error:
        answers.append({"refused": error.code, "message": str(error), "detail": error.detail})
    return answers

  return asyncio.run(run())


def test_operation_table(parity_fixture, assert_parity) -> None:
  assert_parity(_table, parity_fixture("invoicing/delivery_table.expected.json.gz"))


def test_contract_schemas(parity_fixture, assert_parity) -> None:
  assert_parity(_parse, parity_fixture("invoicing/delivery_contract_parse.expected.json.gz"))


def test_fake_adapter_walks(parity_fixture, assert_parity) -> None:
  assert_parity(_walk, parity_fixture("invoicing/delivery_fake_walk.expected.json.gz"))
