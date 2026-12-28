"""What Accounted's parseSIEFile reads from the files these suites write, for as long as api.sie.service.parse_sie_file is a
PortStub; then the port reads them. A new file is recorded by running its test once under SIE_RECORD=1, which needs the
parity copy (docs/port/tools/parity/setup.sh)."""

import gzip
import json
import os
import subprocess
import tempfile
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from api.sie import service

_ROOT = Path(__file__).parents[6]
_RUNNER = _ROOT / "docs/port/tools/parity/run.mjs"
_RECORDING = _ROOT / "services/api/src/api/tests/parity/import_export/sie_parsed_files.expected.json.gz"


def _decode(value: dict[str, Any]) -> Any:
  if value.keys() == {"$date"}:
    return datetime.fromisoformat(value["$date"]).date()
  return {key: item for key, item in value.items() if item != {"$undefined": True}}


@cache
def _recorded() -> dict[str, Any]:
  if not _RECORDING.exists():
    return {}
  cases = json.loads(gzip.decompress(_RECORDING.read_bytes()), object_hook=_decode)["cases"]
  return {case["args"][0]: case["result"] for case in cases}


def _record(source: str) -> None:
  cases = [{"args": [known]} for known in sorted({*_recorded(), source})]
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": cases}, fixture)
    fixture.flush()
    subprocess.run(["node", _RUNNER, "src/lib/import/sie-parser.ts", "parseSIEFile", fixture.name, "--out", _RECORDING], check=True)
  _recorded.cache_clear()


def _as_recorded(source: str) -> dict[str, Any]:
  if source not in _recorded() and os.environ.get("SIE_RECORD"):
    _record(source)
  return deepcopy(_recorded()[source])


_REAL: Callable[[str], dict[str, Any]] | None = None if "PortStub" in service.parse_sie_file.__code__.co_names else service.parse_sie_file

parse = _REAL or _as_recorded
"""parse_sie_file(source)."""


@pytest.fixture
def parser(monkeypatch: pytest.MonkeyPatch) -> None:
  """The parser as the code under test calls it."""
  monkeypatch.setattr(service, "parse_sie_file", parse)
