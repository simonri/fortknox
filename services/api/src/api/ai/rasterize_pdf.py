"""PDF -> page images for backends that cannot read PDF bytes natively (port of lib/ai/rasterize-pdf.ts).

Most OpenAI-compatible endpoints have no PDF content part. This uses poppler's `pdftoppm`, a system binary the
self-host image installs. A missing binary is a configuration state, not a crash: callers stamp
`skipped:pdf_rasterizer_missing` and move on.
"""

import asyncio
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from api.settings import settings

DEFAULT_DPI = 110
DEFAULT_TIMEOUT_SECONDS = 60.0
_MAX_SAFE_INTEGER = 2**53 - 1
_PAGE = re.compile(r"-(\d+)\.png$")


@dataclass(frozen=True, slots=True)
class RasterizedPdf:
  pages: list[bytes]
  page_count: int
  media_type: Literal["image/png"] = "image/png"
  ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class RasterizeFailed:
  reason: Literal["rasterizer_missing", "failed"]
  error: str | None = field(default=None, compare=False)
  ok: Literal[False] = False


type RasterizePdfResult = RasterizedPdf | RasterizeFailed


class ExecError(Exception):
  pass


async def exec_file(binary: str, args: list[str], timeout: float) -> None:
  """Run the binary (execFile): FileNotFoundError when it is missing, ExecError when it fails or times out."""
  process = await asyncio.create_subprocess_exec(binary, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
  try:
    _, stderr = await asyncio.wait_for(process.communicate(), timeout)
  except TimeoutError as e:
    process.kill()
    await process.wait()
    raise ExecError(f"{binary} timed out after {timeout:g}s") from e
  if process.returncode != 0:
    raise ExecError(f"Command failed: {binary} {' '.join(args)}\n{stderr.decode(errors='replace')}")


def _page_number(file_name: str) -> int:
  # pdftoppm names pages <prefix>-1.png, <prefix>-01.png, <prefix>-001.png depending on the page count's digit
  # width. Sort by the numeric suffix.
  match = _PAGE.search(file_name)
  return int(match.group(1)) if match else _MAX_SAFE_INTEGER


async def rasterize_pdf(
  pdf: bytes,
  *,
  max_pages: float,
  dpi: int | None = None,
  binary: str | None = None,
  timeout: float | None = None,
) -> RasterizePdfResult:
  """Render the first `max_pages` pages (invoice data sits on the first page(s)). 110 dpi keeps an A4 page under
  1000x1300 px: readable, cheap in tokens."""
  binary = binary or settings.AI_PDF_RASTERIZER_BIN or "pdftoppm"
  dpi = dpi or DEFAULT_DPI
  pages_wanted = max(1, int(max_pages // 1))

  directory: Path | None = None
  try:
    directory = Path(tempfile.mkdtemp(prefix="fortknox-pdf-"))
    source = directory / "input.pdf"
    prefix = directory / "page"
    source.write_bytes(pdf)

    await exec_file(
      binary,
      ["-r", str(dpi), "-png", "-f", "1", "-l", str(pages_wanted), str(source), str(prefix)],
      timeout or DEFAULT_TIMEOUT_SECONDS,
    )

    names = sorted((n.name for n in directory.iterdir() if n.name.startswith("page-") and n.name.endswith(".png")), key=_page_number)
    if not names:
      return RasterizeFailed(reason="failed", error="pdftoppm produced no pages")
    pages = [(directory / name).read_bytes() for name in names]
    return RasterizedPdf(pages=pages, page_count=len(pages))
  except FileNotFoundError:
    return RasterizeFailed(reason="rasterizer_missing")
  except Exception as e:
    return RasterizeFailed(reason="failed", error=str(e))
  finally:
    if directory is not None:
      shutil.rmtree(directory, ignore_errors=True)
