"""Re-record the tenancy.api.05 parity fixtures from Accounted (PLAN §6.2): who did something, in words, and the
popup outcome page.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_tenancy_attribution.py   # writes the *.expected.json.gz files

| Fixture (under tenancy/)                       | TS                                                       | Python                                                |
| ---------------------------------------------- | -------------------------------------------------------- | ----------------------------------------------------- |
| agent_display_name.expected.json.gz            | src/lib/attribution/format-actor.ts#agentDisplayName      | api.companies.attribution.agent_display_name          |
| format_actor_attribution.expected.json.gz      | src/lib/attribution/format-actor.ts#formatActorAttribution | api.companies.attribution.format_actor_attribution |
| mcp_client_display_name.expected.json.gz       | src/lib/attribution/format-actor.ts#mcpClientDisplayName  | api.companies.attribution.mcp_client_display_name     |
| render_popup_outcome_page.expected.json.gz     | src/lib/branding/popup-outcome-page.ts#renderPopupOutcomePage | api.companies.standalone_page.render_popup_outcome_page |

The words are the default SV_ATTRIBUTION_WORDS (the argument is left undefined). The labels and names carry the
characters JS's trim and \\s read differently from Python's (U+FEFF, U+0085, U+001C) and the provider suffixes.
"""

import itertools
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
TENANCY = HERE.parents[3] / "services/api/src/api/tests/parity/tenancy"
UNDEFINED = {"$undefined": True}

ACTOR_TYPES = [None, UNDEFINED, "user", "api_key", "mcp_oauth", "service_account", "agent_chat", "cron", "system", "other", ""]
LABELS = [
  None,
  UNDEFINED,
  "",
  "  ",
  "﻿",
  "\u0085",
  "Claude (Anthropic)",
  "ChatGPT (OpenAI)",
  "Grok (xAI)",
  "Copilot Studio (Microsoft)",
  "Lagerroboten (registered client)",
  " (Anthropic)",
  "(Anthropic)",
  "Claude (Anthropic)",
  "Claude\u0085(Anthropic)",
  "Claude﻿(Anthropic)",
  "Claude (Anthropic) ",
  "Claude (Anthropic)\n",
  "Claude (Anthropic) (OpenAI)",
  "MCP-klient (OAuth)",
  " MCP-klient (OAuth) ",
  "Lager (test)",
  "\u001cLager\u001c",
  "﻿Lager﻿",
  "Lagerskript",
  "anna@example.se",
  "ärende",
  "ß-konto",
]
PEOPLE = [None, UNDEFINED, "", " ", "﻿", "\u0085", "Jonas Ek", " Jonas Ek ", "﻿Jonas﻿", "ölander"]
CLIENTS = [
  None,
  UNDEFINED,
  "",
  "  ",
  "﻿claude",
  "\u0085claude",
  "claude",
  "claude-code",
  "claude_code",
  "claudecode",
  "Claude-Connector",
  " CLAUDE-DESKTOP ",
  "chatgpt",
  "codex",
  "cursor",
  "gemini",
  "gemeni",
  "grok",
  "openclaw",
  "opencode",
  "accounted-cli",
  "vscode",
  "zed",
  "other",
  "jonas-run-17",
  "x-claude",
  "İclaude",
]


PAGE_TEXTS = ["", "Anslutningen misslyckades", "A <b>title</b> & 'more'", '</script><img src=x onerror=alert(1)> & "x"', "rad 1\nrad 2", "ÅÄÖ \u2028 \ufeff"]
NONCES = ["nonce-123", 'a"><script>alert(1)</script>', "", "&amp;"]


def popup_cases() -> list[list[object]]:
  cases: list[list[object]] = []
  for i, (title, message, note, nonce) in enumerate(itertools.product(PAGE_TEXTS, [UNDEFINED, *PAGE_TEXTS], PAGE_TEXTS, NONCES)):
    page: dict[str, object] = {"title": title, "note": note, "script": f'window.opener.postMessage({{ type: "x{i}" }}, "*") </b>', "cspNonce": nonce}
    if message is not UNDEFINED:
      page["message"] = message
    cases.append([page])
  return cases


def record(export: str, cases: list[list[object]], out: Path, tmp: Path, module: str = "src/lib/attribution/format-actor.ts") -> None:
  import json

  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  TENANCY.mkdir(exist_ok=True)
  options = [UNDEFINED, {"inline": True}, {"inline": False}]
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record(
      "agentDisplayName",
      [[a, label, UNDEFINED, o] for a, label, o in itertools.product(ACTOR_TYPES, LABELS, options)],
      TENANCY / "agent_display_name.expected.json.gz",
      t,
    )
    record(
      "formatActorAttribution",
      [
        [{"actorType": a, "actorLabel": label, "personName": p}, UNDEFINED, o]
        for a, label, p, o in itertools.product(ACTOR_TYPES, LABELS, PEOPLE, options)
      ],
      TENANCY / "format_actor_attribution.expected.json.gz",
      t,
    )
    record("mcpClientDisplayName", [[c] for c in CLIENTS], TENANCY / "mcp_client_display_name.expected.json.gz", t)
    record(
      "renderPopupOutcomePage",
      popup_cases(),
      TENANCY / "render_popup_outcome_page.expected.json.gz",
      t,
      module="src/lib/branding/popup-outcome-page.ts",
    )


if __name__ == "__main__":
  main()
