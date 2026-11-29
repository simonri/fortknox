"""html-to-text 10.0.1's `htmlToText(html)` with its default options, as mailparser calls it to derive a mail's text
from an HTML-only body (purchasing.api.02).

The DOM is built the way htmlparser2 10 builds it in HTML mode (implied closes, void elements, a stray `</p>` or
`</br>`, self-closing honoured only inside svg/math), from the stdlib tokenizer. Only the default selectors exist, so
only their formatters are ported; `tables` is empty, so a table is a block and its cells are inline.

JS measures strings in UTF-16 code units (word lengths, wrapping, long-word splits), so the text is processed with
astral characters as surrogate pairs and joined back at the end.
"""

import math
import re
from collections.abc import Callable
from html import unescape
from html.entities import html5
from html.parser import HTMLParser, attrfind_tolerant, tagfind_tolerant  # type: ignore[attr-defined]

from api.common.js_json import js_number, js_to_number

MAX_INPUT_LENGTH = 1 << 24
WORDWRAP = 80
_WHITESPACE = " \t\r\n\f\u200b"
_WS_CLASS = "".join(f"\\u{ord(c):04x}" for c in _WHITESPACE)
_LEADING_WS = re.compile(f"^[{_WS_CLASS}]")
_TRAILING_WS = re.compile(f"[{_WS_CLASS}]\\Z")
_ALL_WS_OR_EMPTY = re.compile(f"^[{_WS_CLASS}]*\\Z")
_WORD = re.compile(f"[^{_WS_CLASS}]+")
# JS \s, for the list-item filter.
_JS_BLANK = re.compile("^[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*\\Z")
_JS_LEADING_SPACE = re.compile("^[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+")

# ── htmlparser2 + domhandler ─────────────────────────────────────────────────────────────────────────────────────

_P = frozenset({"p"})
_FORM_TAGS = frozenset({"input", "option", "optgroup", "select", "button", "datalist", "textarea"})
_OPEN_IMPLIES_CLOSE: dict[str, frozenset[str]] = {
  "tr": frozenset({"tr", "th", "td"}),
  "th": frozenset({"th"}),
  "td": frozenset({"thead", "th", "td"}),
  "body": frozenset({"head", "link", "script"}),
  "li": frozenset({"li"}),
  **dict.fromkeys(("p", "h1", "h2", "h3", "h4", "h5", "h6"), _P),
  **dict.fromkeys(("select", "input", "output", "button", "datalist", "textarea"), _FORM_TAGS),
  "option": frozenset({"option"}),
  "optgroup": frozenset({"optgroup", "option"}),
  "dd": frozenset({"dd", "dt"}),
  "dt": frozenset({"dd", "dt"}),
  **dict.fromkeys(
    (
      "address",
      "article",
      "aside",
      "blockquote",
      "details",
      "div",
      "dl",
      "fieldset",
      "figcaption",
      "figure",
      "footer",
      "form",
      "header",
      "hr",
      "main",
      "nav",
      "ol",
      "pre",
      "section",
      "table",
      "ul",
    ),
    _P,
  ),  # fmt: skip
  "rt": frozenset({"rt", "rp"}),
  "rp": frozenset({"rt", "rp"}),
  "tbody": frozenset({"thead", "tbody"}),
  "tfoot": frozenset({"thead", "tbody"}),
}
_VOID = frozenset(
  {
    "area",
    "base",
    "basefont",
    "br",
    "col",
    "command",
    "embed",
    "frame",
    "hr",
    "img",
    "input",
    "isindex",
    "keygen",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
  }
)
_FOREIGN = frozenset({"math", "svg"})
_INTEGRATION = frozenset({"mi", "mo", "mn", "ms", "mtext", "annotation-xml", "foreignobject", "desc", "title"})


_CHARREF = re.compile(r"&(#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[^\t\n\f <&#;]{1,32};?)")


def _attribute_charref(match: re.Match[str]) -> str:
  ref = match.group(1)
  if ref[0] == "#":
    return unescape(match.group(0))
  if ref.endswith(";") and ref in html5:
    return html5[ref]
  for end in range(len(ref), 1, -1):
    if ref[:end] in html5:
      following = ref[end : end + 1]
      if following == "=" or (following.isascii() and following.isalnum()):
        return "&" + ref
      return html5[ref[:end]] + ref[end:]
  return "&" + ref


