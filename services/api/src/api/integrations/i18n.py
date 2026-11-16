"""Translation key lookup for extension and sector slugs (port of src/lib/extensions/i18n.ts).

Extension manifests ship Swedish-only names/descriptions in the data layer (api.integrations.catalog and sectors).
Translation happens at the render layer via these slug -> key helpers: for a known slug, the key under the
`extensions` namespace; for an unknown slug, None, and callers fall back to the manifest values.
"""

_EXTENSION_KEY_STEMS: dict[str, str] = {
  "enable-banking": "ext_enable_banking",
  "email": "ext_email",
  "arcim-migration": "ext_arcim_migration",
  "tic": "ext_tic",
  "mcp-server": "ext_mcp_server",
  "cloud-backup": "ext_cloud_backup",
  "skatteverket": "ext_skatteverket",
  "invoice-inbox": "ext_invoice_inbox",
}

_SECTOR_KEY_STEMS: dict[str, str] = {"general": "sector_general"}


def _key(stems: dict[str, str], slug: str, suffix: str) -> str | None:
  stem = stems.get(slug)
  return f"{stem}_{suffix}" if stem is not None else None


def extension_name_key(slug: str) -> str | None:
  return _key(_EXTENSION_KEY_STEMS, slug, "name")


def extension_description_key(slug: str) -> str | None:
  return _key(_EXTENSION_KEY_STEMS, slug, "description")


def extension_long_description_key(slug: str) -> str | None:
  return _key(_EXTENSION_KEY_STEMS, slug, "long_description")


def sector_name_key(slug: str) -> str | None:
  return _key(_SECTOR_KEY_STEMS, slug, "name")


def sector_description_key(slug: str) -> str | None:
  return _key(_SECTOR_KEY_STEMS, slug, "description")
