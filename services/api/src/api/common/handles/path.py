"""Handles in a v1 URL path (`/companies/cmp_.../journal-entries/je_...`), port of src/lib/handles/path.ts.

A path parameter's type is the collection segment before it (the registry's `segments`): a handle of that type
becomes its UUID; a handle of another type is a mismatch; a parameter after a segment no type claims takes a plain
UUID only, so a handle there is a mismatch too. Segments that are not handles are left alone.
"""

from api.common.handles.fields import HandleMismatch, NormalizeResult, mismatch_for
from api.common.handles.format import parse_handle
from api.common.handles.registry import HandleType, type_for_path_segment


def normalize_handle_path(pathname: str) -> NormalizeResult[str]:
  """The pathname with every handle segment replaced by its UUID."""
  segments = pathname.split("/")
  mismatches: list[HandleMismatch] = []
  changed = False
  out: list[str] = []
  for i, segment in enumerate(segments):
    parsed = parse_handle(segment)
    if parsed is None:
      out.append(segment)
      continue
    before = segments[i - 1] if i > 0 else None
    expected = type_for_path_segment(before)
    if parsed["type"] != expected:
      mismatches.append(mismatch_for(f"path.{before or ''}", expected, parsed))
      out.append(segment)
      continue
    changed = True
    out.append(parsed["uuid"])
  if mismatches:
    return {"ok": False, "mismatches": mismatches}
  return {"ok": True, "value": "/".join(out) if changed else pathname, "changed": changed}


def path_param_types(pattern: str) -> dict[str, HandleType | None]:
  """The type each `:param` of a registered v1 path pattern takes, by the segment before it: None for a parameter
  that takes no typed handle."""
  segments = pattern.split("/")
  out: dict[str, HandleType | None] = {}
  for i, segment in enumerate(segments):
    if not segment.startswith(":"):
      continue
    out[segment[1:]] = type_for_path_segment(segments[i - 1] if i > 0 else None)
  return out