class _Node:
  __slots__ = ("attribs", "children", "data", "name", "parent", "type")

  def __init__(self, type_: str, name: str | None = None, attribs: dict[str, str] | None = None, data: str = "", parent: "_Node | None" = None) -> None:
    self.type = type_
    self.name = name
    self.attribs = attribs if attribs is not None else {}
    self.data = data
    self.children: list[_Node] = []
    self.parent = parent


class _DomBuilder(HTMLParser):
  def __init__(self) -> None:
    super().__init__(convert_charrefs=True)
    self.root = _Node("root")
    self.stack: list[_Node] = []
    self.foreign: list[bool] = [False]

  def _current(self) -> _Node:
    return self.stack[-1] if self.stack else self.root

  def _add(self, node: _Node) -> None:
    parent = self._current()
    node.parent = parent
    parent.children.append(node)

  def _open(self, name: str, attrs: list[tuple[str, str | None]]) -> _Node:
    implies_close = _OPEN_IMPLIES_CLOSE.get(name)
    if implies_close:
      while self.stack and self.stack[-1].name in implies_close:
        self.stack.pop()
    attribs: dict[str, str] = {}
    for key, value in attrs:
      if key not in attribs:
        attribs[key] = _to_utf16_units(value) if value is not None else ""
    # domhandler types script and style elements as their own node types, which the walk skips.
    element = _Node(name if name in ("script", "style") else "tag", name, attribs)
    self._add(element)
    if name not in _VOID:
      self.stack.append(element)
      if name in _FOREIGN:
        self.foreign.append(True)
      elif name in _INTEGRATION:
        self.foreign.append(False)
    return element

  def _html5_attrs(self) -> list[tuple[str, str | None]]:
    """The tag's attributes as HTMLParser.parse_starttag reads them, values decoded in the HTML5 attribute mode
    (htmlparser2): a legacy entity without ";" before "=" or an alphanumeric stays as written, so a URL's
    "&copy=4" is not "\u00a9=4"."""
    text = self.get_starttag_text() or ""
    match = tagfind_tolerant.match(text, 1)
    k = match.end() if match else len(text)
    attrs: list[tuple[str, str | None]] = []
    while k < len(text):
      m = attrfind_tolerant.match(text, k)
      if not m:
        break
      name, rest, value = m.group(1, 2, 3)
      if not rest:
        value = None
      elif value[:1] == "'" == value[-1:] or value[:1] == '"' == value[-1:]:
        value = value[1:-1]
      if value:
        value = _CHARREF.sub(_attribute_charref, value)
      attrs.append((name.lower(), value))
      k = m.end()
    return attrs

  def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
    self._open(tag, self._html5_attrs())

  def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
    self._open(tag, self._html5_attrs())
    if self.foreign and self.foreign[-1] and self.stack and self.stack[-1].name == tag:
      self.stack.pop()

  def handle_endtag(self, tag: str) -> None:
    if (tag in _FOREIGN or tag in _INTEGRATION) and self.foreign:
      self.foreign.pop()
    if tag not in _VOID:
      for index in range(len(self.stack) - 1, -1, -1):
        if self.stack[index].name == tag:
          del self.stack[index:]
          return
      if tag == "p":
        self._open("p", [])
        self.stack.pop()
    elif tag == "br":
      self._add(_Node("tag", "br", {}))

  def handle_data(self, data: str) -> None:
    if not data:
      return
    data = _to_utf16_units(data)
    parent = self._current()
    if parent.children and parent.children[-1].type == "text":
      parent.children[-1].data += data
    else:
      self._add(_Node("text", data=data))

  def handle_comment(self, data: str) -> None:
    self._add(_Node("comment", data=data))

  def handle_decl(self, decl: str) -> None:
    self._add(_Node("directive", data=decl))

  def handle_pi(self, data: str) -> None:
    self._add(_Node("directive", data=data))

  def unknown_decl(self, data: str) -> None:
    self._add(_Node("comment", data=data))


def _parse_document(html: str) -> _Node:
  builder = _DomBuilder()
  builder.feed(html)
  builder.close()
  return builder.root


