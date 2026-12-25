"""Where the switch from Enable Banking to Open Payments is done, as a URL (port of src/lib/bank-feed/switch-link.ts,
ported early by banking.delta.07): the Kopplingar page with the connection named, which the page turns into Koppla banken
in switch mode for that row.
"""

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

SWITCH_DEEP_LINK_PARAM = "bank_connect_switch"

BANK_FILE_IMPORT_PATH = "/import?mode=bank"
"""Where a bank the new provider does not reach goes on: the bank file import."""


def switch_deep_link(connection_id: str, origin: str = "") -> str:
  """`/settings/connections?bank_connect_switch=<connection id>`, with an origin for mail."""
  return f"{origin}/settings/connections?{SWITCH_DEEP_LINK_PARAM}={quote(connection_id, safe="!'()*-._~")}"


def switch_link_for(state: Mapping[str, Any], origin: str = "") -> str:
  """The one connection's deep link, or Kopplingar when several wait (each row there offers the switch)."""
  pending = state["pending"]
  return switch_deep_link(pending[0]["connection_id"], origin) if len(pending) == 1 else f"{origin}/settings/connections"
