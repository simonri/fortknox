"""Whether `new URL(input)` parses, and with which scheme: the failure paths of the WHATWG URL Standard's basic URL
parser (no base URL), as Node's URL implements them.

What decides success is ported: scheme, authority, host and port (path, query and fragment never make the parser
fail). For special URLs other than file:, `url_pathname` and `url_search` also give the path and query as `new URL`
serializes them (pinned by tests/parity/events/test_parity_events.py). Hosts go through the Standard's host parser: IPv6 literals, opaque hosts of
non-special schemes, percent-decoding, UTS #46 domain-to-ASCII (`CheckHyphens=false`, `CheckBidi=true`,
`CheckJoiners=true`, `UseSTD3ASCIIRules=false`, `Transitional_Processing=false`, `VerifyDnsLength=false`; the
mapping table, ContextJ and Bidi rules come from the `idna` package), the forbidden domain code points and the IPv4
parser for hosts that end in a number. Pinned against Node by tests/parity/platform/whatwg_url.
"""

import unicodedata

import idna.core as _idna

_SPECIAL = {"ftp", "file", "http", "https", "ws", "wss"}
_FORBIDDEN_HOST = set("\x00\t\n\r #/:<>?@[\\]^|")
_FORBIDDEN_DOMAIN = _FORBIDDEN_HOST | {chr(c) for c in range(0x20)} | {"%", "\x7f"}
_HEX = set("0123456789abcdefABCDEF")
_DIGITS = set("0123456789")
_ALPHA = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")
_SCHEME_CHARS = _ALPHA | _DIGITS | set("+-.")


class _Failure(Exception):
  pass


def url_protocol(value: str) -> str | None:
  """`new URL(value).protocol` ("https:"), or None where `new URL(value)` throws."""
  try:
    return _parse(value) + ":"
  except _Failure:
    return None


def url_parses(value: str) -> bool:
  return url_protocol(value) is not None


def url_hostname(value: str) -> str | None:
  """`new URL(value).hostname`, or None where `new URL(value)` throws.

  A special URL's domain comes back lowercased and punycoded ("https://blåbär.se/x" is "xn--blbr-noae.se"), an
  IPv4 host serialized and an IPv6 host compressed in brackets ("[::1]"); a `file:` URL's "localhost" and a URL
  without a host give "".
  """
  if not url_parses(value):
    return None
  s = value.strip("".join(chr(c) for c in range(0x21)))
  s = s.replace("\t", "").replace("\n", "").replace("\r", "")
  colon = s.index(":")
  scheme = s[:colon].lower()
  rest = s[colon + 1 :]
  if scheme == "file":
    if len(rest) < 2 or rest[0] not in "/\\" or rest[1] not in "/\\":
      return ""
    body = rest[2:]
    end = next((k for k, ch in enumerate(body) if ch in "/\\?#"), len(body))
    host = body[:end]
    if host == "" or (len(host) == 2 and host[0] in _ALPHA and host[1] in ":|"):
      return ""
    ascii_host = domain_to_ascii(host)
    return "" if ascii_host == "localhost" else ascii_host
  special = scheme in _SPECIAL
  if special:
    j = 0
    while j < len(rest) and rest[j] in "/\\":
      j += 1
    rest = rest[j:]
  elif rest.startswith("//"):
    rest = rest[2:]
  else:
    return ""
  stops = "/?#\\" if special else "/?#"
  end = next((k for k, ch in enumerate(rest) if ch in stops), len(rest))
  authority = rest[:end]
  host_port = authority[authority.rfind("@") + 1 :]
  in_brackets = False
  host = host_port
  for k, ch in enumerate(host_port):
    if ch == "[":
      in_brackets = True
    elif ch == "]":
      in_brackets = False
    elif ch == ":" and not in_brackets:
      host = host_port[:k]
      break
  if host.startswith("["):
    return f"[{_ipv6_serialize(host[1:-1])}]"
  if special:
    return domain_to_ascii(host)
  # An opaque host is kept as typed, with the C0 control percent-encode set applied.
  return "".join(ch if 0x20 <= ord(ch) <= 0x7E else "".join(f"%{b:02X}" for b in ch.encode("utf-8", "surrogatepass")) for ch in host)


