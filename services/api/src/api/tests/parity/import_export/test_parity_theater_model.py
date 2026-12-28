"""What the import theater draws of an SIE file, against Accounted's
(docs/port/tools/parity/record_import_export_theater_model.py)."""

from typing import Any

from api.sie.parser import parse_sie_file
from api.sie.theater_model import build_theater_model


def test_draws_what_accounted_draws(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(lambda content: build_theater_model(parse_sie_file(content)), parity_fixture("import_export/theater_model.expected.json.gz"))
