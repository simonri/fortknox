"""Record the corporate.api.07 fixtures from Accounted (PLAN §6.2), on seeded cases.

docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_corporate_api07.py     # writes the signing_* fixtures"""

import base64
import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/corporate"
COMPANIES = [
  "Arcim Technology AB", "Bolaget & Co AB", "Ängsbacka Fårö AB", "örebro bygg hb", "AB", "", "  ", "Bygg 24", "Kompass", "Café Lux",
  "Ek. för. Backen", "Handelsbolaget Å", "A\u030angstro\u0308m AB", "3D-tryck, Lund", "(publ) Åre AB (publ)", "!!!", "\U0001f600 Glad AB",
  "Straße GmbH", "Hyres*avtal* | #1 + bilaga\n\nrad två\t ", "# Rubrik", "x\u00a0y\u2028z",
]  # fmt: skip
PEOPLE = ["Anna", "anna maria", "Anna-Karin", " Åsa ", "", "ß", "Karl Gustav", "\U0001f600"]
SURNAMES = ["Andersson", "Berg Lund", "af ström", "Öberg-Lind", "", "O'Neill", "Östlund"]
URLS = [
  "https://storage.example.test/logos/c/logo-1.png", "https://storage.example.test/a b/logo.JPEG?v=1#x", "https://x.test/l.webp", "https://x.test/l.gif/",
  "http://x.test/logo.png", "data:image/png;base64,AA", "ftp://x.test/logo.png", "not a url", "", None, "HTTPS://X.Test/../logo.png", " https://x.test/å.png ",
  "https://ekonomi.byran.se/verifiera/", "https:///x.png",
]  # fmt: skip
SHA = "0123456789abcdef" * 4


def record(tmp: Path, export: str, cases: Iterable[list[Any]]) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  command = ["node", str(HERE / "run.mjs"), "parity:corporate_api07_oracle.ts", export, str(inputs), "--out", str(OUT / f"signing_{export}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def b64(value: str) -> str:
  return base64.b64encode(value.encode()).decode()


def instant(rng: random.Random) -> str:
  stamp = (
    f"{rng.randint(2025, 2028)}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}T{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:{rng.randint(0, 59):02d}"
  )
  return stamp + rng.choice(["Z", ".123Z", "+02:00", ".123456+00:00"])


def shown(rng: random.Random) -> list[Any]:
  text = [*COMPANIES, "Hyresavtal", "Avtal\r\n+ Fil: annat.pdf"]
  given = {"title": rng.choice(text), "companyName": rng.choice(text), "fileName": rng.choice([*text, "avtal.pdf"]), "sha256": SHA}
  subject = rng.choice([{}, {"contentHash": "cd" * 32}, {"contentHash": "cd" * 32, "periodStart": "2026-01-01", "periodEnd": "2026-12-31"}])
  payload = {"v": 1, "kind": "accounted.signing", "request": rng.choice(["r1", 'å"\\\u2028']), "signer": "s1", "sha256": SHA}
  if "contentHash" in subject:
    payload["content_hash"] = subject["contentHash"]
  return [{**given, "signerName": rng.choice(["Anna *Andersson*", "Åsa Öberg"])}, subject, rng.choice([None, "", "VD", "Styrelseledamot #1"]), payload]


def signature(rng: random.Random) -> list[Any]:
  hidden = '{"v":1,"request":"r1"}'
  carried = rng.choice([hidden, f" {hidden}\n", '{"v":1,"request":"r2"}', hidden.replace('"', "&quot;"), ""])
  inside = rng.choice([b64(carried), carried, b64(carried)[:9] + "\n" + b64(carried)[9:], b64(carried).rstrip("=")])
  prefix = rng.choice(["", "bankid:", "ns2:"])
  text = rng.choice(["# Signera", "  ", "", "Å *b*\nrad"])
  attributes = rng.choice(["", ' charset="UTF-8" visible="wysiwys"'])
  visible = rng.choice(["", f"<{prefix}usrVisibleData{attributes}>{rng.choice([b64(text), text])}</{prefix}usrVisibleData>"])
  xml = f"<Signature>{visible}<{prefix}usrNonVisibleData>{inside}</{prefix}usrNonVisibleData></Signature>"
  return [rng.choice([b64(xml), b64(xml), b64(xml), xml, ""]), hidden]


def bevis(rng: random.Random) -> list[Any]:
  signers = [
    {
      "name": rng.choice(["Anna Andersson", "Åsa <Öberg> & Co"]),
      "role": rng.choice([None, "", "VD"]),
      "bankidGivenName": rng.choice(PEOPLE),
      "bankidSurname": rng.choice(SURNAMES),
      "personnummerMasked": rng.choice([None, "19900101-XXXX"]),
      "signedAt": instant(rng),
    }
    for _ in range(rng.randint(1, 6))
  ]
  return [
    {
      "requestId": "1569bce7-031f-4dd9-8497-bcc8cea485f5",
      "title": rng.choice(["Hyresavtal", 'Avtal "Kontoret" <1>']),
      "companyName": rng.choice([name for name in COMPANIES if name.strip()]),
      "orgNumber": rng.choice([None, "5595386219", "559538-6219", "165595386219", "12"]),
      "logo": rng.choice([None, {"dataUrl": "data:image/png;base64,AA", "width": 300, "height": 100}]),
      "requester": "Karin Byråsson",
      "createdAt": instant(rng),
      "completedAt": instant(rng),
      "fileName": "hyresavtal.pdf",
      "originalPageCount": rng.choice([1, 2, 17]),
      "sha256": SHA,
      "signers": signers,
      "annualReportDate": rng.choice([None, "2026-03-01"]),
      "sealed": rng.choice([None, {"originalAttached": True}, {"originalAttached": False}]),
      "verifyUrl": "https://app.example.se/verifiera",
      "platformName": "Fortknox",
      "fonts": {"sans": "Helvetica", "serif": "Times-Roman", "mono": "Courier"},
    }
  ]


def main() -> None:
  rng = random.Random(20261229)
  edges = ["2026-03-29T00:59:59Z", "2026-03-29T01:00:00Z", "2026-10-25T00:59:59Z", "2026-10-25T01:00:00Z", "2026-12-31T23:00:00Z", "2026-10-17", "nope", ""]
  boxes = [{"width": 160, "height": 48}, {"width": 120, "height": 30}]
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "moment", [[iso] for iso in [*edges, *(instant(rng) for _ in range(150))]])
    slots = ["Anna Andersson", "Karin ÖSTLUND", "Karl Berg", "Anna Lund", "Andersson"]
    record(tmp, "names", [[company, rng.choice(PEOPLE), rng.choice(SURNAMES)] for company in [*COMPANIES, *slots, *slots, *slots] for _ in range(8)])
    record(tmp, "logos", [[url, rng.randint(1, 1200), rng.randint(1, 900), rng.choice(boxes)] for url in URLS for _ in range(10)])
    record(tmp, "shown", [shown(rng) for _ in range(150)])
    record(tmp, "signature", [signature(rng) for _ in range(250)])
    record(tmp, "bevis", [bevis(rng) for _ in range(80)])


if __name__ == "__main__":
  main()
