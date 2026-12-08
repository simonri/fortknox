"""The API's copy of src/lib/extensions/i18n.ts against the shipped set; the TS cases are ported in
apps/web/src/lib/extensions/i18n.test.ts, next to the messages and icons they read."""

from api.integrations import catalog
from api.integrations.i18n import extension_description_key, extension_long_description_key, extension_name_key


def test_every_shipped_extension_has_its_keys() -> None:
  for slug in catalog.ACCOUNTED_ENABLED_IDS:
    stem = f"ext_{slug.replace('-', '_')}"
    assert extension_name_key(slug) == f"{stem}_name"
    assert extension_description_key(slug) == f"{stem}_description"
    assert extension_long_description_key(slug) == f"{stem}_long_description"


def test_falls_back_to_the_manifest_for_a_slug_it_does_not_know() -> None:
  assert extension_name_key("no-such-extension") is None
  assert extension_name_key("bolagsverket") is None
