"""Building the signed copy's PDF (the PDF half of src/lib/signing/seal.ts, pdf-lib -> pyHanko): the original's pages, each stamped in its
bottom margin, then the Signeringsbevis pages, and on a copy that will be sealed its attachments.

The copy is an incremental update: the original's bytes come first, unchanged, and what is added follows them."""

import io
import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import anyio
import pypdfium2
from pyhanko.pdf_utils import generic
from pyhanko.pdf_utils.embed import EmbeddedFileObject, EmbeddedFileParams, FileSpec
from pyhanko.pdf_utils.generic import pdf_name
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.pdf_utils.reader import PdfFileReader

from api.documents.read.pdf import _lock as pdfium_lock
from api.money import js_math_round
from api.signing.certificate_pdf import (
  STAMP_BOTTOM_OFFSET,
  STAMP_MIN_WIDTH,
  SigningCertificateData,
  render_signing_certificate,
  render_stamp_strips,
  signers_initials,
  stamp_line,
)

_INHERITED: Final = ("/Resources", "/MediaBox", "/CropBox", "/Rotate")


@dataclass(frozen=True, slots=True)
class Box:
  x: float
  y: float
  width: float
  height: float


@dataclass(frozen=True, slots=True)
class StampPlacement:
  """Where the stamp goes on a page, given its visible box and rotation."""

  # Width of the strip to draw, in the strip's own points.
  strip_width: float
  # The strip is drawn at this scale (below 1 only on pages narrower than STAMP_MIN_WIDTH).
  scale: float
  x: float
  y: float
  # Counter-clockwise degrees (0, 90, 180 or 270), so the strip reads upright on the page as displayed.
  rotate: int


@dataclass(frozen=True, slots=True)
class SignedPdfAttachment:
  """A file carried inside the signed copy."""

  name: str
  bytes: bytes
  mime_type: str
  description: str


@dataclass(frozen=True, slots=True)
class _Page:
  reference: generic.Reference
  # The page's own and inherited attributes, unresolved.
  attributes: dict[str, Any]


def stamp_placement(box: Box, rotation: float, *, min_width: float = STAMP_MIN_WIDTH, bottom_offset: float = STAMP_BOTTOM_OFFSET) -> StampPlacement:
  """The stamp sits centred in the bottom margin of the page as a reader sees it: along the crop box's bottom edge for an upright page, along
  its right edge for a page shown turned 90 degrees, and so on. The strip's own bottom-left corner lands on the displayed page's bottom-left
  corner, lifted `bottom_offset` off the edge."""
  turn = int(js_math_round(rotation / 90)) * 90 % 360
  visible_width = box.height if turn in (90, 270) else box.width
  scale = min(1, visible_width / min_width)
  strip_width = min_width if scale < 1 else visible_width
  lift = bottom_offset * scale
  right, top = box.x + box.width, box.y + box.height
  x, y = {0: (box.x, box.y + lift), 90: (right - lift, box.y), 180: (right, top - lift), 270: (box.x + lift, top)}[turn]
  return StampPlacement(strip_width, scale, x, y, turn)


def _dictionary(reference: Any) -> generic.DictionaryObject:
  dictionary = reference.get_object()
  if not isinstance(dictionary, generic.DictionaryObject):
    raise TypeError("Not a PDF dictionary")
  return dictionary


def _pages(node: generic.IndirectObject, inherited: dict[str, Any]) -> Iterator[_Page]:
  """The page tree's leaves in order, with what they inherit."""
  dictionary = _dictionary(node)
  attributes = {**inherited, **{key: dictionary.raw_get(key) for key in _INHERITED if key in dictionary}}
  if "/Kids" not in dictionary:
    yield _Page(node.reference, attributes)
    return
  for kid in list(dictionary["/Kids"]):
    yield from _pages(kid, attributes)


def _resolved(value: Any) -> Any:
  return value.get_object() if isinstance(value, generic.IndirectObject) else value