_DEFAULT_PORTS = {"ftp": 21, "http": 80, "https": 443, "ws": 80, "wss": 443}


def url_origin(value: str) -> str | None:
  """`new URL(value).origin` ("https://host:8443", the default port left out), "null" for a scheme without a
  tuple origin (file:, data:, opaque URLs), or None where `new URL(value)` throws. blob: URLs are not unwrapped."""
  protocol = url_protocol(value)
  if protocol is None:
    return None
  scheme = protocol[:-1]
  if scheme not in _DEFAULT_PORTS:
    return "null"
  hostname = url_hostname(value) or ""
  s = value.strip("".join(chr(c) for c in range(0x21))).replace("\t", "").replace("\n", "").replace("\r", "")
  rest = s[s.index(":") + 1 :].lstrip("/\\")
  end = next((k for k, ch in enumerate(rest) if ch in "/?#\\"), len(rest))
  host_port = rest[:end]
  host_port = host_port[host_port.rfind("@") + 1 :]
  in_brackets = False
  port = ""
  for k, ch in enumerate(host_port):
    if ch == "[":
      in_brackets = True
    elif ch == "]":
      in_brackets = False
    elif ch == ":" and not in_brackets:
      port = host_port[k + 1 :]
      break
  if port and int(port) != _DEFAULT_PORTS[scheme]:
    return f"{scheme}://{hostname}:{int(port)}"
  return f"{scheme}://{hostname}"


# The percent-encode sets of the URL Standard (§1.3), applied to code points after the C0 control set.
_QUERY_SET = set(' "#<>')
_SPECIAL_QUERY_SET = _QUERY_SET | {"'"}
_PATH_SET = _QUERY_SET | set("?^`{}")
_SINGLE_DOT = {".", "%2e"}
_DOUBLE_DOT = {"..", ".%2e", "%2e.", "%2e%2e"}


def _percent_encode(value: str, encode_set: set[str]) -> str:
  out: list[str] = []
  for ch in value:
    if ord(ch) < 0x20 or ord(ch) > 0x7E or ch in encode_set:
      # A lone surrogate is U+FFFD, as the USVString conversion of `new URL(input)` makes it.
      data = ch.encode("utf-8") if not 0xD800 <= ord(ch) <= 0xDFFF else "\ufffd".encode()
      out.append("".join(f"%{b:02X}" for b in data))
    else:
      out.append(ch)
  return "".join(out)


def _special_path_and_query(value: str) -> tuple[str, str] | None:
  """`(new URL(value).pathname, new URL(value).search)` for a special URL other than file:, None where `new URL`
  throws. The path state of the basic URL parser: '\\' separates segments as '/' does, '.' and '..' segments (also
  as '%2e', any case) are removed, each segment is percent-encoded with the path set and the query with the special
  query set; the fragment is dropped."""
  protocol = url_protocol(value)
  if protocol is None:
    return None
  scheme = protocol[:-1]
  if scheme not in _SPECIAL or scheme == "file":
    raise ValueError(f"url_pathname/url_search cover special schemes other than file:, not {scheme}:")
  s = value.strip("".join(chr(c) for c in range(0x21)))
  s = s.replace("\t", "").replace("\n", "").replace("\r", "")
  rest = s[s.index(":") + 1 :].lstrip("/\\")
  end = next((k for k, ch in enumerate(rest) if ch in "/?#\\"), len(rest))
  rest = rest[end:]
  hash_at = rest.find("#")
  if hash_at >= 0:
    rest = rest[:hash_at]
  query_at = rest.find("?")
  path, query = (rest, None) if query_at < 0 else (rest[:query_at], rest[query_at + 1 :])
  # Path start state: a leading '/' or '\\' is consumed; the rest splits on either.
  if path[:1] in ("/", "\\"):
    path = path[1:]
  segments: list[str] = []
  raw_segments = path.replace("\\", "/").split("/")
  for k, raw in enumerate(raw_segments):
    last = k == len(raw_segments) - 1
    buffer = _percent_encode(raw, _PATH_SET)
    lowered = buffer.lower()
    if lowered in _DOUBLE_DOT:
      if segments:
        segments.pop()
      if last:
        segments.append("")
    elif lowered in _SINGLE_DOT:
      if last:
        segments.append("")
    else:
      segments.append(buffer)
  pathname = "".join("/" + segment for segment in segments)
  search = "" if not query else "?" + _percent_encode(query, _SPECIAL_QUERY_SET)
  return pathname, search


