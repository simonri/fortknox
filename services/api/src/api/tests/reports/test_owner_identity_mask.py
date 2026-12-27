"""An enskild firma owner's personnummer in report JSON (src/lib/reports/owner-identity-mask.ts, which has no tests of its own)."""

from datetime import date
from decimal import Decimal

import pytest
from api.reports.owner_identity_mask import mask_owner_personnummer, redact_personnummer


@pytest.mark.parametrize(
  ("value", "masked"),
  [("19800101-1234", "19800101-XXXX"), ("198001011234", "19800101XXXX"), ("800101+1234", "800101+XXXX"), ("12", "XX"), ("", ""), (None, None)],
)
def test_masks_the_last_four_digits(value: str | None, masked: str | None) -> None:
  assert mask_owner_personnummer(value) == masked


@pytest.mark.parametrize("known", ["198001011234", "19800101-1234"])
def test_finds_every_spelling_anywhere_in_the_report(known: str) -> None:
  report = {
    "header": {"org_number": "19800101-1234", "net": Decimal("1.50"), "day": date(2026, 1, 1), "closed": None},
    "events": ["Organisationsnummer: 8001011234 -> 800101-1234", "800101+1234", "198001011234", "Annan: 800101-1235"],
  }
  assert redact_personnummer(report, known) == {
    "header": {"org_number": "19800101-XXXX", "net": Decimal("1.50"), "day": date(2026, 1, 1), "closed": None},
    "events": ["Organisationsnummer: 800101XXXX -> 800101-XXXX", "800101+XXXX", "19800101XXXX", "Annan: 800101-1235"],
  }
  assert report["header"] == {"org_number": "19800101-1234", "net": Decimal("1.50"), "day": date(2026, 1, 1), "closed": None}


@pytest.mark.parametrize("known", [None, "", "80010112"])
def test_leaves_the_report_alone_without_a_number_to_protect(known: str | None) -> None:
  report = {"org_number": "8001011234"}
  assert redact_personnummer(report, known) is report