def _visible_box(page: _Page) -> Box:
  attributes = page.attributes
  x0, y0, x1, y1 = (float(_resolved(n)) for n in _resolved(attributes.get("/CropBox") or attributes["/MediaBox"]))
  return Box(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))


def _saved_by_pdfium(pdf: bytes) -> bytes:
  with pdfium_lock:
    document = pypdfium2.PdfDocument(pdf)
    try:
      out = io.BytesIO()
      document.save(out)
      return out.getvalue()
    finally:
      document.close()


def _open(pdf: bytes, page_count: int) -> tuple[IncrementalPdfFileWriter, list[_Page], list[StampPlacement]]:
  writer = IncrementalPdfFileWriter(io.BytesIO(pdf), strict=False)
  pages = list(_pages(writer.root.raw_get("/Pages"), {}))
  if len(pages) != page_count:
    raise ValueError(f"The page tree holds {len(pages)} pages, not {page_count}")
  return writer, pages, [stamp_placement(_visible_box(page), float(_resolved(page.attributes.get("/Rotate", 0)))) for page in pages]


def _open_original(pdf: bytes, page_count: int) -> tuple[IncrementalPdfFileWriter, list[_Page], list[StampPlacement]]:
  try:
    return _open(pdf, page_count)
  except Exception:
    # A file PDFium repaired when it was sent for signing (a broken cross-reference table): PDFium writes it out whole.
    return _open(_saved_by_pdfium(pdf), page_count)


def _stream(writer: IncrementalPdfFileWriter, content: bytes) -> generic.IndirectObject:
  return writer.add_object(generic.StreamObject(stream_data=content))


def _stamp(writer: IncrementalPdfFileWriter, page: _Page, placement: StampPlacement, strip: generic.IndirectObject, save_state: generic.IndirectObject) -> None:
  """Draw the strip after the page's own content, which is wrapped in q/Q first, so a page that leaves its graphics state changed cannot
  move or scale it. The page gets its own copy of the dictionaries it may share with others."""
  dictionary = _dictionary(page.reference)
  resources = generic.DictionaryObject(_resolved(page.attributes.get("/Resources")) or {})
  xobjects = generic.DictionaryObject(_resolved(resources.get("/XObject")) or {})
  name = "/SigningStamp"
  while name in xobjects:
    name += "x"
  xobjects[pdf_name(name)] = strip
  resources[pdf_name("/XObject")] = xobjects
  dictionary[pdf_name("/Resources")] = resources

  turn, scale = math.radians(placement.rotate), placement.scale
  cos, sin = round(math.cos(turn)) * scale, round(math.sin(turn)) * scale
  matrix = " ".join(f"{n:.4f}" for n in (cos, sin, -sin, cos, placement.x, placement.y))
  own: list[Any] = []
  if "/Contents" in dictionary:
    contents = dictionary["/Contents"]
    own = list(contents) if isinstance(contents, generic.ArrayObject) else [dictionary.raw_get("/Contents")]
  drawn = _stream(writer, f"\nQ q {matrix} cm {name} Do Q\n".encode())
  dictionary[pdf_name("/Contents")] = generic.ArrayObject([save_state, *own, drawn])
  writer.mark_update(page.reference)


