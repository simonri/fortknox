"""src/lib/bokslut/assets/__tests__/acquisition-type.test.ts."""

from api.closing.asset_acquisition_type import ASSET_ACQUISITION_TYPES, arrives_depreciated, asset_acquisition_type


class TestAssetAcquisitionType:
  def test_reads_a_row_without_the_column_as_a_purchase(self) -> None:
    assert asset_acquisition_type({}) == "purchase"
    assert asset_acquisition_type({"acquisition_type": None}) == "purchase"

  def test_returns_what_the_row_states(self) -> None:
    for acquisition_type in ASSET_ACQUISITION_TYPES:
      assert asset_acquisition_type({"acquisition_type": acquisition_type}) == acquisition_type


def test_a_fusion_or_an_omklassificering_arrives_depreciated() -> None:
  assert [t for t in ASSET_ACQUISITION_TYPES if arrives_depreciated(t)] == ["merger", "reclassification"]