def url_pathname(value: str) -> str | None:
  """`new URL(value).pathname` for an http(s)/ws(s)/ftp URL ("https://h/a\\b" is "/a/b"), None where `new URL`
  throws. Pinned against Node by test_url_pathname_and_search_match_new_url in
  tests/parity/events/test_parity_events.py."""
  parts = _special_path_and_query(value)
  return None if parts is None else parts[0]


def url_search(value: str) -> str | None:
  """`new URL(value).search` ("?x=1", "" for no or an empty query) for an http(s)/ws(s)/ftp URL, None where
  `new URL` throws."""
  parts = _special_path_and_query(value)
  return None if parts is None else parts[1]


_FRAGMENT_SET = set(' "<>`')
_USERINFO_SET = _PATH_SET | set("/:;=@[\\]|")


def url_href(value: str) -> str | None:
  """`new URL(value).href` for an http(s)/ws(s)/ftp URL, None where `new URL` throws: the origin with the credentials
  (percent-encoded, an empty password left out), the path, the query and the fragment as `new URL` serializes them."""
  parts = _special_path_and_query(value)
  origin = url_origin(value)
  if parts is None or origin is None:
    return None
  s = value.strip("".join(chr(c) for c in range(0x21))).replace("\t", "").replace("\n", "").replace("\r", "")
  scheme_end = s.index(":")
  rest = s[scheme_end + 1 :].lstrip("/\\")
  end = next((k for k, ch in enumerate(rest) if ch in "/?#\\"), len(rest))
  authority = rest[:end]
  at = authority.rfind("@")
  userinfo = ""
  if at >= 0:
    username, _, password = authority[:at].partition(":")
    username, password = _percent_encode(username, _USERINFO_SET), _percent_encode(password, _USERINFO_SET)
    if username or password:
      userinfo = username + (":" + password if password else "") + "@"
  hash_at = s.find("#", scheme_end)
  fragment = "" if hash_at < 0 else "#" + _percent_encode(s[hash_at + 1 :], _FRAGMENT_SET)
  scheme = origin[: origin.index(":")]
  return f"{scheme}://{userinfo}{origin[len(scheme) + 3 :]}{parts[0]}{parts[1]}{fragment}"


def _parse(raw: str) -> str:
  s = raw.strip("".join(chr(c) for c in range(0x21)))
  s = s.replace("\t", "").replace("\n", "").replace("\r", "")
  if not s or s[0] not in _ALPHA:
    raise _Failure
  i = 0
  while i < len(s) and s[i] in _SCHEME_CHARS:
    i += 1
  if i == len(s) or s[i] != ":":
    raise _Failure
  scheme = s[:i].lower()
  rest = s[i + 1 :]
  special = scheme in _SPECIAL
  if scheme == "file":
    _file(rest)
  elif special:
    j = 0
    while j < len(rest) and rest[j] in "/\\":
      j += 1
    _authority(rest[j:], special=True)
  elif rest.startswith("//"):
    _authority(rest[2:], special=False)
  return scheme


