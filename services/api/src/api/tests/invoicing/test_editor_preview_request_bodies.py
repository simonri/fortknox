"""The schema half of src/lib/invoices/editor/__tests__/preview-request.test.ts ("passes the preview schema, also for a
half-filled form" and "survives a cleared number field"): Accounted parsed buildEditorPreviewRequest's bodies with
the route's InvoicePreviewSchema. The builder is the web port (apps/web/src/lib/invoices/editor/preview-request.ts),
whose vitest pins the bodies as apps/web/src/lib/invoices/editor/preview-request.bodies.json; the schema is the API's.
"""

import json
from pathlib import Path
from typing import Any

from api.common.api_schemas.invoices import InvoicePreviewSchema
from api.common.zod import safe_parse, zod_output
from api.tests.port_manifest import behind_pin

BODIES: dict[str, Any] = json.loads(
  (Path(__file__).resolve().parents[6] / "apps/web/src/lib/invoices/editor/preview-request.bodies.json").read_text(encoding="utf-8")
)


class TestEditorPreviewBodiesPassThePreviewSchema:
  def test_passes_the_preview_schema_also_for_a_half_filled_form(self) -> None:
    assert safe_parse(InvoicePreviewSchema, BODIES["full"]).success is True
    parsed = safe_parse(InvoicePreviewSchema, BODIES["half_filled"])
    assert parsed.success is True
    data = zod_output(parsed.data)
    assert data["customer_id"] is None
    assert data["items"] == []

  def test_survives_a_cleared_number_field_nan_serializes_as_null(self) -> None:
    assert BODIES["cleared_number"]["items"][0]["quantity"] is None
    assert safe_parse(InvoicePreviewSchema, BODIES["cleared_number"]).success is True

  @behind_pin("files", "src/lib/invoices/invoice-vat-override.ts", "the override gains reverse_charge_domestic and outside_scope at the pin")
  def test_the_two_treatments_the_editor_states_itself_pass_the_schema(self) -> None:
    domestic = safe_parse(InvoicePreviewSchema, BODIES["reverse_charge_domestic"])
    assert domestic.success is True
    assert zod_output(domestic.data)["vat_treatment"] == "reverse_charge_domestic"
    interest = safe_parse(InvoicePreviewSchema, BODIES["late_interest"])
    assert interest.success is True
    data = zod_output(interest.data)
    assert data["vat_treatment"] == "outside_scope"
    assert data["is_late_interest_invoice"] is True