def _append_pages(writer: IncrementalPdfFileWriter, certificate: bytes) -> None:
  """The certificate's pages at the end of the page tree, taking nothing from what its root lets pages inherit."""
  root_reference = writer.root.raw_get("/Pages")
  root = _dictionary(root_reference)
  reader = PdfFileReader(io.BytesIO(certificate))
  standalone: list[generic.DictionaryObject] = []
  for page in _pages(reader.root.raw_get("/Pages"), {}):
    own = {key: value for key, value in _dictionary(page.reference).items() if key != "/Parent"}
    plain = {"/CropBox": page.attributes["/MediaBox"], "/Rotate": generic.NumberObject(0)}
    dictionary = generic.DictionaryObject({pdf_name(key): value for key, value in {**plain, **page.attributes, **own}.items()})
    standalone.append(dictionary)
  # One import for all of them, so the pages share their fonts.
  everything = generic.ArrayObject(standalone)
  everything.container_ref = reader.root_ref
  imported = writer.import_object(everything)
  assert isinstance(imported, generic.ArrayObject)
  added = [writer.add_object(page) for page in imported]
  for reference in added:
    _dictionary(reference)[pdf_name("/Parent")] = root_reference
  root[pdf_name("/Kids")] = generic.ArrayObject([*root["/Kids"], *added])
  root[pdf_name("/Count")] = generic.NumberObject(root["/Count"] + len(added))
  writer.mark_update(root_reference)


def _attached(node: generic.DictionaryObject) -> Iterator[tuple[Any, Any]]:
  """The (name, file) pairs of a name tree."""
  names = list(node["/Names"]) if "/Names" in node else []
  yield from zip(names[::2], names[1::2], strict=True)
  for kid in node["/Kids"] if "/Kids" in node else []:
    yield from _attached(_resolved(kid))


def _attach(writer: IncrementalPdfFileWriter, attachments: Sequence[SignedPdfAttachment], now: datetime) -> None:
  names = generic.DictionaryObject(writer.root["/Names"] if "/Names" in writer.root else {})
  entries = list(_attached(names["/EmbeddedFiles"])) if "/EmbeddedFiles" in names else []
  for file in attachments:
    params = EmbeddedFileParams(creation_date=now, modification_date=now)
    data = EmbeddedFileObject.from_file_data(writer, file.bytes, mime_type=file.mime_type, params=params)
    spec = FileSpec(file.name, file_name=file.name, embedded_data=data, description=file.description)
    entries.append((generic.pdf_string(file.name), writer.add_object(spec.as_pdf_object())))
  # A name tree is sorted by name.
  entries.sort(key=lambda entry: str(entry[0]))
  tree = generic.DictionaryObject({pdf_name("/Names"): generic.ArrayObject([part for entry in entries for part in entry])})
  names[pdf_name("/EmbeddedFiles")] = writer.add_object(tree)
  writer.root[pdf_name("/Names")] = names
  writer.update_root()


async def build_signed_pdf(original: bytes, certificate: SigningCertificateData, attachments: Sequence[SignedPdfAttachment] = ()) -> bytes:
  """`certificate.original_page_count` is the original's page count. Nothing of the original is covered: the stamp has no background."""
  writer, pages, placements = await anyio.to_thread.run_sync(_open_original, original, certificate.original_page_count)
  widths = list(dict.fromkeys(p.strip_width for p in placements))
  initials = signers_initials([(s.bankid_given_name, s.bankid_surname) for s in certificate.signers])
  line = stamp_line(initials=initials, request_id=certificate.request_id, verify_url=certificate.verify_url)
  strips = await render_stamp_strips(text=line, widths=widths, fonts=certificate.fonts)
  evidence = await render_signing_certificate(certificate)

  def assemble() -> bytes:
    drawn = PdfFileReader(io.BytesIO(strips))
    strip_of = {width: writer.import_page_as_xobject(drawn, i) for i, width in enumerate(widths)}
    save_state = _stream(writer, b"q\n")
    for page, placement in zip(pages, placements, strict=True):
      _stamp(writer, page, placement, strip_of[placement.strip_width], save_state)
    _append_pages(writer, evidence)
    if attachments:
      _attach(writer, attachments, datetime.now(UTC))
    info = generic.DictionaryObject(_resolved(writer.trailer["/Info"]) if "/Info" in writer.trailer else {})
    info[pdf_name("/Producer")] = generic.pdf_string("Fortknox")
    writer.set_info(info)
    writer.document_meta.title = f"{certificate.title} (signerad)"
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()

  return await anyio.to_thread.run_sync(assemble)