# ── InlineTextBuilder / BlockTextBuilder ─────────────────────────────────────────────────────────────────────────


class _InlineTextBuilder:
  def __init__(self, max_line_length: int | None = None) -> None:
    self.lines: list[list[str]] = []
    self.next_line_words: list[str] = []
    self.max_line_length: int = max_line_length or WORDWRAP
    self.next_line_available_chars = self.max_line_length
    self.stashed_space = False
    self.word_break_opportunity = False

  def push_word(self, word: str, no_wrap: bool = False) -> None:
    if self.next_line_available_chars <= 0 and not no_wrap:
      self.start_new_line()
    is_line_start = len(self.next_line_words) == 0
    cost = len(word) + (0 if is_line_start else 1)
    if cost <= self.next_line_available_chars or no_wrap:
      self.next_line_words.append(word)
      self.next_line_available_chars -= cost
    else:
      first, *rest = self._split_long_word(word)
      if not is_line_start:
        self.start_new_line()
      self.next_line_words.append(first)
      self.next_line_available_chars -= len(first)
      for part in rest:
        self.start_new_line()
        self.next_line_words.append(part)
        self.next_line_available_chars -= len(part)

  def pop_word(self) -> str | None:
    if not self.next_line_words:
      return None
    last_word = self.next_line_words.pop()
    is_line_start = len(self.next_line_words) == 0
    self.next_line_available_chars += len(last_word) + (0 if is_line_start else 1)
    return last_word

  def concat_word(self, word: str, no_wrap: bool = False) -> None:
    if self.word_break_opportunity and len(word) > self.next_line_available_chars:
      self.push_word(word, no_wrap)
      self.word_break_opportunity = False
    else:
      last_word = self.pop_word()
      self.push_word(last_word + word if last_word else word, no_wrap)

  def start_new_line(self, n: int = 1) -> None:
    self.lines.append(self.next_line_words)
    for _ in range(n - 1):
      self.lines.append([])
    self.next_line_words = []
    self.next_line_available_chars = self.max_line_length

  def is_empty(self) -> bool:
    return not self.lines and not self.next_line_words

  def clear(self) -> None:
    self.lines = []
    self.next_line_words = []
    self.next_line_available_chars = self.max_line_length

  def to_string(self) -> str:
    return "\n".join(" ".join(words) for words in [*self.lines, self.next_line_words])

  def _split_long_word(self, word: str) -> list[str]:
    """With the default empty `wrapCharacters`, `firstLine.lastIndexOf(this.wrapCharacters[0])` searches for the
    string "undefined": a long word is split after the "u" of one, else kept whole (no forceWrapOnLimit)."""
    parts: list[str] = []
    while len(word) > self.max_line_length:
      first_line, remaining = word[: self.max_line_length], word[self.max_line_length :]
      split_index = first_line.rfind("undefined")
      if split_index == -1:
        break
      word = first_line[split_index + 1 :] + remaining
      parts.append(first_line[: split_index + 1])
    parts.append(word)
    return parts


class _Block:
  """BlockStackItem (ListStackItem and ListItemStackItem are blocks too)."""

  def __init__(self, next_: "_Block | None" = None, leading_line_breaks: int = 1, max_line_length: int | None = None) -> None:
    self.next = next_
    self.leading_line_breaks = leading_line_breaks
    self.inline = _InlineTextBuilder(max_line_length)
    self.raw_text = ""
    self.stashed_line_breaks = 0
    self.is_pre: bool = bool(next_ and next_.is_pre)
    self.is_no_wrap: bool = bool(next_ and next_.is_no_wrap)

  def root(self) -> "_Block":
    return self.next if self.next else self


class _List(_Block):
  def __init__(self, next_: _Block, inter_row_line_breaks: int, leading_line_breaks: int, max_line_length: int, max_prefix_length: int) -> None:
    super().__init__(next_, leading_line_breaks, max_line_length)
    self.max_prefix_length = max_prefix_length
    self.inter_row_line_breaks = inter_row_line_breaks


class _ListItem(_Block):
  def __init__(self, next_: _Block, leading_line_breaks: int, max_line_length: int, prefix: str) -> None:
    super().__init__(next_, leading_line_breaks, max_line_length)
    self.prefix = prefix


