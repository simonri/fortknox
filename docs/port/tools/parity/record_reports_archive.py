"""Re-record the full archive from Accounted: its table contract (platform.tests.01) and what it holds (reports.api.05).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_archive.py       # writes the *.expected.json.gz files

| Fixture                                       | TS                                            | Python (api.reports)                          |
| --------------------------------------------- | --------------------------------------------- | --------------------------------------------- |
| platform/full_archive_contract                | archive_oracle.ts fullArchiveContract         | archive_tables                                |
| reports/full_archive                          | reports_oracle.ts fullArchive                 | full_archive_export, on the same company      |
| reports/zip_bytes, reports/json_text          | reports_oracle.ts zipBytes, jsonText          | zip_writer, archive_folder                    |

The cases are fixed, so a re-record against the same Accounted commit reproduces the files.
"""

import base64
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
PARITY = HERE.parents[3] / "services/api/src/api/tests/parity"

COMPANY = "c0000000-0000-4000-8000-000000000001"
USER = "a0000000-0000-4000-8000-000000000001"
FP25, FP26 = "f0000000-0000-4000-8000-000000002025", "f0000000-0000-4000-8000-000000002026"
HASH = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
NOON = "2026-11-01T10:00:00+00:00"


def document(n: int, name: str, entry: int | None, **extra: Any) -> dict[str, Any]:
  return {
    "id": f"d0000{n:03d}-0000-4000-8000-000000000000",
    "file_name": name,
    "storage_path": f"documents/{COMPANY}/{USER}/{n}.pdf",
    "journal_entry_id": None if entry is None else f"e0000000-0000-4000-8000-{entry:012d}",
    "sha256_hash": f"{n:064x}",
    "version": 1,
    "digitization_date": NOON,
    "upload_source": "file_upload",
    "mime_type": "application/pdf",
    "file_size_bytes": 1000 + n,
    **extra,
  }


DOCUMENTS = [
  document(1, "kvitto.pdf", 101),
  document(2, "kvitto.pdf", 101),
  document(3, "utan ändelse", 101),
  document(4, "utan ändelse", 101),
  document(5, 'fa:k/t*u?r"a<1>|.pdf', 113),
  document(6, "å" * 130 + ".pdf", 114),
  document(7, "borta.pdf", 120),
  document(8, "förra årets.pdf", 2, version=2, upload_source="email", digitization_date=None, file_size_bytes=None),
  document(9, "inkorg.pdf", None, mime_type=None),
  document(10, ".gitignore", None),
  document(11, ".gitignore", None),
  document(12, "gammal nyckel.pdf", 121, storage_path=f"documents/{USER}/12.pdf"),
]


def attachment(n: int, key: str, day: str, name: str, **extra: Any) -> dict[str, Any]:
  return {
    "id": f"b0000{n:03d}-0000-4000-8000-000000000000",
    "account_key": key,
    "through_date": day,
    "file_name": name,
    "storage_bucket": "documents",
    "storage_path": f"documents/{COMPANY}/recon/{n}.pdf",
    "sha256": f"{n:064x}",
    "mime_type": "application/pdf",
    "size_bytes": n,
    "note": None,
    "uploaded_by": USER,
    "uploaded_at": f"2026-11-01T10:00:{n:02d}+00:00",
    "removed_at": None,
    "removed_by": None,
    "removed_reason": None,
    **extra,
  }


ATTACHMENTS = [
  attachment(1, "manual:2350", "2026-12-31", "lån.pdf", note="Årsbesked"),
  attachment(2, "manual:2350", "2026-12-31", "lån.pdf"),
  attachment(3, "manual:2350", "2026-12-31", "fel.pdf", removed_at="2026-11-02T10:00:00+00:00", removed_by=USER, removed_reason="Fel fil"),
  attachment(4, "bank:c0a80101-0000-4000-8000-000000000001", "2025-12-31", "ändelselös"),
  attachment(5, "bank:c0a80101-0000-4000-8000-000000000001", "2025-12-31", "ändelselös"),
  attachment(6, "manual:2390", "2026-12-31", "borta.pdf"),
  attachment(7, "manual:2391", "2026-12-31", "annan hink.pdf", storage_bucket="logos"),
]


