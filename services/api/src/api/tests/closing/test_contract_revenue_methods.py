"""Port of src/lib/bokslut/pagaende-arbeten/__tests__/methods.test.ts: the names of the pågående arbeten methods."""

import json
from pathlib import Path

import pytest
from api.closing.contract_revenue_methods import CONTRACT_REVENUE_METHOD_NAMES, contract_revenue_method_in_text
from api.reports.behandlingshistorik import audit_row_to_event

MESSAGES = Path(__file__).parents[6] / "apps/web/src/messages"


def test_are_the_names_k3_kapitel_23_uses_never_k2s() -> None:
  """Never huvudregeln or alternativregeln."""
  assert CONTRACT_REVENUE_METHOD_NAMES == {"successiv": "Successiv vinstavräkning", "fardigstallande": "Färdigställandemetoden"}
  assert contract_revenue_method_in_text("successiv") == "successiv vinstavräkning"
  assert contract_revenue_method_in_text("fardigstallande") == "färdigställandemetoden"


def test_are_what_the_register_page_shows_in_swedish_and_the_english_page_names_both() -> None:
  def shown(locale: str) -> tuple[str, str]:
    page = json.loads((MESSAGES / f"{locale}.json").read_text())["contract_revenue"]
    return page["method_successiv"], page["method_fardigstallande"]

  assert shown("sv") == (CONTRACT_REVENUE_METHOD_NAMES["successiv"], CONTRACT_REVENUE_METHOD_NAMES["fardigstallande"])
  assert shown("en") == ("Percentage of completion", "Completed contract")


@pytest.mark.needs_stub("api.reports.behandlingshistorik.audit_row_to_event")
@pytest.mark.parametrize("method", CONTRACT_REVENUE_METHOD_NAMES)
def test_are_what_the_behandlingshistorik_states_for_a_chosen_method(method: str) -> None:
  """The report keeps its own copy of the names."""
  event = audit_row_to_event(
    {
      "id": f"audit-{method}",
      "user_id": "user-1",
      "company_id": "company-1",
      "action": "INSERT",
      "table_name": "contract_revenue_settings",
      "record_id": "crs-1",
      "actor_id": "user-1",
      "actor_type": "user",
      "actor_label": None,
      "old_state": None,
      "new_state": {"id": "crs-1", "company_id": "company-1", "method": method, "revenue_account": "3095"},
      "description": None,
      "created_at": "2026-03-10T10:00:00.000Z",
    }
  )
  assert event is not None
  assert f"Metod: {CONTRACT_REVENUE_METHOD_NAMES[method]}" in event["details"]  # type: ignore[index]