def _authority(rest: str, *, special: bool) -> None:
  stops = "/?#\\" if special else "/?#"
  end = next((k for k, ch in enumerate(rest) if ch in stops), len(rest))
  authority = rest[:end]
  at = authority.rfind("@")
  host_port = authority if at < 0 else authority[at + 1 :]
  if at >= 0 and host_port == "":
    raise _Failure
  # Host state: a ':' outside brackets starts the port.
  in_brackets = False
  colon = -1
  for k, ch in enumerate(host_port):
    if ch == "[":
      in_brackets = True
    elif ch == "]":
      in_brackets = False
    elif ch == ":" and not in_brackets:
      colon = k
      break
  host = host_port if colon < 0 else host_port[:colon]
  if host == "":
    if special or colon >= 0:
      raise _Failure
    return
  _host(host, opaque=not special)
  if colon >= 0:
    port = host_port[colon + 1 :]
    if any(ch not in _DIGITS for ch in port):
      raise _Failure
    if port and int(port) > 65535:
      raise _Failure


def _file(rest: str) -> None:
  if not rest or rest[0] not in "/\\":
    return
  if len(rest) < 2 or rest[1] not in "/\\":
    return
  body = rest[2:]
  end = next((k for k, ch in enumerate(body) if ch in "/\\?#"), len(body))
  host = body[:end]
  if host == "" or (len(host) == 2 and host[0] in _ALPHA and host[1] in ":|"):
    return
  _host(host, opaque=False)


def _host(value: str, *, opaque: bool) -> None:
  if value.startswith("["):
    if not value.endswith("]"):
      raise _Failure
    _ipv6(value[1:-1])
    return
  if opaque:
    if any(ch in _FORBIDDEN_HOST for ch in value):
      raise _Failure
    return
  domain = _percent_decode(value.encode("utf-8", "surrogatepass")).decode("utf-8", "replace")
  ascii_domain = _domain_to_ascii(domain)
  if any(ch in _FORBIDDEN_DOMAIN for ch in ascii_domain):
    raise _Failure
  if _ends_in_number(ascii_domain):
    _ipv4(ascii_domain)


def _percent_decode(data: bytes) -> bytes:
  out = bytearray()
  i = 0
  while i < len(data):
    b = data[i]
    if b == 0x25 and i + 2 < len(data) and chr(data[i + 1]) in _HEX and chr(data[i + 2]) in _HEX:
      out.append(int(data[i + 1 : i + 3], 16))
      i += 3
      continue
    out.append(b)
    i += 1
  return bytes(out)


# ── UTS #46 ToASCII ──────────────────────────────────────────────────────────────────────────────────────────


def _domain_to_ascii(domain: str) -> str:
  # Node (Ada) lowercases an all-ASCII domain and stops there, xn-- labels included ("xn--$" passes); only a
  # domain with a non-ASCII code point goes through UTS #46.
  if domain.isascii():
    result = domain.lower()
  else:
    result = _uts46_to_ascii(domain)
  if result == "":
    raise _Failure
  return result


def _uts46_to_ascii(domain: str) -> str:
  try:
    mapped = _idna.uts46_remap(domain, std3_rules=False)
  except _idna.IDNAError as e:
    raise _Failure from e
  labels = mapped.split(".")
  decoded: list[str] = []
  for label in labels:
    if label[:4].lower() == "xn--":
      if not label.isascii():
        raise _Failure
      try:
        uni = label[4:].encode("ascii").decode("punycode")
      except (UnicodeError, ValueError) as e:
        raise _Failure from e
      if uni == "" or uni.isascii():
        raise _Failure
      _check_label(uni, from_punycode=True)
      decoded.append(uni)
    else:
      _check_label(label, from_punycode=False)
      decoded.append(label)
  # The Bidi rule is applied to each label that has a right-to-left character (Node does not hold the other
  # labels of a Bidi domain name to RFC 5893's LTR rules).
  for label in decoded:
    if not _bidi_ok(label):
      raise _Failure
  out: list[str] = []
  for original, label in zip(labels, decoded, strict=True):
    if label.isascii():
      out.append(original if original[:4].lower() == "xn--" else label)
      continue
    try:
      out.append("xn--" + label.encode("punycode").decode("ascii"))
    except UnicodeError as e:
      raise _Failure from e
  return ".".join(out)


