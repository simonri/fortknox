"""Stand-ins for the file parsers a later import_export chunk ports (docs/port/manifest/stubs/import_export.csv): the two
redirect detectors, each faked only while the real one is still a stub, so the tests move onto the real parsers by
themselves."""

import pytest
from api.sie.bank_file import endpoints
from api.tests.ledger.owner_fakes import fake_if_stubbed


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, endpoints, "detect_bg_max", lambda content: content.startswith("01BGMAX"))
  fake_if_stubbed(monkeypatch, endpoints, "detect_camt054", lambda content: "<BkToCstmrDbtCdtNtfctn>" in content)
