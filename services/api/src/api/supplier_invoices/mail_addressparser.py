"""nodemailer 10.0.13's addressparser (lib/addressparser), which mailparser 3.9.32 runs over every address header: a
header value into [{name, address}] and [{name, group: [...]}] entries, comments read as names, and a bare or loose
address found in text. Ported line for line; strings are walked by UTF-16 code unit as the JS does."""

import re
from typing import Any

from api.common.js_regex import js_re

_HAS_WHITESPACE = js_re(r"\s")
_JS_SPACE = "\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
# [\s\S] (any code unit) has no js_re spelling: these two are written with the JS whitespace class directly.
_QUOTED_LOCAL_ADDR = re.compile(f'^("(?:[^"\\\\]|\\\\[\\s\\S])*"@[^{_JS_SPACE}]+)(?:[{_JS_SPACE}]+([\\s\\S]+))?\\Z')
_ADDR_SPEC = js_re(r"^[^@\s]+@[^@\s]+$")
_LOOSE_ADDR_SPEC = js_re(r"^[^@\s]+@\S+$")
_LOOSE_TEXT_ADDR = js_re(r"\s*\b[^@\s]+@[^\s]+\b\s*")
_PLAIN_LOCAL = js_re(r'^[^\s"(),:;<>@[\\\]]+$')
_QUOTED_LOCAL = re.compile('^"(?:[^"\\\\]|\\\\[\\s\\S])*"\\Z')
_SPLIT_WS = js_re(r"\s+")
MAX_NESTED_GROUP_DEPTH = 50


def _code(text: str, at: int) -> float:
  """String.prototype.charCodeAt: NaN (here -1) outside the string."""
  return ord(text[at]) if 0 <= at < len(text) else -1


def _quote_local_part(address: str) -> str:
  last_at = address.rfind("@")
  if last_at < 0:
    return address
  user = address[:last_at]
  if _PLAIN_LOCAL.search(user) or _QUOTED_LOCAL.search(user):
    return address
  return '"' + re.sub(r'(["\\])', r"\\\1", user) + '"@' + address[last_at + 1 :]


def _is_space_code(code: float) -> bool:
  return (
    code == 0x20
    or 0x09 <= code <= 0x0D
    or code == 0xA0
    or code == 0x1680
    or 0x2000 <= code <= 0x200A
    or code in (0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF)
  )


def _is_word_code(code: float) -> bool:
  return 0x30 <= code <= 0x39 or 0x41 <= code <= 0x5A or 0x61 <= code <= 0x7A or code == 0x5F


def _is_boundary(text: str, at: int) -> bool:
  return _is_word_code(_code(text, at - 1)) != _is_word_code(_code(text, at))


def _index_of_at(text: str, start: int, end: int) -> int:
  for i in range(start, end):
    if _code(text, i) == 0x40:
      return i
  return -1


def _loose_address_start(text: str) -> int:
  length = len(text)
  pos = 0
  while pos < length:
    while pos < length and _is_space_code(_code(text, pos)):
      pos += 1
    if pos >= length:
      break
    run_start = pos
    run_end = pos
    while run_end < length and not _is_space_code(_code(text, run_end)):
      run_end += 1
    at = _index_of_at(text, run_start, run_end)
    if at >= 0:
      last_boundary = -1
      for k in range(run_end, run_start, -1):
        if _is_boundary(text, k):
          last_boundary = k
          break
      atom_start = run_start
      while last_boundary >= 0 and at >= 0:
        if at > atom_start and run_end > at + 1 and last_boundary > at + 1:
          for start in range(atom_start, at):
            if _is_boundary(text, start):
              if start > run_start:
                return start
              padded = run_start
              while padded > 0 and _is_space_code(_code(text, padded - 1)):
                padded -= 1
              return padded
        atom_start = at + 1
        at = _index_of_at(text, atom_start, run_end)
    pos = run_end
  return -1


def _recover_addr_spec(data: dict[str, Any]) -> None:
  if not _HAS_WHITESPACE.search(data["address"]):
    return
  quoted = _QUOTED_LOCAL_ADDR.search(data["address"])
  if quoted:
    if not quoted.group(2):
      return
    address = quoted.group(1)
    rest = [quoted.group(2)]
  else:
    if '"' in data["address"]:
      return
    parts = _SPLIT_WS.split(data["address"])
    addr_index = next((i for i, part in enumerate(parts) if _ADDR_SPEC.search(part)), -1)
    if addr_index < 0:
      addr_index = next((i for i, part in enumerate(parts) if _LOOSE_ADDR_SPEC.search(part)), -1)
    if addr_index < 0:
      return
    address = parts.pop(addr_index)
    rest = parts
  data["address"] = address
  data["text"] = " ".join(part for part in [data["text"], *rest] if part)


