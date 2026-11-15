"""XML text escaping (port of lib/xml/escape.ts)."""


def escape_xml(value: str) -> str:
  """Escape a string for XML text or attribute content. Used by every XML-emitting generator (AGI, KU10, pain.001,
  Peppol BIS, ROT/RUT). `&` goes first, so the entities the later replacements produce are not re-escaped."""
  return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&apos;")
