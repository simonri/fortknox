"""Record the agent.api.02 fixtures from Accounted (PLAN §6.2), on seeded cases.

docs/port/tools/parity/setup.sh                          # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api02.py     # writes tests/parity/agent/*.expected.json.gz"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

WORDS = [
  *("Kvitto från Åhléns", "swedish-vat", "SWEDISH", "Swedish moms", "É", "ﬁnal", "œuvre", "100%", "--", "a" * 90, "İstanbul"),
  *("Skicka via Gmail", "epost", "e-post", "Mejla kunden", "mailen", "outlook", "inkorgen", "Bankkonto", "kontoutdrag", "skattekontot", "AGI", "agil"),
  *("momsdeklarationen", "anna.b+x@example.se", "070-123 45 67", "+46701234567", "1070123456", "19900101-1234", "900101+1234", "20261301-1234"),
  *("556016-7452", "SE45 5000 0000 0583 9825 7466", "5050-1055 bankgiro", "123-4567 till BG", "123-4567", "abcSE4550000000058398257466"),
  *("Klart.", "Vad nu?", "Ja!", "t.ex. detta", "lång " * 45, "😀" * 70, "\u00a0", "\ufeffx", "\t", "  ", "\r\n", "\u2028"),
]
BLOCKS = [
  "\n## Så beskrev användaren det\nmina egna ord\n\nmer",
  "\n## How the user described it\nmy words",
  "\n## Steg\n- ett\n- två",
  "\n## Så beskrev användaren det extra\nkvar",
  "\n\n\n",
  "\n# Rubrik",
]
SCALARS = [
  *("yes", "No", "on", "n", "y", "off", "true", "True", "tRue", "null", "~", "Null", "1", "1_000", "-12", "+1", "0x1F", "0o17", "017", "0b11", "1.5", ".5"),
  *("1e3", "1.", "-.5", "+.5", ".inf", "-.Inf", ".nan", "1:30", "12:30:45.5", "2026-01-31", "2026-1-3", "2026-1-3 10:11:12", "2026-01-31T10:11:12Z"),
  *(
    "2026-01-31 10:11:12 +1",
    "<<",
    "=",
    "a: b",
    "a:b",
    "a #b",
    "a#b",
    "a:",
    "# a",
    "- a",
    "-a",
    "-",
    "?",
    "? a",
    "?a",
    ": a",
    ":a",
    "[a]",
    "{a}",
    "a, b",
    "'a'",
  ),
  *(
    '"a"',
    "it's",
    "a's: b",
    "&a",
    "*a",
    "!a",
    "%a",
    "@a",
    "`a`",
    "|",
    "> a",
    " a",
    "a ",
    "a\tb",
    "\ta",
    "a\nb",
    "a\nb\n",
    "a\n\n",
    "\na",
    "\n a",
    " a\nb",
    "\n",
  ),
  *(
    "a\n  b\n",
    "a\n\n\nb",
    "a\r\nb",
    "\x07bell",
    "\x1b",
    "a\x85b",
    "a\u00a0b",
    "a\u2028b",
    "\ufeff",
    "é",
    "😀",
    "\ue000",
    "\x7f",
    "åäö: moms",
    "...",
    "---",
    "--- a",
  ),
  *("x" * 200, "ett " * 60 + "slut", '\\"', "a\\b", "a\x07\\\"b\nc"),
]
# One character inside and outside the longest GitHub URL.
URL_LIMIT = ["a" * 7405, "a" * 7406]
GOOD = {"name": "x", "description": "d", "title": "T", "kind": "workflow", "author": "Anna-B", "industries": "[]", "language": "sv"}
EDITS: list[dict[str, str | None]] = [
  {},
  {"title": None},
  {"title": "yes"},
  {"title": "No"},
  {"title": "1"},
  {"title": "1_0"},
  {"title": "true"},
  {"title": "~"},
  {"title": ""},
  {"title": "2026-01-02"},
  {"title": "1:30"},
  {"title": "0x1G"},
  {"title": "'a''b'"},
  {"title": '"a\\u00e5"'},
  {"title": "|\n  a\n  b"},
  {"title": ">-\n  a\n  b"},
  {"title": "a: b"},
  {"title": "&x a"},
  {"title": "!!str 1"},
  {"title": "x" * 121},
  {"title": "x" * 120},
  {"name": "y"},
  {"description": None},
  {"description": "''"},
  {"description": "x" * 1025},
  {"description": "x" * 600},
  {"kind": "rules"},
  {"kind": "analysis"},
  {"kind": "knowledge"},
  {"author": "-a"},
  {"author": "a" * 40},
  {"author": "12"},
  {"author": "1a"},
  {"industries": "[bygg-hantverk, konsult-it]"},
  {"industries": "[flyg, x]"},
  {"industries": None},
  {"industries": "\n  - e-handel"},
  {"industries": "a"},
  {"language": "en"},
  {"language": "no"},
  {"language": None},
  {"submission": "00000000-0000-4000-8000-00000000000A"},
  {"submission": "nej"},
  {"extra": "[1, {a: b}]"},
  {"kind": "workflow\nkind: workflow"},
  {"kind": "[a", "title": None},
  {"kind": "workflow\n\tx: y"},
  {"name": None, "kind": None, "author": None},
]
BODIES = ["# Rubrik\n\ntext\n", "text", "", "## Nivå två\n#Inte\n#  Andra rubriken  \n", "# Å" + "x" * 130]


def skill_md(edit: dict[str, str | None], body: str, newline: str = "\n") -> str:
  front = [f"{key}: {value}" for key, value in {**GOOD, **edit}.items() if value is not None]
  return "\n".join(["---", *front, "---", "", body]).replace("\n", newline)


def text(rng: random.Random) -> str:
  parts = [rng.choice(WORDS if rng.random() < 0.85 else BLOCKS) for _ in range(rng.randint(1, 9))]
  return rng.choice([" ", " ", "\n", ""]).join(parts)


def parsed_cases() -> list[list[str]]:
  files = [["x", skill_md(edit, BODIES[0])] for edit in EDITS]
  files += [["x", skill_md({"title": None}, body)] for body in BODIES]
  files += [
    ["x", skill_md({}, BODIES[0], "\r\n")],
    ["x", "text"],
    ["x", "---\n---\n"],
    ["x", "---\n\n---\n"],
    ["x", "---\n# bara\n---\n"],
    ["x", "---\n- a\n---\nb"],
  ]
  files += [["x", skill_md({}, "a" * 32_768)], ["x", "\ufeff" + skill_md({}, "a")], ["x", skill_md({}, "a").rstrip("\n") + "\n---\nb"]]
  return files + [[slug, skill_md({"name": slug}, "a")] for slug in ["X", "-a", "a_b", "swedish-vat", "a" * 100, "a" * 101, "åa", "1"]]


def underlag_cases() -> list[list[Any]]:
  """[tx, items]: receipts whose date does not parse, alone and among dated ones (the order of a sort that compares NaN)."""
  row = {"id": "tx", "date": "2026-05-12", "description": "ESPRESSO HOUSE", "merchant_name": None, "amount": -184, "currency": "SEK"}

  def item(
    item_id: str, supplier: str | None, date: str | None, total: float | None, prominent: list[Any] | None = None, currency: str = "SEK"
  ) -> dict[str, Any]:
    extracted = {
      "supplier": {"name": supplier},
      "invoice": {"invoiceDate": date, "currency": currency},
      "totals": {"total": total, "vatAmount": None},
      "prominentAmounts": prominent,
    }
    return {"id": item_id, "document_id": f"doc-{item_id}", "extracted_data": extracted, "channel_context": None}

  unparseable = "12 maj 2026"
  alone = [
    item("seller", "Espresso House", unparseable, 184),
    item("other", "Okänd", unparseable, 184),
    item("near", "Okänd", unparseable, 186),
    item("far", "Okänd", unparseable, 9000),
    item("nameless", None, unparseable, 184),
    item("euros", "Espresso House", unparseable, 184, currency="EUR"),
    item("printed", "Espresso House", unparseable, None, [{"amount": 184, "label": "Belopp"}]),
    item("blank", "Espresso House", "", 184),
    item("dateless", "Espresso House", None, 184),
  ]
  cases: list[list[Any]] = [[row, [one]] for one in alone]
  cases += [[row, alone], [row, alone[::-1]], [row, [alone[3], item("dated", "Okänd", "2026-05-12", 186)]]]
  rng = random.Random(2026)
  for _ in range(300):
    items = [
      item(
        str(i),
        rng.choice(["Espresso House", "Okänd", None]),
        rng.choice([unparseable, "okänt", "2026-05-12", "2026-05-13", "2026-05-16", "2026-05-18", None]),
        rng.choice([184, 184, 184.5, 186, 190]),
      )
      for i in range(rng.choice([2, 3, 4, 6, 12, 50]))
    ]
    cases.append([row, items if rng.random() < 0.5 else [one for one in items if one["extracted_data"]["totals"]["total"] == 184]])
  return cases


def record(tmp: Path, export: str, name: str, cases: Iterable[list[Any]], module: str = "parity:agent_skills_oracle.ts") -> None:
  inputs = tmp / f"{name}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  command = ["node", str(HERE / "run.mjs"), module, export, str(inputs), "--out", str(OUT / f"{name}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  rng = random.Random(20270101)
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "skills", "workflow_skills", [["workflow"], ["kvittojakten"]])
    record(tmp, "agents", "agents", [[]])
    record(
      tmp, "repoText", "community_text", [*([word] for word in [*WORDS, *BLOCKS, *SCALARS, "", "å" * 1300, *URL_LIMIT]), *([text(rng)] for _ in range(300))]
    )
    written = [[value, value, "# A\n\ntext"] for value in SCALARS]
    record(tmp, "written", "community_written", [*written, *([text(rng)[:100], text(rng)[:400], text(rng)] for _ in range(150))])
    record(tmp, "parsed", "community_parsed", parsed_cases())
    record(tmp, "scoreUnderlagCandidates", "underlag_candidates", underlag_cases(), "src/lib/agent-context/underlag-candidates.ts")


if __name__ == "__main__":
  main()