def _status(cp: int) -> str:
  import bisect

  from idna.uts46data import uts46_starts, uts46_statuses

  i = cp if cp < 256 else bisect.bisect_right(uts46_starts, cp) - 1
  return uts46_statuses[i]


def _check_label(label: str, *, from_punycode: bool) -> None:
  if not label:
    return
  if unicodedata.normalize("NFC", label) != label:
    raise _Failure
  if label[:4].lower() == "xn--":
    raise _Failure
  if unicodedata.category(label[0]).startswith("M"):
    raise _Failure
  for pos, ch in enumerate(label):
    cp = ord(ch)
    if from_punycode and _status(cp) not in (_idna._STATUS_VALID, _idna._STATUS_DEVIATION):
      raise _Failure
    if cp in (0x200C, 0x200D):
      try:
        ok = _idna.valid_contextj(label, pos)
      except ValueError:
        ok = False
      if not ok:
        raise _Failure


def _bidi_ok(label: str) -> bool:
  try:
    return bool(_idna.check_bidi(label))
  except _idna.IDNAError:
    return False


# ── IPv4 / IPv6 ──────────────────────────────────────────────────────────────────────────────────────────────


def _ends_in_number(value: str) -> bool:
  parts = value.split(".")
  if parts[-1] == "":
    if len(parts) == 1:
      return False
    parts.pop()
  last = parts[-1]
  if last and all(ch in _DIGITS for ch in last):
    return True
  return _ipv4_number(last) is not None


def _ipv4_number(part: str) -> int | None:
  if part == "":
    return None
  radix = 10
  if part[:2] in ("0x", "0X"):
    part, radix = part[2:], 16
  elif len(part) > 1 and part[0] == "0":
    part, radix = part[1:], 8
  if part == "":
    return 0
  allowed = {10: _DIGITS, 8: set("01234567"), 16: _HEX}[radix]
  if any(ch not in allowed for ch in part):
    return None
  return int(part, radix)


def _ipv4(value: str) -> None:
  parts = value.split(".")
  if parts[-1] == "" and len(parts) > 1:
    parts.pop()
  if len(parts) > 4:
    raise _Failure
  numbers: list[int] = []
  for part in parts:
    n = _ipv4_number(part)
    if n is None:
      raise _Failure
    numbers.append(n)
  if any(n > 255 for n in numbers[:-1]):
    raise _Failure
  if numbers[-1] >= 256 ** (5 - len(numbers)):
    raise _Failure


def _ipv6(s: str) -> None:
  address = [0] * 8
  piece = 0
  compress: int | None = None
  p = 0

  def c(k: int = 0) -> str:
    return s[p + k] if p + k < len(s) else ""

  if c() == ":":
    if c(1) != ":":
      raise _Failure
    p += 2
    piece += 1
    compress = piece
  while c() != "":
    if piece == 8:
      raise _Failure
    if c() == ":":
      if compress is not None:
        raise _Failure
      p += 1
      piece += 1
      compress = piece
      continue
    value = length = 0
    while length < 4 and c() != "" and c() in _HEX:
      value = value * 16 + int(c(), 16)
      p += 1
      length += 1
    if c() == ".":
      if length == 0:
        raise _Failure
      p -= length
      if piece > 6:
        raise _Failure
      seen = 0
      while c() != "":
        v4: int | None = None
        if seen > 0:
          if c() == "." and seen < 4:
            p += 1
          else:
            raise _Failure
        if c() == "" or c() not in _DIGITS:
          raise _Failure
        while c() != "" and c() in _DIGITS:
          n = int(c())
          if v4 is None:
            v4 = n
          elif v4 == 0:
            raise _Failure
          else:
            v4 = v4 * 10 + n
          if v4 > 255:
            raise _Failure
          p += 1
        address[piece] = address[piece] * 0x100 + (v4 or 0)
        seen += 1
        if seen in (2, 4):
          piece += 1
      if seen != 4:
        raise _Failure
      break
    if c() == ":":
      p += 1
      if c() == "":
        raise _Failure
    elif c() != "":
      raise _Failure
    address[piece] = value
    piece += 1
  if compress is None and piece != 8:
    raise _Failure


