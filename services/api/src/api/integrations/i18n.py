"""Translation key lookup for extension slugs (port of src/lib/extensions/i18n.ts).

Extension manifests ship Swedish-only names/descriptions in the data layer (api.integrations.catalog and sectors).
Translation happens at the render layer via these slug -> key helpers: for a known slug, the key under the
`extensions` namespace; for an unknown slug, None, and callers fall back to the manifest values.
"""

from typing import Literal

TRANSLATED_EXTENSIONS: frozenset[str] = frozenset(
  {
    "enable-banking",
    "email",
    "arcim-migration",
    "tic",
    "mcp-server",
    "cloud-backup",
    "skatteverket",
    "invoice-inbox",
    "calendar",
    "document-extraction",
    "stripe",
    "whatsapp-inbox",
    "woocommerce",
    "shopify",
    "zettle",
    "mail",
  }
)
"""Extensions whose name and descriptions are translated under the `extensions` namespace as
ext_<slug, dashes as underscores>_name, _description and _long_description. Every enabled extension must be here, or
an English UI shows its Swedish manifest text."""


def _extension_key(slug: str, field: Literal["name", "description", "long_description"]) -> str | None:
  return f"ext_{slug.replace('-', '_')}_{field}" if slug in TRANSLATED_EXTENSIONS else None


def extension_name_key(slug: str) -> str | None:
  return _extension_key(slug, "name")


def extension_description_key(slug: str) -> str | None:
  return _extension_key(slug, "description")


def extension_long_description_key(slug: str) -> str | None:
  return _extension_key(slug, "long_description")
