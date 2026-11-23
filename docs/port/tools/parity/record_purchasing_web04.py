"""Re-record the purchasing.web.04 parity fixtures from Accounted's email-body-underlag.tsx (PLAN §4.6, §6.2).

  docs/port/tools/parity/setup.sh                                                        # once
  (cd services/api && uv run python -I ../../docs/port/tools/parity/record_purchasing_web04.py)

pypdfium2 comes from the API's environment, hence `uv run`.

- `email_body_to_text`, `is_substantive_body`, `email_body_underlag_model`: emailBodyToText, isSubstantiveBody and
  buildEmailBodyUnderlagModel (purchasing_email_body_underlag_oracle.ts) over a corpus of the characters JS and
  Python disagree on as whitespace (U+FEFF, U+001C-U+001F, U+0085, U+180E, U+200B) and the ones they agree on, at
  the edges, inside and alone, plus bodies and header values past the length budgets in astral characters (UTF-16
  lengths).
- `email_body_underlag_pdf_text`: renderEmailBodyUnderlag's react-pdf output for the test's RENDER_INPUT and a
  truncated mail, reduced to each page's text as pypdfium2 extracts it (the PDF itself carries render-time dates).

The corpus is fixed, so a re-record reproduces the files byte for byte.
"""

import base64
import gzip
import json
import subprocess
import tempfile
from pathlib import Path

import pypdfium2 as pdfium

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/purchasing"
ORACLE = "parity:purchasing_email_body_underlag_oracle.ts"

RECEIPT_HTML = """
<html><body>
<table>
<tr><td>Spotify Premium</td><td>119,00 kr</td></tr>
<tr><td>Moms 25%</td><td>23,80 kr</td></tr>
<tr><td><b>Totalt</b></td><td><b>119,00 kr</b></td></tr>
</table>
<p>Ordernummer: 4711-2026 &amp; tack för ditt köp!</p>
<img src="cid:logo@x" alt="">
</body></html>"""

FORWARD_HEADER = "---------- Forwarded message ---------\nFrån: Spotify <no-reply@spotify.com>\nDate: tors 18 sep. 2026 kl 14:03\n"
RENDER_TEXT = (
  FORWARD_HEADER + "Subject: Ditt kvitto\nTo: <anna@example.se>\n\nSpotify Premium 119,00 kr\nMoms 25% 23,80 kr\nTotalt 119,00 kr\nOrdernummer: 4711-2026"
)

BASE = {
  "from": "Anna Andersson <anna@example.se>",
  "to": ["acme-ab-x7f2@arcim.io"],
  "subject": "Fwd: Ditt kvitto",
  "receivedAt": "2026-09-18T12:03:00Z",
  "messageId": "<msg-1@example.se>",
  "html": RECEIPT_HTML,
  "text": None,
}
RENDER_INPUT = {**BASE, "text": RENDER_TEXT}

DISPUTED = ["﻿", "\x1c", "\x1d", "\x1e", "\x1f", "\x85", "᠎", "​"]
AGREED = [" ", "\t", "\n", "\x0b", "\x0c", "\r", "\xa0", " ", " ", " ", " ", " ", " ", " ", "　"]
ASTRAL = "\U0001d400"  # MATHEMATICAL BOLD CAPITAL A: two UTF-16 units, drawn as '?'
MAX_BODY = 200_000


