"""Port of src/lib/skatteverket/__tests__/ombud-appointment.test.ts. Skatteverket can take from minutes to over an hour to list a fresh
grant; until then the row says 'denied' and that is a wait. Red is a grant that was there and is gone."""

from types import SimpleNamespace
from typing import Any

import pytest
from api.skatteverket.ombud_appointment import ombud_appointment, ombud_check_outcome

INGEN_FUNNEN = 'Ombudshantering svarade 404 (ombud/autentisieratOmbud): {"felkod": 3, "felmeddelande": "Ingen funnen"}'
NOT_LISTED_YET = {
  "status": "denied",
  "detail": f"OMBUD_GRANT_MISSING (ombudsregister otillgängligt: OBR_HTTP_ERROR: {INGEN_FUNNEN})",
}
"""The register's 404 "Ingen funnen" right after signing, as prod recorded it."""

GRANTED = {"status": "granted"}
WITHDRAWN = {"status": "denied", "detail": "ombudsregister 2026-11-09: huvudman saknas", "reason": "withdrawn"}
PREDATES = {"status": "denied", "detail": "ombudsregister: lasombud signerad 2026-06-01, före kopplingen 2026-07-01", "reason": "predates_opt_in"}


def row(status: str = "pending", lasombud: str = "denied", moms: str = "denied", probes: tuple[Any, Any] = (NOT_LISTED_YET, NOT_LISTED_YET)) -> Any:
  detail = dict(zip(("lasombud", "moms_ombud"), probes, strict=True))
  return SimpleNamespace(status=status, lasombud_status=lasombud, moms_ombud_status=moms, last_probe_detail=detail)


def shown(state: str, lasombud: str | None = None, moms: str | None = None, *, predates: bool = False) -> dict[str, Any]:
  roles = {"roles": {"lasombud": lasombud, "moms_ombud": moms}} if lasombud else {}
  return {"state": state, **roles, "predatesOptIn": predates}


NOT_INCLUDED = {"status": "denied", "detail": "ombudsregister: moms_ombud saknas (roller: skol)"}
TIMEOUT = {"status": "error", "detail": "timeout"}


@pytest.mark.parametrize(
  ("connection", "expected"),
  [
    pytest.param(None, shown("none"), id="no row: not appointed"),
    pytest.param(row("revoked", "unknown", "unknown"), shown("none"), id="Koppla från: not appointed, whatever was stored before"),
    pytest.param(row(), shown("waiting"), id="signed and not listed yet: waiting, not missing (2026-11-08)"),
    pytest.param(row(lasombud="unknown", moms="unknown", probes=(None, None)), shown("waiting"), id="a deep link minted, nothing checked: waiting"),
    pytest.param(row("error", "error", probes=(TIMEOUT, None)), shown("waiting"), id="a check that could not ask while nothing is granted: waiting"),
    pytest.param(row("verified", "granted", "granted"), shown("appointed", "granted", "granted"), id="both granted: appointed"),
    pytest.param(
      row("partial", "granted", probes=(GRANTED, NOT_INCLUDED)),
      shown("appointed", "granted", "not_included"),
      id="one granted, the other never: not included rather than missing",
    ),
    pytest.param(row(probes=(WITHDRAWN, WITHDRAWN)), shown("withdrawn", "withdrawn", "withdrawn"), id="a grant Skatteverket withdrew: the red state"),
    pytest.param(
      row("error", "error", probes=({**TIMEOUT, "reason": "withdrawn"}, NOT_LISTED_YET)),
      shown("withdrawn", "withdrawn", "not_included"),
      id="withdrawn stays withdrawn through a check that could not reach Skatteverket",
    ),
    pytest.param(
      row("partial", "granted", probes=(GRANTED, WITHDRAWN)), shown("appointed", "granted", "withdrawn"), id="one granted, one withdrawn: that one red"
    ),
    pytest.param(row(probes=(PREDATES, NOT_LISTED_YET)), shown("none", predates=True), id="only a grant signed before the opt-in: never waiting"),
    pytest.param(
      row("partial", "granted", probes=(GRANTED, PREDATES)),
      shown("appointed", "granted", "not_included", predates=True),
      id="a grant that counts beside one signed before the opt-in",
    ),
  ],
)
def test_ombud_appointment(connection: Any, expected: dict[str, Any]) -> None:
  assert ombud_appointment(connection) == expected


class TestOmbudCheckOutcome:
  """What the toast after the return from signing says: a grant, or a wait."""

  def test_lasombud_granted(self) -> None:
    assert ombud_check_outcome(row("partial", "granted")) == "granted"

  def test_nothing_listed_yet_is_a_wait(self) -> None:
    assert [ombud_check_outcome(row()), ombud_check_outcome(None)] == ["waiting", "waiting"]

  def test_an_older_or_withdrawn_grant_only_means_the_new_signature_is_not_listed_yet(self) -> None:
    answers = [ombud_check_outcome(row(probes=(PREDATES, NOT_LISTED_YET))), ombud_check_outcome(row(probes=(WITHDRAWN, WITHDRAWN)))]
    assert answers == ["waiting", "waiting"]