def _strip_address_comments(address: str) -> tuple[str, list[str]]:
  comments: list[str] = []
  result = ""
  comment = ""
  depth = 0
  closer = ""
  last_char = ""
  i = 0
  length = len(address)
  while i < length:
    chr_ = address[i]
    if depth:
      if chr_ == "\\" and i < length - 1:
        i += 1
        comment += address[i]
      elif chr_ == "(":
        depth += 1
        comment += chr_
      elif chr_ == ")" and depth == 1:
        depth = 0
        comments.append(_js_trim(comment))
        comment = ""
        if last_char != "@" and (address[i + 1] if i + 1 < length else "") != "@":
          result += " "
          last_char = " "
      elif chr_ == ")":
        depth -= 1
        comment += chr_
      else:
        comment += chr_
      i += 1
      continue
    if closer:
      if chr_ == "\\" and closer == '"' and i < length - 1:
        i += 1
        result += chr_ + address[i]
        last_char = address[i]
        i += 1
        continue
      if chr_ == closer:
        closer = ""
    elif chr_ == '"':
      closer = '"'
    elif chr_ == "[":
      closer = "]"
    elif chr_ == "(":
      depth = 1
      i += 1
      continue
    result += chr_
    last_char = chr_
    i += 1
  if depth:
    comments.append(_js_trim(comment))
  return _js_trim(result), [text for text in comments if text]


_JS_WS = "\t\n\v\f\r                  　﻿"


def _js_trim(value: str) -> str:
  return value.strip(_JS_WS)


def _handle_address(tokens: list[dict[str, Any]], depth: int) -> list[dict[str, Any]]:
  is_group = False
  state = "text"
  addresses: list[dict[str, Any]] = []
  data: dict[str, Any] = {"address": [], "comment": [], "group": [], "text": [], "textWasQuoted": []}
  inside_quotes = False
  last_chars = {"address": "", "comment": "", "group": "", "text": ""}

  for i, token in enumerate(tokens):
    prev_token = tokens[i - 1] if i else None
    if token["type"] == "operator":
      value = token["value"]
      if value == "<":
        state = "address"
        inside_quotes = False
      elif value == "(":
        state = "comment"
        inside_quotes = False
      elif value == ":":
        state = "group"
        is_group = True
        inside_quotes = False
      elif value == '"':
        inside_quotes = not inside_quotes
        state = "text"
      else:
        state = "text"
        inside_quotes = False
    elif token["value"]:
      prev_prev_token = tokens[i - 2] if i > 1 else None
      opens_after_empty_quoted_string = (
        prev_token is not None
        and prev_token["type"] == "operator"
        and prev_token["value"] == '"'
        and bool(prev_token.get("noBreak"))
        and prev_prev_token is not None
        and prev_prev_token["type"] == "operator"
        and prev_prev_token["value"] == '"'
      )
      if state == "address":
        token["value"] = re.sub(r"^[^<]*<" + "[" + _JS_WS + "]*", "", token["value"], count=1)
      parts = data[state]
      joins = (
        prev_token is not None
        and prev_token.get("noBreak")
        and len(parts) > 0
        and (prev_token["value"] != ")" or last_chars[state] == "@" or token["value"][:1] == "@")
      )
      if joins:
        data[state][-1] += token["value"]
        if token["value"]:
          last_chars[state] = token["value"][-1]
        if state == "text" and inside_quotes:
          data["textWasQuoted"][-1] = True
      else:
        data[state].append(token["value"])
        last_chars[state] = token["value"][-1:]
        if state == "text":
          data["textWasQuoted"].append(inside_quotes or opens_after_empty_quoted_string)

  if not data["text"] and data["comment"]:
    data["text"] = data["comment"]
    data["comment"] = []

  if is_group:
    text = " ".join(data["text"])
    group_members: list[dict[str, Any]] = []
    if data["group"]:
      for member in addressparser(",".join(data["group"]), _depth=depth + 1):
        if member.get("group") is not None:
          group_members.extend(member["group"])
        else:
          group_members.append(member)
    addresses.append({"name": text or "", "group": group_members})
    return addresses

  address_comments: list[str] = []
  address_parts: list[str] = []
  for part in data["address"]:
    if "(" not in part:
      address_parts.append(part)
      continue
    stripped, comments = _strip_address_comments(part)
    address_comments.extend(comments)
    if stripped:
      address_parts.append(stripped)
  data["address"] = address_parts

  if not data["address"] and data["text"]:
    for i in range(len(data["text"]) - 1, -1, -1):
      if not data["textWasQuoted"][i] and _ADDR_SPEC.search(data["text"][i]):
        data["address"] = [data["text"].pop(i)]
        data["textWasQuoted"].pop(i)
        break
    if not data["address"]:
      extracted = False
      for i in range(len(data["text"]) - 1, -1, -1):
        if not data["textWasQuoted"][i]:
          part = data["text"][i]
          remainder = part
          at = _loose_address_start(part)
          if at >= 0:
            match = _LOOSE_TEXT_ADDR.match(part, at)
            if match:
              data["address"] = [_js_trim(match.group(0))]
              extracted = True
              remainder = part[:at] + " " + part[at + len(match.group(0)) :]
          data["text"][i] = _js_trim(remainder)
          if extracted:
            break

  if not data["text"] and data["comment"]:
    data["text"] = data["comment"]
    data["comment"] = []

  if len(data["address"]) > 1:
    data["text"] = data["text"] + data["address"][1:]
    data["address"] = data["address"][:1]

  address_from_quoted_text = not data["address"] and any(data["textWasQuoted"])
  data["text"] = " ".join(data["text"])
  data["address"] = " ".join(data["address"])

  if address_from_quoted_text and data["text"]:
    data["address"] = _quote_local_part(data["text"])
    data["text"] = ""

  _recover_addr_spec(data)

  if not data["text"] and address_comments:
    data["text"] = " ".join(address_comments)

  entry = {"address": data["address"] or data["text"] or "", "name": data["text"] or data["address"] or ""}
  if entry["address"] == entry["name"]:
    if "@" in (entry["address"] or ""):
      entry["name"] = ""
    else:
      entry["address"] = ""
  addresses.append(entry)
  return addresses