def _get_text(item: _Block) -> str:
  return item.raw_text if item.inline.is_empty() else item.raw_text + item.inline.to_string()


def _add_text(item: _Block, text: str, leading_line_breaks: int, trailing_line_breaks: int) -> None:
  parent_text = _get_text(item)
  line_breaks = max(item.stashed_line_breaks, leading_line_breaks)
  item.inline.clear()
  if parent_text:
    item.raw_text = parent_text + "\n" * line_breaks + text
  else:
    item.raw_text = text
    item.leading_line_breaks = line_breaks
  item.stashed_line_breaks = trailing_line_breaks


def _trim_character(value: str, char: str) -> str:
  start, end = 0, len(value)
  while start < end and value[start] == char:
    start += 1
  while end > start and value[end - 1] == char:
    end -= 1
  return value[start:end]


type _Transform = Callable[[str], str]


class _Builder:
  def __init__(self) -> None:
    self.stack: _Block = _Block()
    self.transforms: list[_Transform] = []

  def push_word_transform(self, transform: _Transform) -> None:
    self.transforms.append(transform)

  def pop_word_transform(self) -> None:
    if self.transforms:
      self.transforms.pop()

  def _combined_transform(self) -> _Transform | None:
    if not self.transforms:
      return None
    transforms = list(self.transforms)

    def apply(value: str) -> str:
      # applyTransformer: the most recently pushed transform runs first.
      for transform in reversed(transforms):
        value = transform(value)
      return value

    return apply

  def add_line_break(self) -> None:
    if self.stack.is_pre:
      self.stack.raw_text += "\n"
    else:
      self.stack.inline.start_new_line()

  def add_word_break_opportunity(self) -> None:
    self.stack.inline.word_break_opportunity = True

  def add_inline(self, value: str, no_word_transform: bool = False) -> None:
    item = self.stack
    if item.is_pre:
      item.raw_text += value
      return
    if len(value) == 0 or (item.stashed_line_breaks and _ALL_WS_OR_EMPTY.match(value)):
      return
    if item.stashed_line_breaks:
      item.inline.start_new_line(item.stashed_line_breaks)
    _shrink_wrap_add(value, item.inline, None if no_word_transform else self._combined_transform(), item.is_no_wrap)
    item.stashed_line_breaks = 0

  def open_block(self, leading_line_breaks: int = 1, reserved_line_length: int = 0, is_pre: bool = False) -> None:
    max_line_length = max(20, self.stack.inline.max_line_length - reserved_line_length)
    self.stack = _Block(self.stack, leading_line_breaks, max_line_length)
    if is_pre:
      self.stack.is_pre = True

  def close_block(self, trailing_line_breaks: int = 1, block_transform: _Transform | None = None) -> None:
    block = self.stack
    assert block.next is not None
    self.stack = block.next
    text = block_transform(_get_text(block)) if block_transform else _get_text(block)
    _add_text(self.stack, text, block.leading_line_breaks, max(block.stashed_line_breaks, trailing_line_breaks))

  def open_list(self, max_prefix_length: int, inter_row_line_breaks: int, leading_line_breaks: int) -> None:
    self.stack = _List(self.stack, inter_row_line_breaks, leading_line_breaks, self.stack.inline.max_line_length, max_prefix_length)

  def open_list_item(self, prefix: str) -> None:
    lst = self.stack
    assert isinstance(lst, _List)
    prefix_length = max(len(prefix), lst.max_prefix_length)
    max_line_length = max(20, lst.inline.max_line_length - prefix_length)
    self.stack = _ListItem(lst, lst.inter_row_line_breaks, max_line_length, prefix)

  def close_list_item(self) -> None:
    item = self.stack
    assert isinstance(item, _ListItem)
    lst = item.next
    assert isinstance(lst, _List)
    self.stack = lst
    prefix_length = max(len(item.prefix), lst.max_prefix_length)
    spacing = "\n" + " " * prefix_length
    text = item.prefix.ljust(prefix_length) + _get_text(item).replace("\n", spacing)
    _add_text(lst, text, item.leading_line_breaks, max(item.stashed_line_breaks, lst.inter_row_line_breaks))

  def close_list(self, trailing_line_breaks: int) -> None:
    lst = self.stack
    assert lst.next is not None
    self.stack = lst.next
    text = _get_text(lst)
    if text:
      _add_text(self.stack, text, lst.leading_line_breaks, trailing_line_breaks)

  def to_string(self) -> str:
    return _get_text(self.stack.root())