# ── url.domainToASCII ────────────────────────────────────────────────────────────────────────────────────────


def domain_to_ascii(domain: str) -> str:
  """Node's `url.domainToASCII(domain)`: the hostname a `ws:` URL ends up with after setting its hostname to
  `domain`, or "" when the setter fails.

  The setter stops at the first '/', '?', '#' or '\\' (a special URL's delimiters) and fails on a ':' outside
  brackets or an empty host. An IPv4 host comes back serialized ("0x7f.1" is "127.0.0.1"), an IPv6 literal in its
  compressed form, a domain lowercased and UTS #46 mapped ("blåbär.se" is "xn--blbr-noae.se").
  """
  end = next((k for k, ch in enumerate(domain) if ch in "/?#\\"), len(domain))
  value = domain[:end]
  in_brackets = False
  for ch in value:
    if ch == "[":
      in_brackets = True
    elif ch == "]":
      in_brackets = False
    elif ch == ":" and not in_brackets:
      return ""
  if value == "":
    return ""
  try:
    if value.startswith("["):
      if not value.endswith("]"):
        return ""
      _ipv6(value[1:-1])
      return f"[{_ipv6_serialize(value[1:-1])}]"
    decoded = _percent_decode(value.encode("utf-8", "surrogatepass")).decode("utf-8", "replace")
    ascii_domain = _domain_to_ascii(decoded)
    if any(ch in _FORBIDDEN_DOMAIN for ch in ascii_domain):
      return ""
    if _ends_in_number(ascii_domain):
      _ipv4(ascii_domain)
      return _ipv4_serialize(ascii_domain)
    return ascii_domain
  except _Failure:
    return ""


def _ipv4_serialize(value: str) -> str:
  parts = value.split(".")
  if parts[-1] == "" and len(parts) > 1:
    parts.pop()
  numbers = [n for n in (_ipv4_number(p) for p in parts) if n is not None]
  ipv4 = numbers[-1]
  for i, n in enumerate(numbers[:-1]):
    ipv4 += n * 256 ** (3 - i)
  return ".".join(str((ipv4 >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def _ipv6_serialize(value: str) -> str:
  import ipaddress

  try:
    packed = ipaddress.IPv6Address(value).packed
  except ValueError:
    # A literal the WHATWG parser takes but Python does not (none known); keep it as typed.
    return value.lower()
  pieces = [int.from_bytes(packed[i : i + 2], "big") for i in range(0, 16, 2)]
  # The first longest run of two or more zero pieces is compressed to "::".
  best_start, best_len, k = -1, 1, 0
  while k < 8:
    if pieces[k] == 0:
      run = k
      while run < 8 and pieces[run] == 0:
        run += 1
      if run - k > best_len:
        best_start, best_len = k, run - k
      k = run
    else:
      k += 1
  out = ""
  k = 0
  while k < 8:
    if k == best_start:
      out += "::" if k == 0 else ":"
      k += best_len
      continue
    out += format(pieces[k], "x")
    if k < 7:
      out += ":"
    k += 1
  return out
