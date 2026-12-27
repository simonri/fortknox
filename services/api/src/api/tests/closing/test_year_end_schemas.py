"""The field descriptions of the loss carryforward and stock count bodies are the argument docs of their operations: the v1 API
and the MCP tools build their inputs from these schemas."""

import pytest
from api.closing.loss_carryforward import OwnershipChangeSchema, SaveLossCarryforwardSchema
from api.closing.stock_count.schemas import SaveStockCountSchema, StockCountRowSchema
from pydantic import BaseModel


@pytest.mark.parametrize(
  ("schema", "undescribed"),
  [(OwnershipChangeSchema, set()), (SaveLossCarryforwardSchema, {"note"}), (StockCountRowSchema, set()), (SaveStockCountSchema, {"note", "rows"})],
)
def test_every_field_accounted_describes_is_described(schema: type[BaseModel], undescribed: set[str]) -> None:
  assert {name for name, field in schema.model_fields.items() if not field.description} == undescribed


def test_the_texts_are_accounteds() -> None:
  assert OwnershipChangeSchema.model_fields["group_block_last_year"].description == (
    "The last fiscal year the koncernbidragsspärr covers, as the calendar year it ends in. Default: the change year + 5 (40:18)."
  )
  assert SaveLossCarryforwardSchema.model_fields["source"].description == (
    "Where brought_forward comes from: manual, ink2_history (the previous year's declaration), "
    + "tax_assessment (the slutskattebesked) or computed (the previous year in this register)."
  )
  assert SaveStockCountSchema.model_fields["roll_forward_note"].description == (
    "Required when count_date is not balansdagen: how the count was rolled forward to it (LIV 1 §)."
  )