def _texts() -> list[str]:
  out: list[str] = []
  for ch in DISPUTED + AGREED:
    out += [ch, ch * 120, f"{ch}Kvitto 119,00 kr{ch}", f"a{ch}{ch}b\n{ch}\nc{ch}", ch + "x" * 119, "x" * 119 + ch * 3]
  out += [ASTRAL * 60, ASTRAL * 59, ASTRAL * (MAX_BODY // 2 + 5), "x" * (MAX_BODY - 1) + ASTRAL + "y"]
  return out


def _body_cases() -> list[tuple[str | None, str | None]]:
  pairs: list[tuple[str | None, str | None]] = [(None, t) for t in _texts()]
  for ch in DISPUTED + AGREED:
    pairs += [(ch, None), (f"<p>Totalt 119,00 kr</p>{ch}", None), (RECEIPT_HTML, f"{ch}Totalt{ch}119,00{ch}kr{ch}"), (ch * 3, ch * 3)]
  pairs += [(RECEIPT_HTML, ASTRAL * 70), ("<p>" + "x" * 30 + "</p>", ASTRAL * 8)]
  return pairs


def _model_cases() -> list[dict[str, object]]:
  cases: list[dict[str, object]] = []
  for html, text in _body_cases():
    cases.append({"args": [{**BASE, "html": html, "text": text}, {}]})
    cases.append({"args": [{**BASE, "html": html, "text": text}, {"requireSubstantive": True}]})
  for ch in DISPUTED + AGREED:
    header = f"{ch}Anna{ch}{ch}Andersson{ch}"
    cases.append({"args": [{**BASE, "from": header, "to": [header, ch], "subject": ch, "messageId": header, "html": None, "text": "Totalt 119,00 kr"}, {}]})
  cases.append({"args": [{**BASE, "from": ASTRAL * 400, "subject": "x" * 499 + ASTRAL, "receivedAt": ASTRAL * 300}, {}]})
  cases.append({"args": [{**BASE, "html": "<p>Totalt 119,00 kr</p>" + " " * MAX_BODY, "text": "Totalt 119,00 kr"}, {}]})
  cases.append({"args": [{**BASE, "html": None, "text": "Totalt 119,00 kr\n" + "﻿" * MAX_BODY}, {}]})
  return cases


TRUNCATED_INPUT = {
  **BASE,
  "html": "<p>Totalt 119,00 kr</p>" + " " * MAX_BODY + "<p>Ordernummer: 4711-2026</p>",
  "text": "Totalt 119,00 kr\nOrdernummer: 4711-2026",
}


def _run(export: str, cases: list[dict[str, object]], out: Path) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": cases}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), ORACLE, export, f.name, "--out", str(out)], check=True)
  Path(f.name).unlink()


def record(export: str, cases: list[dict[str, object]], name: str) -> None:
  _run(export, cases, OUT / f"{name}.expected.json.gz")


def record_pdf_text() -> None:
  cases = [{"args": [RENDER_INPUT, {"generatedAt": "2026-09-20"}]}, {"args": [TRUNCATED_INPUT, {"generatedAt": "2026-09-20"}]}]
  with tempfile.TemporaryDirectory() as tmp:
    raw = Path(tmp) / "pdf.json"
    _run("renderPdf", cases, raw)
    recording = json.loads(raw.read_text())
  for case in recording["cases"]:
    pdf = pdfium.PdfDocument(base64.b64decode(case["result"]["pdf"]))
    case["result"] = {"name": case["result"]["name"], "pages": [page.get_textpage().get_text_range() for page in pdf]}
  lines = ",\n".join(json.dumps(case, ensure_ascii=False, sort_keys=True) for case in recording.pop("cases"))
  head = json.dumps(recording, ensure_ascii=False, sort_keys=True)[:-1]
  body = f'{head}, "cases": [\n{lines}\n]}}\n'
  path = OUT / "email_body_underlag_pdf_text.expected.json.gz"
  with path.open("wb") as fh, gzip.GzipFile(fileobj=fh, mode="wb", mtime=0, filename="") as gz:
    gz.write(body.encode("utf-8"))


def main() -> None:
  bodies = _body_cases()
  record("emailBodyToText", [{"args": [html, text]} for html, text in bodies], "email_body_to_text")
  record("isSubstantiveBody", [{"args": [t]} for t in _texts()], "is_substantive_body")
  record("buildModel", _model_cases(), "email_body_underlag_model")
  record_pdf_text()


if __name__ == "__main__":
  main()
