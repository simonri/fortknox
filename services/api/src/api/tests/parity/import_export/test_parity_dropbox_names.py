"""The Dropbox client's path names and header JSON against Accounted's
(docs/port/tools/parity/record_import_export_dropbox_names.py)."""

from typing import Any

from api.backup.dropbox_client import ascii_json, sanitize_dropbox_name


def test_sanitize_dropbox_name(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(sanitize_dropbox_name, parity_fixture("import_export/sanitize_dropbox_name.expected.json.gz"))


def test_dropbox_ascii_json(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(ascii_json, parity_fixture("import_export/dropbox_ascii_json.expected.json.gz"))
