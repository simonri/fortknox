"""The aktiebok as CSV (src/lib/bolaget/csv.ts, corporate.api.02).

Stubs for the routes of corporate.api.01, which land before the library."""

from typing import Any, Literal

from api.common.port_stub import PortStub

type AktiebokCsvView = Literal["shares", "holders", "history"]


def aktiebok_csv(data: Any, view: AktiebokCsvView) -> str:
  """aktiebokCsv: `view` shares, holders or history. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/csv.ts:aktiebokCsv")
