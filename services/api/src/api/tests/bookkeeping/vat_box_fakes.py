"""src/lib/vat/moms-box-mapping.ts getBoxForAccount (vat.api.01) as Node answers it over the whole of VAT_ACCOUNT_TABLE,
recorded by docs/port/tools/parity/record_bookkeeping_api15_part2.py, while its port is a stub."""

import gzip
import json
from pathlib import Path

import pytest
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.vat import moms_box_mapping

BOXES = Path(__file__).parents[1] / "parity/bookkeeping/api15_vat_boxes.expected.json.gz"


def fake_vat_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
  boxes: dict[str, str | None] = json.loads(gzip.decompress(BOXES.read_bytes()))["cases"][0]["result"]
  fake_if_stubbed(monkeypatch, moms_box_mapping, "get_box_for_account", boxes.get)
