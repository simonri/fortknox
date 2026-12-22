"""The icons a home page declares, read from its <link> tags (port of src/lib/vendor-logos/html.ts). Pure, and
deliberately small: the page is untrusted text, so this only scans for tags and attributes with bounded regular
expressions, never evaluates anything, and resolves every href against the page URL (or its <base>).
"""

import re
from dataclasses import dataclass
from typing import Literal

from api.common.whatwg_url import url_href, url_pathname, url_protocol
from api.common.zod import compile_js_regex, js_trim

type IconKind = Literal["apple-touch-icon", "svg-icon", "icon"]


@dataclass(frozen=True, slots=True)
class IconLink:
  kind: IconKind
  url: str
  """Absolute URL (https:, or a data: URL as written)."""
  declared_size: int | None
  """The largest size the page declares for it, in px; None when unstated (or "any")."""


_TAG = compile_js_regex(r"<(link|base)\b([^>]{0,2000})>", ignore_case=True)
_ATTR = compile_js_regex(r"""([a-z][a-z0-9:_-]*)\s*(?:=\s*("[^"]*"|'[^']*'|[^\s"'=<>`]+))?""", ignore_case=True)
_HEAD_END = compile_js_regex(r"<\/head\s*>", ignore_case=True)
_SPACES = compile_js_regex(r"\s+")
_HEX_ENTITY = re.compile(r"&#x([0-9a-f]{1,6});", re.IGNORECASE | re.ASCII)
_DECIMAL_ENTITY = re.compile(r"&#([0-9]{1,7});")
_SIZE = re.compile(r"([0-9]{1,5})x([0-9]{1,5})")
_SCHEME = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*):")
_C0_AND_SPACE = "".join(chr(c) for c in range(0x21))
_TAB_OR_NEWLINE = re.compile(r"[\t\n\r]")


def _attributes(raw: str) -> dict[str, str]:
  out: dict[str, str] = {}
  for m in _ATTR.finditer(raw):
    name = m[1].lower()
    if name in out:
      continue
    value = m[2] or ""
    if value[:1] in ('"', "'"):
      value = value[1:-1]
    out[name] = _decode_entities(js_trim(value))
  return out


def _code_point(n: int) -> str:
  return chr(n) if 0 < n <= 0x10FFFF else ""


def _decode_entities(s: str) -> str:
  s = _HEX_ENTITY.sub(lambda m: _code_point(int(m[1], 16)), s)
  s = _DECIMAL_ENTITY.sub(lambda m: _code_point(int(m[1])), s)
  for entity, char in (("&quot;", '"'), ("&apos;", "'"), ("&#39;", "'"), ("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&")):
    s = s.replace(entity, char)
  return s


def largest_declared_size(sizes: str | None) -> int | None:
  """The largest WxH in a sizes attribute ("16x16 180x180"), or None for none or "any"."""
  return max((min(int(m[1]), int(m[2])) for m in _SIZE.finditer((sizes or "").lower())), default=None)


def resolve_url(href: str, base: str) -> str | None:
  """`new URL(href, base).href` for an https or http `base` (an absolute URL already serialized), None where it throws.
  An absolute URL of another scheme answers as written: callers only read its scheme."""
  s = _TAB_OR_NEWLINE.sub("", href.strip(_C0_AND_SPACE))
  scheme = _SCHEME.match(s)
  base_scheme, _, base_rest = base.partition("://")
  if scheme:
    name = scheme[1].lower()
    after = s[scheme.end() :]
    if name not in ("http", "https"):
      return s
    # "https:icon.png" on an https page is a relative reference (WHATWG "special relative or authority").
    if name != base_scheme or after.startswith(("//", "/\\", "\\/", "\\\\")):
      return url_href(s)
    s = after
  end = next((i for i, ch in enumerate(s) if ch in "?#"), len(s))
  path, tail = s[:end].replace("\\", "/"), s[end:]
  if path.startswith("//"):
    return url_href(f"{base_scheme}:{path}{tail}")
  base_no_fragment = base.partition("#")[0]
  if path.startswith("/"):
    return url_href(f"{base_scheme}://{base_rest.partition('/')[0]}{path}{tail}")
  without_query = base_no_fragment.partition("?")[0]
  if path:
    return url_href(f"{without_query[: without_query.rindex('/') + 1]}{path}{tail}")
  return url_href(f"{without_query if tail.startswith('?') else base_no_fragment}{tail}")


def _resolve_href(href: str, base: str) -> str | None:
  if not href:
    return None
  if href[:5].lower() == "data:":
    return href
  url = resolve_url(href, base)
  return url if url and url_protocol(url) in ("https:", "http:") else None


def _is_svg(mime: str | None, url: str) -> bool:
  if (mime and "svg" in mime.lower()) or url[:18].lower() == "data:image/svg+xml":
    return True
  if url[:5].lower() == "data:":
    # An opaque URL's pathname is everything up to its query or fragment.
    path = re.split(r"[?#]", url[5:], maxsplit=1)[0]
  else:
    path = url_pathname(url) or ""
  return path.lower().endswith((".svg", ".svgz"))


def icon_links(html: str, page_url: str) -> list[IconLink]:
  """The icon links of a page, in document order. Reads up to </head> when there is one (icons live there; a body full
  of user content does not get a say). mask-icon (Safari's one-colour silhouette) is not an icon here."""
  head_end = _HEAD_END.search(html)
  head = html[: head_end.start()] if head_end else html
  base = page_url
  out: list[IconLink] = []
  for m in _TAG.finditer(head):
    attrs = _attributes(m[2])
    if m[1].lower() == "base":
      resolved = _resolve_href(attrs.get("href", ""), page_url)
      if resolved and not resolved.startswith("data:"):
        base = resolved
      continue
    rel = [word for word in _SPACES.split(attrs.get("rel", "").lower()) if word]
    url = _resolve_href(attrs.get("href", ""), base) if rel else None
    if not url:
      continue
    declared_size = largest_declared_size(attrs.get("sizes"))
    if "apple-touch-icon" in rel or "apple-touch-icon-precomposed" in rel:
      out.append(IconLink("apple-touch-icon", url, declared_size))
    elif "icon" in rel:
      out.append(IconLink("svg-icon" if _is_svg(attrs.get("type"), url) else "icon", url, declared_size))
  return out