def _shrink_wrap_add(text: str, inline: _InlineTextBuilder, transform: _Transform | None, no_wrap: bool) -> None:
  if not text:
    return
  previously_stashed_space = inline.stashed_space
  words = _WORD.findall(text)
  if words:
    first = transform(words[0]) if transform else words[0]
    if previously_stashed_space or _LEADING_WS.search(text):
      inline.push_word(first, no_wrap)
    else:
      inline.concat_word(first, no_wrap)
    for word in words[1:]:
      inline.push_word(transform(word) if transform else word, no_wrap)
  inline.stashed_space = (previously_stashed_space and not words) or bool(_TRAILING_WS.search(text))


# ── Formatters (the default selectors) ───────────────────────────────────────────────────────────────────────────

_BLOCK_TAGS = frozenset({"article", "aside", "div", "footer", "form", "header", "main", "nav", "section"})
_HEADINGS = {"h1": (3, 2), "h2": (3, 2), "h3": (3, 2), "h4": (2, 2), "h5": (2, 2), "h6": (2, 2)}


def _walk(nodes: list[_Node], builder: _Builder) -> None:
  for node in nodes:
    if node.type == "text":
      builder.add_inline(node.data)
    elif node.type == "tag":
      _format(node, builder)


def _format(elem: _Node, builder: _Builder) -> None:
  name = elem.name or ""
  if name == "a":
    _format_anchor(elem, builder)
  elif name in _BLOCK_TAGS:
    builder.open_block(leading_line_breaks=1)
    _walk(elem.children, builder)
    builder.close_block(trailing_line_breaks=1)
  elif name == "blockquote":
    builder.open_block(leading_line_breaks=2, reserved_line_length=2)
    _walk(elem.children, builder)
    builder.close_block(trailing_line_breaks=2, block_transform=lambda s: "\n".join("> " + line for line in _trim_character(s, "\n").split("\n")))
  elif name == "br":
    builder.add_line_break()
  elif name in _HEADINGS:
    leading, trailing = _HEADINGS[name]
    builder.open_block(leading_line_breaks=leading)
    builder.push_word_transform(_js_upper)
    _walk(elem.children, builder)
    builder.pop_word_transform()
    builder.close_block(trailing_line_breaks=trailing)
  elif name == "hr":
    builder.open_block(leading_line_breaks=2)
    builder.add_inline("-" * WORDWRAP)
    builder.close_block(trailing_line_breaks=2)
  elif name == "img":
    _format_image(elem, builder)
  elif name in ("p", "table"):
    builder.open_block(leading_line_breaks=2)
    _walk(elem.children, builder)
    builder.close_block(trailing_line_breaks=2)
  elif name == "pre":
    builder.open_block(leading_line_breaks=2, is_pre=True)
    _walk(elem.children, builder)
    builder.close_block(trailing_line_breaks=2)
  elif name == "ul":
    _format_list(elem, builder, lambda: " * ")
  elif name == "ol":
    _format_ordered_list(elem, builder)
  elif name == "wbr":
    builder.add_word_break_opportunity()
  else:
    _walk(elem.children, builder)


def _js_upper(value: str) -> str:
  return value.upper()


def _with_brackets(value: str) -> str:
  return "[" + value + "]"


def _format_image(elem: _Node, builder: _Builder) -> None:
  alt = elem.attribs.get("alt") or ""
  src = elem.attribs.get("src") or ""
  text = alt if not src else (_with_brackets(src) if not alt else alt + " " + _with_brackets(src))
  builder.add_inline(text, no_word_transform=True)


def _format_anchor(elem: _Node, builder: _Builder) -> None:
  href = elem.attribs.get("href") or ""
  if href:
    href = re.sub(r"^mailto:", "", href)
    if href[:1] == "#":
      href = ""
  if not href:
    _walk(elem.children, builder)
    return
  collected: list[str] = []

  def collect(value: str) -> str:
    if value:
      collected.append(value)
    return value

  builder.push_word_transform(collect)
  _walk(elem.children, builder)
  builder.pop_word_transform()
  text = "".join(collected)
  builder.add_inline(href if not text else " " + _with_brackets(href), no_word_transform=True)


