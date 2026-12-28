"""Stand-ins for the file parsers later import_export chunks port (docs/port/manifest/stubs/import_export.csv): the bank
formats still stubs are left out of the registry, and two redirect detectors are faked. Each only while the real one is
still a stub, so the tests move onto the real parsers by themselves."""

import pytest
from api.sie.bank_file import endpoints, formats
from api.sie.bank_file.types import BankFileFormat
from api.tests.ledger.owner_fakes import fake_if_stubbed


def _is_stub(bank_format: BankFileFormat) -> bool:
  return "PortStub" in bank_format.detect.__code__.co_names


def leave_stubs_out(monkeypatch: pytest.MonkeyPatch) -> None:
  """Detection runs through the ported formats only, instead of raising at the first stub."""
  monkeypatch.setattr(formats, "FORMATS", tuple(f for f in formats.FORMATS if not _is_stub(f)))


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  leave_stubs_out(monkeypatch)
  fake_if_stubbed(monkeypatch, endpoints, "detect_bg_max", lambda content: content.startswith("01BGMAX"))
  fake_if_stubbed(monkeypatch, endpoints, "detect_camt054", lambda content: "<BkToCstmrDbtCdtNtfctn>" in content)
