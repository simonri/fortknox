"""What a Bolaget document prints, read from its HTML as docs/port/tools/parity/react_pdf_texts.ts reads it from react-pdf's tree."""

from html.parser import HTMLParser


class _Texts(HTMLParser):
  """The texts of the document's innermost blocks, page section by page section."""

  def __init__(self) -> None:
    super().__init__()
    self.pages: list[list[str]] = []
    self._own = ""

  def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
    self._own = ""
    if tag == "section":
      self.pages.append([])

  def handle_data(self, data: str) -> None:
    self._own += data

  def handle_endtag(self, tag: str) -> None:
    if tag in ("div", "td", "th") and self._own.strip():
      self.pages[-1].append(self._own)
    self._own = ""


def printed_texts(html: str) -> list[list[str]]:
  """The texts of a document without a running header and footer."""
  parser = _Texts()
  parser.feed(html[html.index("<body>") :])
  return parser.pages


def printed_pages(html: str) -> list[list[str]]:
  # The footer is the first text after the header here, the last of the page in react-pdf's tree.
  return [[page[0], page[1], *page[3:], page[2]] for page in printed_texts(html)]