def _format_list(elem: _Node, builder: _Builder, next_prefix: Callable[[], str]) -> None:
  is_nested = elem.parent is not None and elem.parent.type == "tag" and elem.parent.name == "li"
  max_prefix_length = 0
  items: list[tuple[_Node, str]] = []
  for child in elem.children:
    if child.type == "text" and _JS_BLANK.match(child.data):
      continue
    if child.type != "tag" or child.name != "li":
      items.append((child, ""))
      continue
    prefix = _JS_LEADING_SPACE.sub("", next_prefix()) if is_nested else next_prefix()
    max_prefix_length = max(max_prefix_length, len(prefix))
    items.append((child, prefix))
  if not items:
    return
  builder.open_list(max_prefix_length=max_prefix_length, inter_row_line_breaks=1, leading_line_breaks=1 if is_nested else 2)
  for node, prefix in items:
    builder.open_list_item(prefix)
    _walk([node], builder)
    builder.close_list_item()
  builder.close_list(trailing_line_breaks=1 if is_nested else 2)


def _number_to_letters(num: int, base_char: str) -> str:
  digits: list[int] = []
  while True:
    num -= 1
    digits.append(num % 26)
    num = int(num / 26)
    if num <= 0:
      break
  return "".join(chr(ord(base_char) + n) for n in reversed(digits))


def _number_to_roman(num: int) -> str:
  ones, fives = ["I", "X", "C", "M"], ["V", "L", "D"]
  out: list[str] = []
  for i, ch in enumerate(reversed(str(num))):
    v = int(ch)
    if v % 5 < 4:
      out.append((fives[i] if v >= 5 else "") + ones[i] * (v % 5))
    else:
      out.append(ones[i] + (fives[i] if v < 5 else ones[i + 1]))
  return "".join(reversed(out))


def _js_number_text(value: float) -> str:
  if math.isnan(value):
    return "NaN"
  if math.isinf(value):
    return "Infinity" if value > 0 else "-Infinity"
  return js_number(int(value) if value.is_integer() else value)


def _format_ordered_list(elem: _Node, builder: _Builder) -> None:
  index = [js_to_number(elem.attribs.get("start") or "1")]
  ol_type = elem.attribs.get("type", "1")

  def marker(i: float) -> str:
    if ol_type in ("a", "A", "i", "I") and i.is_integer() and i >= 1:
      n = int(i)
      if ol_type == "a":
        return _number_to_letters(n, "a")
      if ol_type == "A":
        return _number_to_letters(n, "A")
      return _number_to_roman(n).lower() if ol_type == "i" else _number_to_roman(n)
    return _js_number_text(i)

  def next_prefix() -> str:
    current = index[0]
    index[0] = current + 1
    return " " + marker(current) + ". "

  _format_list(elem, builder, next_prefix)


def _find_bases(nodes: list[_Node]) -> list[_Node]:
  results: list[_Node] = []

  def walk(children: list[_Node]) -> None:
    for elem in children:
      if elem.type != "tag":
        continue
      if elem.name == "body":
        results.append(elem)
      else:
        walk(elem.children)

  walk(nodes)
  return results or nodes


def _to_utf16_units(value: str) -> str:
  if value.isascii():
    return value
  return "".join(ch if ord(ch) < 0x10000 else chr(0xD800 + ((ord(ch) - 0x10000) >> 10)) + chr(0xDC00 + ((ord(ch) - 0x10000) & 0x3FF)) for ch in value)


def _from_utf16_units(value: str) -> str:
  return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def html_to_text(html: str) -> str:
  """`htmlToText(html)` with html-to-text's defaults."""
  units = _to_utf16_units(html)
  if len(units) > MAX_INPUT_LENGTH:
    html = _from_utf16_units(units[:MAX_INPUT_LENGTH])
  document = _parse_document(html)
  builder = _Builder()
  _walk(_find_bases(document.children), builder)
  return _from_utf16_units(builder.to_string())
