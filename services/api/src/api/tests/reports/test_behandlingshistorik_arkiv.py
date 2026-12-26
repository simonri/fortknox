"""Port of src/lib/reports/__tests__/behandlingshistorik-arkiv.test.ts."""

from api.reports.behandlingshistorik_types import BEHANDLINGSHISTORIK_CATEGORIES, BEHANDLINGSHISTORIK_CATEGORY_LABELS


class TestArkivInTheBehandlingshistorik:
  def test_is_a_category_of_its_own_with_a_label(self) -> None:
    assert "arkiv" in BEHANDLINGSHISTORIK_CATEGORIES
    assert BEHANDLINGSHISTORIK_CATEGORY_LABELS["arkiv"] == "Arkiv"
