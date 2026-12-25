"""Port of src/lib/collections/provider-mark.ts (early, for invoicing.api.16): the collections provider's mark, a square SVG that
Connect serves beside its catalogue entry, at `{connect base}/providers/{ref}.svg`. The installation never ships a provider's logo
itself; a provider with no file there shows the initials chip.

Only an https base yields a URL (the page's img-src allows https), plain http only for a loopback dev server.
"""

from urllib.parse import quote

from api.common.js_regex import js_re
from api.common.whatwg_url import url_hostname, url_origin, url_pathname, url_protocol
from api.common.zod import js_trim

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})
_TRAILING_SLASHES = js_re(r"\/+$")


def provider_mark_url(base_url: str | None, ref: str | None) -> str | None:
  slug = js_trim(ref or "")
  if not base_url or not slug:
    return None
  protocol = url_protocol(base_url)
  if protocol is None:
    return None
  hostname = url_hostname(base_url) or ""
  loopback = hostname in _LOOPBACK_HOSTS or f"[{hostname}]" in _LOOPBACK_HOSTS
  if protocol != "https:" and not (protocol == "http:" and loopback):
    return None
  path = _TRAILING_SLASHES.sub("", url_pathname(base_url) or "")
  return f"{url_origin(base_url)}{path}/providers/{quote(slug, safe="!'()*")}.svg"
