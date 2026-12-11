"""tenancy.api.05 against Node (fixtures from docs/port/tools/parity/record_tenancy_attribution.py): who did something,
in words (src/lib/attribution/format-actor.ts), and the popup outcome page (src/lib/branding/popup-outcome-page.ts)."""

from typing import Any

from api.companies.attribution import agent_display_name, format_actor_attribution, mcp_client_display_name
from api.companies.standalone_page import PopupOutcomePage, render_popup_outcome_page
from api.tests.parity.conftest import UNDEFINED


def _undefined(raw: Any) -> bool:
  # The fixture loader's UNDEFINED; compared by type, since pytest may import the conftest under a second name.
  return raw is UNDEFINED or type(raw).__name__ == type(UNDEFINED).__name__


def _value(raw: Any) -> Any:
  return None if _undefined(raw) else raw


def _inline(options: Any) -> bool:
  return not _undefined(options) and bool(options.get("inline"))


def test_agent_display_name(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda actor_type, label, _words, options: agent_display_name(_value(actor_type), _value(label), inline=_inline(options)),
    parity_fixture("tenancy/agent_display_name.expected.json.gz"),
  )


def test_format_actor_attribution(parity_fixture, assert_parity) -> None:
  def run(input_: dict[str, Any], _words: Any, options: Any) -> str:
    return format_actor_attribution(
      _value(input_.get("actorType")), _value(input_.get("actorLabel")), _value(input_.get("personName")), inline=_inline(options)
    )

  assert_parity(run, parity_fixture("tenancy/format_actor_attribution.expected.json.gz"))


def test_mcp_client_display_name(parity_fixture, assert_parity) -> None:
  assert_parity(lambda client: mcp_client_display_name(_value(client)), parity_fixture("tenancy/mcp_client_display_name.expected.json.gz"))


def test_render_popup_outcome_page(parity_fixture, assert_parity) -> None:
  def run(page: dict[str, Any]) -> str:
    return render_popup_outcome_page(
      PopupOutcomePage(title=page["title"], note=page["note"], script=page["script"], csp_nonce=page["cspNonce"], message=page.get("message"))
    )

  assert_parity(run, parity_fixture("tenancy/render_popup_outcome_page.expected.json.gz"))
