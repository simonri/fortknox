"""The release flag of the K3 iXBRL document (src/lib/bokslut/ixbrl/__tests__/k3-release.test.ts)."""

import pytest
from api.annual_report.ixbrl.k3_release import k3_ixbrl_enabled
from api.tests.annual_report.conftest import SetFlags


@pytest.mark.parametrize(("arsredovisning", "ixbrl", "enabled"), [("", "", False), ("true", "", False), ("", "true", False), ("true", "true", True)])
def test_the_k3_document_opens_only_once_the_k3_report_is_released(set_flags: SetFlags, arsredovisning: str, ixbrl: str, enabled: bool) -> None:
  set_flags(k3=arsredovisning, k3_ixbrl=ixbrl)
  assert k3_ixbrl_enabled() is enabled