_OPERATORS = {'"': '"', "(": ")", "<": ">", ",": "", ":": ";", ";": ""}


def _tokenize(value: str) -> list[dict[str, Any]]:
  nodes: list[dict[str, Any]] = []
  node: dict[str, Any] | None = None
  expecting = ""
  escaped = False
  in_domain_literal = False
  length = len(value)
  for i in range(length):
    chr_ = value[i]
    next_chr = value[i + 1] if i < length - 1 else None
    if not escaped and not expecting:
      if not in_domain_literal and chr_ == "[":
        in_domain_literal = True
      elif in_domain_literal and chr_ in ("]", ",", ";"):
        in_domain_literal = False
    if escaped:
      pass
    elif expecting and chr_ == expecting:
      node = {"type": "operator", "value": chr_}
      if next_chr and next_chr not in (" ", "\t", "\r", "\n", ",", ";"):
        node["noBreak"] = True
      nodes.append(node)
      node = None
      expecting = ""
      escaped = False
      continue
    elif not expecting and not in_domain_literal and chr_ in _OPERATORS:
      node = {"type": "operator", "value": chr_}
      nodes.append(node)
      node = None
      expecting = _OPERATORS[chr_]
      escaped = False
      continue
    elif expecting in ('"', "'") and chr_ == "\\":
      escaped = True
      continue
    if node is None:
      node = {"type": "text", "value": ""}
      nodes.append(node)
    if chr_ == "\n":
      chr_ = " "
    if ord(chr_) >= 0x21 or chr_ in (" ", "\t"):
      node["value"] += chr_
    escaped = False
  out = []
  for item in nodes:
    item["value"] = _js_trim(str(item["value"] or ""))
    if item["value"]:
      out.append(item)
  return out


def addressparser(value: str, *, _depth: int = 0) -> list[dict[str, Any]]:
  if _depth > MAX_NESTED_GROUP_DEPTH:
    return []
  tokens = _tokenize(value or "")
  grouped: list[list[dict[str, Any]]] = []
  address: list[dict[str, Any]] = []
  for token in tokens:
    if token["type"] == "operator" and token["value"] in (",", ";"):
      if address:
        grouped.append(address)
      address = []
    else:
      address.append(token)
  if address:
    grouped.append(address)

  parsed: list[dict[str, Any]] = []
  for addr in grouped:
    parsed.extend(_handle_address(addr, _depth))

  merged: list[dict[str, Any]] = []
  for current in reversed(parsed):
    following = merged[-1] if merged else None
    if (
      following and current.get("address") == "" and current.get("name") and current.get("group") is None and following.get("address") and following.get("name")
    ):
      following["name"] = current["name"] + ", " + following["name"]
    else:
      merged.append(current)
  merged.reverse()
  return merged
