"""Reads of the port manifest (docs/port/manifest) for tests that hold code to it."""

import csv
from pathlib import Path

import pytest

MANIFEST = Path(__file__).resolve().parents[5] / "docs/port/manifest"
CLOSED = ("done", "replaced", "dropped")


def pending_repin(table: str) -> set[str]:
  """Keys of `table` that the last Accounted re-pin lists in a delta chunk still open (manifest/delta.csv): the code
  catches up with them when that chunk lands, so until then a registry test holds the code to the previous pin."""
  delta = MANIFEST / "delta.csv"
  if not delta.exists():
    return set()
  with (MANIFEST / "chunks.csv").open() as f:
    open_chunks = {r["chunk"] for r in csv.DictReader(f) if r["status"] not in CLOSED}
  with delta.open() as f:
    return {r["key"] for r in csv.DictReader(f) if r["table"] == table and r["chunk"] in open_chunks}


def behind_pin(table: str, key: str, reason: str) -> pytest.MarkDecorator:
  """A test that holds code to the previous Accounted pin while a platform.schema chunk already brought the schema to
  the new one: expected to fail (strict) while the delta chunk holding `key` is open, and required to pass once that
  chunk closes, so its executor brings the test to the pin."""
  return pytest.mark.xfail(condition=key in pending_repin(table), reason=f"behind the pin until {key} closes: {reason}", strict=True)