def sie_import(n: int, path: str | None, **extra: Any) -> dict[str, Any]:
  return {
    "id": f"50000{n:03d}-0000-4000-8000-000000000000",
    "user_id": USER,
    "filename": f"år {n}.se",
    "file_hash": f"{n:064x}",
    "file_storage_path": path,
    "org_number": "5566778899",
    "company_name": "Bolaget AB",
    "sie_type": 4,
    "fiscal_year_start": "2025-01-01",
    "fiscal_year_end": "2025-12-31",
    "accounts_count": 42,
    "transactions_count": 120,
    "status": "completed",
    "fiscal_period_id": FP25,
    "imported_at": NOON,
    "created_at": f"2026-11-01T09:00:{n:02d}+00:00",
    "job_state": None,
    "manifest": {},
    "supersedes_import_id": None,
    "migration_documentation": None,
    **extra,
  }


def import_id(n: int) -> str:
  return sie_import(n, None)["id"]


def original(path: str, sha256: str) -> dict[str, Any]:
  return {"originalSource": {"format": "original_bytes", "path": path, "sha256": sha256}}


KEPT = f"{COMPANY}/sie-originals/{HASH}.se"
IMPORTS = [
  sie_import(1, f"{COMPANY}/{import_id(1)}.se"),
  sie_import(2, f"{USER}/{import_id(2)}.se"),
  sie_import(3, f"{COMPANY}/sie-jobs/{3:064x}.se", manifest={"originalSource": {"format": "provided_text"}}),
  sie_import(4, None),
  sie_import(5, f"{COMPANY}/{import_id(1)}.se"),
  sie_import(6, f"{COMPANY}/{import_id(6)}.se", manifest=original(KEPT, HASH)),
  sie_import(7, f"{COMPANY}/{import_id(7)}.se", manifest=original(f"{COMPANY}/sie-originals/{HASH.upper()}.se", HASH.upper())),
  sie_import(8, f"{COMPANY}/{import_id(8)}.se", file_hash="", filename="", imported_at=None),
]
TABLES = {
  "company_settings": [{"company_name": "Bolaget \"Å\" AB", "org_number": "5566778899", "moms_period": "quarterly"}],
  "document_attachments": DOCUMENTS,
  "account_reconciliation_attachments": ATTACHMENTS,
  "sie_imports": IMPORTS,
}
GONE = [DOCUMENTS[6]["storage_path"], ATTACHMENTS[5]["storage_path"], IMPORTS[7]["file_storage_path"], DOCUMENTS[11]["storage_path"]]

ARCHIVES = [
  [TABLES, GONE, {"scope": "period", "period_id": FP26}],
  [TABLES, GONE, {"scope": "period", "period_id": FP25, "include_documents": False}],
  [TABLES, GONE, {"scope": "all"}],
  [TABLES, GONE, {"scope": "all", "include_documents": False}],
]

DATE = {"$date": "2026-11-22T04:05:07.000Z"}
FILES = [
  [name, base64.b64encode(data).decode()]
  for name, data in (
    ("LÄSMIG.txt", "Räkenskapsår 2024: åäö".encode()),
    ("sie/2024.se", b"#FLAGGA 0\n"),
    ("dokument/2024/A17_kvitto.pdf", bytes(n * 31 % 256 for n in range(4096))),
    ("dokument/manifest.json", b""),
  )
]
ZIPS = [[FILES, DATE], [[], DATE], [FILES, DATE, {"uint32": 64, "uint16": 2}], [FILES, DATE, {"uint32": 64, "uint16": 9}]]

ROW = {
  "id": "a-1",
  "company_id": None,
  "old_state": {"amount": -12.5, "list": [1, "två", None, True, {"deep": []}], "empty": {}},
  "new_state": {"text": 'rad\nbrytning "citat" \\ € \U0001f9fe \u2028 åäö \u0001 \u007f', "2": "b", "10": "c", "1": "a"},
  "numbers": [0.1, 1e21, 1e-7, 123456789012, -0.0, 1.005],
}
TEXTS = [[[ROW, None, 0, "text", [], {}, [[1, [2]], {"a": []}]]], [[ROW]], [[]]]


def record(oracle: str, export: str, args: list[list[Any]], out: Path) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": a} for a in args]}))
    # The head module graph reaches a server-only import.
    subprocess.run(["node", str(RUN), f"parity:{oracle}", export, str(inputs), "--out", str(out), "--conditions", "react-server"], check=True)


def main() -> None:
  record("archive_oracle.ts", "fullArchiveContract", [[]], PARITY / "platform/full_archive_contract.expected.json.gz")
  for export, args, name in (("fullArchive", ARCHIVES, "full_archive"), ("zipBytes", ZIPS, "zip_bytes"), ("jsonText", TEXTS, "json_text")):
    record("reports_oracle.ts", export, args, PARITY / f"reports/{name}.expected.json.gz")


if __name__ == "__main__":
  main()
