"""Record the Dropbox client's names and header parity fixtures from Accounted (PLAN 6.2; import_export.api.05).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_dropbox_names.py  # writes import_export/*.expected.json.gz

| Fixture (under import_export/) | TS (cloud-backup/lib/dropbox-client.ts) | Python (api.backup.dropbox_client) |
| ------------------------------ | --------------------------------------- | ---------------------------------- |
| sanitize_dropbox_name          | sanitizeDropboxName                     | sanitize_dropbox_name              |
| dropbox_ascii_json             | asciiJson                               | ascii_json                         |

Deterministic: a re-record against the same Accounted commit reproduces every file byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export"
CLIENT = "src/extensions/general/cloud-backup/lib/dropbox-client.ts"
PIECES = ["Bolaget", " AB", "Åkeri", "Ö", "/", "\\", ":", "?", "*", '"', "<", ">", "|", ".", " ", "..", "\t", "\n", "\x7f", "\x1c", "\x85", "\xa0"]
PIECES += ["\ufeff", "\u2028", "\u2003", "🚀", "é", "(556000-0000)", "x" * 60, "🚀" * 45, "-", "'", "%"]


def run(export: str, cases: list[list[Any]], out: str, tmp: Path) -> None:
  fixture = tmp / f"{out}.json"
  fixture.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(HERE / "run.mjs"), CLIENT, export, str(fixture), "--out", str(OUT / f"{out}.expected.json.gz")], check=True)


def main() -> None:
  rng = random.Random(20261228)
  names = ["".join(rng.choices(PIECES, k=rng.randint(0, 9))) for _ in range(2000)]
  arguments = [
    {"cursor": {"session_id": name, "offset": rng.choice([0, 8388608, 5 * 10**9])}, "commit": {"path": f"/{name}", "mute": True}, "close": False}
    for name in names[:600]
  ]
  with tempfile.TemporaryDirectory() as directory:
    run("sanitizeDropboxName", [[name] for name in names], "sanitize_dropbox_name", Path(directory))
    run("asciiJson", [[argument] for argument in arguments], "dropbox_ascii_json", Path(directory))


if __name__ == "__main__":
  main()
